"""Handlers for `collect`, `check`, `close`, `status`, and `self-scan` subcommands."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any

from .attended import (
    active_frozen_decisions,
    current_analysis_version,
    draft_note_hints,
    has_valid_round_release,
    round_requires_human_release,
    sync_round_draft_scope_locked,
)
from .cmd_round import detect_author_defaults
from .wakeup import is_closed, privacy_blocked, skip_reason
from .locks import (
    BoardResolutionError,
    atomic_write_json,
    atomic_write_text,
    board_lock,
    get_state_root,
    load_registry_unlocked,
    read_json,
    registry_lock,
    resolve_board,
    utc_now_iso,
)
from .observability import enrich_round_status_readonly
from .parser import (
    annotate_suspected_duplicates,
    parse_deferred_entries,
    parse_review_markdown,
    parse_verdict_markdown,
    validate_verdicts_and_convergence,
)
from .privacy import scan_repository_files
from .runners import remove_dispatch_config_snapshot
from .staging import (
    is_terminal_seat_status,
    publish_persisted_staged_seats,
    read_staged_seat_review_readonly,
)
from .snapshots import (
    SnapshotError,
    canonical_snapshot_worktree,
    cleanup_snapshot_worktree,
    find_repo_roots,
    get_current_head_sha,
)
from .templates import (
    append_ledgers_idempotent,
    render_cr_summary_markdown,
    render_inbox_markdown,
    render_verdict_markdown,
)


def _resolve_head_check_worktree(board_meta: dict[str, Any], round_meta: dict[str, Any]) -> Path:
    """Resolve the active worktree for HEAD comparison (linked source_worktree first, else main repo_root; R5)."""
    for candidate_raw in (round_meta.get("source_worktree"), board_meta.get("source_worktree"), board_meta.get("repo_root")):
        if candidate_raw:
            cand = Path(str(candidate_raw))
            if cand.is_dir():
                return cand
    return Path(board_meta["repo_root"])


def build_or_refresh_inbox(
    board_dir: Path,
    board_meta: dict[str, Any],
    round_dir: Path,
    round_meta: dict[str, Any],
    *,
    publish: bool = True,
    state_root: Path | None = None,
) -> tuple[dict[str, Any], dict[str, dict[str, str]]]:
    round_num = int(round_meta["round"])
    board_id = str(board_meta["board_id"])
    effective_state_root = state_root.resolve() if state_root is not None else get_state_root()
    expected_snapshot_id = str(round_meta["snapshot_id"])
    deferred_md = (board_dir / "deferred.md").read_text(encoding="utf-8") if (board_dir / "deferred.md").is_file() else ""
    deferred_entries = parse_deferred_entries(deferred_md)

    blocking_entries: list[dict[str, Any]] = []
    non_blocking_items: list[dict[str, Any]] = []
    overflow_items: list[dict[str, Any]] = []
    all_items_for_dup: list[dict[str, Any]] = []
    report_hashes: dict[str, str] = {}

    if publish and round_meta.get("sealed"):
        publish_persisted_staged_seats(round_dir, round_meta.get("seats", []), effective_state_root)

    for s in round_meta.get("seats", []):
        sid = s["seat_id"]
        rfile = round_dir / "reviews" / f"{sid}.md"
        seat_status = str(s.get("status", ""))
        blocked_or_failed = seat_status in ("blocked:egress", "timeout", "failed", "pending", "running", "joined", "invalid_contract")
        review_text: str | None = None
        if not blocked_or_failed:
            if rfile.is_file():
                review_text = rfile.read_text(encoding="utf-8", errors="replace")
            elif not publish and round_meta.get("sealed"):
                review_text = read_staged_seat_review_readonly(round_dir, s, effective_state_root, board_id, round_num)

        if review_text is None:
            # R2: Never accept a cached valid-* parse_state when the review file on disk is absent!
            s["parse_state"] = "incomplete" if is_terminal_seat_status(seat_status) else None
            s["verdict"] = None
            continue

        parsed = parse_review_markdown(
            review_text,
            expected_snapshot_id=expected_snapshot_id,
            round_num=round_num,
            seat_id=sid,
            seat_label=s.get("display_name", sid),
        )
        s["parse_state"] = parsed["seat_state"]
        s["verdict"] = parsed["verdict"]
        if parsed["seat_state"] == "incomplete":
            continue
        report_hashes[sid] = hashlib.sha256(review_text.encode("utf-8")).hexdigest()

        for it in parsed["items"]:
            all_items_for_dup.append(it)
            if it["severity"] in ("blocker", "major"):
                it["entry_kind"] = "finding"
                blocking_entries.append(it)
            else:
                non_blocking_items.append(it)

        overflow_items.extend(parsed["overflow_items"])

        if parsed["seat_state"] == "valid-judgment":
            j_id = f"r{round_num:02d}-{sid.replace('-', '')}-JUDGMENT"
            blocking_entries.append({
                "id": j_id,
                "entry_kind": "judgment",
                "round": round_num,
                "seat_id": sid,
                "seat_label": s.get("display_name", sid),
                "severity": "judgment",
                "title": f"席位 {s.get('display_name', sid)} 请求人工判断",
                "evidence": parsed.get("summary_note") or "详见该席位评审正文",
                "impact": "涉及产品取舍或人工判断，未裁决前不可结算",
                "suggestion": "请在 verdict.md 中填写 `已裁决` / `采纳` / `驳回` 或 `升级站主`",
                "reopen_ref": None,
            })

    annotate_suspected_duplicates(all_items_for_dup, deferred_entries)

    verdict_path = round_dir / "verdict.md"
    existing_verdicts = (
        parse_verdict_markdown(verdict_path.read_text(encoding="utf-8"))
        if verdict_path.is_file()
        else {}
    )

    report_digest = hashlib.sha256(
        json.dumps([expected_snapshot_id, report_hashes], sort_keys=True).encode("utf-8")
    ).hexdigest()
    inbox_data = {
        "board_id": board_meta["board_id"],
        "round": round_num,
        "snapshot_id": expected_snapshot_id,
        "report_digest": report_digest,
        "blocking_entries": blocking_entries,
        "non_blocking_items": non_blocking_items,
        "overflow_items": overflow_items,
        "updated_at": utc_now_iso(),
    }
    return inbox_data, existing_verdicts


def cmd_collect(args: argparse.Namespace) -> int:
    generation = getattr(args, "if_generation", None)
    if args.round is not None and args.round < 1:
        print("错误: --round 必须为正整数", file=sys.stderr)
        return 2
    if generation is not None and (generation < 1 or args.round is None):
        print("错误: --if-generation 必须为正整数并显式指定 --round", file=sys.stderr)
        return 2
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

    with board_lock(board_dir):
        board_meta = read_json(board_dir / "board.json")
        author_cli, _, author_session = detect_author_defaults(args, preferred_cli=str(board_meta.get("author_cli") or ""))
        round_num = int(args.round or board_meta["current_round"])
        round_dir = board_dir / f"round-{round_num:02d}"
        round_file = round_dir / "round.json"
        if not round_file.is_file():
            print(f"错误: 未找到第 {round_num:02d} 轮: {round_file}", file=sys.stderr)
            return 2

        round_meta = read_json(round_file)
        def skip(reason: str) -> int:
            print(json.dumps({"board_id": board_id, "round": round_num, "skipped": True, "reason": reason}))
            return 0

        if generation is not None:
            reason = skip_reason(board_meta, round_dir, round_meta, round_num, generation)
            if reason:
                return skip(reason)
        if privacy_blocked(round_meta) or not round_meta.get("sealed"):
            print("错误: 该轮尚未封轮或未通过隐私检查，请使用 status 查看进度", file=sys.stderr)
            return 2

        if is_closed(round_dir, round_meta):
            # History belongs to the original round, not the current board owner.
            if not all((round_dir / name).is_file() for name in ("inbox.json", "inbox.md", "verdict.md")):
                print("错误: 已关闭轮次缺少存档文件", file=sys.stderr)
                return 2
            return _print_collection(board_id, round_num, round_dir, round_meta, read_json(round_dir / "inbox.json"))

        cur_seal_gen = int(round_meta.get("seal_generation") or 1)
        previous = round_meta.get("consumed_by") or {}
        if int(previous.get("seal_generation") or 1) != cur_seal_gen:
            previous = {}
        owner = board_meta.get("author_session") if board_meta["current_round"] == round_num else None
        if round_meta.get("author_gate_token") and not str(board_meta.get("author_session") or "").strip() and author_session:
            print("错误: 当前轮次使用本轮作者标识鉴权且未登记原生会话，拒绝外部会话认领。", file=sys.stderr)
            return 2
        if generation is not None and not author_session:
            print("错误: 通知消费需要作者会话", file=sys.stderr)
            return 2
        if author_session and any(s and s != author_session for s in (owner, previous.get("session"))):
            print(f"错误: 第 {round_num:02d} 轮属于另一作者会话，禁止争抢。", file=sys.stderr)
            return 2
        confirmed = previous.get("source") == "session" and previous.get("session") == author_session
        if generation is not None and confirmed:
            return skip("already_consumed")

        inbox_data, existing_verdicts = build_or_refresh_inbox(board_dir, board_meta, round_dir, round_meta)
        inbox_md = render_inbox_markdown(
            board_meta=board_meta,
            round_meta=round_meta,
            blocking_entries=inbox_data["blocking_entries"],
            non_blocking_items=inbox_data["non_blocking_items"],
            overflow_items=inbox_data["overflow_items"],
        )
        if round_meta.get("decision_mode") == "attended":
            sync_round_draft_scope_locked(
                board_id=board_id,
                round_dir=round_dir,
                round_meta=round_meta,
                inbox_data=inbox_data,
            )
        verdict_md = render_verdict_markdown(
            board_meta=board_meta,
            round_num=round_num,
            blocking_entries=inbox_data["blocking_entries"],
            existing_verdicts=existing_verdicts,
            optional_items=[*inbox_data["non_blocking_items"], *inbox_data["overflow_items"]],
            note_hints=draft_note_hints(board_id, round_dir, round_meta, inbox_data),
        )

        # A manual view without a session must never stand in for the registered author.
        if author_session and not confirmed:
            round_meta["consumed_by"] = {
                "cli": author_cli or board_meta.get("author_cli") or "cli",
                "session": author_session,
                "source": "session",
                "seal_generation": cur_seal_gen,
                "at": utc_now_iso(),
            }
        atomic_write_json(round_dir / "inbox.json", inbox_data, mode=0o600)
        atomic_write_text(round_dir / "inbox.md", inbox_md, mode=0o600)
        atomic_write_text(round_dir / "verdict.md", verdict_md, mode=0o600)
        atomic_write_json(round_file, round_meta, mode=0o600)

    return _print_collection(board_id, round_num, round_dir, round_meta, inbox_data)


def _compute_awaiting_release(
    round_dir: Path,
    round_meta: dict[str, Any],
    inbox_data: dict[str, Any],
) -> tuple[bool, int]:
    aver = current_analysis_version(round_dir, round_meta, str(inbox_data.get("report_digest") or ""))
    if is_closed(round_dir, round_meta):
        return False, aver
    needed = round_requires_human_release(round_meta, inbox_data) and not has_valid_round_release(
        round_meta, inbox_data, aver
    )
    return needed, aver


def _print_collection(board_id: str, round_num: int, round_dir: Path,
                      round_meta: dict[str, Any], inbox_data: dict[str, Any]) -> int:
    awaiting, aver = _compute_awaiting_release(round_dir, round_meta, inbox_data)
    print(json.dumps({
        "board_id": board_id,
        "round": round_num,
        "decision_mode": round_meta.get("decision_mode", "auto"),
        "awaiting_release": awaiting,
        "analysis_version": aver,
        "inbox_md": str(round_dir / "inbox.md"),
        "verdict_md": str(round_dir / "verdict.md"),
        "blocking_count": len(inbox_data["blocking_entries"]),
        "non_blocking_count": len(inbox_data["non_blocking_items"]),
        "overflow_count": len(inbox_data["overflow_items"]),
        "consumed_by": round_meta.get("consumed_by"),
        "skipped": False,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    state_root = get_state_root()
    repo_hint: Path | None = None
    try:
        _, repo_hint = find_repo_roots(Path.cwd())
    except SnapshotError:
        pass

    try:
        _, board_dir, _ = resolve_board(args.board, repo_hint=repo_hint, state_root=state_root)
    except BoardResolutionError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    with board_lock(board_dir):
        board_meta = read_json(board_dir / "board.json")
        round_num = int(args.round or board_meta["current_round"])
        round_dir = board_dir / f"round-{round_num:02d}"
        round_file = round_dir / "round.json"
        if not round_file.is_file():
            print(f"错误: 未找到第 {round_num:02d} 轮元数据: {round_file}", file=sys.stderr)
            return 2
        round_meta = read_json(round_file)

        # R4: Always refresh from live reviews/ without mutating disk (check is strictly read-only)
        inbox_data, _ = build_or_refresh_inbox(board_dir, board_meta, round_dir, round_meta, publish=False)
        verdict_path = round_dir / "verdict.md"
        verdicts = parse_verdict_markdown(verdict_path.read_text(encoding="utf-8")) if verdict_path.is_file() else {}
        deferred_md = (board_dir / "deferred.md").read_text(encoding="utf-8") if (board_dir / "deferred.md").is_file() else ""
        deferred_ids = {d["id"] for d in parse_deferred_entries(deferred_md)}
        awaiting_rel, _ = _compute_awaiting_release(round_dir, round_meta, inbox_data)
        frozen_decs = active_frozen_decisions(round_dir, round_meta, inbox_data)

        res = validate_verdicts_and_convergence(
            board_meta=board_meta,
            round_meta=round_meta,
            inbox_data=inbox_data,
            verdicts=verdicts,
            deferred_ids=deferred_ids,
            awaiting_release=awaiting_rel,
            frozen_decisions=frozen_decs,
        )

    print(json.dumps(res, ensure_ascii=False, indent=2))

    if res["status"] == "incomplete":
        return 2
    if res["converged"]:
        return 0
    return 1


def cmd_close(args: argparse.Namespace) -> int:
    state_root = get_state_root()
    wt_base = state_root.resolve() / "worktrees"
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

    with board_lock(board_dir):
        board_meta = read_json(board_dir / "board.json")
        round_num = int(args.round or board_meta["current_round"])
        round_dir = board_dir / f"round-{round_num:02d}"
        round_file = round_dir / "round.json"
        if not round_file.is_file():
            print(f"错误: 未找到第 {round_num:02d} 轮元数据: {round_file}", file=sys.stderr)
            return 2
        round_meta = read_json(round_file)
        closed_marker = round_dir / ".closed"
        repo_root = Path(board_meta["repo_root"])
        head_check_wt = _resolve_head_check_worktree(board_meta, round_meta)
        canonical_wt = canonical_snapshot_worktree(state_root, board_id, round_num)

        if not closed_marker.is_file():
            preview_meta = json.loads(json.dumps(round_meta))
            preview_inbox, _ = build_or_refresh_inbox(
                board_dir, board_meta, round_dir, preview_meta, publish=False
            )
            preview_awaiting, _ = _compute_awaiting_release(round_dir, preview_meta, preview_inbox)
            if preview_awaiting:
                preview_res = validate_verdicts_and_convergence(
                    board_meta=board_meta,
                    round_meta=preview_meta,
                    inbox_data=preview_inbox,
                    verdicts={},
                    deferred_ids=set(),
                    awaiting_release=True,
                )
                if preview_res["status"] == "awaiting_release":
                    print(f"错误: {preview_res['message']}", file=sys.stderr)
                    return 1

        # R4: Always rebuild inbox from live reviews/ and sync missing items into verdict.md under lock!
        inbox_data, existing_verdicts = build_or_refresh_inbox(board_dir, board_meta, round_dir, round_meta, publish=True)
        atomic_write_json(round_dir / "inbox.json", inbox_data, mode=0o600)
        atomic_write_text(
            round_dir / "inbox.md",
            render_inbox_markdown(
                board_meta=board_meta,
                round_meta=round_meta,
                blocking_entries=inbox_data["blocking_entries"],
                non_blocking_items=inbox_data["non_blocking_items"],
                overflow_items=inbox_data["overflow_items"],
            ),
            mode=0o600,
        )
        atomic_write_text(
            round_dir / "verdict.md",
            render_verdict_markdown(
                board_meta=board_meta,
                round_num=round_num,
                blocking_entries=inbox_data["blocking_entries"],
                existing_verdicts=existing_verdicts,
                optional_items=[*inbox_data["non_blocking_items"], *inbox_data["overflow_items"]],
                note_hints=draft_note_hints(board_id, round_dir, round_meta, inbox_data),
            ),
            mode=0o600,
        )

        verdicts = parse_verdict_markdown((round_dir / "verdict.md").read_text(encoding="utf-8"))
        deferred_md_before = (board_dir / "deferred.md").read_text(encoding="utf-8") if (board_dir / "deferred.md").is_file() else ""
        deferred_ids = {d["id"] for d in parse_deferred_entries(deferred_md_before)}
        awaiting_rel, _ = _compute_awaiting_release(round_dir, round_meta, inbox_data)
        frozen_decs = active_frozen_decisions(round_dir, round_meta, inbox_data)

        check_res = validate_verdicts_and_convergence(
            board_meta=board_meta,
            round_meta=round_meta,
            inbox_data=inbox_data,
            verdicts=verdicts,
            deferred_ids=deferred_ids,
            awaiting_release=awaiting_rel,
            frozen_decisions=frozen_decs,
        )

        if closed_marker.is_file():
            repaired_round = False
            if not round_meta.get("sealed"):
                round_meta["sealed"] = True
                repaired_round = True
            if not round_meta.get("closed_at"):
                round_meta["closed_at"] = utc_now_iso()
                repaired_round = True
            if repaired_round:
                check_res = validate_verdicts_and_convergence(
                    board_meta=board_meta,
                    round_meta=round_meta,
                    inbox_data=inbox_data,
                    verdicts=verdicts,
                    deferred_ids=deferred_ids,
                )
            wt_str = round_meta.get("snapshot_worktree")
            cleanup_info = (
                cleanup_snapshot_worktree(repo_root, Path(wt_str), canonical_wt, trusted_worktrees_root=wt_base)
                if wt_str
                else {"cleaned": True, "status": "none"}
            )
            remove_dispatch_config_snapshot(state_root, str(board_meta["board_id"]), round_num)
            settled = round_meta.get("settled_result") or {
                "status": check_res["status"],
                "clean": check_res["clean"],
                "converged": check_res["converged"],
                "effective_clean_streak": check_res.get("effective_clean_streak", int(board_meta.get("clean_streak", 0))),
                "message": check_res["message"],
            }
            if "settled_result" not in round_meta or repaired_round:
                round_meta["settled_result"] = settled
                round_meta["worktree_cleanup"] = cleanup_info
                atomic_write_json(round_file, round_meta)
            out_already: dict[str, Any] = {
                "board_id": board_id,
                "round": round_num,
                "already_closed": True,
                "check_status": settled["status"],
                "clean": settled["clean"],
                "converged": settled["converged"],
                "worktree_cleanup": cleanup_info,
            }
            effective_kind = str(round_meta.get("kind") or board_meta["kind"])
            if effective_kind == "code":
                deferred_now = (board_dir / "deferred.md").read_text(encoding="utf-8") if (board_dir / "deferred.md").is_file() else ""
                cur_head = get_current_head_sha(head_check_wt)
                cr_md = render_cr_summary_markdown(
                    board_meta=board_meta,
                    round_meta=round_meta,
                    inbox_data=inbox_data,
                    verdicts=verdicts,
                    check_result=settled,
                    deferred_md=deferred_now,
                    current_head_sha=cur_head,
                )
                round_cr_path = round_dir / "cr-summary.md"
                atomic_write_text(round_cr_path, cr_md)
                # R5: Only update board-root cr-summary.md when closing the latest active round!
                if round_num == int(board_meta.get("current_round", 0)):
                    cr_path = board_dir / "cr-summary.md"
                    atomic_write_text(cr_path, cr_md)
                    out_already["cr_summary_md"] = str(cr_path)
                else:
                    out_already["cr_summary_md"] = str(round_cr_path)
            print(json.dumps(out_already, ensure_ascii=False, indent=2))
            return 0

        if check_res["status"] == "incomplete":
            print(f"错误: {check_res['message']}", file=sys.stderr)
            return 2

        if not check_res["all_resolved"]:
            print("错误: 尚有阻塞项或人工判断项未完成裁决，无法 close 本轮：", file=sys.stderr)
            for err in check_res["errors"]:
                print(f"  - {err}", file=sys.stderr)
            return 1

        crash_hook = os.environ.get("REVIEW_BOARD_CRASH_AFTER_FIRST_LEDGER", "").strip() == "1"
        append_ledgers_idempotent(
            board_dir=board_dir,
            board_meta=board_meta,
            round_meta=round_meta,
            inbox_data=inbox_data,
            verdicts=verdicts,
            is_clean=bool(check_res["clean"]),
            crash_after_first_ledger=crash_hook,
        )

        settled_snapshot = {
            "status": check_res["status"],
            "clean": check_res["clean"],
            "converged": check_res["converged"],
            "effective_clean_streak": check_res["effective_clean_streak"],
            "message": check_res["message"],
        }
        board_meta["clean_streak"] = check_res["effective_clean_streak"]
        board_meta["converged"] = check_res["converged"]
        board_meta["updated_at"] = utc_now_iso()
        atomic_write_json(board_dir / "board.json", board_meta)

        cr_summary_path: Path | None = None
        effective_kind = str(round_meta.get("kind") or board_meta["kind"])
        if effective_kind == "code":
            deferred_after = (board_dir / "deferred.md").read_text(encoding="utf-8") if (board_dir / "deferred.md").is_file() else ""
            cur_head = get_current_head_sha(head_check_wt)
            cr_md = render_cr_summary_markdown(
                board_meta=board_meta,
                round_meta=round_meta,
                inbox_data=inbox_data,
                verdicts=verdicts,
                check_result=settled_snapshot,
                deferred_md=deferred_after,
                current_head_sha=cur_head,
            )
            round_cr_path = round_dir / "cr-summary.md"
            atomic_write_text(round_cr_path, cr_md)
            if round_num == int(board_meta.get("current_round", 0)):
                cr_summary_path = board_dir / "cr-summary.md"
                atomic_write_text(cr_summary_path, cr_md)
            else:
                cr_summary_path = round_cr_path

        wt_str = round_meta.get("snapshot_worktree")
        cleanup_info = (
            cleanup_snapshot_worktree(repo_root, Path(wt_str), canonical_wt, trusted_worktrees_root=wt_base)
            if wt_str
            else {"cleaned": True, "status": "none"}
        )
        remove_dispatch_config_snapshot(state_root, str(board_meta["board_id"]), round_num)
        round_meta["sealed"] = True
        round_meta["status"] = "closed"
        round_meta["closed_at"] = utc_now_iso()
        round_meta["settled_result"] = settled_snapshot
        round_meta["worktree_cleanup"] = cleanup_info
        # Persist round.json BEFORE writing .closed marker so interrupted close never leaves unpersisted settled state!
        atomic_write_json(round_file, round_meta)
        atomic_write_text(closed_marker, f"closed_at={round_meta['closed_at']}\n")

    out = {
        "board_id": board_id,
        "round": round_num,
        "already_closed": False,
        "check_status": check_res["status"],
        "clean": check_res["clean"],
        "converged": check_res["converged"],
        "worktree_cleanup": cleanup_info,
    }
    if cr_summary_path:
        out["cr_summary_md"] = str(cr_summary_path)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    state_root = get_state_root()
    if not args.board:
        with registry_lock(state_root) as reg_file:
            reg = load_registry_unlocked(reg_file)
        items = []
        for bid, entry in sorted(reg["boards"].items(), key=lambda x: x[1].get("updated_at", ""), reverse=True):
            bdir = Path(entry.get("path", ""))
            exists = (bdir / "board.json").is_file()
            bmeta = read_json(bdir / "board.json") if exists else {}
            items.append({
                "board_id": bid,
                "aliases": entry.get("aliases", []),
                "kind": entry.get("kind"),
                "repo_root": entry.get("repo_root"),
                "current_round": bmeta.get("current_round", 0),
                "converged": bmeta.get("converged", False),
                "path": entry.get("path"),
                "exists": exists,
            })
        print(json.dumps({"boards": items}, ensure_ascii=False, indent=2))
        return 0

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

    bmeta = read_json(board_dir / "board.json")
    cur_round = int(args.round or bmeta.get("current_round", 0))
    rdata = {}
    if cur_round >= 1 and (board_dir / f"round-{cur_round:02d}/round.json").is_file():
        rdata = enrich_round_status_readonly(read_json(board_dir / f"round-{cur_round:02d}/round.json"))
    print(json.dumps({"board_id": board_id, "board": bmeta, "current_round_detail": rdata}, ensure_ascii=False, indent=2))
    return 0


def cmd_self_scan(args: argparse.Namespace) -> int:
    target = Path(args.path or ".").resolve()
    hits = scan_repository_files(target)
    if hits:
        print(f"隐私自检失败: 在 {target} 中发现 {len(hits)} 处疑似真实敏感信息：", file=sys.stderr)
        for h in hits:
            print(f"  - {h['source']}:{h['line']} [{h['rule']}]: {h['excerpt']}", file=sys.stderr)
        return 1
    print(f"隐私自检通过: {target}")
    return 0
