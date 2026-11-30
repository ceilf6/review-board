"""Handler for the `dispatch` subcommand (re-exporting `cmd_open`, `cmd_join`, and `cmd_submit`)."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import sys
import time
from typing import Any

from .cmd_open import SKILL_ROOT, cmd_open, detect_author_defaults
from .locks import (
    BoardResolutionError,
    atomic_write_json,
    board_lock,
    get_state_root,
    read_json,
    resolve_board,
    seal_and_board_lock,
    try_file_lock,
    utc_now_iso,
)
from .parser import FAILURE_SEAT_STATUSES
from .runners import (
    RETRYABLE_FAILURE_STATUSES,
    EgressScriptMissingError,
    RunningSeat,
    allocate_inflight_stage_dir,
    archive_and_remove_stage_dir,
    build_launch_spec,
    build_running_seat_handle,
    build_seat_record,
    finalize_finished_seat,
    kill_running_seat,
    load_persisted_launch_spec,
    load_reviewers_config,
    poll_running_seat,
    publish_persisted_staged_seats,
    read_dispatch_config_snapshot,
    read_persisted_seat_pgid,
    should_trigger_fallback,
    spawn_seat,
    sync_seat_config_fields,
    trigger_author_wakeup,
    try_seal_round,
    validate_seat_stage_dir,
    write_dispatch_config_snapshot,
)
from .scheduling import (
    LEGACY_FALLBACK_MIN_REMAINING_SEC,
    LEGACY_ISO_TRUNCATION_TOLERANCE_SEC,
    as_epoch,
    compute_round_budget,
    compute_next_poll_sleep,
    epoch_to_iso,
    explicit_timeout_warnings,
    is_same_cli_seat,
    is_scheduling_v2,
    paired_now,
    parse_utc_iso,
    seat_timeout,
)
from .snapshots import SnapshotError, canonical_snapshot_worktree, find_repo_roots, state_root_tracked_worktree

from .cmd_interactive import cmd_join, cmd_submit  # noqa: E402,F401  (re-exported for board.py)

__all__ = ["cmd_open", "cmd_dispatch", "cmd_join", "cmd_submit", "detect_author_defaults"]


STALE_ATTEMPT_FIELDS = (
    "exit_code",
    "failure_reason",
    "finished_at",
    "duration_sec",
    "stderr_tail",
    "egress_verified",
)


def _remaining_window_sec(rdata: dict[str, Any], now_epoch: float) -> float:
    dl = as_epoch(rdata.get("deadline_epoch"))
    if dl is None:
        dl = parse_utc_iso(rdata.get("deadline"))
    return (dl - now_epoch) if dl is not None else 0.0


def fallback_eligible(seat: dict[str, Any]) -> bool:
    """A finished failure that may trigger the round's single fallback (never after a window-deadline kill)."""
    return should_trigger_fallback(seat) and seat.get("failure_reason") != "deadline_timeout"


def _first_valid_fallback(rdata: dict[str, Any], rev_cfg: dict[str, Any]) -> str | None:
    existing_keys = {s.get("seat_key") for s in rdata.get("seats", [])}
    for fb_key in rdata.get("fallback_seats") or []:
        if fb_key in existing_keys:
            continue
        if (rev_cfg.get("seats") or {}).get(fb_key):
            return fb_key
    return None


def _maybe_spawn_fallback_unlocked(
    rdata: dict[str, Any],
    rev_cfg: dict[str, Any],
    author_vendor: str,
    launch_fn: Any,
    *,
    author_cli: str = "",
    now_epoch: float | None = None,
) -> None:
    """Launch at most one fallback seat per round, only if the remaining window can fit its timeout."""
    if rdata.get("sealed") or rdata.get("fallback_triggered"):
        return
    fb_key = _first_valid_fallback(rdata, rev_cfg)
    if fb_key is None:
        return
    now = time.time() if now_epoch is None else now_epoch
    remaining = _remaining_window_sec(rdata, now)
    v2 = is_scheduling_v2(rdata)
    if v2:
        required = seat_timeout(rev_cfg, fb_key)
        if remaining < required:
            rdata["fallback_skipped"] = {
                "seat_key": fb_key,
                "reason": "insufficient_budget",
                "remaining_sec": round(max(0.0, remaining), 1),
                "required_sec": required,
                "at": utc_now_iso(),
            }
            return
    elif remaining <= LEGACY_FALLBACK_MIN_REMAINING_SEC:
        return
    fb_cfg = rev_cfg["seats"][fb_key]
    seats_list = rdata.get("seats", [])
    fb_rec = build_seat_record(
        seat_id=f"seat-{len(seats_list) + 1:02d}",
        seat_key=fb_key,
        display_name=f"{fb_key}(fallback)",
        origin="headless",
        model=fb_cfg.get("model"),
        author_vendor=author_vendor,
        egress=str(fb_cfg.get("egress") or "run_with_proxy"),
        delivered=rdata.get("delivered_default") or "full",
        is_fallback=True,
        same_cli=is_same_cli_seat(fb_key, fb_cfg, author_cli),
        extra={"timeout_sec": seat_timeout(rev_cfg, fb_key)} if v2 else None,
    )
    seats_list.append(fb_rec)
    rdata["seats"] = seats_list
    rdata["fallback_triggered"] = True
    rdata.pop("fallback_skipped", None)
    launch_fn(fb_rec)


WINDOW_SAME = "same"  # crash re-entry of the persisted v2 window (possibly with a `--timeout` override)
WINDOW_RETRY = "retry"  # `--retry-failed` opened a new window
WINDOW_RENEWED = "renewed"  # first dispatch, or a legacy round (every dispatch opens a new window)


@dataclass(frozen=True)
class WindowBinding:
    """How running attempts relate to the dispatch window computed for this invocation."""

    mode: str
    deadline_epoch: float
    legacy_prev_deadline_epoch: float | None = None

    @property
    def launch_allowed(self) -> bool:
        return time.time() < self.deadline_epoch

    def bind_before_classification(self, srec: dict[str, Any]) -> None:
        if self.mode == WINDOW_SAME:
            # Same window: every running attempt belongs to the current (possibly re-timed) deadline.
            srec["attempt_round_deadline_epoch"] = self.deadline_epoch
        elif self.mode == WINDOW_RENEWED and self.legacy_prev_deadline_epoch is not None:
            if as_epoch(srec.get("attempt_round_deadline_epoch")) is None:
                srec["attempt_round_deadline_epoch"] = self.legacy_prev_deadline_epoch + LEGACY_ISO_TRUNCATION_TOLERANCE_SEC
            if as_epoch(srec.get("started_epoch")) is None:
                legacy_start = parse_utc_iso(srec.get("started_at"))
                if legacy_start is not None:
                    srec["started_epoch"] = legacy_start

    def live_window_deadline(self, srec: dict[str, Any]) -> float | None:
        """Window deadline a live orphan must already respect (renewed windows simply adopt it)."""
        if self.mode == WINDOW_RENEWED:
            return None
        return as_epoch(srec.get("attempt_round_deadline_epoch"))


def _recover_running_seat(
    *,
    srec: dict[str, Any],
    seats_list: list[dict[str, Any]],
    idx: int,
    state_root: Path,
    board_id: str,
    round_num: int,
    expected_snapshot_id: str,
    dispatch_start: float,
    binding: WindowBinding,
    active_procs: dict[str, RunningSeat],
    recovered_failures: list[dict[str, Any]],
    launch_fn: Any,
    now_epoch: float | None = None,
    now_mono: float | None = None,
    same_cli_fn: Any = None,
) -> None:
    """Adopt a live orphan seat, finalize a terminated orphan seat, or relaunch if interrupted before fork.

    Window binding (`binding.mode`):
    - `same`: every running attempt is bound to the current window deadline before classification.
    - `retry`: exited orphans are judged against the window they ran in; a live orphan already past its seat
      or old-window deadline is killed and relaunched, otherwise it is rebound to the new window.
    - `renewed` (first dispatch / legacy rounds): missing float deadlines are backfilled from the previous
      ISO deadline (+1s truncation tolerance) and live orphans are adopted into the new window.
    """
    if now_epoch is None or now_mono is None:
        now_epoch, now_mono = paired_now()

    def _relaunch(target: dict[str, Any]) -> None:
        launch_fn(target)
        if target.get("status") in FAILURE_SEAT_STATUSES:
            recovered_failures.append(target)

    retry_failed = binding.mode == WINDOW_RETRY
    launch_allowed = binding.launch_allowed
    binding.bind_before_classification(srec)

    sdir_raw = srec.get("staged_dir")
    sdir_valid = validate_seat_stage_dir(state_root, board_id, round_num, srec["seat_id"], sdir_raw)
    if sdir_raw and sdir_valid is None and Path(str(sdir_raw)).exists():
        srec["staged_dir"] = None
        srec["pid"] = None
        if retry_failed and launch_allowed:
            _relaunch(srec)
        else:
            srec["status"] = "failed"
            srec["parse_state"] = "incomplete"
            srec["failure_reason"] = "invalid_staged_dir"
            srec["finished_at"] = utc_now_iso()
            recovered_failures.append(srec)
        return

    if sdir_valid is not None:
        adopted_cfg = load_persisted_launch_spec(sdir_valid, srec)
        if same_cli_fn is not None and same_cli_fn(srec):
            # Attempts launched before same-CLI detection may carry a stale `independent` launch spec.
            srec["same_cli"] = True
            srec["independence"] = "peer"
            if isinstance(srec.get("launch_spec"), dict):
                srec["launch_spec"]["independence"] = "peer"
        recovered_pid = read_persisted_seat_pgid(sdir_valid, srec["seat_id"], int(srec.get("pid") or 0))
        if recovered_pid > 0:
            srec["pid"] = recovered_pid
        started_epoch = as_epoch(srec.get("started_epoch"))
        seat_dl_epoch = as_epoch(srec.get("seat_deadline_epoch"))
        adopted = build_running_seat_handle(
            seat_meta=srec,
            seat_cfg=adopted_cfg,
            state_root=state_root,
            board_id=board_id,
            round_num=round_num,
            stage_dir=sdir_valid,
            proc=None,
            pid=recovered_pid,
            started_at=(now_mono - max(0.0, now_epoch - started_epoch)) if started_epoch is not None else dispatch_start,
            seat_deadline_mono=(now_mono + (seat_dl_epoch - now_epoch)) if seat_dl_epoch is not None else None,
        )
        rc = poll_running_seat(adopted)
        if rc is None:
            window_dl = binding.live_window_deadline(srec)
            exceeded: list[tuple[float, str]] = []
            if seat_dl_epoch is not None and now_epoch >= seat_dl_epoch:
                exceeded.append((seat_dl_epoch, "seat_timeout"))
            if window_dl is not None and now_epoch >= window_dl:
                exceeded.append((window_dl, "deadline_timeout"))
            if not exceeded:
                srec["attempt_round_deadline_epoch"] = binding.deadline_epoch
                active_procs[srec["seat_id"]] = adopted
                return
            kill_running_seat(adopted)
            rc = poll_running_seat(adopted)
            finalized = finalize_finished_seat(
                adopted,
                rc=-9 if rc is None else rc,
                expected_snapshot_id=expected_snapshot_id,
                round_num=round_num,
                timeout_reason=min(exceeded)[1],  # the earliest exceeded deadline is the one that applied
            )
            seats_list[idx] = finalized
            if retry_failed and launch_allowed:
                _relaunch(finalized)
            else:
                recovered_failures.append(finalized)
            return
        invalid_md = adopted.stage_dir / f"{srec['seat_id']}.invalid.md"
        was_spawned = adopted.exit_rc_file.is_file() or adopted.alive_lock_file.exists() or any(
            p.is_file() and p.stat().st_size > 0
            for p in (
                adopted.staged_review,
                adopted.staged_raw_json,
                invalid_md,
                adopted.fd3_part,
                adopted.codex_out_part,
                adopted.staged_stderr,
            )
        )
        if was_spawned:
            finalized = finalize_finished_seat(
                adopted,
                rc=rc,
                expected_snapshot_id=expected_snapshot_id,
                round_num=round_num,
            )
            seats_list[idx] = finalized
            if finalized.get("status") != "done":
                if retry_failed and launch_allowed:
                    _relaunch(finalized)
                else:
                    recovered_failures.append(finalized)
            return
        shutil.rmtree(sdir_valid, ignore_errors=True)
        srec["staged_dir"] = None

    if not launch_allowed:
        # Interrupted before fork and the window already expired: leave it for the forced deadline seal.
        srec["status"] = "pending"
        return
    _relaunch(srec)


def _load_dispatch_reviewers_config(
    args: argparse.Namespace,
    state_root: Path,
    board_id: str,
    round_num: int,
    round_meta: dict[str, Any],
) -> dict[str, Any]:
    """Explicit `--reviewers-config` > frozen per-round snapshot > path recorded at open (legacy rounds)."""
    if args.reviewers_config:
        cfg = load_reviewers_config(SKILL_ROOT, state_root, Path(args.reviewers_config).resolve())
        write_dispatch_config_snapshot(state_root, board_id, round_num, cfg)
        return cfg
    frozen = read_dispatch_config_snapshot(state_root, board_id, round_num)
    if frozen is not None:
        return frozen
    cfg_str = round_meta.get("reviewers_config")
    cfg = load_reviewers_config(SKILL_ROOT, state_root, Path(str(cfg_str)).resolve() if cfg_str else None)
    write_dispatch_config_snapshot(state_root, board_id, round_num, cfg)
    return cfg


def _deliver_wakeup_once(
    board_dir: Path,
    round_file: Path,
    round_num: int,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Idempotently deliver or retry author wakeup for the current `seal_generation` and persist receipt."""
    board_meta_latest = read_json(board_dir / "board.json")
    final_rdata = read_json(round_file)
    if _needs_author_wakeup_retry(board_meta_latest, final_rdata):
        wake_info = trigger_author_wakeup(board_meta_latest, round_num, board_dir, round_meta=final_rdata)
        with board_lock(board_dir):
            final_rdata = read_json(round_file)
            if _needs_author_wakeup_retry(board_meta_latest, final_rdata):
                final_rdata["wakeup"] = wake_info
                atomic_write_json(round_file, final_rdata)
            else:
                wake_info = final_rdata["wakeup"]
    else:
        wake_info = final_rdata["wakeup"]
    return board_meta_latest, final_rdata, wake_info


def cmd_dispatch(args: argparse.Namespace) -> int:
    state_root = get_state_root()
    repo_hint: Path | None = None
    try:
        _, repo_hint = find_repo_roots(Path.cwd())
    except SnapshotError:
        pass

    try:
        board_id, board_dir, _ = resolve_board(args.board, repo_hint=repo_hint, state_root=state_root)
    except BoardResolutionError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    board_meta = read_json(board_dir / "board.json")
    round_num = int(args.round or board_meta["current_round"])
    round_dir = board_dir / f"round-{round_num:02d}"
    round_file = round_dir / "round.json"
    if not round_file.is_file():
        print(f"错误: 未找到第 {round_num:02d} 轮元数据: {round_file}", file=sys.stderr)
        return 2

    round_meta = read_json(round_file)
    if (round_dir / ".closed").is_file() or round_meta.get("closed_at"):
        print(f"错误: 第 {round_num:02d} 轮已结算关闭 (.closed)，禁止重新派发或解封；请通过 open 开启新一轮。", file=sys.stderr)
        return 2
    tracked_wt = state_root_tracked_worktree(state_root)
    if tracked_wt is not None:
        print(f"错误: 状态目录 {state_root} 位于 Git 工作树 {tracked_wt} 内且未被忽略，拒绝派发（会落盘含凭据的配置快照）。", file=sys.stderr)
        return 2
    pscan = round_meta.get("privacy_scan") or {}
    if not pscan.get("passed") and not pscan.get("bypassed"):
        print(f"隐私闸门拦截: 第 {round_num:02d} 轮未通过隐私扫描，拒绝派发。", file=sys.stderr)
        for h in (pscan.get("hits") or [])[:20]:
            print(f"  - {h['source']}:{h['line']} [{h['rule']}]: {h['excerpt']}", file=sys.stderr)
        return 2

    try:
        dispatch_lock_ctx = try_file_lock(round_dir / ".dispatch.lock")
    except OSError as exc:
        print(f"错误: 无法打开派发锁: {exc}", file=sys.stderr)
        return 2

    try:
        with dispatch_lock_ctx:
            return _run_dispatch_locked(args, state_root, board_id, board_dir, board_meta, round_num, round_dir, round_file)
    except BlockingIOError:
        print(f"错误: 第 {round_num:02d} 轮已有另一个 dispatch 进程正在运行，请等待其完成。", file=sys.stderr)
        return 2


def _run_dispatch_locked(
    args: argparse.Namespace,
    state_root: Path,
    board_id: str,
    board_dir: Path,
    board_meta: dict[str, Any],
    round_num: int,
    round_dir: Path,
    round_file: Path,
) -> int:
    if args.timeout is not None and int(args.timeout) <= 0:
        print("错误: --timeout 必须为正整数秒", file=sys.stderr)
        return 2
    round_meta = read_json(round_file)
    try:
        rev_cfg = _load_dispatch_reviewers_config(args, state_root, board_id, round_num, round_meta)
    except Exception as exc:
        print(f"错误: 读取 reviewers 配置失败: {exc}", file=sys.stderr)
        return 2
    global_rwp = rev_cfg.get("rwp_script")
    snapshot_wt = canonical_snapshot_worktree(state_root, board_id, round_num)
    expected_snapshot_id = str(round_meta["snapshot_id"])
    author_vendor = str(board_meta.get("author_vendor") or "unknown")
    author_cli = str(board_meta.get("author_cli") or "")
    v2 = is_scheduling_v2(round_meta)
    poll_interval = float(args.poll_interval or 1.0)

    active_procs: dict[str, RunningSeat] = {}

    def _launch_seat_record(srec: dict[str, Any], persist_rdata: dict[str, Any] | None = None) -> None:
        skey = srec.get("seat_key") or srec["display_name"]
        scfg = rev_cfg.get("seats", {}).get(skey)
        if not scfg:
            srec["status"] = "failed"
            srec["parse_state"] = "incomplete"
            srec["failure_reason"] = f"missing seat config: {skey}"
            if persist_rdata is not None:
                atomic_write_json(round_file, persist_rdata)
            return
        sync_seat_config_fields(srec, scfg, author_vendor, author_cli)
        srec["author_vendor"] = author_vendor
        if srec.get("staged_dir"):
            archive_and_remove_stage_dir(round_dir, state_root, board_id, round_num, srec["seat_id"], srec.get("staged_dir"))
        stage_dir = allocate_inflight_stage_dir(state_root, board_id, round_num, srec["seat_id"])
        hist = list(srec.get("attempt_history") or [])
        if stage_dir.name not in hist:
            hist.append(stage_dir.name)
        srec["attempt_history"] = hist
        # One paired clock sample is both persisted (epochs) and handed to the in-memory handle (monotonic).
        attempt_epoch, attempt_mono = paired_now()
        # Every new attempt takes its limit from the current (frozen or explicitly passed) config.
        seat_limit = seat_timeout(rev_cfg, skey) if v2 else None
        for stale in STALE_ATTEMPT_FIELDS:
            srec.pop(stale, None)
        srec["parse_state"] = None
        srec["verdict"] = None
        srec["attempt_id"] = stage_dir.name
        srec["staged_dir"] = str(stage_dir)
        srec["status"] = "running"
        srec["started_at"] = epoch_to_iso(attempt_epoch)
        srec["started_epoch"] = attempt_epoch
        srec["attempt_round_deadline_epoch"] = (persist_rdata or {}).get("deadline_epoch")
        if seat_limit is not None:
            srec["timeout_sec"] = seat_limit
            srec["seat_deadline_epoch"] = attempt_epoch + seat_limit
        else:
            srec.pop("seat_deadline_epoch", None)
        srec["pid"] = None
        build_launch_spec(srec, scfg)
        # Persist attempt registration BEFORE spawning child process so mid-batch crashes never double-spawn!
        if persist_rdata is not None:
            atomic_write_json(round_file, persist_rdata)
        try:
            running = spawn_seat(
                seat_meta=srec,
                seat_cfg=scfg,
                skill_root=SKILL_ROOT,
                state_root=state_root,
                board_id=board_id,
                round_num=round_num,
                round_dir=round_dir,
                snapshot_wt=snapshot_wt,
                global_rwp_script=global_rwp,
                stage_dir=stage_dir,
                attempt_mono=attempt_mono,
                seat_deadline_mono=(attempt_mono + seat_limit) if seat_limit is not None else None,
            )
            active_procs[srec["seat_id"]] = running
        except EgressScriptMissingError as exc:
            shutil.rmtree(stage_dir, ignore_errors=True)
            srec["staged_dir"] = None
            srec["status"] = "blocked:egress"
            srec["parse_state"] = "incomplete"
            srec["failure_reason"] = str(exc)
        except Exception as exc:
            shutil.rmtree(stage_dir, ignore_errors=True)
            srec["staged_dir"] = None
            srec["status"] = "failed"
            srec["parse_state"] = "incomplete"
            srec["failure_reason"] = str(exc)
        if persist_rdata is not None:
            atomic_write_json(round_file, persist_rdata)

    was_already_sealed = False
    now_epoch, now_mono = paired_now()
    window_start_epoch = now_epoch
    window_deadline_epoch = now_epoch
    with seal_and_board_lock(round_dir, board_dir):
        round_meta = read_json(round_file)
        if (round_dir / ".closed").is_file() or round_meta.get("closed_at"):
            print(f"错误: 第 {round_num:02d} 轮已结算关闭 (.closed)，禁止重新派发或解封；请通过 open 开启新一轮。", file=sys.stderr)
            return 2

        if round_meta.get("sealed") and not args.retry_failed:
            was_already_sealed = True
            publish_persisted_staged_seats(round_dir, round_meta.get("seats", []), state_root)
            atomic_write_json(round_file, round_meta)
        else:
            if args.retry_failed:
                round_meta["sealed"] = False
                round_meta["sealed_at"] = None
                round_meta["consumed_by"] = None
                round_meta["seal_generation"] = int(round_meta.get("seal_generation") or 1) + 1
                round_meta.pop("wakeup", None)
                round_meta.pop("fallback_skipped", None)

            # v2 crash re-entry continues the persisted window; --retry-failed and legacy rounds open a new one.
            window_renewed = bool(args.retry_failed) or not v2 or not round_meta.get("dispatch_started_epoch")
            legacy_prev_deadline = None if v2 else parse_utc_iso(round_meta.get("deadline"))
            if args.timeout is not None:
                timeout_sec = int(args.timeout)
                if v2:
                    round_meta["timeout_mode"] = "explicit"
                    headless_keys = [
                        str(s.get("seat_key")) for s in round_meta.get("seats", []) if s.get("origin") == "headless"
                    ]
                    round_meta["timeout_warnings"] = explicit_timeout_warnings(rev_cfg, headless_keys, timeout_sec)
                    for warn in round_meta["timeout_warnings"]:
                        print(f"警告: {warn}", file=sys.stderr)
            else:
                timeout_sec = int(round_meta.get("timeout_sec") or 600)
                if v2 and window_renewed and round_meta.get("timeout_mode") == "auto":
                    # A new window recomputes the auto budget from the current config, so seat limits raised via
                    # `--reviewers-config` are not cut short by a budget derived from the old limits.
                    primaries = [
                        str(s.get("seat_key"))
                        for s in round_meta.get("seats", [])
                        if s.get("origin") == "headless" and not s.get("is_fallback")
                    ]
                    pending_fallbacks = [] if round_meta.get("fallback_triggered") else list(round_meta.get("fallback_seats") or [])
                    timeout_sec = compute_round_budget(
                        rev_cfg, primaries, pending_fallbacks, join_grace_sec=float(round_meta.get("join_grace_sec") or 0)
                    )
                    round_meta["round_budget_sec"] = timeout_sec
                elif v2 and window_renewed and round_meta.get("timeout_mode") == "explicit":
                    headless_keys = [str(s.get("seat_key")) for s in round_meta.get("seats", []) if s.get("origin") == "headless"]
                    round_meta["timeout_warnings"] = explicit_timeout_warnings(rev_cfg, headless_keys, timeout_sec)
                    for warn in round_meta["timeout_warnings"]:
                        print(f"警告: {warn}", file=sys.stderr)
            window_start_epoch = now_epoch if window_renewed else float(round_meta["dispatch_started_epoch"])
            window_deadline_epoch = window_start_epoch + timeout_sec
            round_meta["timeout_sec"] = timeout_sec
            round_meta["dispatch_started_epoch"] = window_start_epoch
            round_meta["dispatch_started_at"] = epoch_to_iso(window_start_epoch)
            round_meta["deadline_epoch"] = window_deadline_epoch
            round_meta["deadline"] = epoch_to_iso(window_deadline_epoch, millis=False)
            binding = WindowBinding(
                mode=WINDOW_RETRY if args.retry_failed else (WINDOW_RENEWED if window_renewed else WINDOW_SAME),
                deadline_epoch=window_deadline_epoch,
                legacy_prev_deadline_epoch=legacy_prev_deadline,
            )
            # Re-entering a window that already expired offline must not spawn anything new.
            launch_allowed = now_epoch < window_deadline_epoch

            recovered_failures: list[dict[str, Any]] = []
            seats_list = round_meta.get("seats", [])
            for idx, srec in enumerate(seats_list):
                if srec.get("origin") != "headless":
                    continue
                st = str(srec.get("status") or "pending")
                if st == "running":
                    _recover_running_seat(
                        srec=srec,
                        seats_list=seats_list,
                        idx=idx,
                        state_root=state_root,
                        board_id=board_id,
                        round_num=round_num,
                        expected_snapshot_id=expected_snapshot_id,
                        dispatch_start=now_mono - (now_epoch - window_start_epoch),
                        binding=binding,
                        active_procs=active_procs,
                        recovered_failures=recovered_failures,
                        launch_fn=lambda sr: _launch_seat_record(sr, round_meta),
                        now_epoch=now_epoch,
                        now_mono=now_mono,
                        same_cli_fn=lambda sr: is_same_cli_seat(
                            str(sr.get("seat_key") or ""), (rev_cfg.get("seats") or {}).get(sr.get("seat_key")) or {}, author_cli
                        ),
                    )
                    continue

                if not launch_allowed:
                    continue
                if st == "pending" or (args.retry_failed and st in RETRYABLE_FAILURE_STATUSES):
                    _launch_seat_record(srec, round_meta)
                    if srec.get("status") in FAILURE_SEAT_STATUSES:
                        recovered_failures.append(srec)

            # Consider every failed headless seat on the roster, including failures persisted before a crash.
            if launch_allowed and any(s.get("origin") == "headless" and fallback_eligible(s) for s in seats_list):
                _maybe_spawn_fallback_unlocked(
                    round_meta,
                    rev_cfg,
                    author_vendor,
                    lambda sr: _launch_seat_record(sr, round_meta),
                    author_cli=author_cli,
                )

            atomic_write_json(round_file, round_meta)

    if was_already_sealed:
        board_meta_latest, final_rdata, wake_info = _deliver_wakeup_once(board_dir, round_file, round_num)
        _print_dispatch_summary(board_id, board_meta_latest["alias"], round_num, final_rdata, wake_info)
        return 0

    dispatch_start = now_mono - (now_epoch - window_start_epoch)
    deadline_mono = now_mono + (window_deadline_epoch - now_epoch)

    def _reap_finished(at_deadline: bool = False) -> None:
        finished_updates: dict[str, dict[str, Any]] = {}
        for sid, running in list(active_procs.items()):
            rc = poll_running_seat(running)
            timeout_reason: str | None = None
            if rc is None:
                if at_deadline:
                    timeout_reason = "deadline_timeout"
                elif running.seat_deadline_mono is not None and time.monotonic() >= running.seat_deadline_mono:
                    timeout_reason = "seat_timeout"
                if timeout_reason is not None:
                    kill_running_seat(running)
                    rc = poll_running_seat(running)
                    if rc is None:
                        rc = -9
            if rc is not None:
                active_procs.pop(sid, None)
                finished_updates[sid] = finalize_finished_seat(
                    running,
                    rc=rc,
                    expected_snapshot_id=expected_snapshot_id,
                    round_num=round_num,
                    timeout_reason=timeout_reason,
                )

        if not finished_updates:
            return

        with board_lock(board_dir):
            rdata = read_json(round_file)
            seats_list = rdata.get("seats", [])
            for idx, s in enumerate(seats_list):
                if s["seat_id"] in finished_updates:
                    seats_list[idx] = finished_updates[s["seat_id"]]

            if not at_deadline and any(fallback_eligible(u) for u in finished_updates.values()):
                _maybe_spawn_fallback_unlocked(
                    rdata,
                    rev_cfg,
                    author_vendor,
                    lambda sr: _launch_seat_record(sr, rdata),
                    author_cli=author_cli,
                )

            atomic_write_json(round_file, rdata)

    while True:
        _reap_finished(at_deadline=False)
        # Check the window first: re-entering after an offline expiry must seal as `deadline` (the forced path
        # still reports `all_seats_terminal` when the round was genuinely sealable within the window).
        if time.monotonic() < deadline_mono:
            sealed, final_rdata = try_seal_round(
                board_dir=board_dir,
                round_dir=round_dir,
                round_file=round_file,
                state_root=state_root,
                dispatch_started_monotonic=dispatch_start,
                force_deadline=False,
            )
            if sealed:
                break
        if time.monotonic() >= deadline_mono:
            _reap_finished(at_deadline=True)
            _, final_rdata = try_seal_round(
                board_dir=board_dir,
                round_dir=round_dir,
                round_file=round_file,
                state_root=state_root,
                dispatch_started_monotonic=dispatch_start,
                force_deadline=True,
            )
            break
        time.sleep(
            compute_next_poll_sleep(
                poll_interval,
                time.monotonic(),
                [r.seat_deadline_mono for r in active_procs.values()] + [deadline_mono],
            )
        )

    board_meta_latest, final_rdata, wake_info = _deliver_wakeup_once(board_dir, round_file, round_num)
    _print_dispatch_summary(board_id, board_meta_latest["alias"], round_num, final_rdata, wake_info)
    return 0


def _needs_author_wakeup_retry(board_meta: dict[str, Any], rdata: dict[str, Any]) -> bool:
    if "wakeup" not in rdata:
        return True
    existing = rdata.get("wakeup")
    if isinstance(existing, dict) and existing.get("triggered"):
        return False
    author_cli = str(board_meta.get("author_cli") or "").strip().lower()
    author_session = str(board_meta.get("author_session") or "").strip()
    return author_cli == "codex" and bool(author_session)


def _print_dispatch_summary(
    board_id: str,
    alias: str,
    round_num: int,
    final_rdata: dict[str, Any],
    wake_info: dict[str, Any],
) -> None:
    print(json.dumps({
        "board_id": board_id,
        "alias": alias,
        "round": round_num,
        "sealed": final_rdata.get("sealed"),
        "seal_reason": final_rdata.get("seal_reason"),
        "seats": [
            {
                "seat_id": s["seat_id"],
                "display_name": s.get("display_name"),
                "status": s.get("status"),
                "parse_state": s.get("parse_state"),
                "verdict": s.get("verdict"),
                "exit_code": s.get("exit_code"),
            }
            for s in final_rdata.get("seats", [])
        ],
        "wakeup": wake_info,
    }, ensure_ascii=False, indent=2))
