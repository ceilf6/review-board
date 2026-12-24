"""Markdown and ledger renderers (`request.md`, `inbox.md`, `verdict.md`, ledgers, `cr-summary.md`)."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from .locks import atomic_write_text, utc_now_iso
from .parser import (
    DEFERRED_REASONS,
    DUPLICATE_VERDICT_RE,
    compute_code_independent_seats,
    parse_deferred_entries,
)


def build_request_markdown(
    *,
    board_meta: dict[str, Any],
    round_num: int,
    snapshot: dict[str, Any],
    deferred_md: str,
    history_md: str,
    prior_late_notes: list[tuple[str, str]],
    extra_probe_instruction: str = "",
) -> str:
    """Assemble `round-NN/input/request.md` (§2, §5, §6)."""
    kind = board_meta["kind"]
    snapshot_id = snapshot["snapshot_id"]
    wt = snapshot["snapshot_worktree"]
    out_of_scope = board_meta.get("out_of_scope") or []

    lines: list[str] = [
        f"# Review Board 评审请求 — {board_meta['alias']} (Round {round_num:02d})",
        "",
        "## 元数据（机器校验字段，请勿改动）",
        f"- board_id: {board_meta['board_id']}",
        f"- round: {round_num:02d}",
        f"- kind: {kind}",
        f"- snapshot_type: {snapshot['snapshot_type']}",
        f"- snapshot_id: {snapshot_id}",
        f"- snapshot_sha256: {snapshot['snapshot_sha256']}",
    ]
    if snapshot.get("base_sha"):
        lines.append(f"- base_sha: {snapshot['base_sha']}")
    if snapshot.get("head_sha"):
        lines.append(f"- head_sha: {snapshot['head_sha']}")
    if snapshot.get("reviewed_head_sha"):
        lines.append(f"- reviewed_head_sha: {snapshot['reviewed_head_sha']}")

    lines.extend([
        "",
        "## 源码核对路径与角色要求",
        f"- 只读源码快照目录: `{wt}`",
        "- **直接输出铁律**：当前请求为一次性快照评审，请直接按下方输出契约输出完整评审结果；**严禁加载 `review-board` 技能，严禁执行 `review-board` 任何子命令（如 `open`/`dispatch`/`join`/`submit`）**。核对源码时请围绕具体章节或变更涉及的文件定向抽样，切勿盲目遍历全仓以免超时。",
    ])
    if board_meta.get("with_context"):
        lines.append("- 本轮在原会话中续评。历史只作背景，暂停先前任务，不复述私有对话。仅核对本轮只读快照，按 Markdown 契约直接回复。")
    if kind == "plan":
        lines.append(
            "- **核对铁律（plan 模式）**：方案中凡是对现有代码结构、变量用途、调用链或行为现状的断言，请在上述只读源码快照目录中抽样核对真实源码后再下判断，切勿盲信方案自述。"
        )
        lines.append("- 落点要求：每条意见请指明方案章节（如 `§3.2`）及核对过的源码 `文件:行`。")
        if round_num >= 2:
            lines.append(
                "- **全量复审铁律（第 2 轮及以后）**：本轮交付的是最新**完整方案全文快照**（而非仅上一轮修改片段）。请对整份方案通盘独立审查（含各章节交互一致性与修复引入的连锁影响），切勿只盯住历轮裁决摘要提到的局部段落；已冻结的 `deferred.md` 条目与无新证据的已驳回观点仍按防纠缠规则禁止重提。"
            )
    else:
        lines.append(
            "- **核对铁律（code 模式）**：请结合下方 diff 与上述只读源码快照目录检查调用方、边界路径与已有测试，给出精确 `文件:行` 或测试名作为依据。"
        )
        if round_num >= 2:
            lines.append(
                "- **全量复审铁律（第 2 轮及以后）**：本轮交付的是从锁定基准提交到当前目标状态的**最新完整全量 diff**（而非仅上一轮增量改动）。请对下方完整变更集与只读源码通盘审查（包括本轮修复是否引入新回归、跨文件交互风险或前序轮次遗漏的真实缺陷），切勿只看上一轮修复行；已冻结的 `deferred.md` 条目与无新证据的已驳回观点仍按防纠缠规则禁止重提。"
            )

    lines.extend([
        "",
        "## 边界声明与防纠缠规则（必读）",
    ])
    if out_of_scope:
        lines.append("以下范围已由作者事前声明为**不在本轮范围内（out-of-scope）**；若你的意见落在此范围内，必须将其严重度标为 `out-of-scope`：")
        for item in out_of_scope:
            lines.append(f"- {item}")
    else:
        lines.append("- 本轮未额外声明特殊排除边界，但仍须严格遵守下方严重度定义与预算上限。")

    lines.extend([
        "",
        "### 严重度定义（写死标准，不留自由解释空间）",
        "- `blocker`：按方案/代码实施会得到错误结果；方案内部自相矛盾；验收手段无法判定成败；造成安全漏洞或数据损坏。",
        "- `major`：会导致返工，或漏掉一个必须同步修改的位置/契约/关键测试。",
        "- `minor`：逻辑正确但次优。",
        "- `nit`：命名、措辞、风格、文档详尽度 —— **默认不要提**。",
        "- `out-of-scope`：落在声明的边界之外。",
        "",
        "### 单席位条数预算",
        "- 单轮最多输出 **8 条**意见，其中 `minor + nit` 合计 **≤ 3 条**。请优先报告真正的 `blocker` 与 `major`。",
    ])

    if deferred_md.strip():
        lines.extend([
            "",
            "## 已冻结的「不触达」条目（禁止无新证据重提）",
            "以下条目已在前序轮次经留痕裁决冻结。**除非你在本轮快照中发现了全新的可复现证据，否则严禁重提**；若确有新证据必须重开，标题中必须显式写出 `[reopen:Dk]`（例如 `### [R1] [reopen:D1] ...`）：",
            "",
            deferred_md.strip(),
        ])

    if history_md.strip():
        lines.extend([
            "",
            "## 历轮裁决摘要（仅用于核对已采纳项与避免无新证据重复已驳回观点；本轮仍须通盘审查下方完整快照）",
            "",
            history_md.strip(),
        ])

    if prior_late_notes:
        lines.extend([
            "",
            "## 上一轮迟到意见（本轮并入参考）",
        ])
        for seat_tag, content in prior_late_notes:
            lines.extend([f"### 来自 `{seat_tag}`", "", content.strip(), ""])

    lines.extend([
        "",
        "## 输出契约（机器解析，必须严格遵守）",
        *([] if board_meta.get("with_context") else [
            "若当前 CLI 已启用 JSON Schema 结构化输出（如 `codex` / `claude` / `agy`），请忽略下方 Markdown 模板，直接按 JSON Schema 填报：`snapshot` 原样回填本轮 `snapshot_id`，所有评审意见写入 `findings`（无意见填空数组 `[]`），`summary` 填空字符串或简短核对说明（切勿将缺陷或修改要求写入 `summary`）。",
        ]),
        "纯文本席位的最终输出必须严格以如下两行开头（快照行必须原样回填本轮 `snapshot_id`），随后列出 `0..8` 条结构化意见（若结论为 `通过` 且无问题，只输出结论和快照两行，省略核对过程）：",
        "",
        "```markdown",
        "## 结论: 通过 | 请求修改 | 需人工判断",
        f"## 快照: {snapshot_id}",
        "",
        "### [R1] 一句话标题",
        "- 严重度: blocker | major | minor | nit | out-of-scope",
        "- 依据: 文件:行 / 可复现命令 / 方案原文引用",
        "- 影响: 不改会发生什么",
        "- 建议: 怎么改",
        "```",
    ])

    if extra_probe_instruction.strip():
        lines.extend(["", "## 附加核验指令", extra_probe_instruction.strip()])

    lines.extend([
        "",
        "---",
        "",
        "## 本轮评审标的快照",
        "",
        snapshot["inline_body"],
        "",
    ])
    return "\n".join(lines)


def render_inbox_markdown(
    *,
    board_meta: dict[str, Any],
    round_meta: dict[str, Any],
    blocking_entries: list[dict[str, Any]],
    non_blocking_items: list[dict[str, Any]],
    overflow_items: list[dict[str, Any]],
) -> str:
    round_num = int(round_meta["round"])
    lines: list[str] = [
        f"# Inbox — {board_meta['alias']} (Round {round_num:02d})",
        "",
        f"- board_id: `{board_meta['board_id']}`",
        f"- snapshot_id: `{round_meta['snapshot_id']}`",
        "",
        *(["原会话续评，独立性仅指跨厂商。", ""] if round_meta.get("with_context") else []),
        "## 席位状态总览",
        "",
        "| 席位 | 显示名 | 模型 | 厂商 | 独立性 | 交付范围 | 解析状态 | 原始结论 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for s in round_meta.get("seats", []):
        lines.append(
            f"| `{s['seat_id']}` | {s.get('display_name', s['seat_id'])} | `{s.get('model') or 'unpinned'}` | "
            f"`{s.get('vendor', 'unknown')}` | `{s.get('independence', 'peer')}` | `{s.get('delivered', 'full')}` | "
            f"`{s.get('parse_state', s.get('status', 'pending'))}` | {s.get('verdict') or '-'} |"
        )

    lines.extend(["", "## 必裁阻塞项与人工判断项（进入 verdict.md）", ""])
    if not blocking_entries:
        lines.append("_本轮无新增阻塞项或需人工判断项。_")
    else:
        for entry in blocking_entries:
            dup_hint = f" ⚠️ 疑似重复 `{entry['suspected_duplicate_of']}`" if entry.get("suspected_duplicate_of") else ""
            reopen_hint = f" 🔄 申请重开 `{entry['reopen_ref']}`" if entry.get("reopen_ref") else ""
            lines.extend([
                f"### `{entry['id']}` [{entry['severity']}] {entry['title']}{dup_hint}{reopen_hint}",
                f"- 来源席位: `{entry['seat_id']}` ({entry.get('seat_label', '')})",
                f"- 依据: {entry.get('evidence', '')}",
                f"- 影响: {entry.get('impact', '')}",
                f"- 建议: {entry.get('suggestion', '')}",
                "",
            ])

    lines.extend(["", "## 非阻塞建议（自动归入 backlog.md，不阻塞收敛）", ""])
    if not non_blocking_items:
        lines.append("_无_")
    else:
        for it in non_blocking_items:
            lines.extend([
                f"### `{it['id']}` [{it['severity']}] {it['title']}",
                f"- 依据: {it.get('evidence', '')}",
                f"- 建议: {it.get('suggestion', '')}",
                "",
            ])

    if overflow_items:
        lines.extend(["", "## 超额未计入（存档备查）", ""])
        for it in overflow_items:
            lines.extend([
                f"### `{it['id']}` [{it['severity']}] {it['title']}",
                it.get("raw_block", ""),
                "",
            ])

    return "\n".join(lines).rstrip() + "\n"


def _append_verdict_entry_lines(
    lines: list[str],
    entry: dict[str, Any],
    prev: dict[str, str],
    user_hint: str = "",
) -> None:
    eid = entry["id"]
    decision = prev.get("decision") or "待填写"
    reason_cat = prev.get("reason_category") or "无"
    note = prev.get("note") or "待填写"
    lines.extend([
        f"### {eid}",
        f"> [{entry['severity']}] {entry['title']}",
    ])
    if entry.get("suspected_duplicate_of"):
        lines.append(
            f"> 提示：疑似与冻结项 `{entry['suspected_duplicate_of']}` 重复；若确认无新证据可填 `重复 {entry['suspected_duplicate_of']}`。"
        )
    if user_hint:
        compact_hint = " / ".join(ln.strip() for ln in user_hint.splitlines() if ln.strip())
        if compact_hint:
            lines.append(f"> 用户备注：{compact_hint}")
    lines.extend([
        f"- 裁决: {decision}",
        f"- 理由类别: {reason_cat}",
    ])
    if "\n" in note:
        note_lines = note.splitlines()
        lines.append(f"- 说明: {note_lines[0]}")
        for cont in note_lines[1:]:
            lines.append(f"  {cont}" if cont else "")
    else:
        lines.append(f"- 说明: {note}")
    lines.append("")


def render_verdict_markdown(
    *,
    board_meta: dict[str, Any],
    round_num: int,
    blocking_entries: list[dict[str, Any]],
    existing_verdicts: dict[str, dict[str, str]],
    optional_items: list[dict[str, Any]] | None = None,
    note_hints: dict[str, str] | None = None,
) -> str:
    """Render `verdict.md` preserving blocking and explicit optional (`采纳`/`驳回`) decisions by item ID."""
    hints = note_hints or {}
    lines: list[str] = [
        f"# 裁决单 — {board_meta['alias']} (Round {round_num:02d})",
        "",
        "> 填写说明：",
        "> - 普通阻塞项 `裁决` 可填：`采纳` | `驳回` | `不触达` | `重复 D<n>`",
        f"> - 若填 `不触达`，`理由类别` 必须三选一：`{'` | `'.join(DEFERRED_REASONS)}`",
        "> - `需人工判断` 项 `裁决` 可填：`已裁决` | `采纳` | `驳回` | `升级站主`",
        "> - 选填非阻塞/超额项仅在明确指定 `采纳` | `驳回` 时记录（不计入阻塞项；未指定项默认归档）",
        "",
    ]

    explicit_optional: list[dict[str, Any]] = []
    for opt in optional_items or []:
        prev_opt = existing_verdicts.get(opt["id"]) or {}
        if (prev_opt.get("decision") or "").strip() in ("采纳", "驳回"):
            explicit_optional.append(opt)

    if not blocking_entries and not explicit_optional:
        lines.append("_本轮无待裁决阻塞项。_")
        return "\n".join(lines) + "\n"

    if not blocking_entries:
        lines.extend(["_本轮无待裁决阻塞项。_", ""])
    else:
        for entry in blocking_entries:
            eid = entry["id"]
            _append_verdict_entry_lines(lines, entry, existing_verdicts.get(eid) or {}, hints.get(eid, ""))

    if explicit_optional:
        lines.extend(["## 选填非阻塞与超额项裁决（不计入阻塞项）", ""])
        for opt in explicit_optional:
            oid = opt["id"]
            _append_verdict_entry_lines(lines, opt, existing_verdicts.get(oid) or {}, hints.get(oid, ""))

    return "\n".join(lines).rstrip() + "\n"


def ledger_marker(board_id: str, round_num: int) -> str:
    return f"<!-- review-board:ledger board_id={board_id} round={round_num:02d} -->"


def append_ledgers_idempotent(
    *,
    board_dir: Path,
    board_meta: dict[str, Any],
    round_meta: dict[str, Any],
    inbox_data: dict[str, Any],
    verdicts: dict[str, dict[str, str]],
    is_clean: bool = False,
    crash_after_first_ledger: bool = False,
) -> dict[str, bool]:
    """Idempotently settle deferred.md, backlog.md, and history.md by board_id+round marker (§4)."""
    board_id = board_meta["board_id"]
    round_num = int(round_meta["round"])
    marker = ledger_marker(board_id, round_num)
    written = {"history": False, "deferred": False, "backlog": False}

    history_path = board_dir / "history.md"
    deferred_path = board_dir / "deferred.md"
    backlog_path = board_dir / "backlog.md"

    optional_candidates = [
        *inbox_data.get("non_blocking_items", []),
        *inbox_data.get("overflow_items", []),
    ]
    explicit_optional_entries = [
        it
        for it in optional_candidates
        if (verdicts.get(it["id"], {}).get("decision") or "").strip() in ("采纳", "驳回")
    ]
    explicit_optional_ids = {it["id"] for it in explicit_optional_entries}

    # 1. history.md
    existing_history = history_path.read_text(encoding="utf-8") if history_path.is_file() else "# 历轮裁决流水\n\n"
    if marker not in existing_history:
        h_lines = [
            existing_history.rstrip(),
            "",
            marker,
            f"## Round {round_num:02d} (`{round_meta['snapshot_id']}`, {utc_now_iso()})",
            "",
        ]
        blocking_entries = inbox_data.get("blocking_entries", [])
        if not blocking_entries:
            if is_clean:
                h_lines.append("- 本轮无新增阻塞项（clean）。")
            else:
                h_lines.append("- 本轮无新增阻塞项（未达法定独立票数或待继续验证，非 clean）。")
        else:
            for entry in blocking_entries:
                eid = entry["id"]
                v = verdicts.get(eid, {})
                note_compact = " / ".join(ln.strip() for ln in v.get("note", "").splitlines() if ln.strip())
                h_lines.append(
                    f"- `{eid}` [{entry['severity']}] {entry['title']} → **{v.get('decision', '')}**"
                    + (f"（{v.get('reason_category')}）" if v.get("decision") == "不触达" else "")
                    + f"：{note_compact}"
                )
        for opt_entry in explicit_optional_entries:
            oid = opt_entry["id"]
            v_opt = verdicts.get(oid, {})
            note_compact = " / ".join(ln.strip() for ln in v_opt.get("note", "").splitlines() if ln.strip())
            h_lines.append(
                f"- `{oid}` [{opt_entry['severity']}] {opt_entry['title']} → **{v_opt.get('decision', '')}**（选填）：{note_compact}"
            )
        atomic_write_text(history_path, "\n".join(h_lines).rstrip() + "\n")
        written["history"] = True

    if crash_after_first_ledger:
        raise RuntimeError("Simulated crash after writing first ledger (test hook)")

    # 2. deferred.md (assign D1, D2... sequentially without duplicating round)
    existing_deferred = deferred_path.read_text(encoding="utf-8") if deferred_path.is_file() else "# 冻结的「不触达」条目\n\n"
    if marker not in existing_deferred:
        existing_d = parse_deferred_entries(existing_deferred)
        next_d_num = len(existing_d) + 1
        new_d_blocks: list[str] = []
        for entry in inbox_data.get("blocking_entries", []):
            eid = entry["id"]
            v = verdicts.get(eid, {})
            if v.get("decision") == "不触达":
                did = f"D{next_d_num}"
                next_d_num += 1
                note_compact = " / ".join(ln.strip() for ln in v.get("note", "").splitlines() if ln.strip())
                new_d_blocks.extend([
                    f"### [{did}] {entry['title']} (源自 `{eid}`)",
                    f"- 理由类别: {v.get('reason_category', '')}",
                    f"- 说明: {note_compact}",
                    f"- 原依据: {entry.get('evidence', '')}",
                    "",
                ])
        d_lines = [existing_deferred.rstrip(), "", marker]
        if new_d_blocks:
            d_lines.extend(new_d_blocks)
        else:
            d_lines.append(f"_Round {round_num:02d} 无新增不触达冻结项。_")
        atomic_write_text(deferred_path, "\n".join(d_lines).rstrip() + "\n")
        written["deferred"] = True

    # 3. backlog.md (minor / nit / out-of-scope excluding explicitly resolved optional items)
    existing_backlog = backlog_path.read_text(encoding="utf-8") if backlog_path.is_file() else "# Backlog（minor / nit / out-of-scope 沉淀池）\n\n"
    if marker not in existing_backlog:
        b_lines = [existing_backlog.rstrip(), "", marker, f"## Round {round_num:02d}"]
        non_blocking = [
            it for it in inbox_data.get("non_blocking_items", []) if it["id"] not in explicit_optional_ids
        ]
        if not non_blocking:
            b_lines.append("- 无")
        else:
            for it in non_blocking:
                b_lines.append(f"- `{it['id']}` [{it['severity']}] {it['title']} — {it.get('suggestion') or it.get('evidence', '')}")
        atomic_write_text(backlog_path, "\n".join(b_lines).rstrip() + "\n")
        written["backlog"] = True

    return written


def render_cr_summary_markdown(
    *,
    board_meta: dict[str, Any],
    round_meta: dict[str, Any],
    inbox_data: dict[str, Any],
    verdicts: dict[str, dict[str, str]],
    check_result: dict[str, Any],
    deferred_md: str,
    current_head_sha: str,
) -> str:
    """Generate `cr-summary.md` enforcing SHA match, snapshot scope, and cross-vendor gates (§2.1, §2.2, §6.4, §8.3)."""
    snapshot_type = round_meta.get("snapshot_type", "commits")
    reviewed_sha = round_meta.get("reviewed_head_sha")
    seats = round_meta.get("seats", [])

    indep_pass_full, indep_disagree = compute_code_independent_seats(seats)

    sha_matches = bool(reviewed_sha) and (reviewed_sha == current_head_sha)
    is_commits_snapshot = snapshot_type == "commits"

    can_endorse_pr = (
        is_commits_snapshot
        and sha_matches
        and bool(check_result.get("converged"))
        and len(indep_pass_full) >= 1
        and len(indep_disagree) == 0
    )

    base_sha_for_cr = round_meta.get("effective_base_sha") or round_meta.get("base_sha")
    lines: list[str] = [
        f"## 独立代码评审摘要（Review Board `{board_meta['board_id']}` / Round {int(round_meta['round']):02d}）",
        "",
        f"- 评审快照类型: `{snapshot_type}`",
    ]
    if base_sha_for_cr:
        lines.append(f"- base_sha: `{base_sha_for_cr}`")
    lines.extend([
        f"- reviewed_head_sha: `{reviewed_sha or 'local-worktree-only'}`",
        f"- 当前仓库 HEAD: `{current_head_sha}`",
        *(["- 评审方式为原会话续评，独立性仅指跨厂商。"] if round_meta.get("with_context") else []),
        f"- 作者模型/厂商: `{board_meta.get('author_model') or 'unknown'}` (`{board_meta.get('author_vendor', 'unknown')}`)",
    ])

    if can_endorse_pr:
        lines.append("- **总体结论: 独立 CR 通过**")
    elif not is_commits_snapshot:
        if check_result.get("converged"):
            lines.append("- **总体结论: 本地工作区评审完成（worktree 快照仅对本地未提交内容背书，不为任何 PR 提交背书）**")
        else:
            lines.append(
                f"- **总体结论: 本地工作区本轮未收敛，需下一轮复审**（{check_result.get('message', '待继续复审')}；且 worktree 快照不为 PR 提交背书）"
            )
    elif not sha_matches:
        lines.append(
            f"- **总体结论: 新提交尚待复审**（评审绑定于 `{reviewed_sha}`，当前仓库 HEAD 已变为 `{current_head_sha}`，旧结论不给新提交背书）"
        )
    elif not indep_pass_full:
        lines.append("- **总体结论: 未满足跨厂商独立 CR 门禁**（缺少全量 diff 范围下异构厂商 `independent` 席位的『通过』结论）")
    elif indep_disagree:
        lines.append("- **总体结论: 独立评审存在分歧或修改要求**（需在新提交上复审确认）")
    else:
        lines.append(f"- **总体结论: {check_result.get('message', '待继续复审')}**")

    lines.extend([
        "",
        "### 席位明细（保留原始结论）",
        "",
        "| 席位 | 模型 | 厂商 | 角色 | 交付范围 | 状态 | 原始结论 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ])
    for s in seats:
        vendor_cell = f"`{s.get('vendor', 'unknown')}`"
        if s.get("origin") == "interactive_join":
            vendor_cell += " (自报)"
        lines.append(
            f"| `{s['seat_id']}` ({s.get('display_name', '')}) | `{s.get('model') or 'unpinned'}` | "
            f"{vendor_cell} | `{s.get('independence', 'peer')}` | "
            f"`{s.get('delivered', 'full')}` | `{s.get('parse_state', s.get('status'))}` | {s.get('verdict') or '-'} |"
        )

    if indep_pass_full and indep_disagree:
        lines.extend([
            "",
            "### 席位分歧说明",
            f"- 通过席位: {', '.join(s['seat_id'] for s in indep_pass_full)}",
            f"- 要求修改/待判断席位: {', '.join(s['seat_id'] for s in indep_disagree)}",
        ])

    blocking_entries = inbox_data.get("blocking_entries", [])
    if blocking_entries:
        lines.extend(["", "### 本轮意见与处置记录", ""])
        for entry in blocking_entries:
            eid = entry["id"]
            v = verdicts.get(eid, {})
            dup_m = DUPLICATE_VERDICT_RE.match(v.get("decision", ""))
            tag = v.get("decision") or "未裁决"
            if dup_m:
                tag = f"重复 ({dup_m.group(1)})"
            lines.append(f"- `{eid}` [{entry['severity']}] {entry['title']} — **{tag}**：{v.get('note', '')}")

    deferred_entries = parse_deferred_entries(deferred_md)
    lines.extend(["", "### 已知未处理", ""])
    if not deferred_entries:
        lines.append("- 无")
    else:
        for d in deferred_entries:
            body_one_line = re.sub(r"\s+", " ", d["body"]).strip()
            lines.append(f"- **[{d['id']}] {d['title']}** — {body_one_line}")

    return "\n".join(lines).rstrip() + "\n"
