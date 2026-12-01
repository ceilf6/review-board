"""Handlers for interactive `join` and `submit` subcommands (ticket-bound seats)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from .locks import (
    BoardResolutionError,
    atomic_write_json,
    atomic_write_text,
    get_state_root,
    make_ticket,
    parse_ticket,
    read_json,
    resolve_board,
    seal_and_board_lock,
    utc_now_iso,
)
from .parser import parse_review_markdown
from .runners import allocate_inflight_stage_dir, build_seat_record, derive_vendor, validate_seat_stage_dir
from .scheduling import dispatch_window_expired
from .staging import complete_pending_cap_archives

__all__ = ["cmd_join", "cmd_submit"]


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
        is_late = bool(rdata.get("sealed")) or (round_dir / ".closed").exists() or dispatch_window_expired(rdata)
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

        if rdata.get("sealed") or (round_dir / ".closed").exists() or dispatch_window_expired(rdata):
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
            notice = f"第 {round_num:02d} 轮已封轮或派发窗口已截止；你的提交将归入 round-{round_num:02d}/late/，不阻塞当前轮次，后续开启的新轮次将自动带入。"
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
        is_round_sealed = (
            bool(rdata.get("sealed")) or (round_dir / ".closed").exists() or dispatch_window_expired(rdata)
        )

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

        if complete_pending_cap_archives(rdata, round_dir, state_root):
            atomic_write_json(round_file, rdata)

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
            late_subs = [
                item
                for item in (rdata.get("late_submissions") or [])
                if not (item.get("seat_id") == seat_id or item.get("path") == str(late_path))
            ]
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
        matched_seat["completed_epoch"] = staged_review.stat().st_mtime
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
