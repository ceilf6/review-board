"""Read-only whitelisted data projection for the local HTTP review board UI."""

from __future__ import annotations

import copy
from pathlib import Path
import re
from typing import Any

from .attended import (
    all_round_items_map,
    build_round_scope,
    current_analysis_version,
    has_valid_round_release,
    load_or_init_round_draft,
    load_round_analysis,
    round_requires_human_release,
    summarize_draft_items,
)
from .cmd_settle import build_or_refresh_inbox
from .locks import load_registry_unlocked, read_json, registry_lock
from .observability import enrich_round_status_readonly
from .parser import DEFERRED_REASONS, parse_deferred_entries, parse_verdict_markdown
from .wakeup import is_closed, privacy_blocked

BOARD_ID_RE = re.compile(r"^[0-9a-f]{8}$")
MAX_TARGET_PREVIEW_CHARS = 400_000
_SEVERITY_RANK = {
    "blocker": 0,
    "major": 1,
    "judgment": 2,
    "minor": 3,
    "nit": 4,
    "out-of-scope": 5,
}
_ENTRY_KIND_RANK = {
    "judgment": 0,
    "finding": 1,
    "optional": 2,
}


def _aggregate_card_items(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str, str]:
    ordered = sorted(
        items,
        key=lambda it: (
            _ENTRY_KIND_RANK.get(it["entry_kind"], 9),
            _SEVERITY_RANK.get(it["severity"], 99),
        ),
    )
    kinds = {it["entry_kind"] for it in ordered}
    entry_kind = "judgment" if "judgment" in kinds else ("finding" if "finding" in kinds else "optional")
    severity = ordered[0]["severity"] if ordered else ""
    return ordered, entry_kind, severity


class WebBoardNotFoundError(LookupError):
    """Raised when a board or round does not exist in the local registry."""


def resolve_registered_board_dir(state_root: Path, board_id: str) -> tuple[Path, dict[str, Any]]:
    clean_id = (board_id or "").strip().lower()
    if not BOARD_ID_RE.fullmatch(clean_id):
        raise WebBoardNotFoundError(f"无效讨论区编号: {board_id!r}")
    with registry_lock(state_root) as reg_file:
        reg = load_registry_unlocked(reg_file)
        entry = (reg.get("boards") or {}).get(clean_id)
    if not isinstance(entry, dict) or not entry.get("path"):
        raise WebBoardNotFoundError(f"未注册讨论区: {clean_id}")
    board_dir = Path(str(entry["path"])).resolve()
    board_json = board_dir / "board.json"
    if not board_json.is_file():
        raise WebBoardNotFoundError(f"讨论区元数据缺失: {clean_id}")
    board_meta = read_json(board_json)
    if str(board_meta.get("board_id") or "") != clean_id:
        raise WebBoardNotFoundError(f"讨论区编号不一致: {clean_id}")
    return board_dir, board_meta


def _truncate_preview(text: str) -> str:
    if len(text) <= MAX_TARGET_PREVIEW_CHARS:
        return text
    return text[:MAX_TARGET_PREVIEW_CHARS] + "\n\n... [内容超出看板单页预览上限，已截断] ...\n"


def _extract_round_target(round_dir: Path, round_meta: dict[str, Any], kind: str) -> dict[str, Any]:
    input_dir = round_dir / "input"
    content = ""
    if not input_dir.is_symlink() and input_dir.is_dir():
        if kind == "plan":
            docs_dir = input_dir / "docs"
            if not docs_dir.is_symlink() and docs_dir.is_dir():
                parts: list[str] = []
                for doc_file in sorted(docs_dir.glob("*.md")):
                    if not doc_file.is_symlink() and doc_file.is_file():
                        parts.append(doc_file.read_text(encoding="utf-8", errors="replace"))
                content = "\n\n---\n\n".join(parts)
        else:
            diff_file = input_dir / "target.diff"
            if not diff_file.is_symlink() and diff_file.is_file():
                content = diff_file.read_text(encoding="utf-8", errors="replace")

        if not content:
            req_file = input_dir / "request.md"
            if not req_file.is_symlink() and req_file.is_file():
                req_text = req_file.read_text(encoding="utf-8", errors="replace")
                marker = "## 本轮评审标的快照"
                pos = req_text.find(marker)
                content = req_text[pos + len(marker) :].strip() if pos >= 0 else req_text

    return {
        "kind": kind,
        "label": "当轮方案原文" if kind == "plan" else "当轮代码变更",
        "snapshot_id": str(round_meta.get("snapshot_id") or ""),
        "snapshot_type": str(round_meta.get("snapshot_type") or ""),
        "reviewed_head_sha": round_meta.get("reviewed_head_sha"),
        "content": _truncate_preview(content),
    }


def _project_seats(enriched_round: dict[str, Any]) -> list[dict[str, Any]]:
    seats_out: list[dict[str, Any]] = []
    for s in enriched_round.get("seats") or []:
        seats_out.append({
            "seat_id": str(s.get("seat_id") or ""),
            "display_name": str(s.get("display_name") or s.get("seat_id") or ""),
            "model": str(s.get("model") or "unpinned"),
            "vendor": str(s.get("vendor") or "unknown"),
            "independence": str(s.get("independence") or "peer"),
            "delivered": str(s.get("delivered") or "full"),
            "status": str(s.get("status") or "pending"),
            "parse_state": s.get("parse_state"),
            "verdict": s.get("verdict"),
            "progress": s.get("progress"),
            "elapsed_sec": s.get("elapsed_sec"),
            "remaining_sec": s.get("remaining_sec"),
        })
    return seats_out


def build_board_round_payload(
    state_root: Path,
    board_id: str,
    round_num: int | None = None,
) -> dict[str, Any]:
    """Build a strictly whitelisted, secret-free JSON view of a board and round without mutating disk."""
    board_dir, board_meta = resolve_registered_board_dir(state_root, board_id)
    clean_id = str(board_meta["board_id"])
    cur_round = int(board_meta.get("current_round") or 0)
    if cur_round < 1:
        raise WebBoardNotFoundError(f"讨论区 {clean_id} 尚无活跃轮次")

    rounds_summary: list[dict[str, Any]] = []
    for rnum in range(1, cur_round + 1):
        rdir_i = board_dir / f"round-{rnum:02d}"
        rfile_i = rdir_i / "round.json"
        if not rfile_i.is_file():
            continue
        rmeta_i = read_json(rfile_i)
        closed_i = is_closed(rdir_i, rmeta_i)
        rounds_summary.append({
            "round": rnum,
            "status": "closed" if closed_i else str(rmeta_i.get("status") or "open"),
            "sealed": bool(rmeta_i.get("sealed")),
            "closed": closed_i,
            "privacy_blocked": privacy_blocked(rmeta_i),
            "decision_mode": str(rmeta_i.get("decision_mode") or board_meta.get("decision_mode") or "auto"),
        })

    selected_round = int(round_num if round_num is not None else cur_round)
    round_dir = board_dir / f"round-{selected_round:02d}"
    round_file = round_dir / "round.json"
    if selected_round < 1 or selected_round > cur_round or not round_file.is_file():
        raise WebBoardNotFoundError(f"未找到第 {selected_round:02d} 轮")

    raw_round_meta = read_json(round_file)
    enriched_round = enrich_round_status_readonly(raw_round_meta)
    kind = str(raw_round_meta.get("kind") or board_meta.get("kind") or "plan")
    decision_mode = str(raw_round_meta.get("decision_mode") or board_meta.get("decision_mode") or "auto")
    closed = is_closed(round_dir, raw_round_meta)
    sealed = bool(raw_round_meta.get("sealed"))
    priv_blocked = privacy_blocked(raw_round_meta)
    ready = sealed and not priv_blocked

    deferred_md = (board_dir / "deferred.md").read_text(encoding="utf-8") if (board_dir / "deferred.md").is_file() else ""
    deferred_ids = [d["id"] for d in parse_deferred_entries(deferred_md)]

    target = _extract_round_target(round_dir, raw_round_meta, kind)
    seats_view = _project_seats(enriched_round)

    round_status = "closed" if closed else str(raw_round_meta.get("status") or "open")
    if not ready:
        empty_scope = build_round_scope(clean_id, raw_round_meta, "", 0)
        return {
            "board_id": clean_id,
            "alias": str(board_meta.get("alias") or clean_id),
            "kind": kind,
            "decision_mode": decision_mode,
            "board_decision_mode": str(board_meta.get("decision_mode") or "auto"),
            "current_round": cur_round,
            "converged": bool(board_meta.get("converged")),
            "round": selected_round,
            "round_status": round_status,
            "privacy_blocked": priv_blocked,
            "rounds": rounds_summary,
            "sealed": sealed,
            "closed": closed,
            "ready": False,
            "editable": False,
            "awaiting_release": False,
            "released": False,
            "all_seats_incomplete": False,
            "settled_result": raw_round_meta.get("settled_result"),
            "scope": empty_scope,
            "draft": {"version": 0, "frozen": False, "updated_at": None},
            "deferred_reasons": list(DEFERRED_REASONS),
            "deferred_ids": deferred_ids,
            "seats": seats_view,
            "target": target,
            "cards": [],
        }

    round_copy = copy.deepcopy(raw_round_meta)
    inbox_data, _ = build_or_refresh_inbox(board_dir, board_meta, round_dir, round_copy, publish=False)
    seats_view = _project_seats(enrich_round_status_readonly(round_copy))
    valid_seats = [
        s for s in seats_view if s.get("parse_state") in ("valid-pass", "valid-issues", "valid-judgment")
    ]
    report_digest = str(inbox_data.get("report_digest") or "")
    analysis = load_round_analysis(round_dir, round_copy, report_digest)
    analysis_ver = current_analysis_version(round_dir, round_copy, report_digest)
    released = has_valid_round_release(round_copy, inbox_data, analysis_ver)
    awaiting_release = (not closed) and round_requires_human_release(round_copy, inbox_data) and (not released)
    editable = (
        (not closed)
        and (selected_round == cur_round)
        and (decision_mode == "attended")
        and (not released)
    )

    draft = load_or_init_round_draft(
        board_id=clean_id,
        round_dir=round_dir,
        round_meta=round_copy,
        inbox_data=inbox_data,
    )
    items_summary, pending_discuss = summarize_draft_items(round_dir, round_copy, inbox_data, draft)
    verdict_path = round_dir / "verdict.md"
    verdicts_map = parse_verdict_markdown(verdict_path.read_text(encoding="utf-8")) if verdict_path.is_file() else {}
    ordered_items, by_id = all_round_items_map(inbox_data)

    def _project_item(iid: str) -> dict[str, Any]:
        raw_it = by_id[iid]
        d_it = items_summary[iid]
        v_raw = verdicts_map.get(iid) or {}
        v_dec = str(v_raw.get("decision") or "").strip()
        final_verdict = (
            {
                "decision": v_dec,
                "reason_category": str(v_raw.get("reason_category") or "").strip(),
                "note": str(v_raw.get("note") or "").strip(),
            }
            if v_dec and v_dec != "待填写"
            else None
        )
        return {
            "id": iid,
            "severity": str(raw_it.get("severity") or ""),
            "bucket": str(raw_it.get("bucket") or ""),
            "entry_kind": str(raw_it.get("entry_kind") or "finding"),
            "seat_id": str(raw_it.get("seat_id") or ""),
            "seat_label": str(raw_it.get("seat_label") or raw_it.get("seat_id") or ""),
            "title": str(raw_it.get("title") or ""),
            "evidence": str(raw_it.get("evidence") or ""),
            "impact": str(raw_it.get("impact") or ""),
            "suggestion": str(raw_it.get("suggestion") or ""),
            "raw_block": str(raw_it.get("raw_block") or ""),
            "suspected_duplicate_of": raw_it.get("suspected_duplicate_of"),
            "recommended_decision": d_it["recommended_decision"],
            "recommended_reason_category": d_it["recommended_reason_category"],
            "choice": d_it["choice"],
            "reason_category": d_it["reason_category"],
            "note": d_it["note"],
            "state": d_it["state"],
            "effective_decision": d_it["effective_decision"],
            "effective_reason_category": d_it["effective_reason_category"],
            "final_verdict": final_verdict,
        }

    cards: list[dict[str, Any]] = []
    if analysis and isinstance(analysis.get("groups"), list):
        for grp in analysis["groups"]:
            iids = [str(x) for x in (grp.get("item_ids") or []) if str(x) in by_id]
            if not iids:
                continue
            projected_items, card_entry_kind, card_severity = _aggregate_card_items(
                [_project_item(iid) for iid in iids]
            )
            ordered_iids = [it["id"] for it in projected_items]
            cards.append({
                "card_id": str(grp.get("group_id") or f"{len(cards) + 1:02d}"),
                "item_ids": ordered_iids,
                "title": str(grp.get("title") or projected_items[0]["title"]),
                "severity": card_severity,
                "entry_kind": card_entry_kind,
                "sources": sorted({it["seat_label"] for it in projected_items}),
                "verification": str(grp.get("verification") or ""),
                "recommended_decision": str(grp.get("recommended_decision") or ""),
                "recommended_reason_category": str(grp.get("recommended_reason_category") or ""),
                "recommendation_note": str(grp.get("recommendation_note") or ""),
                "options": list(grp.get("options") or []),
                "snippets": list(grp.get("snippets") or []),
                "items": projected_items,
            })
    else:
        for idx, it in enumerate(ordered_items, start=1):
            p_it = _project_item(it["id"])
            cards.append({
                "card_id": f"{idx:02d}",
                "item_ids": [it["id"]],
                "title": p_it["title"],
                "severity": p_it["severity"],
                "entry_kind": p_it["entry_kind"],
                "sources": [p_it["seat_label"]],
                "verification": "",
                "recommended_decision": p_it["recommended_decision"],
                "recommended_reason_category": p_it["recommended_reason_category"],
                "recommendation_note": "",
                "options": [],
                "snippets": [],
                "items": [p_it],
            })

    return {
        "board_id": clean_id,
        "alias": str(board_meta.get("alias") or clean_id),
        "kind": kind,
        "decision_mode": decision_mode,
        "board_decision_mode": str(board_meta.get("decision_mode") or "auto"),
        "current_round": cur_round,
        "converged": bool(board_meta.get("converged")),
        "round": selected_round,
        "round_status": round_status,
        "privacy_blocked": priv_blocked,
        "rounds": rounds_summary,
        "sealed": sealed,
        "closed": closed,
        "ready": True,
        "editable": editable,
        "awaiting_release": awaiting_release,
        "released": released,
        "all_seats_incomplete": len(valid_seats) == 0,
        "settled_result": raw_round_meta.get("settled_result"),
        "scope": draft["scope"],
        "draft": {
            "version": draft["version"],
            "frozen": draft["frozen"],
            "updated_at": draft["updated_at"],
        },
        "pending_discussion_ids": pending_discuss,
        "deferred_reasons": list(DEFERRED_REASONS),
        "deferred_ids": deferred_ids,
        "seats": seats_view,
        "target": target,
        "cards": cards,
    }
