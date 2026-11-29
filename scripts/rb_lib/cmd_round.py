"""Handlers for `dispatch`, `join`, and `submit` subcommands (re-exporting `cmd_open`)."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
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
    make_ticket,
    parse_ticket,
    read_json,
    resolve_board,
    seal_and_board_lock,
    try_file_lock,
    utc_now_iso,
)
from .parser import FAILURE_SEAT_STATUSES, parse_review_markdown
from .runners import (
    RETRYABLE_FAILURE_STATUSES,
    EgressScriptMissingError,
    RunningSeat,
    allocate_inflight_stage_dir,
    archive_and_remove_stage_dir,
    build_running_seat_handle,
    build_seat_record,
    derive_vendor,
    finalize_finished_seat,
    kill_running_seat,
    load_persisted_launch_spec,
    load_reviewers_config,
    poll_running_seat,
    publish_persisted_staged_seats,
    read_persisted_seat_pgid,
    seat_output_format,
    should_trigger_fallback,
    spawn_seat,
    sync_seat_config_fields,
    trigger_author_wakeup,
    try_seal_round,
    validate_seat_stage_dir,
)
from .snapshots import SnapshotError, canonical_snapshot_worktree, find_repo_roots

__all__ = ["cmd_open", "cmd_dispatch", "cmd_join", "cmd_submit", "detect_author_defaults"]


def _maybe_spawn_fallback_unlocked(
    rdata: dict[str, Any],
    rev_cfg: dict[str, Any],
    author_vendor: str,
    launch_fn: Any,
) -> None:
    if rdata.get("sealed") or rdata.get("fallback_triggered"):
        return
    seats_list = rdata.get("seats", [])
    existing_keys = {s.get("seat_key") for s in seats_list}
    for fb_key in rdata.get("fallback_seats") or []:
        if fb_key in existing_keys:
            continue
        fb_cfg = rev_cfg.get("seats", {}).get(fb_key)
        if not fb_cfg:
            continue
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
        )
        seats_list.append(fb_rec)
        rdata["seats"] = seats_list
        rdata["fallback_triggered"] = True
        launch_fn(fb_rec)
        break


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
    round_meta = read_json(round_file)
    cfg_path_str = args.reviewers_config or round_meta.get("reviewers_config")
    cfg_path = Path(cfg_path_str).resolve() if cfg_path_str else None
    try:
        rev_cfg = load_reviewers_config(SKILL_ROOT, state_root, cfg_path)
    except Exception as exc:
        print(f"错误: 读取 reviewers 配置失败: {exc}", file=sys.stderr)
        return 2
    global_rwp = rev_cfg.get("rwp_script")
    snapshot_wt = canonical_snapshot_worktree(state_root, board_id, round_num)
    expected_snapshot_id = str(round_meta["snapshot_id"])
    author_vendor = str(board_meta.get("author_vendor") or "unknown")

    timeout_sec = int(args.timeout or round_meta.get("timeout_sec", 600))
    poll_interval = float(args.poll_interval or 1.0)
    dispatch_start = time.monotonic()
    deadline_mono = dispatch_start + timeout_sec
    effective_deadline_iso = (
        (datetime.now(timezone.utc) + timedelta(seconds=timeout_sec))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )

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
        sync_seat_config_fields(srec, scfg, author_vendor)
        srec["author_vendor"] = author_vendor
        if srec.get("staged_dir"):
            archive_and_remove_stage_dir(round_dir, state_root, board_id, round_num, srec["seat_id"], srec.get("staged_dir"))
        stage_dir = allocate_inflight_stage_dir(state_root, board_id, round_num, srec["seat_id"])
        hist = list(srec.get("attempt_history") or [])
        if stage_dir.name not in hist:
            hist.append(stage_dir.name)
        srec["attempt_history"] = hist
        srec["attempt_id"] = stage_dir.name
        srec["staged_dir"] = str(stage_dir)
        srec["status"] = "running"
        srec["started_at"] = utc_now_iso()
        srec["pid"] = None
        pre_kind = str(scfg.get("kind") or "command")
        if pre_kind == "dsh":
            srec["model_verified"] = False
            srec["independence"] = "peer"
        else:
            srec["model_verified"] = bool(str(scfg.get("model") or "").strip())
        srec["launch_spec"] = {
            "kind": pre_kind,
            "egress": srec["egress"],
            "format": seat_output_format(scfg),
            "model": srec.get("model"),
            "vendor": srec.get("vendor"),
            "author_vendor": author_vendor,
            "independence": srec.get("independence"),
            "model_verified": srec.get("model_verified"),
        }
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
                round_meta.pop("wakeup", None)
            round_meta["deadline"] = effective_deadline_iso
            round_meta["timeout_sec"] = timeout_sec

            recovered_failures: list[dict[str, Any]] = []
            seats_list = round_meta.get("seats", [])
            for idx, srec in enumerate(seats_list):
                if srec.get("origin") != "headless":
                    continue
                st = str(srec.get("status") or "pending")
                skey = srec.get("seat_key") or srec["display_name"]
                scfg = rev_cfg.get("seats", {}).get(skey)

                if st == "running":
                    sdir_raw = srec.get("staged_dir")
                    sdir_valid = validate_seat_stage_dir(
                        state_root, board_id, round_num, srec["seat_id"], sdir_raw
                    )
                    if sdir_raw and sdir_valid is None and Path(str(sdir_raw)).exists():
                        srec["staged_dir"] = None
                        srec["pid"] = None
                        if args.retry_failed:
                            _launch_seat_record(srec, round_meta)
                        else:
                            srec["status"] = "failed"
                            srec["parse_state"] = "incomplete"
                            srec["failure_reason"] = "invalid_staged_dir"
                            srec["finished_at"] = utc_now_iso()
                            recovered_failures.append(srec)
                        continue
                    if sdir_valid is not None:
                        adopted_cfg = load_persisted_launch_spec(sdir_valid, srec)
                        recovered_pid = read_persisted_seat_pgid(
                            sdir_valid, srec["seat_id"], int(srec.get("pid") or 0)
                        )
                        if recovered_pid > 0:
                            srec["pid"] = recovered_pid
                        adopted = build_running_seat_handle(
                            seat_meta=srec,
                            seat_cfg=adopted_cfg,
                            state_root=state_root,
                            board_id=board_id,
                            round_num=round_num,
                            stage_dir=sdir_valid,
                            proc=None,
                            pid=recovered_pid,
                            started_at=dispatch_start,
                        )
                        rc = poll_running_seat(adopted)
                        if rc is None:
                            active_procs[srec["seat_id"]] = adopted
                            continue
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
                                timed_out=False,
                            )
                            seats_list[idx] = finalized
                            if finalized.get("status") != "done":
                                if args.retry_failed:
                                    _launch_seat_record(finalized, round_meta)
                                else:
                                    recovered_failures.append(finalized)
                            continue
                        shutil.rmtree(sdir_valid, ignore_errors=True)
                        srec["staged_dir"] = None
                    # Orphan died before spawn or stage_dir missing -> relaunch cleanly
                    _launch_seat_record(srec, round_meta)
                    if srec.get("status") in FAILURE_SEAT_STATUSES:
                        recovered_failures.append(srec)
                    continue

                if st == "pending" or (args.retry_failed and st in RETRYABLE_FAILURE_STATUSES):
                    _launch_seat_record(srec, round_meta)
                    if srec.get("status") in FAILURE_SEAT_STATUSES:
                        recovered_failures.append(srec)

            if (
                recovered_failures
                and (time.monotonic() + 5.0 < deadline_mono)
                and any(should_trigger_fallback(u) for u in recovered_failures)
            ):
                _maybe_spawn_fallback_unlocked(
                    round_meta, rev_cfg, author_vendor, lambda sr: _launch_seat_record(sr, round_meta)
                )

            atomic_write_json(round_file, round_meta)

    if was_already_sealed:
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
        _print_dispatch_summary(board_id, board_meta_latest["alias"], round_num, final_rdata, wake_info)
        return 0

    def _reap_finished(at_deadline: bool = False) -> None:
        finished_updates: dict[str, dict[str, Any]] = {}
        for sid, running in list(active_procs.items()):
            rc = poll_running_seat(running)
            killed_by_timeout = False
            if rc is None and at_deadline:
                kill_running_seat(running)
                killed_by_timeout = True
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
                    timed_out=killed_by_timeout,
                )

        if not finished_updates:
            return

        with board_lock(board_dir):
            rdata = read_json(round_file)
            seats_list = rdata.get("seats", [])
            for idx, s in enumerate(seats_list):
                if s["seat_id"] in finished_updates:
                    seats_list[idx] = finished_updates[s["seat_id"]]

            if (
                not at_deadline
                and (time.monotonic() + 5.0 < deadline_mono)
                and any(should_trigger_fallback(u) for u in finished_updates.values())
            ):
                _maybe_spawn_fallback_unlocked(rdata, rev_cfg, author_vendor, lambda sr: _launch_seat_record(sr, rdata))

            atomic_write_json(round_file, rdata)

    while True:
        _reap_finished(at_deadline=False)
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
        time.sleep(poll_interval)

    board_meta_latest = read_json(board_dir / "board.json")
    wake_info = trigger_author_wakeup(board_meta_latest, round_num, board_dir, round_meta=final_rdata)
    with board_lock(board_dir):
        final_rdata = read_json(round_file)
        final_rdata["wakeup"] = wake_info
        atomic_write_json(round_file, final_rdata)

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


def _print_ticket_reentry_json(mode: str, board_id: str, round_num: int, seat_id: str, ticket: str, round_dir: Path, rdata: dict[str, Any]) -> None:
    print(json.dumps({
        "mode": mode,
        "board_id": board_id,
        "round": round_num,
        "seat_id": seat_id,
        "ticket": ticket,
        "snapshot_id": rdata["snapshot_id"],
        "request_md": str(round_dir / "input/request.md"),
        "snapshot_worktree": rdata["snapshot_worktree"],
        "deadline": rdata["deadline"],
    }, ensure_ascii=False, indent=2))


def cmd_join(args: argparse.Namespace) -> int:
    state_root = get_state_root()
    repo_hint = Path(args.repo).resolve() if args.repo else None

    if args.ticket:
        try:
            t_bid, t_round, t_seat, t_secret = parse_ticket(args.ticket)
            _, board_dir, _ = resolve_board(t_bid, state_root=state_root)
        except (ValueError, BoardResolutionError) as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2
        round_dir = board_dir / f"round-{t_round:02d}"
        round_file_t = round_dir / "round.json"
        if not round_file_t.is_file():
            print(f"错误: 凭据指向的轮次不存在或已清理: round-{t_round:02d}", file=sys.stderr)
            return 2
        rdata = read_json(round_file_t)
        is_late = bool(rdata.get("sealed")) or (round_dir / ".closed").exists()
        for s in rdata.get("seats", []):
            if s["seat_id"] == t_seat and s.get("ticket_secret") == t_secret:
                _print_ticket_reentry_json("late" if is_late else "active_round", t_bid, t_round, t_seat, args.ticket, round_dir, rdata)
                return 0
        late_entry = (rdata.get("late_tickets") or {}).get(t_seat)
        if late_entry and late_entry.get("ticket_secret") == t_secret:
            _print_ticket_reentry_json("late", t_bid, t_round, t_seat, args.ticket, round_dir, rdata)
            return 0
        print("错误: 凭据校验不匹配", file=sys.stderr)
        return 2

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
        print(f"错误: 讨论区尚未开启第 {round_num:02d} 轮", file=sys.stderr)
        return 2

    with seal_and_board_lock(round_dir, board_dir):
        rdata = read_json(round_file)
        pscan = rdata.get("privacy_scan") or {}
        if not pscan.get("passed") and not pscan.get("bypassed"):
            print(f"隐私闸门拦截: 第 {round_num:02d} 轮未通过隐私扫描，拒绝加入评审。", file=sys.stderr)
            return 2

        display_name = (args.as_name or "interactive").strip()
        smodel = (args.model or "").strip() or None
        author_vendor = str(board_meta.get("author_vendor") or "unknown")
        delivered_scope = str(rdata.get("delivered_default") or "full")

        if rdata.get("sealed") or (round_dir / ".closed").exists():
            late_idx = len(rdata.get("late_tickets") or {}) + 1
            seat_id = f"seat-late-{late_idx:02d}"
            ticket, secret = make_ticket(board_id, round_num, seat_id)
            late_tickets = dict(rdata.get("late_tickets") or {})
            late_tickets[seat_id] = {
                "display_name": display_name,
                "model": smodel,
                "vendor": derive_vendor(smodel),
                "delivered": delivered_scope,
                "ticket_secret": secret,
                "joined_at": utc_now_iso(),
            }
            rdata["late_tickets"] = late_tickets
            atomic_write_json(round_file, rdata)
            mode = "late"
            notice = f"第 {round_num:02d} 轮已封轮；你的提交将归入 round-{round_num:02d}/late/，不阻塞当前轮次，后续开启的新轮次将自动带入。"
        else:
            seats_list = rdata.get("seats", [])
            seat_id = f"seat-{len(seats_list) + 1:02d}"
            ticket, secret = make_ticket(board_id, round_num, seat_id)
            seats_list.append(
                build_seat_record(
                    seat_id=seat_id,
                    seat_key="interactive",
                    display_name=display_name,
                    origin="interactive_join",
                    model=smodel,
                    author_vendor=author_vendor,
                    egress="interactive",
                    delivered=delivered_scope,
                    status="joined",
                    extra={"ticket_secret": secret, "joined_at": utc_now_iso()},
                )
            )
            rdata["seats"] = seats_list
            atomic_write_json(round_file, rdata)
            mode = "active_round"
            notice = f"已成功占席 {seat_id}；dispatch 将等待你通过 `submit --ticket` 交稿（直至 deadline）。"

    print(json.dumps({
        "mode": mode,
        "notice": notice,
        "board_id": board_id,
        "alias": board_meta["alias"],
        "round": round_num,
        "seat_id": seat_id,
        "display_name": display_name,
        "ticket": ticket,
        "delivered": delivered_scope,
        "snapshot_id": rdata["snapshot_id"],
        "request_md": str(round_dir / "input/request.md"),
        "snapshot_worktree": rdata["snapshot_worktree"],
        "deadline": rdata["deadline"],
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_submit(args: argparse.Namespace) -> int:
    state_root = get_state_root()
    try:
        board_id, round_num, seat_id, secret = parse_ticket(args.ticket)
        _, board_dir, _ = resolve_board(board_id, state_root=state_root)
    except (ValueError, BoardResolutionError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    round_dir = board_dir / f"round-{round_num:02d}"
    round_file = round_dir / "round.json"
    if not round_file.is_file():
        print(f"错误: 凭据指向的轮次不存在: round-{round_num:02d}", file=sys.stderr)
        return 2

    if args.file:
        fpath = Path(args.file).expanduser()
        if not fpath.is_file():
            print(f"错误: 评审文件不存在: {fpath}", file=sys.stderr)
            return 2
        content = fpath.read_text(encoding="utf-8")
    else:
        content = sys.stdin.read()

    rdata_preview = read_json(round_file)
    expected_snapshot_id = str(rdata_preview["snapshot_id"])
    parsed = parse_review_markdown(
        content,
        expected_snapshot_id=expected_snapshot_id,
        round_num=round_num,
        seat_id=seat_id,
        seat_label=seat_id,
    )
    if parsed["seat_state"] == "incomplete":
        print(
            f"错误: 提交内容不符合输出契约 ({parsed['reason']}): {'; '.join(parsed['warnings'])}\n"
            f"请确保包含 `## 结论: 通过 | 请求修改 | 需人工判断` 与 `## 快照: {expected_snapshot_id}`。",
            file=sys.stderr,
        )
        return 2

    with seal_and_board_lock(round_dir, board_dir):
        rdata = read_json(round_file)
        is_round_sealed = bool(rdata.get("sealed")) or (round_dir / ".closed").exists()

        matched_seat: dict[str, Any] | None = None
        for s in rdata.get("seats", []):
            if s["seat_id"] == seat_id:
                if s.get("ticket_secret") != secret:
                    print("错误: 提交凭据密钥不匹配", file=sys.stderr)
                    return 2
                matched_seat = s
                break

        late_tickets = rdata.get("late_tickets") or {}
        matched_late = late_tickets.get(seat_id)
        if matched_seat is None and (not matched_late or matched_late.get("ticket_secret") != secret):
            print(f"错误: 未找到与凭据匹配的席位 {seat_id}", file=sys.stderr)
            return 2

        seat_already_done = matched_seat is not None and (
            matched_seat.get("status") == "done" or (round_dir / "reviews" / f"{seat_id}.md").is_file()
        )
        if seat_already_done:
            if is_round_sealed:
                print(
                    f"错误: 席位 {seat_id} 已在本轮完成交稿且本轮已封轮，禁止再次写入 late/（如需补充意见请 join 最新轮次）",
                    file=sys.stderr,
                )
                return 2
            if not args.replace:
                print(f"错误: 席位 {seat_id} 已完成交稿，拒绝重复覆盖（如需覆盖请显式传 --replace）", file=sys.stderr)
                return 2

        if is_round_sealed or matched_seat is None:
            late_dir = round_dir / "late"
            late_dir.mkdir(parents=True, exist_ok=True)
            late_path = late_dir / f"{seat_id}.md"
            late_rel_key = f"round-{round_num:02d}/late/{seat_id}.md"
            bmeta_live = read_json(board_dir / "board.json")
            if late_rel_key in set(bmeta_live.get("ingested_late_files") or []):
                print(
                    f"错误: 迟到席位报告 {late_rel_key} 已被后续轮次带入，拒绝覆盖已消费的归档；请直接 join 当前最新轮次交稿",
                    file=sys.stderr,
                )
                return 2
            if late_path.is_file() and not args.replace:
                print(f"错误: 迟到席位报告 {late_path} 已存在；如需覆盖请传 --replace", file=sys.stderr)
                return 2
            atomic_write_text(late_path, content.rstrip() + "\n", mode=0o600)
            late_subs = list(rdata.get("late_submissions") or [])
            late_subs.append({
                "seat_id": seat_id,
                "display_name": (matched_seat or matched_late or {}).get("display_name", seat_id),
                "path": str(late_path),
                "submitted_at": utc_now_iso(),
            })
            rdata["late_submissions"] = late_subs
            atomic_write_json(round_file, rdata)
            print(json.dumps({
                "destination": "late",
                "board_id": board_id,
                "round": round_num,
                "seat_id": seat_id,
                "path": str(late_path),
            }, ensure_ascii=False, indent=2))
            return 0

        existing_stage = matched_seat.get("staged_dir")
        if existing_stage:
            raw_existing = Path(str(existing_stage))
            if raw_existing.exists() or raw_existing.is_symlink():
                validated_stage = validate_seat_stage_dir(state_root, board_id, round_num, seat_id, existing_stage)
                if validated_stage is None:
                    print(f"错误: 席位 {seat_id} 的暂存目录归属校验失败，拒绝写入", file=sys.stderr)
                    return 2
                stage_dir = validated_stage
            else:
                stage_dir = allocate_inflight_stage_dir(state_root, board_id, round_num, seat_id)
        else:
            stage_dir = allocate_inflight_stage_dir(state_root, board_id, round_num, seat_id)
        staged_review = stage_dir / f"{seat_id}.md"
        atomic_write_text(staged_review, content.rstrip() + "\n", mode=0o600)
        matched_seat["staged_dir"] = str(stage_dir)
        matched_seat["status"] = "done"
        matched_seat["parse_state"] = parsed["seat_state"]
        matched_seat["verdict"] = parsed["verdict"]
        matched_seat["finished_at"] = utc_now_iso()
        atomic_write_json(round_file, rdata)

    print(json.dumps({
        "destination": "reviews",
        "staged_until_seal": True,
        "board_id": board_id,
        "round": round_num,
        "seat_id": seat_id,
        "parse_state": parsed["seat_state"],
        "verdict": parsed["verdict"],
        "path": str(round_dir / "reviews" / f"{seat_id}.md"),
    }, ensure_ascii=False, indent=2))
    return 0
