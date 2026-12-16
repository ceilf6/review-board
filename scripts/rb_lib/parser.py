"""Output contract parser, agy JSON translator, sort-before-truncate, and convergence rules (§5, §6)."""

from __future__ import annotations

import json
import re
from typing import Any


VALID_VERDICTS = ("通过", "请求修改", "需人工判断")
FAILURE_SEAT_STATUSES = frozenset({"failed", "timeout", "blocked:egress", "invalid_contract"})
RETRYABLE_FAILURE_STATUSES = FAILURE_SEAT_STATUSES | frozenset({"pending"})
TERMINAL_SEAT_STATUSES = FAILURE_SEAT_STATUSES | frozenset({"done", "skipped"})
SEVERITY_ORDER = {
    "blocker": 0,
    "major": 1,
    "minor": 2,
    "nit": 3,
    "out-of-scope": 4,
}
MAX_TOTAL_ITEMS = 8
MAX_MINOR_NIT_ITEMS = 3

DEFERRED_REASONS = (
    "无可达代码路径",
    "无设备环境可复现",
    "修复成本高于风险且风险已记录",
)

VERDICT_LINE_RE = re.compile(r"^##\s*结论\s*[:：]\s*(.+?)\s*$", re.MULTILINE)
SNAPSHOT_LINE_RE = re.compile(r"^##\s*快照\s*[:：]\s*(\S+)\s*$", re.MULTILINE)
ITEM_HEADING_RE = re.compile(r"^###\s*\[([A-Za-z0-9_-]+)\]\s*(.+?)\s*$", re.MULTILINE)
REOPEN_TAG_RE = re.compile(r"\[reopen\s*:\s*(D\d+)\]", re.IGNORECASE)
SUMMARY_RE = re.compile(r"^<!--\s*(?:agy|claude|codex)-summary:\s*(.*?)\s*-->$", re.MULTILINE)


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text).replace("\r\n", "\n")


def translate_agy_json_to_markdown(raw_json_text: str) -> str:
    """Parse agy `--output-format json --json-schema` envelope and render §5 Markdown (§8.1)."""
    cleaned = raw_json_text.strip()
    if not cleaned:
        raise ValueError("agy 输出为空")
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("agy JSON 顶层不是对象")

    # Unwrap Antigravity CLI envelope (`{"status": "SUCCESS", "structured_output": {...}}`)
    if "structured_output" in data and isinstance(data["structured_output"], dict):
        if data.get("status") not in (None, "SUCCESS"):
            raise ValueError(f"agy 执行状态异常: {data.get('status')}")
        payload = data["structured_output"]
    elif "response" in data and isinstance(data["response"], str) and "verdict" not in data:
        if not data["response"].strip():
            if data.get("denied_actions"):
                raise ValueError(f"agy 无头权限拦截未产出结果: {data['denied_actions']}")
            raise ValueError("agy envelope response 为空且无 structured_output")
        payload = json.loads(data["response"])
    else:
        payload = data

    return _structured_review_markdown(payload, "agy")


def translate_claude_json_to_markdown(raw_json_text: str) -> str:
    """Only successful StructuredOutput results carry a validated review."""
    data = json.loads(raw_json_text)
    if (not isinstance(data, dict) or data.get("type") != "result"
            or data.get("subtype") != "success" or data.get("is_error") is not False):
        raise ValueError("claude 结构化评审未成功完成")
    return _structured_review_markdown(data.get("structured_output"), "claude")


def translate_codex_json_to_markdown(raw_json_text: str) -> str:
    """Parse `codex exec --output-schema -o` JSON output and render §5 Markdown."""
    cleaned = raw_json_text.strip()
    if not cleaned:
        raise ValueError("codex 输出为空")
    return _structured_review_markdown(json.loads(cleaned), "codex")


def _structured_review_markdown(payload: Any, provider: str) -> str:
    if not isinstance(payload, dict):
        raise ValueError(f"{provider} structured_output 不是对象")

    allowed_top_keys = {"verdict", "snapshot", "summary", "findings"}
    extra_top = set(payload.keys()) - allowed_top_keys
    if extra_top:
        raise ValueError(f"{provider} 输出包含 schema 未允许的顶层字段: {sorted(extra_top)}")
    for req_top in ("verdict", "snapshot", "findings"):
        if req_top not in payload:
            raise ValueError(f"{provider} 输出缺少必填顶层字段: {req_top}")
    if "summary" in payload and payload["summary"] is not None and not isinstance(payload["summary"], str):
        raise ValueError(f"{provider} summary 必须为字符串")
    if not isinstance(payload["verdict"], str) or not isinstance(payload["snapshot"], str):
        raise ValueError(f"{provider} verdict 与 snapshot 必须为字符串")

    verdict = payload["verdict"].strip()
    snapshot = payload["snapshot"].strip()
    findings = payload["findings"]
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"{provider} verdict 非法: {verdict!r}")
    if not snapshot:
        raise ValueError(f"{provider} snapshot 缺失")
    if not isinstance(findings, list):
        raise ValueError(f"{provider} findings 不是数组")

    lines = [
        f"## 结论: {verdict}",
        f"## 快照: {snapshot}",
        "",
    ]
    summary = str(payload.get("summary") or "").strip()
    if summary:
        safe_one_line = re.sub(r"\s+", " ", summary).replace("-->", "--&gt;")
        lines.append(f"<!-- {provider}-summary: {safe_one_line} -->")
        lines.append("")

    allowed_item_keys = {"title", "severity", "evidence", "impact", "suggestion"}
    for idx, item in enumerate(findings, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"{provider} finding #{idx} 不是对象")
        extra_item = set(item.keys()) - allowed_item_keys
        if extra_item:
            raise ValueError(f"{provider} finding #{idx} 含额外字段: {sorted(extra_item)}")
        for req_k in allowed_item_keys:
            if req_k not in item or not isinstance(item[req_k], str) or not item[req_k].strip():
                raise ValueError(f"{provider} finding #{idx} 缺少非空必填字段: {req_k}")
        title = item["title"].strip()
        sev = item["severity"].strip().lower()
        evidence = item["evidence"].strip()
        impact = item["impact"].strip()
        suggestion = item["suggestion"].strip()
        if sev not in SEVERITY_ORDER:
            raise ValueError(f"{provider} finding #{idx} 非法 severity: {sev!r}")
        lines.extend([
            f"### [R{idx}] {title}",
            f"- 严重度: {sev}",
            f"- 依据: {evidence}",
            f"- 影响: {impact}",
            f"- 建议: {suggestion}",
            "",
        ])
    return "\n".join(lines).rstrip() + "\n"


FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _extract_field(block: str, label: str) -> str:
    pat = re.compile(rf"^\s*-\s*{label}\s*[:：]\s*(.+?)\s*$", re.MULTILINE)
    m = pat.search(block)
    return m.group(1).strip() if m else ""


def _extract_verdict_note(block: str) -> str:
    """Extract single-line or indented multi-line `- 说明:` value without truncating continuation lines."""
    lines = block.splitlines()
    for idx, line in enumerate(lines):
        m = re.match(r"^\s*-\s*说明\s*[:：]\s*(.*)$", line)
        if not m:
            continue
        collected = [m.group(1).rstrip()]
        for sub in lines[idx + 1 :]:
            if re.match(r"^\s*-\s*(?:裁决|理由类别|说明)\s*[:：]", sub) or re.match(r"^#{1,6}\s+", sub):
                break
            if sub.startswith("  "):
                collected.append(sub[2:].rstrip())
            else:
                collected.append(sub.rstrip())
        while len(collected) > 1 and not collected[-1].strip():
            collected.pop()
        return "\n".join(collected).strip()
    return ""


def _scan_unfenced_body_structure(body_text: str) -> tuple[bool, list[tuple[int, int, str, str]], str]:
    """Scan lines outside fenced code blocks and blockquotes for duplicate headers and `### [Rn]` headings."""
    lines = body_text.splitlines(keepends=True)
    in_fence = False
    fence_char = ""
    fence_len = 0
    offset = 0
    headings: list[tuple[int, int, str, str]] = []
    unfenced_nonquote_lines: list[str] = []

    for raw_line in lines:
        line_start = offset
        offset += len(raw_line)
        stripped_nl = raw_line.rstrip("\r\n")

        if in_fence:
            m_close = re.match(rf"^ {{0,3}}{re.escape(fence_char)}{{{fence_len},}}\s*$", stripped_nl)
            if m_close:
                in_fence = False
            continue

        m_open = FENCE_OPEN_RE.match(stripped_nl)
        if m_open:
            marker = m_open.group(1)
            in_fence = True
            fence_char = marker[0]
            fence_len = len(marker)
            continue

        if stripped_nl.lstrip().startswith(">"):
            continue

        if VERDICT_LINE_RE.match(stripped_nl) or SNAPSHOT_LINE_RE.match(stripped_nl):
            return True, [], ""

        m_item = ITEM_HEADING_RE.match(stripped_nl)
        if m_item:
            headings.append((line_start, offset, m_item.group(1).strip(), m_item.group(2).strip()))
        else:
            unfenced_nonquote_lines.append(stripped_nl)

    return False, headings, "\n".join(unfenced_nonquote_lines).strip()


def parse_review_markdown(
    text: str,
    *,
    expected_snapshot_id: str,
    round_num: int,
    seat_id: str,
    seat_label: str,
) -> dict[str, Any]:
    """Parse a single seat review file with anchored document-head contract headers (§5, §6.3)."""
    cleaned = strip_ansi(text).lstrip("\ufeff").strip()
    if not cleaned:
        return {
            "seat_state": "incomplete",
            "reason": "empty_output",
            "verdict": None,
            "snapshot_id": None,
            "items": [],
            "overflow_items": [],
            "warnings": ["输出为空"],
        }

    all_lines = cleaned.splitlines(keepends=True)
    pos = 0
    line_idx = 0
    while line_idx < len(all_lines) and not all_lines[line_idx].strip():
        pos += len(all_lines[line_idx])
        line_idx += 1

    first_line = all_lines[line_idx].rstrip("\r\n") if line_idx < len(all_lines) else ""
    m_verdict = VERDICT_LINE_RE.match(first_line)
    if not m_verdict:
        return {
            "seat_state": "incomplete",
            "reason": "missing_verdict_header",
            "verdict": None,
            "snapshot_id": None,
            "items": [],
            "overflow_items": [],
            "warnings": ["文档首行必须锚定为 `## 结论:`（禁止前置引言或示例覆盖结论）"],
        }
    verdict = m_verdict.group(1).strip()
    if verdict not in VALID_VERDICTS:
        return {
            "seat_state": "incomplete",
            "reason": f"invalid_verdict:{verdict}",
            "verdict": verdict,
            "snapshot_id": None,
            "items": [],
            "overflow_items": [],
            "warnings": [f"非法结论枚举: {verdict}"],
        }

    pos += len(all_lines[line_idx])
    line_idx += 1
    while line_idx < len(all_lines) and not all_lines[line_idx].strip():
        pos += len(all_lines[line_idx])
        line_idx += 1

    second_line = all_lines[line_idx].rstrip("\r\n") if line_idx < len(all_lines) else ""
    m_snap = SNAPSHOT_LINE_RE.match(second_line)
    if not m_snap:
        return {
            "seat_state": "incomplete",
            "reason": "missing_snapshot_header",
            "verdict": verdict,
            "snapshot_id": None,
            "items": [],
            "overflow_items": [],
            "warnings": ["紧随 `## 结论:` 之后必须锚定 `## 快照:` 行"],
        }
    snap_id = m_snap.group(1).strip()
    if snap_id != expected_snapshot_id:
        return {
            "seat_state": "incomplete",
            "reason": f"snapshot_mismatch:{snap_id}!={expected_snapshot_id}",
            "verdict": verdict,
            "snapshot_id": snap_id,
            "items": [],
            "overflow_items": [],
            "warnings": [f"快照 ID 不匹配: 收到 {snap_id}，期望 {expected_snapshot_id}"],
        }

    pos += len(all_lines[line_idx])
    after_headers = cleaned[pos:]

    summaries = [note.strip() for note in SUMMARY_RE.findall(after_headers) if note.strip()]
    structured_summary = "\n".join(summaries)
    body_text = SUMMARY_RE.sub("", after_headers)
    body_wo_headers = body_text.strip()

    has_dup_header, headings, _ = _scan_unfenced_body_structure(body_text)
    if has_dup_header:
        return {
            "seat_state": "incomplete",
            "reason": "duplicate_contract_header",
            "verdict": verdict,
            "snapshot_id": snap_id,
            "items": [],
            "overflow_items": [],
            "warnings": ["正文非引用区出现重复的 `## 结论:` 或 `## 快照:` 头"],
        }

    raw_items: list[dict[str, Any]] = []
    seat_compact = seat_id.replace("-", "")
    warnings: list[str] = []

    preamble_note = structured_summary
    if headings:
        seen_local_codes: set[str] = set()
        for idx, (_h_start, h_end, local_code, title) in enumerate(headings):
            if local_code in seen_local_codes:
                return {
                    "seat_state": "incomplete",
                    "verdict": verdict,
                    "snapshot_id": snap_id,
                    "items": [],
                    "overflow_items": [],
                    "reason": f"duplicate_local_id:{local_code}",
                    "warnings": [f"同一席位内出现重复本地条目编号 `[{local_code}]`"],
                }
            seen_local_codes.add(local_code)
            end = headings[idx + 1][0] if idx + 1 < len(headings) else len(body_text)
            block = body_text[h_end:end].strip()
            sev = _extract_field(block, "严重度").lower()
            unparsed_flag = False
            if sev not in SEVERITY_ORDER:
                warnings.append(f"条目 [{local_code}] 严重度 `{sev}` 非法，按 major 待人工处理")
                sev = "major"
                unparsed_flag = True
            reopen_m = REOPEN_TAG_RE.search(title)
            stable_id = f"r{round_num:02d}-{seat_compact}-{local_code}"
            raw_items.append({
                "id": stable_id,
                "round": round_num,
                "seat_id": seat_id,
                "seat_label": seat_label,
                "local_id": local_code,
                "title": title,
                "severity": sev,
                "evidence": _extract_field(block, "依据") or block,
                "impact": _extract_field(block, "影响"),
                "suggestion": _extract_field(block, "建议"),
                "reopen_ref": reopen_m.group(1).upper() if reopen_m else None,
                "unparsed": unparsed_flag,
                "raw_block": f"### [{local_code}] {title}\n{block}".strip(),
                "original_order": idx,
            })
    elif body_wo_headers and verdict != "需人工判断":
        # Unparsed non-empty body under `通过` or `请求修改` -> keep verbatim as 1 major item (§5: 宁可吵，不可静默丢)
        stable_id = f"r{round_num:02d}-{seat_compact}-UNPARSED"
        raw_items.append({
            "id": stable_id,
            "round": round_num,
            "seat_id": seat_id,
            "seat_label": seat_label,
            "local_id": "UNPARSED",
            "title": "未按条目结构化输出的评审正文（待人工阅读）",
            "severity": "major",
            "evidence": body_wo_headers,
            "impact": "格式未按 ### [R1] 契约拆分，整段保留防漏",
            "suggestion": "请人工阅读原文并给出裁决",
            "reopen_ref": None,
            "unparsed": True,
            "raw_block": body_wo_headers,
            "original_order": 0,
        })
    elif not body_wo_headers and verdict == "请求修改":
        return {
            "seat_state": "incomplete",
            "reason": "changes_requested_without_items",
            "verdict": verdict,
            "snapshot_id": snap_id,
            "items": [],
            "overflow_items": [],
            "warnings": ["结论为请求修改但未提供任何条目或正文"],
        }

    # Sort BEFORE truncation (§5): blocker > major > minor > nit > out-of-scope
    sorted_items = sorted(raw_items, key=lambda it: (SEVERITY_ORDER[it["severity"]], it["original_order"]))

    kept_items: list[dict[str, Any]] = []
    overflow_items: list[dict[str, Any]] = []
    minor_nit_count = 0

    for it in sorted_items:
        sev = it["severity"]
        if sev in ("blocker", "major"):
            # Never truncate blocker/major (§5)
            kept_items.append(it)
            continue
        if sev == "out-of-scope":
            kept_items.append(it)
            continue
        # minor / nit budget: <= 3 minor+nit AND total non-out-of-scope <= 8
        active_count = sum(1 for k in kept_items if k["severity"] != "out-of-scope")
        if minor_nit_count < MAX_MINOR_NIT_ITEMS and active_count < MAX_TOTAL_ITEMS:
            minor_nit_count += 1
            kept_items.append(it)
        else:
            overflow_items.append(it)

    blocking_count = sum(1 for k in kept_items if k["severity"] in ("blocker", "major"))
    if blocking_count > MAX_TOTAL_ITEMS:
        warnings.append(f"阻塞项数量 ({blocking_count}) 超出单席位 8 条预算，已按规则全量保留未截断")
    if overflow_items:
        warnings.append(f"已按严重度预算截断 {len(overflow_items)} 条 minor/nit，原文保留在 inbox.md 末尾")

    # Determine 4-state seat status (§5 table)
    if verdict == "需人工判断":
        seat_state = "valid-judgment"
    elif verdict == "请求修改" or blocking_count > 0:
        seat_state = "valid-issues"
    else:
        seat_state = "valid-pass"

    if verdict == "需人工判断" and not preamble_note:
        if headings:
            preamble_note = body_text[: headings[0][0]].strip()
        else:
            preamble_note = body_wo_headers

    return {
        "seat_state": seat_state,
        "reason": "ok",
        "verdict": verdict,
        "snapshot_id": snap_id,
        "summary_note": preamble_note,
        "items": kept_items,
        "overflow_items": overflow_items,
        "warnings": warnings,
    }


TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_./:-]{2,}|[\u4e00-\u9fff]{2,}")
STOPWORDS = frozenset({
    "方案", "代码", "问题", "建议", "修改", "需要", "可能", "如果", "没有", "一个", "文件", "行号", "导致", "处理",
    "the", "and", "for", "with", "that", "this", "from", "should", "when", "into",
})


def _significant_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for raw in TOKEN_RE.findall(text.lower()):
        if raw in STOPWORDS:
            continue
        if re.fullmatch(r"[\u4e00-\u9fff]{4,}", raw):
            # Add Chinese 2-character bigrams so reworded phrases sharing core domain nouns match reliably
            for i in range(len(raw) - 1):
                bg = raw[i : i + 2]
                if bg not in STOPWORDS:
                    tokens.add(bg)
        tokens.add(raw)
    return tokens


def parse_deferred_entries(deferred_md: str) -> list[dict[str, str]]:
    """Extract D1, D2... entries from deferred.md."""
    entries: list[dict[str, str]] = []
    pat = re.compile(r"^###\s*\[(D\d+)\]\s*(.+?)\s*$", re.MULTILINE)
    matches = list(pat.finditer(deferred_md))
    for idx, m in enumerate(matches):
        did = m.group(1)
        title = m.group(2)
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(deferred_md)
        body = deferred_md[start:end].strip()
        entries.append({"id": did, "title": title, "body": body})
    return entries


def annotate_suspected_duplicates(items: list[dict[str, Any]], deferred_entries: list[dict[str, str]]) -> None:
    """Flag items that overlap frozen deferred entries without `[reopen:Dk]` (§5)."""
    if not deferred_entries:
        return
    def_tokens = [
        (d["id"], _significant_tokens(d["title"] + " " + d["body"]))
        for d in deferred_entries
    ]
    for it in items:
        if it.get("reopen_ref"):
            it["suspected_duplicate_of"] = None
            continue
        it_toks = _significant_tokens(it["title"] + " " + it.get("evidence", ""))
        best_id = None
        best_overlap = 0
        for did, dtoks in def_tokens:
            overlap = len(it_toks & dtoks)
            if overlap >= 2 and overlap > best_overlap:
                best_overlap = overlap
                best_id = did
        it["suspected_duplicate_of"] = best_id


VERDICT_SECTION_RE = re.compile(r"^###\s+(\S+)\s*$", re.MULTILINE)
DUPLICATE_VERDICT_RE = re.compile(r"^重复\s+([A-Za-z0-9_-]+)\s*$")


def parse_verdict_markdown(verdict_md: str) -> dict[str, dict[str, str]]:
    """Parse round-NN/verdict.md into `{entry_id: {decision, reason_category, note}}`."""
    if not verdict_md.strip():
        return {}
    result: dict[str, dict[str, str]] = {}
    matches = list(VERDICT_SECTION_RE.finditer(verdict_md))
    for idx, m in enumerate(matches):
        entry_id = m.group(1).strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(verdict_md)
        block = verdict_md[start:end]
        decision = _extract_field(block, "裁决")
        category = _extract_field(block, "理由类别")
        note = _extract_verdict_note(block)
        result[entry_id] = {
            "decision": decision,
            "reason_category": category,
            "note": note,
        }
    return result


def compute_code_independent_seats(seats: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return `(indep_pass_full, indep_disagree)`; exclude interactive self-reported `--model` from PR endorsement."""
    indep_pass_full = [
        s for s in seats
        if s.get("origin") != "interactive_join"
        and s.get("independence") == "independent"
        and s.get("model_verified") is not False
        and s.get("parse_state") == "valid-pass"
        and s.get("verdict") == "通过"
        and s.get("delivered") == "full"
    ]
    indep_disagree = [
        s for s in seats
        if s.get("independence") == "independent"
        and s.get("model_verified") is not False
        and s.get("parse_state") in ("valid-issues", "valid-judgment")
    ]
    return indep_pass_full, indep_disagree


def validate_verdicts_and_convergence(
    *,
    board_meta: dict[str, Any],
    round_meta: dict[str, Any],
    inbox_data: dict[str, Any],
    verdicts: dict[str, dict[str, str]],
    deferred_ids: set[str],
    awaiting_release: bool = False,
    frozen_decisions: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Evaluate blocking item verdicts, valid-judgment settlement, quorum, and convergence (§5, §6)."""
    kind = str(round_meta.get("kind") or board_meta["kind"])
    seats: list[dict[str, Any]] = round_meta.get("seats", [])

    # R4: Unsealed rounds or rounds with non-terminal seats must NEVER report clean or settle!
    non_terminal = [s["seat_id"] for s in seats if str(s.get("status", "")) not in TERMINAL_SEAT_STATUSES]
    if not round_meta.get("sealed") or non_terminal:
        return {
            "status": "incomplete",
            "message": f"评审尚未封轮：仍有运行中或未交稿席位 ({', '.join(non_terminal) or 'unsealed'})",
            "quorum_met": False,
            "all_resolved": False,
            "clean": False,
            "converged": False,
            "unresolved_ids": [],
            "errors": ["轮次未封轮，禁止提前判定 clean 或结算"],
        }

    valid_seats = [
        s for s in seats
        if s.get("parse_state") in ("valid-pass", "valid-issues", "valid-judgment")
    ]

    if not valid_seats:
        return {
            "status": "incomplete",
            "message": "评审未完成：本轮没有任何有效席位报告（全员超时、失败或出口拦截）",
            "quorum_met": False,
            "all_resolved": False,
            "clean": False,
            "converged": False,
            "unresolved_ids": [],
            "errors": ["全员 incomplete，禁止判定 clean 或结算"],
        }

    if awaiting_release:
        return {
            "status": "awaiting_release",
            "message": "人工把关模式尚未登记有效放行（需用户在原会话明确确认后执行 release）",
            "quorum_met": False,
            "all_resolved": False,
            "awaiting_release": True,
            "clean": False,
            "converged": False,
            "unresolved_ids": [e["id"] for e in inbox_data.get("blocking_entries", [])],
            "errors": ["当前轮次处于人工把关模式且存在待确认意见，未登记匹配当前报告与分析版本的放行前禁止结算"],
        }

    errors: list[str] = []
    unresolved_ids: list[str] = []
    new_blocking_count = 0

    required_entries: list[dict[str, Any]] = list(inbox_data.get("blocking_entries", []))
    for entry in required_entries:
        eid = entry["id"]
        entry_kind = entry.get("entry_kind", "finding")  # finding | judgment
        v = verdicts.get(eid)
        if not v or not v["decision"] or v["decision"] == "待填写":
            unresolved_ids.append(eid)
            errors.append(f"未裁决条目: {eid} ({entry.get('title', '')})")
            continue

        dec = v["decision"].strip()
        cat = v["reason_category"].strip()
        note = v["note"].strip()

        if entry_kind == "judgment":
            if dec not in ("已裁决", "采纳", "驳回", "升级站主"):
                unresolved_ids.append(eid)
                errors.append(f"{eid}: `需人工判断` 席位裁决必须为 `采纳 | 驳回 | 已裁决 | 升级站主`，当前为 `{dec}`")
            elif not note or note == "待填写":
                unresolved_ids.append(eid)
                errors.append(f"{eid}: 请在 `说明` 中填写裁决依据或提交给站主的问题摘要")
            elif dec == "升级站主":
                # Explicitly escalated to owner -> still unsettled until owner decides!
                unresolved_ids.append(eid)
                errors.append(f"{eid}: 已标记 `升级站主`，待站主拍板后再结算")
            continue

        dup_m = DUPLICATE_VERDICT_RE.match(dec)
        if dup_m:
            ref_id = dup_m.group(1).strip().upper()
            if not re.fullmatch(r"D\d+", ref_id) or ref_id not in deferred_ids:
                unresolved_ids.append(eid)
                errors.append(f"{eid}: `重复` 裁决仅允许引用已存在于 deferred.md 的冻结编号 `D<n>`，当前为 `{dup_m.group(1)}`")
            continue

        # Standard blocker / major finding
        new_blocking_count += 1
        if dec in ("采纳", "驳回"):
            if not note or note == "待填写":
                unresolved_ids.append(eid)
                errors.append(f"{eid}: 裁决为 `{dec}` 时必须填写非空 `说明`")
        elif dec == "不触达":
            if cat not in DEFERRED_REASONS:
                unresolved_ids.append(eid)
                errors.append(
                    f"{eid}: 裁决为 `不触达` 时 `理由类别` 必须三选一 ({' / '.join(DEFERRED_REASONS)})，当前为 `{cat}`"
                )
            elif not note or note == "待填写":
                unresolved_ids.append(eid)
                errors.append(f"{eid}: 裁决为 `不触达` 时必须在 `说明` 中给出具体原因")
        else:
            unresolved_ids.append(eid)
            errors.append(f"{eid}: 未知裁决类型 `{dec}`（允许：采纳 | 驳回 | 不触达 | 重复 D<n>）")

    optional_entries = [
        *inbox_data.get("non_blocking_items", []),
        *inbox_data.get("overflow_items", []),
    ]
    for opt in optional_entries:
        oid = opt["id"]
        v_opt = verdicts.get(oid)
        if not v_opt or not v_opt.get("decision", "").strip():
            continue
        opt_dec = v_opt["decision"].strip()
        opt_note = v_opt.get("note", "").strip()
        if opt_dec not in ("采纳", "驳回"):
            unresolved_ids.append(oid)
            errors.append(f"{oid}: 选填非阻塞/超额项仅允许显式记录 `采纳 | 驳回`，当前为 `{opt_dec}`")
        elif not opt_note or opt_note == "待填写":
            unresolved_ids.append(oid)
            errors.append(f"{oid}: 选填项裁决为 `{opt_dec}` 时必须填写非空 `说明`")

    for fid, fz in (frozen_decisions or {}).items():
        exp_dec = str(fz.get("decision") or "").strip()
        exp_cat = str(fz.get("reason_category") or "").strip()
        actual = verdicts.get(fid) or {}
        act_dec = str(actual.get("decision") or "").strip()
        act_cat = str(actual.get("reason_category") or "").strip()
        if exp_dec == "归档":
            if act_dec:
                if fid not in unresolved_ids:
                    unresolved_ids.append(fid)
                errors.append(f"{fid}: 已确认归档的非阻塞建议禁止在 verdict.md 中擅自改为 `{act_dec}`")
            continue
        if act_dec != exp_dec:
            if fid not in unresolved_ids:
                unresolved_ids.append(fid)
            errors.append(f"{fid}: verdict.md 裁决 (`{act_dec or '空'}`) 与已确认冻结的选择 (`{exp_dec}`) 不一致")
        elif exp_dec == "不触达" and exp_cat and exp_cat != "无" and act_cat != exp_cat:
            if fid not in unresolved_ids:
                unresolved_ids.append(fid)
            errors.append(f"{fid}: verdict.md 理由类别 (`{act_cat}`) 与已确认冻结的选择 (`{exp_cat}`) 不一致")

    all_resolved = len(unresolved_ids) == 0 and len(errors) == 0

    # Quorum check (§6.5 & §2.2 delivered scope; exclude self-reported interactive seats from code independent quorum)
    if kind == "plan":
        quorum_met = len(valid_seats) >= 1
    else:
        indep_full_pass, _ = compute_code_independent_seats(valid_seats)
        quorum_met = len(indep_full_pass) >= 1

    has_unsettled_judgment = any(
        e.get("entry_kind") == "judgment" and e["id"] in unresolved_ids
        for e in required_entries
    )
    clean = all_resolved and new_blocking_count == 0 and quorum_met and (not has_unsettled_judgment)

    # R7: Read round-pinned prior_clean_streak so repeated check/close on the same round never double-increments!
    prior_clean_streak = int(round_meta.get("prior_clean_streak", board_meta.get("clean_streak", 0)))
    effective_streak = (prior_clean_streak + 1) if clean else 0
    require_clean = int(board_meta.get("require_clean", 1))
    max_rounds = int(board_meta.get("max_rounds", 4))
    current_round = int(round_meta["round"])

    converged = clean and effective_streak >= require_clean
    reached_max_rounds = (not converged) and current_round >= max_rounds

    if not all_resolved:
        status = "needs_verdict"
        msg = f"存在 {len(unresolved_ids)} 条未完成裁决或需人工拍板项"
    elif converged:
        status = "converged"
        msg = f"可收敛（连续 clean {effective_streak}/{require_clean} 轮）"
    elif reached_max_rounds:
        status = "max_rounds_reached"
        msg = f"已达轮次上限 ({current_round}/{max_rounds})，停止自动派发，需人工决断"
    elif clean:
        status = "clean_continue"
        msg = f"本轮 clean ({effective_streak}/{require_clean})，还需继续验证轮次"
    elif not quorum_met and kind == "code" and new_blocking_count == 0:
        status = "missing_independent_quorum"
        msg = "本轮虽无新增阻塞项，但缺少满足全量 diff 范围的跨厂商独立席位（independent）『通过』结论，不可判定独立 CR 通过"
    else:
        status = "resolved_need_next_round"
        msg = f"本轮 {new_blocking_count} 条阻塞项已全部裁决；请按裁决更新标的并开启下一轮复审"

    return {
        "status": status,
        "message": msg,
        "quorum_met": quorum_met,
        "all_resolved": all_resolved,
        "new_blocking_count": new_blocking_count,
        "clean": clean,
        "effective_clean_streak": effective_streak,
        "converged": converged,
        "reached_max_rounds": reached_max_rounds,
        "unresolved_ids": unresolved_ids,
        "errors": errors,
    }
