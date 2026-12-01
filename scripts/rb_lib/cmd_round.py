"""Handler for the `dispatch` subcommand (re-exporting `cmd_open`, `cmd_join`, and `cmd_submit`)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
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
from .privacy import redact_text
from .recovery import (
    cleanup_unspawned_stage_dir,
    fallback_eligible,
    mark_done_seats_past_deadline,
    maybe_spawn_fallback_unlocked,
    prepare_dispatch_window_locked,
    recover_running_seat,
)
from .retry import (
    INSUFFICIENT_BUDGET,
    RETRYING_STATUS,
    archive_attempt,
    decide_retry,
    plan_retry,
    release_retry_plan,
    reset_manual_retry_state,
)
from .runners import (
    RETRYABLE_FAILURE_STATUSES,
    EgressScriptMissingError,
    RunningSeat,
    allocate_inflight_stage_dir,
    archive_and_remove_stage_dir,
    build_launch_spec,
    finalize_finished_seat,
    kill_running_seat,
    load_reviewers_config,
    poll_running_seat,
    publish_persisted_staged_seats,
    read_dispatch_config_snapshot,
    spawn_seat,
    sync_seat_config_fields,
    trigger_author_wakeup,
    try_seal_round,
    write_dispatch_config_snapshot,
)
from .scheduling import (
    WINDOW_SAME,
    as_epoch,
    compute_next_poll_sleep,
    epoch_to_iso,
    is_same_cli_seat,
    is_scheduling_v2,
    paired_now,
    parse_utc_iso,
    seat_timeout,
)
from .snapshots import SnapshotError, canonical_snapshot_worktree, find_repo_roots, state_root_tracked_worktree
from .staging import complete_pending_cap_archives, load_redaction_manifest_strict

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
    "completed_epoch",
    "duration_sec",
    "stderr_tail",
    "egress_verified",
    "pending_cap_archive",
    "redaction_quarantined",
    "redaction_verified",
    "attempt_auto_retry",
)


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
    window_generation = 1

    active_procs: dict[str, RunningSeat] = {}

    def _admit_and_launch_seat_unlocked(srec: dict[str, Any], persist_rdata: dict[str, Any] | None = None) -> None:
        """Single admission point for every launch: first dispatch, retry relaunch, fallback, and crash re-entry."""
        attempt_epoch, attempt_mono = paired_now()
        dl_cap = as_epoch((persist_rdata or {}).get("deadline_epoch"))
        if dl_cap is None and persist_rdata is not None:
            dl_cap = parse_utc_iso(persist_rdata.get("deadline"))
        if dl_cap is not None and attempt_epoch >= dl_cap:
            if srec.get("status") == RETRYING_STATUS:
                release_retry_plan(srec, INSUFFICIENT_BUDGET, srec.get("failure_reason"))
            else:
                srec["status"] = "pending"
            return
        cur_win_gen = int((persist_rdata or {}).get("window_generation") or window_generation)
        was_auto_retry = int(srec.get("auto_retries_used") or 0) > 0
        skey = srec.get("seat_key") or srec["display_name"]
        scfg = rev_cfg.get("seats", {}).get(skey)
        if not scfg:
            for stale in STALE_ATTEMPT_FIELDS:
                srec.pop(stale, None)
            srec["attempt_auto_retry"] = was_auto_retry
            srec["attempt_window_generation"] = cur_win_gen
            srec["status"] = "failed"
            srec["parse_state"] = "incomplete"
            srec["non_retryable"] = True
            srec["failure_reason"] = f"missing seat config: {skey}"
            srec["redaction_verified"] = True
            srec["finished_at"] = utc_now_iso()
            srec["attempt_id"] = f"cfgerr-{len(srec.get('attempts') or []) + 1}"
            archive_attempt(srec)
            if persist_rdata is not None:
                atomic_write_json(round_file, persist_rdata)
            return
        sync_seat_config_fields(srec, scfg, author_vendor, author_cli)
        srec["author_vendor"] = author_vendor
        if srec.get("staged_dir"):
            archive_and_remove_stage_dir(
                round_dir,
                state_root,
                board_id,
                round_num,
                srec["seat_id"],
                srec.get("staged_dir"),
                origin=str(srec.get("origin") or "headless"),
            )
        stage_dir = allocate_inflight_stage_dir(state_root, board_id, round_num, srec["seat_id"])
        hist = list(srec.get("attempt_history") or [])
        if stage_dir.name not in hist:
            hist.append(stage_dir.name)
        srec["attempt_history"] = hist
        seat_limit = seat_timeout(rev_cfg, skey) if v2 else None
        for stale in STALE_ATTEMPT_FIELDS:
            srec.pop(stale, None)
        srec["attempt_auto_retry"] = was_auto_retry
        srec["parse_state"] = None
        srec["verdict"] = None
        srec["attempt_id"] = stage_dir.name
        srec["staged_dir"] = str(stage_dir)
        srec["status"] = "running"
        srec["started_at"] = epoch_to_iso(attempt_epoch)
        srec["started_epoch"] = attempt_epoch
        srec["attempt_window_generation"] = cur_win_gen
        srec["attempt_round_deadline_epoch"] = (persist_rdata or {}).get("deadline_epoch")
        if seat_limit is not None:
            srec["timeout_sec"] = seat_limit
            srec["seat_deadline_epoch"] = attempt_epoch + seat_limit
        else:
            srec.pop("seat_deadline_epoch", None)
        srec["pid"] = None
        build_launch_spec(srec, scfg)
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
            manifest = load_redaction_manifest_strict(stage_dir, srec["seat_id"], required=True)
            reason = redact_text(str(exc), manifest[0]) if manifest is not None else "egress_script_missing"
            if cleanup_unspawned_stage_dir(stage_dir, srec["seat_id"]):
                srec["staged_dir"] = None
            srec["status"] = "blocked:egress"
            srec["parse_state"] = "incomplete"
            srec["non_retryable"] = True
            srec["failure_reason"] = reason
            srec["redaction_verified"] = True
            srec["finished_at"] = utc_now_iso()
            archive_attempt(srec)
        except Exception as exc:
            manifest = load_redaction_manifest_strict(stage_dir, srec["seat_id"], required=True)
            if manifest is not None:
                reason = redact_text(str(exc), manifest[0])
            elif isinstance(exc, FileNotFoundError):
                reason = "cli_binary_not_found"
            elif isinstance(exc, ValueError):
                reason = "invalid_seat_config"
            else:
                reason = "launch_error_redaction_unavailable"
            if cleanup_unspawned_stage_dir(stage_dir, srec["seat_id"]):
                srec["staged_dir"] = None
            srec["status"] = "failed"
            srec["parse_state"] = "incomplete"
            # Pre-supervision startup errors mark non_retryable=True; fallback_eligible evaluates fallback next.
            srec["non_retryable"] = True
            srec["failure_reason"] = reason
            srec["redaction_verified"] = True
            srec["finished_at"] = utc_now_iso()
            archive_attempt(srec)
        srec.pop("retry_not_before", None)
        srec.pop("retry_not_before_epoch", None)
        if persist_rdata is not None:
            atomic_write_json(round_file, persist_rdata)

    def _settle_finalized(srec: dict[str, Any], *, allow_retry: bool) -> None:
        archive_attempt(srec)
        if not allow_retry:
            return
        now_epoch = time.time()
        decision = decide_retry(srec, rev_cfg, scheduling_v2=v2, now_epoch=now_epoch, deadline_epoch=window_deadline_epoch)
        if decision.retry:
            plan_retry(srec, decision, now_epoch=now_epoch)
        elif decision.reason == INSUFFICIENT_BUDGET:
            srec["retry_skipped"] = INSUFFICIENT_BUDGET

    def _launch_due_retries() -> float | None:
        """Pre-check all `retrying` seats under lock and re-verify per-seat budget right before each launch."""
        next_epoch: float | None = None
        with board_lock(board_dir):
            now_epoch = time.time()
            rdata = read_json(round_file)
            mutated = False
            due = []
            for srec in rdata.get("seats", []):
                if srec.get("status") != RETRYING_STATUS:
                    continue
                skey = srec.get("seat_key")
                nb = as_epoch(srec.get("retry_not_before_epoch"))
                effective_start = max(now_epoch, nb if nb is not None else now_epoch)
                if skey not in (rev_cfg.get("seats") or {}):
                    release_retry_plan(srec, "seat_config_missing", srec.get("failure_reason") or "missing seat config")
                    mutated = True
                elif window_deadline_epoch - effective_start < seat_timeout(rev_cfg, skey):
                    release_retry_plan(srec, INSUFFICIENT_BUDGET, srec.get("failure_reason"))
                    mutated = True
                elif nb is None or nb <= now_epoch:
                    due.append(srec)
                elif next_epoch is None or nb < next_epoch:
                    next_epoch = nb
            if not due and not mutated:
                return next_epoch
            for srec in due:
                launch_now = time.time()
                skey = srec.get("seat_key")
                if skey not in (rev_cfg.get("seats") or {}):
                    release_retry_plan(srec, "seat_config_missing", srec.get("failure_reason") or "missing seat config")
                elif window_deadline_epoch - launch_now < seat_timeout(rev_cfg, skey):
                    release_retry_plan(srec, INSUFFICIENT_BUDGET, srec.get("failure_reason"))
                else:
                    _admit_and_launch_seat_unlocked(srec, rdata)
            if any(fallback_eligible(s) for s in rdata.get("seats", [])):
                maybe_spawn_fallback_unlocked(
                    rdata, rev_cfg, author_vendor, lambda sr: _admit_and_launch_seat_unlocked(sr, rdata), author_cli=author_cli
                )
            atomic_write_json(round_file, rdata)
            return next_epoch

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
        rev_cfg_opt: dict[str, Any] | None = None
        if args.reviewers_config:
            try:
                rev_cfg_opt = _load_dispatch_reviewers_config(args, state_root, board_id, round_num, round_meta)
            except Exception as exc:
                print(f"错误: 读取 reviewers 配置失败: {exc}", file=sys.stderr)
                return 2

        if complete_pending_cap_archives(round_meta, round_dir, state_root):
            atomic_write_json(round_file, round_meta)

        if round_meta.get("sealed") and not args.retry_failed:
            was_already_sealed = True
            publish_persisted_staged_seats(round_dir, round_meta.get("seats", []), state_root)
            atomic_write_json(round_file, round_meta)
        else:
            try:
                rev_cfg = rev_cfg_opt if rev_cfg_opt is not None else _load_dispatch_reviewers_config(
                    args, state_root, board_id, round_num, round_meta
                )
            except Exception as exc:
                print(f"错误: 读取 reviewers 配置失败: {exc}", file=sys.stderr)
                return 2
            global_rwp = rev_cfg.get("rwp_script")
            now_epoch, now_mono = paired_now()
            binding = prepare_dispatch_window_locked(
                round_meta,
                rev_cfg,
                explicit_timeout=args.timeout,
                retry_failed=bool(args.retry_failed),
                now_epoch=now_epoch,
            )
            window_generation = binding.window_generation
            window_start_epoch = binding.start_epoch
            window_deadline_epoch = binding.deadline_epoch
            launch_allowed = binding.launch_allowed

            if binding.mode == WINDOW_SAME:
                mark_done_seats_past_deadline(
                    round_meta,
                    state_root=state_root,
                    board_id=board_id,
                    round_num=round_num,
                    window_deadline_epoch=window_deadline_epoch,
                )
                atomic_write_json(round_file, round_meta)
                if complete_pending_cap_archives(round_meta, round_dir, state_root):
                    atomic_write_json(round_file, round_meta)
            else:
                # Persist new window, generation, frozen deadlines, and `retry_window_inflight` BEFORE touching any seat.
                atomic_write_json(round_file, round_meta)

            seats_list = round_meta.get("seats", [])
            for idx, srec in enumerate(seats_list):
                if srec.get("origin") != "headless":
                    continue
                st = str(srec.get("status") or "pending")
                if st == "running":
                    recover_running_seat(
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
                        same_cli_fn=lambda sr: is_same_cli_seat(
                            str(sr.get("seat_key") or ""), (rev_cfg.get("seats") or {}).get(sr.get("seat_key")) or {}, author_cli
                        ),
                        settle_fn=_settle_finalized,
                    )
                    continue

                if not launch_allowed:
                    continue
                manual_retry = binding.is_manual_retry_for(srec)
                if st == "pending" or (manual_retry and st in RETRYABLE_FAILURE_STATUSES | {RETRYING_STATUS}):
                    if manual_retry:
                        reset_manual_retry_state(srec)
                    _admit_and_launch_seat_unlocked(srec, round_meta)

            if launch_allowed and any(s.get("origin") == "headless" and fallback_eligible(s) for s in seats_list):
                maybe_spawn_fallback_unlocked(
                    round_meta,
                    rev_cfg,
                    author_vendor,
                    lambda sr: _admit_and_launch_seat_unlocked(sr, round_meta),
                    author_cli=author_cli,
                )

            round_meta.pop("retry_window_inflight", None)
            atomic_write_json(round_file, round_meta)

    if was_already_sealed:
        board_meta_latest, final_rdata, wake_info = _deliver_wakeup_once(board_dir, round_file, round_num)
        _print_dispatch_summary(board_id, board_meta_latest["alias"], round_num, final_rdata, wake_info)
        return 0

    dispatch_start = now_mono - (now_epoch - window_start_epoch)
    deadline_mono = now_mono + (window_deadline_epoch - now_epoch)

    def _reap_finished(cur_mono: float) -> None:
        at_deadline = cur_mono >= deadline_mono
        finished_updates: dict[str, dict[str, Any]] = {}
        for sid, running in list(active_procs.items()):
            rc = poll_running_seat(running)
            timeout_reason: str | None = None
            if rc is None:
                exceeded: list[tuple[float, str]] = []
                if running.seat_deadline_mono is not None and cur_mono >= running.seat_deadline_mono:
                    exceeded.append((running.seat_deadline_mono, "seat_timeout"))
                if at_deadline:
                    exceeded.append((deadline_mono, "deadline_timeout"))
                if exceeded:
                    timeout_reason = min(exceeded)[1]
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
                maybe_spawn_fallback_unlocked(
                    rdata,
                    rev_cfg,
                    author_vendor,
                    lambda sr: _admit_and_launch_seat_unlocked(sr, rdata),
                    author_cli=author_cli,
                )

            atomic_write_json(round_file, rdata)

    while True:
        cur_mono = time.monotonic()
        _reap_finished(cur_mono)
        if cur_mono >= deadline_mono:
            _, final_rdata = try_seal_round(
                board_dir=board_dir,
                round_dir=round_dir,
                round_file=round_file,
                state_root=state_root,
                dispatch_started_monotonic=dispatch_start,
                force_deadline=True,
            )
            break
        next_retry_epoch = _launch_due_retries()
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
            _reap_finished(time.monotonic())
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
                + ([time.monotonic() + max(0.0, next_retry_epoch - time.time())] if next_retry_epoch else []),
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
