"""CLI handlers for `analyze`, `draft`, `release`, and `mode` subcommands."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from .attended import (
    DraftConflictError,
    all_round_items_map,
    build_round_scope,
    current_analysis_version,
    ensure_round_gate_token,
    extract_snapshot_snippet,
    has_valid_round_release,
    load_or_init_round_draft,
    materialize_decisions_into_verdicts,
    normalize_decision_mode,
    round_requires_human_release,
    save_round_draft_locked,
    summarize_draft_items,
    sync_round_draft_scope_locked,
    validate_decision_for_item,
    verify_author_gate_access,
)
from .cmd_open import detect_author_defaults
from .cmd_settle import build_or_refresh_inbox
from .locks import (
    BoardResolutionError,
    atomic_write_json,
    atomic_write_text,
    board_lock,
    get_state_root,
    read_json,
    resolve_board,
    utc_now_iso,
)
from .parser import parse_deferred_entries
from .snapshots import SnapshotError, canonical_snapshot_worktree, find_repo_roots
from .templates import render_inbox_markdown, render_verdict_markdown
from .wakeup import is_closed, privacy_blocked


def _parse_kv_pairs(raw_pairs: list[str] | None, flag_name: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in raw_pairs or []:
        if "=" not in raw:
            raise ValueError(f"{flag_name} 参数格式必须为 <item_id>=<value>，收到: {raw!r}")
        k, v = raw.split("=", 1)
        key = k.strip()
        if not key:
            raise ValueError(f"{flag_name} 缺少 item_id: {raw!r}")
        out[key] = v
    return out


def _resolve_board_for_cli(board_arg: str, state_root: Path) -> tuple[str, Path]:
    repo_hint: Path | None = None
    try:
        _, repo_hint = find_repo_roots(Path.cwd())
    except SnapshotError:
        pass
    board_id, board_dir, _ = resolve_board(board_arg, repo_hint=repo_hint, state_root=state_root)
    return board_id, board_dir


def cmd_analyze(args: argparse.Namespace) -> int:
    if args.round is not None and args.round < 1:
        print("错误: --round 必须为正整数", file=sys.stderr)
        return 2

    try:
        raw_text = (
            Path(args.file).read_text(encoding="utf-8")
            if getattr(args, "file", None)
            else sys.stdin.read()
        )
    except (OSError, UnicodeDecodeError) as exc:
        print(f"错误: 读取分析文件失败: {exc}", file=sys.stderr)
        return 2
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        print(f"错误: 分析 JSON 解析失败: {exc}", file=sys.stderr)
        return 2
    if not isinstance(payload, dict) or not isinstance(payload.get("groups"), list):
        print("错误: 分析 JSON 顶层必须包含 `groups` 数组", file=sys.stderr)
        return 2

    state_root = get_state_root()
    try:
        board_id, board_dir = _resolve_board_for_cli(args.board, state_root)
    except BoardResolutionError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    with board_lock(board_dir):
        board_meta = read_json(board_dir / "board.json")
        caller_cli, _, caller_session = detect_author_defaults(args, preferred_cli=str(board_meta.get("author_cli") or ""))
        round_num = int(args.round or board_meta["current_round"])
        round_dir = board_dir / f"round-{round_num:02d}"
        round_file = round_dir / "round.json"
        if not round_file.is_file():
            print(f"错误: 未找到第 {round_num:02d} 轮: {round_file}", file=sys.stderr)
            return 2
        round_meta = read_json(round_file)
        if round_num != int(board_meta["current_round"]) or is_closed(round_dir, round_meta):
            print("错误: 只能向当前尚未关闭的轮次提交核实分析", file=sys.stderr)
            return 2
        if privacy_blocked(round_meta) or not round_meta.get("sealed"):
            print("错误: 该轮尚未封轮或未通过隐私检查，无法提交分析", file=sys.stderr)
            return 2
        if round_meta.get("decision_mode") != "attended":
            print("错误: 当前轮次处于无人值守自动模式，无需也不允许提交人工把关分析", file=sys.stderr)
            return 2

        try:
            verify_author_gate_access(
                board_meta,
                round_meta,
                caller_cli=caller_cli,
                caller_session=caller_session,
                gate_token=getattr(args, "gate_token", None),
                require_gate_token=(round_meta.get("decision_mode") == "attended"),
            )
        except PermissionError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2

        inbox_data, _ = build_or_refresh_inbox(board_dir, board_meta, round_dir, round_meta, publish=True)
        ordered, by_id = all_round_items_map(inbox_data)
        deferred_md = (board_dir / "deferred.md").read_text(encoding="utf-8") if (board_dir / "deferred.md").is_file() else ""
        deferred_ids = {d["id"] for d in parse_deferred_entries(deferred_md)}
        canonical_wt = canonical_snapshot_worktree(state_root, board_id, round_num)
        wt_path = Path(round_meta["snapshot_worktree"]) if round_meta.get("snapshot_worktree") else None

        seen_ids: set[str] = set()
        normalized_groups: list[dict[str, Any]] = []
        try:
            for idx, raw_grp in enumerate(payload["groups"], start=1):
                if not isinstance(raw_grp, dict):
                    raise ValueError(f"groups[{idx - 1}] 必须为对象")
                raw_iids = raw_grp.get("item_ids")
                if not isinstance(raw_iids, list) or not raw_iids:
                    raise ValueError(f"groups[{idx - 1}] 必须提供非空 `item_ids` 列表")
                iids: list[str] = []
                for raw_id in raw_iids:
                    iid = str(raw_id).strip()
                    if iid not in by_id:
                        raise ValueError(f"未知的本轮意见编号: {iid}")
                    if iid in seen_ids:
                        raise ValueError(f"意见编号重复出现在多个分组中: {iid}")
                    seen_ids.add(iid)
                    iids.append(iid)

                if len({by_id[iid]["entry_kind"] == "judgment" for iid in iids}) > 1:
                    raise ValueError(f"分组 {iids} 不能混用人工判断项与普通评审意见")

                rec_dec = str(raw_grp.get("recommended_decision") or "").strip()
                rec_cat = str(raw_grp.get("recommended_reason_category") or "").strip()
                if not rec_dec:
                    raise ValueError(f"分组 {iids} 缺少 `recommended_decision`")
                for iid in iids:
                    validate_decision_for_item(
                        by_id[iid],
                        rec_dec,
                        rec_cat,
                        deferred_ids,
                        allow_discuss=False,
                        require_deferred_category=True,
                    )

                snippets_out: list[dict[str, Any]] = []
                for raw_snip in raw_grp.get("snippets") or []:
                    if not isinstance(raw_snip, dict):
                        raise ValueError("snippets 元素必须为对象")
                    snippets_out.append(
                        extract_snapshot_snippet(
                            raw_path=str(raw_snip.get("path") or ""),
                            start_line=raw_snip.get("start_line"),
                            end_line=raw_snip.get("end_line"),
                            round_dir=round_dir,
                            snapshot_worktree=wt_path,
                            canonical_wt=canonical_wt,
                            label=str(raw_snip.get("label") or ""),
                        )
                    )

                options_out: list[dict[str, str]] = []
                for opt in raw_grp.get("options") or []:
                    if not isinstance(opt, dict) or not str(opt.get("label") or "").strip():
                        raise ValueError("options 元素必须包含非空 `label`")
                    options_out.append({
                        "label": str(opt["label"]).strip(),
                        "description": str(opt.get("description") or "").strip(),
                    })

                primary = by_id[iids[0]]
                normalized_groups.append({
                    "group_id": f"{len(normalized_groups) + 1:02d}",
                    "item_ids": iids,
                    "title": str(raw_grp.get("title") or primary["title"]).strip(),
                    "verification": str(raw_grp.get("verification") or "").strip(),
                    "recommended_decision": rec_dec,
                    "recommended_reason_category": rec_cat if rec_dec == "不触达" else "",
                    "recommendation_note": str(raw_grp.get("recommendation_note") or "").strip(),
                    "options": options_out,
                    "snippets": snippets_out,
                })

            missing_blocking = [
                it["id"] for it in inbox_data.get("blocking_entries", []) if it["id"] not in seen_ids
            ]
            if missing_blocking:
                raise ValueError(f"尚有必裁阻塞项或人工判断项未包含在分析中: {', '.join(missing_blocking)}")

            for it in ordered:
                if it["id"] in seen_ids:
                    continue
                normalized_groups.append({
                    "group_id": f"{len(normalized_groups) + 1:02d}",
                    "item_ids": [it["id"]],
                    "title": it["title"],
                    "verification": "",
                    "recommended_decision": "归档",
                    "recommended_reason_category": "",
                    "recommendation_note": "非阻塞建议默认归入待办沉淀池",
                    "options": [],
                    "snippets": [],
                })
        except ValueError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2

        apath = round_dir / "analysis.json"
        prev_ver = int(read_json(apath).get("version") or 0) if apath.is_file() else 0
        next_ver = prev_ver + 1
        report_digest = str(inbox_data.get("report_digest") or "")
        analysis_doc = {
            "version": next_ver,
            "scope": {
                "board_id": board_id,
                "round": round_num,
                "seal_generation": int(round_meta.get("seal_generation") or 1),
                "report_digest": report_digest,
            },
            "groups": normalized_groups,
            "updated_at": utc_now_iso(),
        }
        atomic_write_json(apath, analysis_doc, mode=0o600)

        synced_draft = load_or_init_round_draft(
            board_id=board_id,
            round_dir=round_dir,
            round_meta=round_meta,
            inbox_data=inbox_data,
        )
        synced_draft["frozen"] = False
        synced_draft["updated_at"] = utc_now_iso()
        atomic_write_json(round_dir / "draft.json", synced_draft, mode=0o600)
        atomic_write_json(round_dir / "inbox.json", inbox_data, mode=0o600)
        atomic_write_json(round_file, round_meta, mode=0o600)

    from .web_server import ensure_board_server

    srv = ensure_board_server(state_root, board_id)
    print(json.dumps({
        "board_id": board_id,
        "round": round_num,
        "board_url": srv.get("url"),
        "analysis_version": next_ver,
        "draft_version": synced_draft["version"],
        "analysis_json": str(round_dir / "analysis.json"),
        "groups": normalized_groups,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_draft(args: argparse.Namespace) -> int:
    if args.round is not None and args.round < 1:
        print("错误: --round 必须为正整数", file=sys.stderr)
        return 2

    try:
        choice_updates = _parse_kv_pairs(getattr(args, "set_choices", None), "--set")
        reason_updates = _parse_kv_pairs(getattr(args, "reason_categories", None), "--reason-category")
        note_updates = _parse_kv_pairs(getattr(args, "notes", None), "--note")
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    mutating = bool(choice_updates or reason_updates or note_updates or getattr(args, "bulk_accept", False))

    state_root = get_state_root()
    try:
        board_id, board_dir = _resolve_board_for_cli(args.board, state_root)
    except BoardResolutionError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    with board_lock(board_dir):
        board_meta = read_json(board_dir / "board.json")
        caller_cli, _, caller_session = detect_author_defaults(args, preferred_cli=str(board_meta.get("author_cli") or ""))
        round_num = int(args.round or board_meta["current_round"])
        round_dir = board_dir / f"round-{round_num:02d}"
        round_file = round_dir / "round.json"
        if not round_file.is_file():
            print(f"错误: 未找到第 {round_num:02d} 轮: {round_file}", file=sys.stderr)
            return 2
        round_meta = read_json(round_file)
        if privacy_blocked(round_meta) or not round_meta.get("sealed"):
            print("错误: 该轮尚未封轮或未通过隐私检查", file=sys.stderr)
            return 2

        inbox_data, _ = build_or_refresh_inbox(board_dir, board_meta, round_dir, round_meta, publish=mutating)
        if mutating:
            try:
                verify_author_gate_access(
                    board_meta,
                    round_meta,
                    caller_cli=caller_cli,
                    caller_session=caller_session,
                    gate_token=getattr(args, "gate_token", None),
                )
            except PermissionError as exc:
                print(f"错误: {exc}", file=sys.stderr)
                return 2
            try:
                draft = save_round_draft_locked(
                    board_dir=board_dir,
                    board_meta=board_meta,
                    round_dir=round_dir,
                    round_meta=round_meta,
                    inbox_data=inbox_data,
                    expected_version=getattr(args, "expected_version", None),
                    expected_scope=None,
                    choice_updates=choice_updates,
                    reason_updates=reason_updates,
                    note_updates=note_updates,
                    bulk_accept=bool(getattr(args, "bulk_accept", False)),
                )
            except DraftConflictError as exc:
                print(f"错误: {exc}", file=sys.stderr)
                return 1
            except ValueError as exc:
                print(f"错误: {exc}", file=sys.stderr)
                return 2
        else:
            draft = sync_round_draft_scope_locked(
                board_id=board_id,
                round_dir=round_dir,
                round_meta=round_meta,
                inbox_data=inbox_data,
            )

        items_view, pending_discuss = summarize_draft_items(round_dir, round_meta, inbox_data, draft)
        awaiting = round_requires_human_release(round_meta, inbox_data) and not has_valid_round_release(
            round_meta, inbox_data, int(draft["scope"]["analysis_version"])
        )

    print(json.dumps({
        "board_id": board_id,
        "round": round_num,
        "decision_mode": round_meta.get("decision_mode", "auto"),
        "awaiting_release": awaiting,
        "scope": draft["scope"],
        "draft": {
            "version": draft["version"],
            "frozen": draft["frozen"],
            "updated_at": draft["updated_at"],
            "discarded_choice_ids": draft.get("discarded_choice_ids") or [],
        },
        "pending_discussion_ids": pending_discuss,
        "items": items_view,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_release(args: argparse.Namespace) -> int:
    if args.round is None or args.round < 1:
        print("错误: release 必须显式指定正整数 --round", file=sys.stderr)
        return 2

    state_root = get_state_root()
    try:
        board_id, board_dir = _resolve_board_for_cli(args.board, state_root)
    except BoardResolutionError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    with board_lock(board_dir):
        board_meta = read_json(board_dir / "board.json")
        caller_cli, _, caller_session = detect_author_defaults(args, preferred_cli=str(board_meta.get("author_cli") or ""))
        round_num = int(args.round)
        round_dir = board_dir / f"round-{round_num:02d}"
        round_file = round_dir / "round.json"
        if not round_file.is_file():
            print(f"错误: 未找到第 {round_num:02d} 轮: {round_file}", file=sys.stderr)
            return 2
        round_meta = read_json(round_file)
        if round_num != int(board_meta["current_round"]) or is_closed(round_dir, round_meta):
            print("错误: 只能放行当前尚未关闭的轮次", file=sys.stderr)
            return 2
        if privacy_blocked(round_meta) or not round_meta.get("sealed"):
            print("错误: 该轮尚未封轮或未通过隐私检查，无法放行", file=sys.stderr)
            return 2
        if round_meta.get("decision_mode") != "attended":
            print("错误: 当前轮次并非人工把关模式，无需也不能执行 release", file=sys.stderr)
            return 2

        try:
            verify_author_gate_access(
                board_meta,
                round_meta,
                caller_cli=caller_cli,
                caller_session=caller_session,
                gate_token=getattr(args, "gate_token", None),
            )
        except PermissionError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2

        inbox_data, existing_verdicts = build_or_refresh_inbox(board_dir, board_meta, round_dir, round_meta, publish=True)
        report_digest = str(inbox_data.get("report_digest") or "")
        live_analysis_ver = current_analysis_version(round_dir, round_meta, report_digest)
        expected_live_scope = build_round_scope(board_id, round_meta, report_digest, live_analysis_ver)
        dpath = round_dir / "draft.json"
        if not dpath.is_file() or (read_json(dpath).get("scope") != expected_live_scope):
            print("错误: 本轮报告或封轮代次尚未经 collect/draft 同步至当前草稿，请先重新读取最新意见后再放行", file=sys.stderr)
            return 1
        if getattr(args, "report_digest", None) and str(args.report_digest).strip() != report_digest:
            print("错误: 报告摘要不匹配，请先重新读取最新草稿", file=sys.stderr)
            return 1
        draft = load_or_init_round_draft(
            board_id=board_id,
            round_dir=round_dir,
            round_meta=round_meta,
            inbox_data=inbox_data,
        )
        live_scope = draft["scope"]
        if args.analysis_version is not None and int(args.analysis_version) != live_analysis_ver:
            print(
                f"错误: 分析版本不匹配 (expected={args.analysis_version}, current={live_analysis_ver})，请先重新读取最新草稿",
                file=sys.stderr,
            )
            return 1
        if int(args.draft_version) != int(draft["version"]):
            print(
                f"错误: 草稿版本不匹配 (expected={args.draft_version}, current={draft['version']})，请先读取最新草稿核对用户选择",
                file=sys.stderr,
            )
            return 1

        items_view, pending_discuss = summarize_draft_items(round_dir, round_meta, inbox_data, draft)
        if pending_discuss:
            print(f"错误: 尚有标记为 `待讨论` 的问题未与用户澄清: {', '.join(pending_discuss)}", file=sys.stderr)
            return 1

        deferred_md = (board_dir / "deferred.md").read_text(encoding="utf-8") if (board_dir / "deferred.md").is_file() else ""
        deferred_ids = {d["id"] for d in parse_deferred_entries(deferred_md)}
        _, by_id = all_round_items_map(inbox_data)

        for iid, info in items_view.items():
            eff_dec = info["effective_decision"]
            eff_cat = info["effective_reason_category"]
            if not eff_dec:
                print(f"错误: 必裁项 {iid} 缺少有效的处理决定或预填建议，无法放行", file=sys.stderr)
                return 1
            try:
                validate_decision_for_item(
                    by_id[iid],
                    eff_dec,
                    eff_cat,
                    deferred_ids,
                    allow_discuss=False,
                    require_deferred_category=True,
                )
            except ValueError as exc:
                print(f"错误: {exc}", file=sys.stderr)
                return 1

        updated_verdicts, note_hints = materialize_decisions_into_verdicts(
            existing_verdicts=existing_verdicts,
            items_view=items_view,
            explicit_user_only=False,
        )

        frozen_decisions = {
            iid: {
                "decision": info["effective_decision"],
                "reason_category": info["effective_reason_category"] if info["effective_decision"] == "不触达" else "无",
            }
            for iid, info in items_view.items()
        }
        draft["frozen"] = True
        draft["updated_at"] = utc_now_iso()
        round_meta["release"] = {
            "round": round_num,
            "seal_generation": int(live_scope["seal_generation"]),
            "report_digest": str(live_scope["report_digest"]),
            "analysis_version": live_analysis_ver,
            "draft_version": int(draft["version"]),
            "frozen_decisions": frozen_decisions,
            "released_at": utc_now_iso(),
        }

        verdict_md = render_verdict_markdown(
            board_meta=board_meta,
            round_num=round_num,
            blocking_entries=inbox_data["blocking_entries"],
            existing_verdicts=updated_verdicts,
            optional_items=[*inbox_data["non_blocking_items"], *inbox_data["overflow_items"]],
            note_hints=note_hints,
        )
        inbox_md = render_inbox_markdown(
            board_meta=board_meta,
            round_meta=round_meta,
            blocking_entries=inbox_data["blocking_entries"],
            non_blocking_items=inbox_data["non_blocking_items"],
            overflow_items=inbox_data["overflow_items"],
        )
        atomic_write_json(round_dir / "draft.json", draft, mode=0o600)
        atomic_write_json(round_dir / "inbox.json", inbox_data, mode=0o600)
        atomic_write_text(round_dir / "inbox.md", inbox_md, mode=0o600)
        atomic_write_text(round_dir / "verdict.md", verdict_md, mode=0o600)
        atomic_write_json(round_file, round_meta, mode=0o600)

    print(json.dumps({
        "board_id": board_id,
        "round": round_num,
        "released": True,
        "awaiting_release": False,
        "release": round_meta["release"],
        "verdict_md": str(round_dir / "verdict.md"),
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_mode(args: argparse.Namespace) -> int:
    if not getattr(args, "decision_mode", None) and not getattr(args, "attended", False):
        print("错误: mode 必须显式指定 --decision-mode {auto,attended} 或 --attended", file=sys.stderr)
        return 2
    try:
        target_mode = normalize_decision_mode(args.decision_mode, attended_flag=bool(getattr(args, "attended", False)))
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    state_root = get_state_root()
    try:
        board_id, board_dir = _resolve_board_for_cli(args.board, state_root)
    except BoardResolutionError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    generated_token: str | None = None
    preserved_ids: list[str] = []

    with board_lock(board_dir):
        board_meta = read_json(board_dir / "board.json")
        caller_cli, _, caller_session = detect_author_defaults(args, preferred_cli=str(board_meta.get("author_cli") or ""))
        cur_round = int(board_meta.get("current_round") or 0)
        round_dir = board_dir / f"round-{cur_round:02d}"
        round_file = round_dir / "round.json"
        round_meta = read_json(round_file) if (cur_round >= 1 and round_file.is_file()) else None

        try:
            if round_meta is not None:
                verify_author_gate_access(
                    board_meta,
                    round_meta,
                    caller_cli=caller_cli,
                    caller_session=caller_session,
                    gate_token=getattr(args, "gate_token", None),
                    require_gate_token=(target_mode == "auto" and round_meta.get("decision_mode") == "attended"),
                )
            elif str(board_meta.get("author_session") or "").strip():
                if caller_session.strip() != str(board_meta["author_session"]).strip():
                    raise PermissionError("当前调用不属于已登记的作者会话")
        except PermissionError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2

        board_meta["decision_mode"] = target_mode
        board_meta["updated_at"] = utc_now_iso()

        if round_meta is not None and not is_closed(round_dir, round_meta) and not privacy_blocked(round_meta):
            if target_mode == "auto":
                if round_meta.get("sealed"):
                    inbox_data, existing_verdicts = build_or_refresh_inbox(
                        board_dir, board_meta, round_dir, round_meta, publish=True
                    )
                    report_digest = str(inbox_data.get("report_digest") or "")
                    cur_gen = int(round_meta.get("seal_generation") or 1)
                    aver = current_analysis_version(round_dir, round_meta, report_digest)
                    rel = round_meta.get("release") if isinstance(round_meta.get("release"), dict) else {}
                    prior_rel_frozen = (
                        {str(k): dict(v) for k, v in (rel.get("frozen_decisions") or {}).items() if isinstance(v, dict)}
                        if (
                            int(rel.get("round") or 0) == cur_round
                            and int(rel.get("seal_generation") or 0) == cur_gen
                            and str(rel.get("report_digest") or "") == report_digest
                        )
                        else {}
                    )
                    if has_valid_round_release(round_meta, inbox_data, aver):
                        preserved_ids = list(prior_rel_frozen.keys())
                        round_meta["locked_user_decisions"] = {
                            "seal_generation": cur_gen,
                            "report_digest": report_digest,
                            "decisions": prior_rel_frozen,
                        }
                    else:
                        draft = load_or_init_round_draft(
                            board_id=board_id,
                            round_dir=round_dir,
                            round_meta=round_meta,
                            inbox_data=inbox_data,
                        )
                        items_view, _ = summarize_draft_items(round_dir, round_meta, inbox_data, draft)
                        for iid, fz in prior_rel_frozen.items():
                            if iid in items_view and not items_view[iid]["choice"]:
                                items_view[iid]["choice"] = str(fz.get("decision") or "")
                                items_view[iid]["reason_category"] = str(fz.get("reason_category") or "")
                        updated_verdicts, note_hints = materialize_decisions_into_verdicts(
                            existing_verdicts=existing_verdicts,
                            items_view=items_view,
                            explicit_user_only=True,
                        )
                        locked_map = {
                            iid: {
                                "decision": info["choice"],
                                "reason_category": info["reason_category"],
                            }
                            for iid, info in items_view.items()
                            if info["choice"] and info["choice"] != "待讨论"
                        }
                        preserved_ids = list(locked_map.keys())
                        round_meta["locked_user_decisions"] = {
                            "seal_generation": cur_gen,
                            "report_digest": report_digest,
                            "decisions": locked_map,
                        }
                        verdict_md = render_verdict_markdown(
                            board_meta=board_meta,
                            round_num=cur_round,
                            blocking_entries=inbox_data["blocking_entries"],
                            existing_verdicts=updated_verdicts,
                            optional_items=[*inbox_data["non_blocking_items"], *inbox_data["overflow_items"]],
                            note_hints=note_hints,
                        )
                        atomic_write_json(round_dir / "inbox.json", inbox_data, mode=0o600)
                        atomic_write_text(round_dir / "verdict.md", verdict_md, mode=0o600)
                round_meta["decision_mode"] = "auto"
                atomic_write_json(round_file, round_meta, mode=0o600)
            else:
                already_released = False
                inbox_preview: dict[str, Any] | None = None
                if round_meta.get("sealed"):
                    inbox_preview, _ = build_or_refresh_inbox(
                        board_dir, board_meta, round_dir, round_meta, publish=False
                    )
                    aver = current_analysis_version(round_dir, round_meta, str(inbox_preview.get("report_digest") or ""))
                    already_released = has_valid_round_release(round_meta, inbox_preview, aver)
                round_meta["decision_mode"] = "attended"
                if not already_released:
                    round_meta.pop("locked_user_decisions", None)
                    generated_token = ensure_round_gate_token(board_meta, round_meta)
                    if inbox_preview is not None and (round_dir / "draft.json").is_file():
                        draft = load_or_init_round_draft(
                            board_id=board_id,
                            round_dir=round_dir,
                            round_meta=round_meta,
                            inbox_data=inbox_preview,
                        )
                        draft["frozen"] = False
                        draft["version"] = int(draft["version"]) + 1
                        draft["updated_at"] = utc_now_iso()
                        atomic_write_json(round_dir / "draft.json", draft, mode=0o600)
                else:
                    generated_token = ensure_round_gate_token(board_meta, round_meta)
                atomic_write_json(round_file, round_meta, mode=0o600)

        atomic_write_json(board_dir / "board.json", board_meta, mode=0o600)

    from .web_server import ensure_board_server

    srv = ensure_board_server(state_root, board_id)
    out: dict[str, Any] = {
        "board_id": board_id,
        "decision_mode": target_mode,
        "current_round": cur_round,
        "board_url": srv.get("url"),
        "preserved_explicit_ids": preserved_ids,
    }
    if generated_token:
        out["author_gate_token"] = generated_token
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0
