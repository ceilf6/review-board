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
    atomic_write_text,
    board_lock,
    get_state_root,
    read_json,
    resolve_board,
    seal_and_board_lock,
    try_file_lock,
    utc_now_iso,
)
from .privacy import redact_text
from .retry import INSUFFICIENT_BUDGET, RETRYING_STATUS, archive_attempt, decide_retry
from .staging import redact_stage_text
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
    compute_next_poll_sleep,
    epoch_to_iso,
    is_same_cli_seat,
    is_scheduling_v2,
    WINDOW_RENEWED,
    WINDOW_RETRY,
    WINDOW_SAME,
    paired_now,
    parse_utc_iso,
    pending_fallback_keys,
    resolve_dispatch_window,
    seat_timeout,
)
from .snapshots import SnapshotError, canonical_snapshot_worktree, find_repo_roots, state_root_tracked_worktree

from .cmd_interactive import cmd_join, cmd_submit  # noqa: E402,F401  (re-exported for board.py)

__all__ = ["cmd_open", "cmd_dispatch", "cmd_join", "cmd_submit", "detect_author_defaults"]


STALE_ATTEMPT_FIELDS = (
    "egress_transient",
    "retry_not_before",
    "retry_not_before_epoch",
    "retry_skipped",
    "last_failure",
    "non_retryable",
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
    return (
        seat.get("status") not in (RETRYING_STATUS, "skipped")
        and should_trigger_fallback(seat)
        and seat.get("failure_reason") != "deadline_timeout"
    )


def _first_valid_fallback(rdata: dict[str, Any], rev_cfg: dict[str, Any]) -> str | None:
    return next(iter(pending_fallback_keys(rdata, rev_cfg)), None)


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
    if any(s.get("is_fallback") for s in rdata.get("seats", [])):
        # The round's single fallback slot is already consumed (running, done, or budget-skipped placeholder).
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
            fb_cfg = rev_cfg["seats"][fb_key]
            seats_list = rdata.get("seats", [])
            seats_list.append(
                build_seat_record(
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
                    extra={"timeout_sec": required, "status": "skipped", "parse_state": "incomplete", "failure_reason": "insufficient_budget"},
                )
            )
            rdata["seats"] = seats_list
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


@dataclass(frozen=True)
class WindowBinding:
    """How running attempts relate to the dispatch window computed for this invocation."""

    mode: str
    deadline_epoch: float
    legacy_prev_deadline_epoch: float | None = None
    launch_allowed: bool = True  # fixed at resolution time: False when re-entering an already expired window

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


def _retroactively_cap_done_seat_if_past_deadline(
    srec: dict[str, Any],
    *,
    rdata: dict[str, Any],
    round_dir: Path,
    state_root: Path,
    board_id: str,
    round_num: int,
    window_deadline_epoch: float,
) -> None:
    """Re-verify an already-reaped `done` seat when `WINDOW_SAME` re-entry tightens `--timeout`."""
    sid = str(srec.get("seat_id") or "")
    sdir = validate_seat_stage_dir(state_root, board_id, round_num, sid, srec.get("staged_dir"))
    completed_epoch: float | None = None
    if sdir is not None:
        for cand in (sdir / f"{sid}.exit.rc", sdir / f"{sid}.md"):
            if cand.is_file():
                completed_epoch = cand.stat().st_mtime
                break
    if completed_epoch is None:
        started = as_epoch(srec.get("started_epoch"))
        dur = as_epoch(srec.get("duration_sec"))
        if started is not None and dur is not None:
            completed_epoch = started + dur
        else:
            completed_epoch = parse_utc_iso(srec.get("finished_at"))
    if srec.get("origin") == "headless":
        srec["attempt_round_deadline_epoch"] = window_deadline_epoch
    if completed_epoch is not None and completed_epoch > window_deadline_epoch:
        staged_md = (sdir / f"{sid}.md") if sdir is not None else None
        if staged_md is not None and staged_md.is_file():
            if srec.get("origin") == "interactive_join":
                late_dir = round_dir / "late"
                late_dir.mkdir(parents=True, exist_ok=True)
                late_path = late_dir / f"{sid}.md"
                atomic_write_text(late_path, staged_md.read_text(encoding="utf-8", errors="replace").rstrip() + "\n", mode=0o600)
                late_subs = list(rdata.get("late_submissions") or [])
                if not any(item.get("seat_id") == sid for item in late_subs):
                    late_subs.append({
                        "seat_id": sid,
                        "display_name": srec.get("display_name", sid),
                        "path": str(late_path),
                        "submitted_at": srec.get("finished_at") or utc_now_iso(),
                    })
                rdata["late_submissions"] = late_subs
            else:
                logs_dir = round_dir / "logs"
                logs_dir.mkdir(parents=True, exist_ok=True)
                body = redact_stage_text(staged_md.read_text(encoding="utf-8", errors="replace"), sdir, sid)
                atomic_write_text(logs_dir / f"{sid}.timed_out.md", body.rstrip() + "\n", mode=0o600)
            try:
                staged_md.unlink()
            except OSError:
                pass
        srec["status"] = "timeout"
        srec["parse_state"] = "incomplete"
        srec["verdict"] = None
        srec["failure_reason"] = "deadline_timeout"
        srec["attempt_round_deadline_epoch"] = window_deadline_epoch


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
    launch_fn: Any,
    now_epoch: float | None = None,
    now_mono: float | None = None,
    same_cli_fn: Any = None,
    settle_fn: Any = None,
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

    retry_failed = binding.mode == WINDOW_RETRY
    launch_allowed = binding.launch_allowed
    binding.bind_before_classification(srec)

    sdir_raw = srec.get("staged_dir")
    sdir_valid = validate_seat_stage_dir(state_root, board_id, round_num, srec["seat_id"], sdir_raw)
    if sdir_raw and sdir_valid is None and Path(str(sdir_raw)).exists():
        srec["staged_dir"] = None
        srec["pid"] = None
        if retry_failed and launch_allowed:
            launch_fn(srec)
        else:
            srec["status"] = "failed"
            srec["parse_state"] = "incomplete"
            srec["failure_reason"] = "invalid_staged_dir"
            srec["finished_at"] = utc_now_iso()
        return

    if sdir_valid is not None:
        adopted_cfg = load_persisted_launch_spec(sdir_valid, srec)
        if "same_cli" not in adopted_cfg and same_cli_fn is not None and same_cli_fn(srec):
            # Legacy attempts launched before `same_cli` was frozen in `launch.json`.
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
            if settle_fn is not None:
                settle_fn(finalized, allow_retry=not retry_failed)
            if retry_failed and launch_allowed:
                launch_fn(finalized)
            return
        invalid_md = adopted.stage_dir / f"{srec['seat_id']}.invalid.md"
        was_spawned = adopted.exit_rc_file.is_file() or adopted.pgid_file.is_file() or any(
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
            if settle_fn is not None:
                settle_fn(finalized, allow_retry=not retry_failed)
            if finalized.get("status") != "done" and retry_failed and launch_allowed:
                launch_fn(finalized)
            return
        shutil.rmtree(sdir_valid, ignore_errors=True)
        srec["staged_dir"] = None

    if not launch_allowed:
        # Interrupted before fork and the window already expired: leave it for the forced deadline seal.
        srec["status"] = "pending"
        return
    launch_fn(srec)


def _load_dispatch_reviewers_config(
    args: argparse.Namespace,
    state_root: Path,
    board_id: str,
    round_num: int,
    round_meta: dict[str, Any],
) -> dict[str, Any]:
    """Explicit `--reviewers-config` > frozen per-round snapshot > path recorded at open (legacy rounds only)."""
    if args.reviewers_config:
        cfg = load_reviewers_config(SKILL_ROOT, state_root, Path(args.reviewers_config).resolve())
        write_dispatch_config_snapshot(state_root, board_id, round_num, cfg)
        return cfg
    frozen = read_dispatch_config_snapshot(state_root, board_id, round_num)
    if frozen is not None:
        return frozen
    if is_scheduling_v2(round_meta):
        raise FileNotFoundError(
            f"缺少第 {round_num:02d} 轮冻结配置快照（可通过 --reviewers-config 显式指定配置文件恢复）"
        )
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
    snapshot_wt = canonical_snapshot_worktree(state_root, board_id, round_num)
    author_vendor = str(board_meta.get("author_vendor") or "unknown")
    author_cli = str(board_meta.get("author_cli") or "")
    poll_interval = float(args.poll_interval or 1.0)
    rev_cfg: dict[str, Any] = {}
    global_rwp: Any = None
    expected_snapshot_id = ""
    v2 = False

    active_procs: dict[str, RunningSeat] = {}

    def _admit_and_launch_seat_unlocked(srec: dict[str, Any], persist_rdata: dict[str, Any] | None = None) -> None:
        """Single admission point for every launch: first dispatch, retry relaunch, fallback, and crash re-entry.

        The hard round-deadline gate lives here; call-site gates (`_launch_due_retries` retry budget,
        `_maybe_spawn_fallback_unlocked` fallback budget) decide whether a seat is even offered to it.
        """
        # Re-check hard round deadline right before allocating a stage dir so slow prior recovery never over-spawns.
        attempt_epoch, attempt_mono = paired_now()
        dl_cap = as_epoch((persist_rdata or {}).get("deadline_epoch"))
        if dl_cap is None and persist_rdata is not None:
            dl_cap = parse_utc_iso(persist_rdata.get("deadline"))
        if dl_cap is not None and attempt_epoch >= dl_cap:
            srec["status"] = "pending"
            return
        skey = srec.get("seat_key") or srec["display_name"]
        scfg = rev_cfg.get("seats", {}).get(skey)
        if not scfg:
            srec["status"] = "failed"
            srec["parse_state"] = "incomplete"
            srec["non_retryable"] = True
            srec["failure_reason"] = f"missing seat config: {skey}"
            srec["attempt_id"] = f"cfgerr-{len(srec.get('attempts') or []) + 1}"
            archive_attempt(srec)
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
            srec["non_retryable"] = True
            srec["failure_reason"] = redact_text(str(exc))
            archive_attempt(srec)
        except Exception as exc:
            shutil.rmtree(stage_dir, ignore_errors=True)
            srec["staged_dir"] = None
            srec["status"] = "failed"
            srec["parse_state"] = "incomplete"
            # Only deterministic launch errors skip retry; EMFILE/ENOSPC-style OSErrors may be transient.
            srec["non_retryable"] = isinstance(exc, (FileNotFoundError, ValueError, PermissionError))
            srec["failure_reason"] = redact_text(str(exc))
            archive_attempt(srec)
        srec.pop("retry_not_before", None)
        srec.pop("retry_not_before_epoch", None)
        if persist_rdata is not None:
            atomic_write_json(round_file, persist_rdata)

    def _settle_finalized(srec: dict[str, Any], *, allow_retry: bool) -> None:
        """Archive the finished attempt and either park the seat in backoff or leave it for fallback."""
        archive_attempt(srec)
        if not allow_retry:
            return
        now_epoch = time.time()
        decision = decide_retry(srec, rev_cfg, scheduling_v2=v2, now_epoch=now_epoch, deadline_epoch=window_deadline_epoch)
        if decision.retry:
            not_before = now_epoch + decision.backoff_sec
            srec["auto_retries_used"] = int(srec.get("auto_retries_used") or 0) + 1
            srec["last_failure"] = {"status": srec.get("status"), "failure_reason": srec.get("failure_reason")}
            srec["status"] = RETRYING_STATUS
            srec["retry_not_before_epoch"] = not_before
            srec["retry_not_before"] = epoch_to_iso(not_before)
        elif decision.reason == INSUFFICIENT_BUDGET:
            srec["retry_skipped"] = INSUFFICIENT_BUDGET

    def _pending_retry_epochs() -> list[float]:
        with board_lock(board_dir):
            rdata = read_json(round_file)
        epochs = []
        for s in rdata.get("seats", []):
            if s.get("status") == RETRYING_STATUS:
                nb = as_epoch(s.get("retry_not_before_epoch"))
                if nb is not None:
                    epochs.append(nb)
        return epochs

    def _launch_due_retries() -> None:
        """Relaunch backoff seats whose `retry_not_before` has arrived; budget re-checked at wake time."""
        now_epoch = time.time()
        with board_lock(board_dir):
            rdata = read_json(round_file)
            due = [
                s
                for s in rdata.get("seats", [])
                if s.get("status") == RETRYING_STATUS
                and (as_epoch(s.get("retry_not_before_epoch")) or now_epoch) <= now_epoch
            ]
            if not due:
                return
            for srec in due:
                skey = srec.get("seat_key")
                if skey not in (rev_cfg.get("seats") or {}):
                    last = srec.get("last_failure") or {}
                    srec["status"] = last.get("status") or "failed"
                    srec["failure_reason"] = last.get("failure_reason") or "missing seat config"
                    srec["retry_skipped"] = "seat_config_missing"
                elif window_deadline_epoch - now_epoch < seat_timeout(rev_cfg, skey):
                    last = srec.get("last_failure") or {}
                    srec["status"] = last.get("status") or "failed"
                    srec["failure_reason"] = last.get("failure_reason")
                    srec["retry_skipped"] = INSUFFICIENT_BUDGET
                else:
                    _admit_and_launch_seat_unlocked(srec, rdata)
            if any(fallback_eligible(s) for s in rdata.get("seats", [])):
                _maybe_spawn_fallback_unlocked(
                    rdata, rev_cfg, author_vendor, lambda sr: _admit_and_launch_seat_unlocked(sr, rdata), author_cli=author_cli
                )
            atomic_write_json(round_file, rdata)

    was_already_sealed = False
    now_epoch, now_mono = paired_now()
    window_start_epoch = now_epoch
    window_deadline_epoch = now_epoch
    with seal_and_board_lock(round_dir, board_dir):
        round_meta = read_json(round_file)
        if (round_dir / ".closed").is_file() or round_meta.get("closed_at"):
            print(f"错误: 第 {round_num:02d} 轮已结算关闭 (.closed)，禁止重新派发或解封；请通过 open 开启新一轮。", file=sys.stderr)
            return 2

        expected_snapshot_id = str(round_meta["snapshot_id"])
        v2 = is_scheduling_v2(round_meta)
        rev_cfg: dict[str, Any] | None = None
        if args.reviewers_config:
            try:
                rev_cfg = _load_dispatch_reviewers_config(args, state_root, board_id, round_num, round_meta)
            except Exception as exc:
                print(f"错误: 读取 reviewers 配置失败: {exc}", file=sys.stderr)
                return 2
        if round_meta.get("sealed") and not args.retry_failed:
            was_already_sealed = True
            publish_persisted_staged_seats(round_dir, round_meta.get("seats", []), state_root)
            atomic_write_json(round_file, round_meta)
        else:
            try:
                if rev_cfg is None:
                    rev_cfg = _load_dispatch_reviewers_config(args, state_root, board_id, round_num, round_meta)
            except Exception as exc:
                print(f"错误: 读取 reviewers 配置失败: {exc}", file=sys.stderr)
                return 2
            global_rwp = rev_cfg.get("rwp_script")
            now_epoch, now_mono = paired_now()
            if args.retry_failed:
                for srec in round_meta.get("seats", []):
                    if srec.get("origin") == "headless" and srec.get("status") in RETRYABLE_FAILURE_STATUSES | {RETRYING_STATUS}:
                        srec["auto_retries_used"] = 0
                        srec.pop("retry_skipped", None)
                round_meta["sealed"] = False
                round_meta["sealed_at"] = None
                round_meta["consumed_by"] = None
                round_meta["seal_generation"] = int(round_meta.get("seal_generation") or 1) + 1
                round_meta.pop("wakeup", None)
                round_meta.pop("fallback_skipped", None)

            legacy_prev_deadline = None if v2 else parse_utc_iso(round_meta.get("deadline"))
            window = resolve_dispatch_window(
                round_meta, rev_cfg, explicit_timeout=args.timeout, retry_failed=bool(args.retry_failed), now_epoch=now_epoch
            )
            window_start_epoch = window.start_epoch
            window_deadline_epoch = window.deadline_epoch
            if window.timeout_mode is not None:
                round_meta["timeout_mode"] = window.timeout_mode
            if is_scheduling_v2(round_meta):
                # Always mirror the effective window so hosts sizing their background timeout never read a stale value.
                round_meta["round_budget_sec"] = window.timeout_sec
            if args.retry_failed:
                for srec in round_meta.get("seats", []):
                    if srec.get("status") != "skipped" or srec.get("failure_reason") != INSUFFICIENT_BUDGET:
                        continue
                    if window_deadline_epoch - now_epoch < seat_timeout(rev_cfg, str(srec.get("seat_key") or "")):
                        continue
                    srec["status"] = "pending"
                    srec["parse_state"] = None
                    srec.pop("failure_reason", None)
                    # Reviving consumes the round's single fallback slot; later primary failures must not add another.
                    round_meta["fallback_triggered"] = True
                    round_meta.pop("fallback_skipped", None)
            if window.timeout_mode == "explicit" and (args.timeout is not None or window.renewed):
                round_meta["timeout_warnings"] = window.warnings
                for warn in window.warnings:
                    print(f"警告: {warn}", file=sys.stderr)
            round_meta["timeout_sec"] = window.timeout_sec
            round_meta["dispatch_started_epoch"] = window_start_epoch
            round_meta["dispatch_started_at"] = epoch_to_iso(window_start_epoch)
            round_meta["deadline_epoch"] = window_deadline_epoch
            round_meta["deadline"] = epoch_to_iso(window_deadline_epoch, millis=False)
            binding = WindowBinding(
                mode=window.mode,
                deadline_epoch=window_deadline_epoch,
                legacy_prev_deadline_epoch=legacy_prev_deadline,
                launch_allowed=window.launch_allowed,
            )
            # Re-entering a window that already expired offline must not spawn anything new.
            launch_allowed = binding.launch_allowed

            seats_list = round_meta.get("seats", [])
            for idx, srec in enumerate(seats_list):
                st = str(srec.get("status") or "pending")
                if binding.mode == WINDOW_SAME and args.timeout is not None and st == "done":
                    _retroactively_cap_done_seat_if_past_deadline(
                        srec,
                        rdata=round_meta,
                        round_dir=round_dir,
                        state_root=state_root,
                        board_id=board_id,
                        round_num=round_num,
                        window_deadline_epoch=window_deadline_epoch,
                    )
                    continue
                if srec.get("origin") != "headless":
                    continue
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
                        launch_fn=lambda sr: _admit_and_launch_seat_unlocked(sr, round_meta),
                        now_epoch=now_epoch,
                        now_mono=now_mono,
                        same_cli_fn=lambda sr: is_same_cli_seat(
                            str(sr.get("seat_key") or ""), (rev_cfg.get("seats") or {}).get(sr.get("seat_key")) or {}, author_cli
                        ),
                        settle_fn=_settle_finalized,
                    )
                    continue

                if not launch_allowed:
                    continue
                if st == "pending" or (args.retry_failed and st in RETRYABLE_FAILURE_STATUSES | {RETRYING_STATUS}):
                    _admit_and_launch_seat_unlocked(srec, round_meta)

            # Consider every failed headless seat on the roster, including failures persisted before a crash.
            if launch_allowed and any(s.get("origin") == "headless" and fallback_eligible(s) for s in seats_list):
                _maybe_spawn_fallback_unlocked(
                    round_meta,
                    rev_cfg,
                    author_vendor,
                    lambda sr: _admit_and_launch_seat_unlocked(sr, round_meta),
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
                    _settle_finalized(seats_list[idx], allow_retry=not at_deadline)

            if not at_deadline and any(fallback_eligible(u) for u in finished_updates.values()):
                _maybe_spawn_fallback_unlocked(
                    rdata,
                    rev_cfg,
                    author_vendor,
                    lambda sr: _admit_and_launch_seat_unlocked(sr, rdata),
                    author_cli=author_cli,
                )

            atomic_write_json(round_file, rdata)

    while True:
        _reap_finished(at_deadline=False)
        _launch_due_retries()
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
                [r.seat_deadline_mono for r in active_procs.values()]
                + [deadline_mono]
                + [time.monotonic() + max(0.0, nb - time.time()) for nb in _pending_retry_epochs()],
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
