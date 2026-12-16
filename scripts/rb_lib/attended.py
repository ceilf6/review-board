"""Attended (human-gated) review state machine, analysis/draft persistence, and release gate."""

from __future__ import annotations

from pathlib import Path, PurePosixPath
import re
import secrets
from typing import Any

from .locks import atomic_write_json, read_json, utc_now_iso
from .parser import DEFERRED_REASONS, DUPLICATE_VERDICT_RE, parse_deferred_entries
from .wakeup import is_closed, privacy_blocked

DECISION_MODES = ("auto", "attended")
MAX_SNIPPET_LINES = 120
MAX_NOTE_CHARS = 4000
BLOCKING_FINDING_CHOICES = ("采纳", "驳回", "不触达")
JUDGMENT_CHOICES = ("已裁决", "采纳", "驳回", "升级站主")
OPTIONAL_ITEM_CHOICES = ("采纳", "驳回", "归档")


def normalize_decision_mode(
    raw: str | None,
    *,
    attended_flag: bool = False,
    fallback: str = "auto",
) -> str:
    cleaned = (raw or "").strip().lower()
    if cleaned == "human":
        cleaned = "attended"
    if attended_flag and cleaned == "auto":
        raise ValueError("参数冲突: --attended 不能与 --decision-mode auto 同时指定")
    if attended_flag:
        return "attended"
    if cleaned:
        if cleaned not in DECISION_MODES:
            raise ValueError(f"无效的 decision_mode: {raw!r}（仅支持 auto | attended）")
        return cleaned
    norm_fb = fallback.strip().lower()
    return "attended" if norm_fb in ("attended", "human") else "auto"


def active_consumed_session(round_meta: dict[str, Any]) -> str:
    cur_gen = int(round_meta.get("seal_generation") or 1)
    consumed = round_meta.get("consumed_by") or {}
    if consumed.get("source") == "session" and int(consumed.get("seal_generation") or 1) == cur_gen:
        return str(consumed.get("session") or "").strip()
    return ""


def registered_native_session(board_meta: dict[str, Any], round_meta: dict[str, Any]) -> str:
    owner_sess = str(board_meta.get("author_session") or "").strip()
    consumed_sess = active_consumed_session(round_meta)
    if owner_sess and consumed_sess and owner_sess != consumed_sess:
        raise PermissionError("讨论区登记会话与本轮消费会话冲突，拒绝执行操作")
    return owner_sess or consumed_sess


def ensure_round_gate_token(board_meta: dict[str, Any], round_meta: dict[str, Any]) -> str | None:
    """Allocate a per-round gate token when entering attended mode without a native host session ID."""
    if round_meta.get("decision_mode") != "attended":
        return None
    if str(board_meta.get("author_session") or "").strip() or active_consumed_session(round_meta):
        return None
    existing = str(round_meta.get("author_gate_token") or "").strip()
    if existing:
        return existing
    round_num = int(round_meta["round"])
    token = f"gate-r{round_num:02d}-{secrets.token_hex(12)}"
    round_meta["author_gate_token"] = token
    return token


def verify_author_gate_access(
    board_meta: dict[str, Any],
    round_meta: dict[str, Any],
    *,
    caller_cli: str,
    caller_session: str,
    gate_token: str | None,
    require_gate_token: bool = True,
) -> None:
    """Enforce session ownership or per-round gate token before mutating attended state or releasing."""
    owner_sess = str(board_meta.get("author_session") or "").strip()
    expected_tok = str(round_meta.get("author_gate_token") or "").strip()
    clean_caller_sess = caller_session.strip()

    # When a round holds a gate token without a board-level native session, token auth takes strict precedence
    # over any later `consumed_by` entry so an external `collect` can never hijack release/mode privileges.
    if not owner_sess and expected_tok:
        if clean_caller_sess:
            raise PermissionError("当前讨论区未登记原生会话编号，拒绝携带其他非空会话编号操作")
        provided = (gate_token or "").strip()
        if not provided or not secrets.compare_digest(provided, expected_tok):
            raise PermissionError("缺少或不匹配的本轮作者标识 (--gate-token)")
        return

    expected_sess = registered_native_session(board_meta, round_meta)
    if expected_sess:
        if not clean_caller_sess:
            raise PermissionError("当前讨论区已登记作者会话，必须携带一致的非空会话编号（无会话只读环境无权执行此操作）")
        if clean_caller_sess != expected_sess:
            raise PermissionError("当前调用不属于已登记的作者会话，拒绝争抢操作")
        return

    if clean_caller_sess:
        raise PermissionError("当前讨论区未登记原生会话编号，拒绝携带其他非空会话编号操作")

    if require_gate_token:
        raise PermissionError("当前轮次缺少有效的本轮作者标识，无法核验放行权限")

    board_cli = str(board_meta.get("author_cli") or "").strip().lower()
    if board_cli and caller_cli.strip().lower() and caller_cli.strip().lower() != board_cli:
        raise PermissionError(f"当前调用 CLI ({caller_cli}) 与讨论区作者 CLI ({board_cli}) 不一致")


def round_has_any_items(inbox_data: dict[str, Any]) -> bool:
    return bool(
        inbox_data.get("blocking_entries")
        or inbox_data.get("non_blocking_items")
        or inbox_data.get("overflow_items")
    )


def round_requires_human_release(round_meta: dict[str, Any], inbox_data: dict[str, Any]) -> bool:
    return round_meta.get("decision_mode") == "attended" and round_has_any_items(inbox_data)


def load_round_analysis(
    round_dir: Path,
    round_meta: dict[str, Any],
    report_digest: str,
) -> dict[str, Any] | None:
    """Return active round analysis only when its scope matches current seal_generation and report_digest."""
    apath = round_dir / "analysis.json"
    if not apath.is_file():
        return None
    data = read_json(apath)
    scope = data.get("scope") or {}
    cur_gen = int(round_meta.get("seal_generation") or 1)
    if (
        int(scope.get("round") or 0) != int(round_meta["round"])
        or int(scope.get("seal_generation") or 0) != cur_gen
        or str(scope.get("report_digest") or "") != report_digest
    ):
        return None
    return data


def current_analysis_version(round_dir: Path, round_meta: dict[str, Any], report_digest: str) -> int:
    active = load_round_analysis(round_dir, round_meta, report_digest)
    return int(active.get("version") or 0) if active else 0


def build_round_scope(
    board_id: str,
    round_meta: dict[str, Any],
    report_digest: str,
    analysis_version: int,
) -> dict[str, Any]:
    return {
        "board_id": board_id,
        "round": int(round_meta["round"]),
        "seal_generation": int(round_meta.get("seal_generation") or 1),
        "report_digest": report_digest,
        "analysis_version": int(analysis_version),
    }


def has_valid_round_release(
    round_meta: dict[str, Any],
    inbox_data: dict[str, Any],
    analysis_version: int,
) -> bool:
    rel = round_meta.get("release")
    if not isinstance(rel, dict):
        return False
    return (
        int(rel.get("round") or 0) == int(round_meta["round"])
        and int(rel.get("seal_generation") or 0) == int(round_meta.get("seal_generation") or 1)
        and str(rel.get("report_digest") or "") == str(inbox_data.get("report_digest") or "")
        and int(rel.get("analysis_version") or 0) == int(analysis_version)
    )


def all_round_items_map(inbox_data: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    ordered: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for entry in inbox_data.get("blocking_entries", []):
        item = {**entry, "bucket": "blocking", "entry_kind": entry.get("entry_kind", "finding")}
        ordered.append(item)
        by_id[item["id"]] = item
    for entry in inbox_data.get("non_blocking_items", []):
        item = {**entry, "bucket": "non_blocking", "entry_kind": "optional"}
        ordered.append(item)
        by_id[item["id"]] = item
    for entry in inbox_data.get("overflow_items", []):
        item = {**entry, "bucket": "overflow", "entry_kind": "optional"}
        ordered.append(item)
        by_id[item["id"]] = item
    return ordered, by_id


def validate_decision_for_item(
    item: dict[str, Any],
    decision: str,
    reason_category: str,
    deferred_ids: set[str],
    *,
    allow_discuss: bool,
    require_deferred_category: bool,
) -> None:
    dec = decision.strip()
    if allow_discuss and dec == "待讨论":
        return
    kind = item.get("entry_kind", "finding")
    eid = item["id"]
    if kind == "judgment":
        if dec not in JUDGMENT_CHOICES:
            raise ValueError(f"{eid}: `需人工判断` 项仅支持 {' | '.join(JUDGMENT_CHOICES)}，收到 {dec!r}")
        return
    if kind == "optional":
        if dec not in OPTIONAL_ITEM_CHOICES:
            raise ValueError(f"{eid}: 非阻塞/超额项仅支持 {' | '.join(OPTIONAL_ITEM_CHOICES)}，收到 {dec!r}")
        return

    dup_m = DUPLICATE_VERDICT_RE.match(dec)
    if dup_m:
        ref_id = dup_m.group(1).strip().upper()
        if not re.fullmatch(r"D\d+", ref_id) or ref_id not in deferred_ids:
            raise ValueError(f"{eid}: `重复` 仅可引用 deferred.md 中已存在的冻结编号 D<n>，收到 {dec!r}")
        return
    if dec not in BLOCKING_FINDING_CHOICES:
        raise ValueError(f"{eid}: 阻塞项仅支持 采纳 | 驳回 | 不触达 | 重复 D<n>，收到 {dec!r}")
    if dec == "不触达" and require_deferred_category and reason_category.strip() not in DEFERRED_REASONS:
        raise ValueError(f"{eid}: `不触达` 必须指定三选一理由类别 ({' / '.join(DEFERRED_REASONS)})")
    if reason_category.strip() and reason_category.strip() not in (*DEFERRED_REASONS, "无"):
        raise ValueError(f"{eid}: 非法理由类别 {reason_category!r}")


def extract_snapshot_snippet(
    *,
    raw_path: str,
    start_line: int,
    end_line: int,
    round_dir: Path,
    snapshot_worktree: Path | None,
    canonical_wt: Path,
    label: str = "",
) -> dict[str, Any]:
    """Extract plain-text lines from round input/ or read-only snapshot worktree, blocking traversal and symlinks."""
    cleaned = (raw_path or "").strip()
    if not cleaned or "\x00" in cleaned or "\\" in cleaned:
        raise ValueError(f"非法片段路径: {raw_path!r}")
    posix = PurePosixPath(cleaned)
    if posix.is_absolute() or not posix.parts or any(part in ("", ".", "..") for part in posix.parts):
        raise ValueError(f"拒绝越界或非相对片段路径: {raw_path!r}")

    if posix.parts[0] == "input":
        sub_parts = posix.parts[1:]
        if not sub_parts:
            raise ValueError(f"input/ 片段路径缺少具体文件名: {raw_path!r}")
        root_dir = round_dir / "input"
        source_kind = "input"
        display_path = "/".join(posix.parts)
    else:
        if snapshot_worktree is None or snapshot_worktree.resolve() != canonical_wt.resolve():
            raise ValueError("当前轮次快照工作树不可用或路径不匹配，无法提取源码片段")
        sub_parts = posix.parts
        root_dir = canonical_wt
        source_kind = "snapshot"
        display_path = "/".join(posix.parts)

    if root_dir.is_symlink() or not root_dir.is_dir():
        raise ValueError(f"快照根目录不存在或包含软链接: {display_path}")

    cursor = root_dir
    for seg in sub_parts:
        cursor = cursor / seg
        if cursor.is_symlink():
            raise ValueError(f"拒绝软链接路径引用: {raw_path!r}")

    resolved_root = root_dir.resolve()
    resolved_target = cursor.resolve()
    try:
        resolved_target.relative_to(resolved_root)
    except ValueError as exc:
        raise ValueError(f"拒绝越出本轮快照目录的路径引用: {raw_path!r}") from exc

    if not resolved_target.is_file():
        raise ValueError(f"快照片段目标文件不存在: {raw_path!r}")

    if not isinstance(start_line, int) or not isinstance(end_line, int) or isinstance(start_line, bool) or isinstance(end_line, bool):
        raise ValueError(f"片段行号必须为正整数: {raw_path!r}")
    if start_line < 1 or end_line < start_line:
        raise ValueError(f"非法片段行号范围 ({start_line}..{end_line}): {raw_path!r}")
    if end_line - start_line + 1 > MAX_SNIPPET_LINES:
        raise ValueError(f"单段引用最多允许 {MAX_SNIPPET_LINES} 行: {raw_path!r}")

    all_lines = resolved_target.read_text(encoding="utf-8", errors="replace").splitlines()
    if all_lines and start_line > len(all_lines):
        raise ValueError(f"片段起始行 ({start_line}) 超出文件总行数 ({len(all_lines)}): {raw_path!r}")
    actual_end = min(end_line, len(all_lines)) if all_lines else start_line
    selected = all_lines[start_line - 1 : actual_end] if all_lines else []
    entry: dict[str, Any] = {
        "path": display_path,
        "source": source_kind,
        "start_line": start_line,
        "end_line": actual_end,
        "content": "\n".join(selected),
    }
    if label.strip():
        entry["label"] = label.strip()
    return entry


def load_or_init_round_draft(
    *,
    board_id: str,
    round_dir: Path,
    round_meta: dict[str, Any],
    inbox_data: dict[str, Any],
) -> dict[str, Any]:
    """Load current round draft aligned to live scope without mutating disk."""
    report_digest = str(inbox_data.get("report_digest") or "")
    analysis_ver = current_analysis_version(round_dir, round_meta, report_digest)
    scope = build_round_scope(board_id, round_meta, report_digest, analysis_ver)
    released = has_valid_round_release(round_meta, inbox_data, analysis_ver)
    dpath = round_dir / "draft.json"
    if not dpath.is_file():
        return {
            "scope": scope,
            "version": 0,
            "frozen": released,
            "choices": {},
            "updated_at": None,
        }

    saved = read_json(dpath)
    saved_scope = saved.get("scope") or {}
    saved_ver = int(saved.get("version") or 0)
    same_reports = (
        str(saved_scope.get("board_id") or "") == board_id
        and int(saved_scope.get("round") or 0) == int(round_meta["round"])
        and int(saved_scope.get("seal_generation") or 0) == int(round_meta.get("seal_generation") or 1)
        and str(saved_scope.get("report_digest") or "") == report_digest
    )
    if same_reports and int(saved_scope.get("analysis_version") or 0) == analysis_ver:
        return {
            "scope": scope,
            "version": saved_ver,
            "frozen": released,
            "choices": dict(saved.get("choices") or {}),
            "updated_at": saved.get("updated_at"),
        }

    _, by_id = all_round_items_map(inbox_data)
    saved_choices = saved.get("choices") or {}
    preserved_choices = (
        {k: v for k, v in saved_choices.items() if k in by_id}
        if same_reports
        else {}
    )
    discarded_ids = (
        sorted(str(k) for k, v in saved_choices.items() if isinstance(v, dict) and v.get("choice"))
        if not same_reports
        else []
    )
    return {
        "scope": scope,
        "version": saved_ver + 1,
        "frozen": released,
        "choices": preserved_choices,
        "discarded_choice_ids": discarded_ids,
        "updated_at": utc_now_iso(),
    }


def sync_round_draft_scope_locked(
    *,
    board_id: str,
    round_dir: Path,
    round_meta: dict[str, Any],
    inbox_data: dict[str, Any],
) -> dict[str, Any]:
    """Persist `draft.json` when initializing or advancing scope on an active attended round."""
    draft = load_or_init_round_draft(
        board_id=board_id,
        round_dir=round_dir,
        round_meta=round_meta,
        inbox_data=inbox_data,
    )
    dpath = round_dir / "draft.json"
    need_write = not dpath.is_file()
    if not need_write:
        saved = read_json(dpath)
        if saved.get("scope") != draft["scope"]:
            need_write = True
    if need_write and not is_closed(round_dir, round_meta) and round_meta.get("decision_mode") == "attended":
        atomic_write_json(
            dpath,
            {
                "scope": draft["scope"],
                "version": draft["version"],
                "frozen": draft["frozen"],
                "choices": draft["choices"],
                "discarded_choice_ids": draft.get("discarded_choice_ids") or [],
                "updated_at": draft["updated_at"] or utc_now_iso(),
            },
            mode=0o600,
        )
    return draft


def recommendations_by_item_id(
    round_dir: Path,
    round_meta: dict[str, Any],
    inbox_data: dict[str, Any],
) -> dict[str, dict[str, str]]:
    report_digest = str(inbox_data.get("report_digest") or "")
    analysis = load_round_analysis(round_dir, round_meta, report_digest)
    recs: dict[str, dict[str, str]] = {}
    if analysis:
        for grp in analysis.get("groups", []):
            rec_dec = str(grp.get("recommended_decision") or "").strip()
            rec_cat = str(grp.get("recommended_reason_category") or "").strip()
            rec_note = str(grp.get("recommendation_note") or "").strip()
            gid = str(grp.get("group_id") or "")
            for iid in grp.get("item_ids", []):
                recs[iid] = {
                    "decision": rec_dec,
                    "reason_category": rec_cat,
                    "note": rec_note,
                    "group_id": gid,
                }
    ordered, _ = all_round_items_map(inbox_data)
    for it in ordered:
        if it["id"] not in recs:
            default_dec = "归档" if it["entry_kind"] == "optional" else ""
            recs[it["id"]] = {"decision": default_dec, "reason_category": "", "note": "", "group_id": ""}
    return recs


def summarize_draft_items(
    round_dir: Path,
    round_meta: dict[str, Any],
    inbox_data: dict[str, Any],
    draft: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    ordered, _ = all_round_items_map(inbox_data)
    recs = recommendations_by_item_id(round_dir, round_meta, inbox_data)
    choices = draft.get("choices") or {}
    items_view: dict[str, dict[str, Any]] = {}
    pending_discuss: list[str] = []
    for it in ordered:
        iid = it["id"]
        rec = recs.get(iid) or {}
        ch = choices.get(iid) or {}
        pick = str(ch.get("choice") or "").strip()
        user_cat = str(ch.get("reason_category") or "").strip()
        note = str(ch.get("note") or "")
        rec_dec = str(rec.get("decision") or "")
        rec_cat = str(rec.get("reason_category") or "")

        if pick == "待讨论":
            state = "discuss"
            eff_dec = "待讨论"
            eff_cat = ""
            pending_discuss.append(iid)
        elif pick:
            state = "selected"
            eff_dec = pick
            eff_cat = user_cat or (rec_cat if pick == rec_dec else "")
        elif note.strip():
            state = "note_only"
            eff_dec = rec_dec
            eff_cat = rec_cat
        else:
            state = "recommended"
            eff_dec = rec_dec
            eff_cat = rec_cat

        items_view[iid] = {
            "id": iid,
            "severity": it["severity"],
            "bucket": it["bucket"],
            "entry_kind": it["entry_kind"],
            "title": it["title"],
            "group_id": rec.get("group_id") or "",
            "recommended_decision": rec_dec,
            "recommended_reason_category": rec_cat,
            "choice": pick,
            "reason_category": user_cat,
            "note": note,
            "state": state,
            "effective_decision": eff_dec,
            "effective_reason_category": eff_cat,
        }
    return items_view, pending_discuss


class DraftConflictError(RuntimeError):
    """Raised on optimistic lock version mismatch, stale scope, or frozen draft."""


def save_round_draft_locked(
    *,
    board_dir: Path,
    board_meta: dict[str, Any],
    round_dir: Path,
    round_meta: dict[str, Any],
    inbox_data: dict[str, Any],
    expected_version: int | None,
    expected_scope: dict[str, Any] | None,
    choice_updates: dict[str, str] | None = None,
    reason_updates: dict[str, str] | None = None,
    note_updates: dict[str, str] | None = None,
    bulk_accept: bool = False,
    replace_choices: dict[str, dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Validate and atomically persist `round-NN/draft.json` under `board_lock`."""
    board_id = str(board_meta["board_id"])
    round_num = int(round_meta["round"])
    if round_num != int(board_meta.get("current_round") or 0) or is_closed(round_dir, round_meta):
        raise DraftConflictError("该轮次已结算关闭或非当前活跃轮，草稿只读")
    if privacy_blocked(round_meta) or not round_meta.get("sealed"):
        raise DraftConflictError("该轮次尚未封轮或未通过隐私检查，暂不可保存草稿")
    if round_meta.get("decision_mode") != "attended":
        raise DraftConflictError("当前讨论区处于无人值守自动模式，草稿只读")

    draft = load_or_init_round_draft(
        board_id=board_id,
        round_dir=round_dir,
        round_meta=round_meta,
        inbox_data=inbox_data,
    )
    if draft.get("frozen"):
        raise DraftConflictError("本轮决策已放行冻结，禁止覆盖草稿")

    live_scope = draft["scope"]
    if expected_scope is not None:
        for k in ("board_id", "round", "seal_generation", "report_digest", "analysis_version"):
            if expected_scope.get(k) != live_scope.get(k):
                raise DraftConflictError(f"草稿作用域已过期 ({k} 不匹配)，请刷新最新轮次数据")

    if expected_version is not None and int(expected_version) != int(draft["version"]):
        raise DraftConflictError(f"草稿版本冲突 (expected={expected_version}, current={draft['version']})，拒绝过期覆盖")

    deferred_md = (board_dir / "deferred.md").read_text(encoding="utf-8") if (board_dir / "deferred.md").is_file() else ""
    deferred_ids = {d["id"] for d in parse_deferred_entries(deferred_md)}
    ordered, by_id = all_round_items_map(inbox_data)
    recs = recommendations_by_item_id(round_dir, round_meta, inbox_data)

    new_choices: dict[str, dict[str, str]] = (
        {}
        if replace_choices is not None
        else {k: dict(v) for k, v in (draft.get("choices") or {}).items() if k in by_id}
    )

    if replace_choices is not None:
        for iid, entry in replace_choices.items():
            if iid not in by_id:
                raise ValueError(f"未知的本轮意见编号: {iid}")
            if not isinstance(entry, dict):
                raise ValueError(f"草稿项格式错误: {iid}")
            pick = str(entry.get("choice") or entry.get("pick") or "").strip()
            cat = str(entry.get("reason_category") or "").strip()
            note = str(entry.get("note") or "")
            if len(note) > MAX_NOTE_CHARS:
                raise ValueError(f"{iid}: 备注长度超出 {MAX_NOTE_CHARS} 字符上限")
            if pick:
                validate_decision_for_item(
                    by_id[iid],
                    pick,
                    cat,
                    deferred_ids,
                    allow_discuss=True,
                    require_deferred_category=False,
                )
            elif cat and cat not in (*DEFERRED_REASONS, "无"):
                raise ValueError(f"{iid}: 非法理由类别 {cat!r}")
            if pick or cat or note:
                new_choices[iid] = {"choice": pick, "reason_category": cat, "note": note}

    for iid, pick_raw in (choice_updates or {}).items():
        if iid not in by_id:
            raise ValueError(f"未知的本轮意见编号: {iid}")
        pick = pick_raw.strip()
        cur = dict(new_choices.get(iid) or {"choice": "", "reason_category": "", "note": ""})
        if pick:
            validate_decision_for_item(
                by_id[iid],
                pick,
                cur.get("reason_category", ""),
                deferred_ids,
                allow_discuss=True,
                require_deferred_category=False,
            )
            if pick != "不触达":
                cur["reason_category"] = ""
        else:
            cur["reason_category"] = ""
        cur["choice"] = pick
        new_choices[iid] = cur

    for iid, cat_raw in (reason_updates or {}).items():
        if iid not in by_id:
            raise ValueError(f"未知的本轮意见编号: {iid}")
        cat = cat_raw.strip()
        if cat and cat not in (*DEFERRED_REASONS, "无"):
            raise ValueError(f"{iid}: 理由类别必须为 {' / '.join(DEFERRED_REASONS)}")
        cur = dict(new_choices.get(iid) or {"choice": "", "reason_category": "", "note": ""})
        cur["reason_category"] = "" if cat == "无" else cat
        new_choices[iid] = cur

    for iid, note_val in (note_updates or {}).items():
        if iid not in by_id:
            raise ValueError(f"未知的本轮意见编号: {iid}")
        if len(note_val) > MAX_NOTE_CHARS:
            raise ValueError(f"{iid}: 备注长度超出 {MAX_NOTE_CHARS} 字符上限")
        cur = dict(new_choices.get(iid) or {"choice": "", "reason_category": "", "note": ""})
        cur["note"] = note_val
        new_choices[iid] = cur

    if bulk_accept:
        for it in ordered:
            iid = it["id"]
            cur = dict(new_choices.get(iid) or {"choice": "", "reason_category": "", "note": ""})
            if not cur.get("choice"):
                rec = recs.get(iid) or {}
                rec_dec = str(rec.get("decision") or "").strip()
                if rec_dec:
                    cur["choice"] = rec_dec
                    if rec_dec == "不触达" and not cur.get("reason_category"):
                        cur["reason_category"] = str(rec.get("reason_category") or "").strip()
                    new_choices[iid] = cur

    cleaned_choices = {
        iid: entry
        for iid, entry in new_choices.items()
        if entry.get("choice") or entry.get("reason_category") or entry.get("note")
    }
    updated_draft = {
        "scope": live_scope,
        "version": int(draft["version"]) + 1,
        "frozen": False,
        "choices": cleaned_choices,
        "updated_at": utc_now_iso(),
    }
    atomic_write_json(round_dir / "draft.json", updated_draft, mode=0o600)
    return updated_draft


def materialize_decisions_into_verdicts(
    *,
    existing_verdicts: dict[str, dict[str, str]],
    items_view: dict[str, dict[str, Any]],
    explicit_user_only: bool,
) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    updated = {k: dict(v) for k, v in existing_verdicts.items()}
    hints: dict[str, str] = {}
    for iid, info in items_view.items():
        if explicit_user_only:
            dec = info["choice"]
            cat = info["reason_category"]
            if not dec or dec == "待讨论":
                continue
        else:
            dec = info["effective_decision"]
            cat = info["effective_reason_category"]

        user_note = info["note"].strip()
        if user_note:
            hints[iid] = user_note

        if info["entry_kind"] == "optional":
            if dec in ("采纳", "驳回"):
                prev = updated.get(iid) or {}
                keep_note = (
                    prev.get("note", "")
                    if prev.get("decision") == dec and prev.get("note", "").strip() not in ("", "待填写")
                    else "待填写"
                )
                updated[iid] = {"decision": dec, "reason_category": "无", "note": keep_note}
            elif not explicit_user_only:
                updated.pop(iid, None)
            continue

        prev = updated.get(iid) or {}
        keep_note = (
            prev.get("note", "")
            if prev.get("decision") == dec and prev.get("note", "").strip() not in ("", "待填写")
            else "待填写"
        )
        updated[iid] = {
            "decision": dec,
            "reason_category": (cat or "待填写") if dec == "不触达" else "无",
            "note": keep_note,
        }
    return updated, hints


def active_frozen_decisions(
    round_dir: Path,
    round_meta: dict[str, Any],
    inbox_data: dict[str, Any],
) -> dict[str, dict[str, str]]:
    """Return confirmed item decisions frozen by `release` (any mode) or locked during an `attended -> auto` switch."""
    report_digest = str(inbox_data.get("report_digest") or "")
    cur_gen = int(round_meta.get("seal_generation") or 1)
    aver = current_analysis_version(round_dir, round_meta, report_digest)
    if has_valid_round_release(round_meta, inbox_data, aver):
        rel = round_meta.get("release") or {}
        frozen = rel.get("frozen_decisions")
        if isinstance(frozen, dict):
            return {str(k): dict(v) for k, v in frozen.items() if isinstance(v, dict)}

    if round_meta.get("decision_mode") == "attended":
        return {}

    locked = round_meta.get("locked_user_decisions")
    if (
        isinstance(locked, dict)
        and int(locked.get("seal_generation") or 0) == cur_gen
        and str(locked.get("report_digest") or "") == report_digest
        and isinstance(locked.get("decisions"), dict)
    ):
        return {str(k): dict(v) for k, v in locked["decisions"].items() if isinstance(v, dict)}
    return {}


def draft_note_hints(
    board_id: str,
    round_dir: Path,
    round_meta: dict[str, Any],
    inbox_data: dict[str, Any],
) -> dict[str, str]:
    """Extract user note hints from the active-scope draft so `collect` and `close` preserve them in `verdict.md`."""
    if not (round_dir / "draft.json").is_file():
        return {}
    draft = load_or_init_round_draft(
        board_id=board_id,
        round_dir=round_dir,
        round_meta=round_meta,
        inbox_data=inbox_data,
    )
    hints: dict[str, str] = {}
    for iid, entry in (draft.get("choices") or {}).items():
        if isinstance(entry, dict):
            note = str(entry.get("note") or "").strip()
            if note:
                hints[str(iid)] = note
    return hints
