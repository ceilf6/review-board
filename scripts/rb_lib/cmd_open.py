"""Handler for `open` subcommand, safe alias derivation, target validation, and snapshot rollback."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

from .attended import ensure_round_gate_token, normalize_decision_mode, verify_author_gate_access
from .base_lock import (
    ResolvedCodeBase,
    discover_default_code_alias,
    resolve_locked_snapshot_type,
    resolve_pinned_seats,
    resolve_round_code_base,
    validate_open_args,
)
from .wakeup import mode_summary
from .locks import (
    allocate_board_id,
    atomic_write_json,
    atomic_write_text,
    board_lock,
    ensure_private_dir,
    get_state_root,
    load_registry_unlocked,
    read_json,
    register_board,
    registry_lock,
    utc_now_iso,
)
from .privacy import scan_text
from .cli_specs import dynamic_default_xdg_rwp_path
from .egress_config import (
    validate_egress_value,
    validate_roster_egress_ambiguity,
    warn_unreferenced_default_xdg_rwp,
)
from .runners import (
    build_launch_spec,
    build_seat_record,
    derive_vendor,
    load_reviewers_config_with_meta,
    write_dispatch_config_snapshot,
)
from .scheduling import (
    SCHEDULING_VERSION,
    compute_round_budget,
    epoch_to_iso,
    explicit_timeout_warnings,
    is_same_cli_seat,
    seat_timeout,
    select_round_seats,
)
from .snapshots import (
    DirtyWorktreeError,
    InlineLimitExceededError,
    SnapshotError,
    canonical_snapshot_worktree,
    cleanup_snapshot_worktree,
    compute_board_base_dir,
    create_round_snapshot,
    find_repo_roots,
    is_git_ignored,
    is_working_tree_dirty,
    state_root_tracked_worktree,
)
from .session_review import bind_sessions, fingerprint
from .templates import build_request_markdown

SKILL_ROOT = Path(__file__).resolve().parents[2]
SAFE_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
GENERIC_PLAN_SLUGS = frozenset({"plan", "design", "readme", "spec", "doc", "draft"})


def detect_author_defaults(args: argparse.Namespace, preferred_cli: str = "") -> tuple[str, str, str]:
    cli = (getattr(args, "author_cli", None) or os.environ.get("REVIEW_BOARD_AUTHOR_CLI") or "").strip()
    model = (getattr(args, "author_model", None) or os.environ.get("REVIEW_BOARD_AUTHOR_MODEL") or "").strip()
    session = (getattr(args, "author_session", None) or os.environ.get("REVIEW_BOARD_AUTHOR_SESSION") or "").strip()

    pref = (cli or preferred_cli).lower()
    if pref == "codex" and os.environ.get("CODEX_THREAD_ID"):
        return "codex", model, session or os.environ["CODEX_THREAD_ID"].strip()
    claude_session = os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CLAUDE_SESSION_ID")
    if pref == "claude" and claude_session:
        return "claude", model, session or claude_session.strip()
    if pref == "agy" and os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "agy", model, session or os.environ["ANTIGRAVITY_CONVERSATION_ID"].strip()

    if not cli:
        if os.environ.get("CODEX_THREAD_ID"):
            cli = "codex"
        elif claude_session or os.environ.get("CLAUDECODE"):
            cli = "claude"
        elif os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
            cli = "agy"
    if not session:
        session = (
            os.environ.get("CODEX_THREAD_ID")
            or claude_session
            or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or ""
        ).strip()
    return cli, model, session


def _slug(raw: str) -> str:
    return re.sub(r"\.{2,}", "-", re.sub(r"[^A-Za-z0-9._-]+", "-", raw)).strip(".-")


def _validate_safe_alias(alias: str) -> None:
    if not alias or ".." in alias or "/" in alias or "\\" in alias or not SAFE_ALIAS_RE.fullmatch(alias):
        raise ValueError(f"非法讨论区别名 {alias!r}：必须是单个安全路径段（仅允许字母、数字、`.`、`_`、`-`，不得含 `/` 或 `..`）")


def _derive_default_alias(kind: str, plan_paths: list[Path], live_top: Path, base_ref: str, head_ref: str) -> str:
    if kind == "plan" and plan_paths:
        first = plan_paths[0].resolve()
        raw_stem = first.stem
        stem_slug = _slug(raw_stem)
        has_non_ascii = any(ord(ch) > 127 for ch in raw_stem)
        if not stem_slug or stem_slug.lower() in GENERIC_PLAN_SLUGS or has_non_ascii or len(plan_paths) > 1:
            target_sig = "|".join(str(p.resolve()) for p in plan_paths)
            short_h = hashlib.sha256(target_sig.encode("utf-8")).hexdigest()[:8]
            return f"{stem_slug or 'plan'}-{short_h}"
        return stem_slug

    res = subprocess.run(
        ["git", "-C", str(live_top), "rev-parse", "--abbrev-ref", "HEAD"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    branch = _slug(res.stdout.strip() or "detached") or "detached"
    b_short = (_slug(base_ref)[:12]) or "base"
    h_short = (_slug(head_ref)[:12]) or "head"
    return f"{branch}-{b_short}-{h_short}"


def _collect_uningested_late_notes(
    board_dir: Path,
    upto_round: int,
    already_ingested: list[str],
) -> tuple[list[tuple[str, str]], list[str]]:
    ingested_set = set(already_ingested)
    notes: list[tuple[str, str]] = []
    newly_ingested: list[str] = []
    for rnum in range(1, upto_round + 1):
        late_dir = board_dir / f"round-{rnum:02d}" / "late"
        if not late_dir.is_dir():
            continue
        for p in sorted(late_dir.glob("*.md")):
            rel_key = f"round-{rnum:02d}/late/{p.name}"
            if rel_key in ingested_set:
                continue
            notes.append((f"r{rnum:02d}-{p.stem}", p.read_text(encoding="utf-8", errors="replace")))
            newly_ingested.append(rel_key)
    return notes, newly_ingested


def _parse_out_of_scope(raw_list: list[str] | None) -> list[str]:
    items: list[str] = []
    for raw in raw_list or []:
        for part in raw.split(";"):
            cleaned = part.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    return items


def _scan_round_inputs(request_md_text: str, full_scan_sources: list[tuple[str, str]]) -> list[dict[str, Any]]:
    combined: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for label, text in [("input/request.md", request_md_text), *full_scan_sources]:
        for hit in scan_text(text, source_label=label):
            key = (hit["source"], int(hit["line"]), hit["rule"])
            if key not in seen:
                seen.add(key)
                combined.append(hit)
    return combined


def _compute_exclude_prefixes(live_top: Path, reviews_base: Path) -> tuple[str, ...]:
    prefixes = ["sessions/reviews"]
    try:
        rel_reviews = str(reviews_base.resolve().relative_to(live_top.resolve()))
        if rel_reviews and rel_reviews not in prefixes:
            prefixes.append(rel_reviews)
    except ValueError:
        pass
    return tuple(prefixes)


def _normalized_plan_targets(paths: list[Path]) -> list[str]:
    return [str(p.resolve()) for p in paths]


def cmd_open(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).resolve() if args.cwd else Path.cwd().resolve()
    state_root = get_state_root()
    tracked_wt = state_root_tracked_worktree(state_root)
    if tracked_wt is not None:
        print(
            f"错误: 状态目录 {state_root} 位于 Git 工作树 {tracked_wt} 内且未被忽略；其中会保存含凭据的派发配置快照与脱敏清单。"
            "请把 REVIEW_BOARD_HOME 指向仓库外目录，或将其加入忽略规则。",
            file=sys.stderr,
        )
        return 2
    wt_base = state_root.resolve() / "worktrees"
    try:
        live_top, main_root = find_repo_roots(cwd)
    except SnapshotError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    contextual = bool(getattr(args, "with_context", False))
    kind = "code" if args.code else "plan"
    plan_paths = [Path(p if Path(p).is_absolute() else (cwd / p)).resolve() for p in (args.targets or [])]
    if kind == "plan" and not plan_paths:
        print("错误: plan 模式必须提供至少一个方案文档路径（或使用 --code 开启代码评审）", file=sys.stderr)
        return 2
    if kind == "code" and plan_paths:
        print("错误: --code 模式不接受位置文档参数", file=sys.stderr)
        return 2

    snapshot_type = args.snapshot or ("commits" if kind == "code" else "docs")
    if kind == "plan" and snapshot_type not in ("docs", "worktree"):
        print(f"错误: plan 模式不支持快照类型 {snapshot_type}", file=sys.stderr)
        return 2
    if kind == "code" and snapshot_type not in ("commits", "worktree"):
        print(f"错误: code 模式仅支持 commits 或 worktree 快照，收到 {snapshot_type}", file=sys.stderr)
        return 2

    try:
        vargs = validate_open_args(args, kind)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    reviews_base = compute_board_base_dir(main_root, live_top, kind, plan_paths)
    exclude_prefixes = _compute_exclude_prefixes(live_top, reviews_base)

    explicit_id = bool(args.id and args.id.strip())
    if contextual and not explicit_id:
        print("错误: --with-context 需要用 --id 指定独立讨论区别名", file=sys.stderr)
        return 2
    default_alias_key: str | None = None
    matched_legacy_default = False
    try:
        if explicit_id:
            alias = args.id.strip()
        elif kind == "code":
            alias, default_alias_key, matched_legacy_default = discover_default_code_alias(
                reviews_base=reviews_base,
                main_root=main_root,
                live_top=live_top,
                snapshot_type=snapshot_type,
                raw_head_arg=vargs.raw_head_arg,
            )
        else:
            alias = _derive_default_alias(kind, plan_paths, live_top, "origin/main", vargs.raw_head_arg).strip()
        _validate_safe_alias(alias)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    cfg_path = Path(args.reviewers_config).resolve() if args.reviewers_config else None
    try:
        rev_cfg, inherited_public_egress = load_reviewers_config_with_meta(SKILL_ROOT, state_root, cfg_path)
    except Exception as exc:
        print(f"错误: 读取 reviewers 配置失败: {exc}", file=sys.stderr)
        return 2

    try:
        normalize_decision_mode(
            getattr(args, "decision_mode", None),
            attended_flag=bool(getattr(args, "attended", False)),
        )
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    if args.timeout is not None and int(args.timeout) <= 0:
        print("错误: --timeout 必须为正整数秒（省略则按席位时限自动推导整轮预算）", file=sys.stderr)
        return 2
    for sname in vargs.explicit_seats or []:
        if sname not in (rev_cfg.get("seats") or {}):
            print(f"错误: 未在 reviewers 配置中找到席位 `{sname}`", file=sys.stderr)
            return 2

    if kind == "code" and snapshot_type == "commits" and not args.allow_dirty:
        try:
            dirty = is_working_tree_dirty(live_top, exclude_prefixes)
        except SnapshotError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2
        if dirty:
            print(
                "错误: 检测到工作区存在未提交改动，但当前选择了 `--snapshot commits`（仅评审已提交的 base...head）。\n"
                "请先 git commit，或改用 `--snapshot worktree` 评审本地未提交改动，或显式传 `--allow-dirty` 确认只评已提交部分。",
                file=sys.stderr,
            )
            return 2

    board_dir = (reviews_base / alias).resolve()
    if board_dir.parent != reviews_base.resolve():
        print(f"错误: 讨论区目录越出允许范围: {board_dir}", file=sys.stderr)
        return 2

    if board_dir.exists() and not board_dir.is_dir():
        print(f"错误: 目标讨论区路径已存在非目录文件，保留现场并中止: {board_dir}", file=sys.stderr)
        return 2

    existing_board_meta: dict[str, Any] | None = None
    if (board_dir / "board.json").is_file():
        existing_board_meta = read_json(board_dir / "board.json")
        if existing_board_meta.get("repo_root") != str(main_root):
            alias = f"{alias}-{int(datetime.now(timezone.utc).timestamp())}"
            board_dir = (reviews_base / alias).resolve()
            existing_board_meta = None
        else:
            existing_kind = existing_board_meta.get("kind")
            if existing_kind != kind:
                print(
                    f"错误: 讨论区 '{alias}' 已存在且类型为 `{existing_kind}`，不能以 `{kind}` 模式混用；请通过 `--id` 指定新别名。",
                    file=sys.stderr,
                )
                return 2
            if kind == "plan":
                prev_targets = [str(Path(t).resolve()) for t in (existing_board_meta.get("targets") or [])]
                curr_targets = _normalized_plan_targets(plan_paths)
                if prev_targets != curr_targets:
                    if explicit_id:
                        print(
                            f"错误: 讨论区 '{alias}' 已绑定方案标的 {prev_targets}，与当前传入的 {curr_targets} 不一致；请通过 `--id` 指定新别名。",
                            file=sys.stderr,
                        )
                        return 2
                    short_h = hashlib.sha256("|".join(curr_targets).encode("utf-8")).hexdigest()[:8]
                    alias = f"{alias}-{short_h}"
                    board_dir = (reviews_base / alias).resolve()
                    existing_board_meta = read_json(board_dir / "board.json") if (board_dir / "board.json").is_file() else None

    # Check global registry for same-repo same-alias collision across different base dirs (e.g. docs/sessions/reviews vs sessions/reviews)
    with registry_lock(state_root) as reg_file:
        reg_snapshot = load_registry_unlocked(reg_file)
    for reg_bid, reg_entry in (reg_snapshot.get("boards") or {}).items():
        if reg_entry.get("repo_root") != str(main_root):
            continue
        if alias not in (reg_entry.get("aliases") or []):
            continue
        reg_path = Path(str(reg_entry.get("path") or "")).resolve()
        if reg_path != board_dir and (reg_path / "board.json").is_file():
            other_meta = read_json(reg_path / "board.json")
            if explicit_id:
                print(
                    f"错误: 当前仓库已存在同名讨论区 '{alias}' (board_id={reg_bid}, kind={other_meta.get('kind')}, path={reg_path})；"
                    "请通过 `--id` 指定其他别名避免同仓冲突。",
                    file=sys.stderr,
                )
                return 2
            disambig_seed = "|".join(_normalized_plan_targets(plan_paths)) if kind == "plan" else f"{kind}:{board_dir}"
            short_h = hashlib.sha256(disambig_seed.encode("utf-8")).hexdigest()[:8]
            alias = f"{alias}-{short_h}"
            board_dir = (reviews_base / alias).resolve()
            existing_board_meta = read_json(board_dir / "board.json") if (board_dir / "board.json").is_file() else None
            break

    pending_marker = board_dir / "board.pending.json"
    pending_meta = read_json(pending_marker) if pending_marker.is_file() else None
    if existing_board_meta is None and pending_meta is None and board_dir.is_dir() and any(board_dir.iterdir()):
        # Also allow recovering if an interrupted first-open wrote `round-01/round.json` belonging to `main_root`
        r1_file = board_dir / "round-01/round.json"
        allowed_entries = {".lock", "round-01", "board.pending.json"}
        actual_entries = {p.name for p in board_dir.iterdir()}
        if not (r1_file.is_file() and actual_entries.issubset(allowed_entries)):
            print(f"错误: 目标讨论区路径已存在非空目录且不含 board.json，保留现场并中止: {board_dir}", file=sys.stderr)
            return 2
        pending_meta = {"board_id": read_json(r1_file).get("board_id"), "pending_round": 1}

    if existing_board_meta is None and pending_meta is None and vargs.allow_base_change:
        print(
            f"错误: 讨论区 '{alias}' 为首次开启（Round 01），无需使用 --allow-base-change；请核对 --id 是否拼写正确。",
            file=sys.stderr,
        )
        return 2
    try:
        preflight_seats, _ = resolve_pinned_seats(
            alias=alias,
            existing_board_meta=existing_board_meta,
            explicit_seats=vargs.explicit_seats,
            allow_seat_drop=vargs.allow_seat_drop,
        )
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    for sname in preflight_seats or []:
        if sname not in (rev_cfg.get("seats") or {}):
            print(f"错误: 未在 reviewers 配置中找到席位 `{sname}`", file=sys.stderr)
            return 2

    if not is_git_ignored(main_root, board_dir / "board.json"):
        print(
            f"警告: 讨论区路径未被 Git 忽略 ({board_dir})。建议加入 .git/info/exclude 或 .gitignore（本技能不会自动修改仓库文件）。",
            file=sys.stderr,
        )

    author_cli, author_model, author_session = detect_author_defaults(args)
    effective_author_cli = author_cli or str((existing_board_meta or {}).get("author_cli") or "")
    effective_author_vendor = (
        derive_vendor(author_model) if author_model else str((existing_board_meta or {}).get("author_vendor") or "unknown")
    )
    try:
        seat_names, fallback_names, selection_warnings = select_round_seats(
            rev_cfg,
            explicit_seats=preflight_seats,
            no_fallback=contextual or bool(args.no_fallback),
            author_cli=effective_author_cli,
            author_vendor=effective_author_vendor,
        )
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    if not seat_names:
        print("错误: 至少需要配置一个有效的评审席位", file=sys.stderr)
        return 2
    for sname in seat_names:
        if sname not in (rev_cfg.get("seats") or {}):
            print(f"错误: 未在 reviewers 配置中找到席位 `{sname}`", file=sys.stderr)
            return 2
    try:
        validate_roster_egress_ambiguity(
            rev_cfg,
            inherited_public_egress,
            [*seat_names, *fallback_names],
            explicit_config_path=cfg_path,
        )
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    warn_unreferenced_default_xdg_rwp(
        inherited_public_egress,
        [*seat_names, *fallback_names],
        dynamic_default_xdg_rwp_path(),
        explicit_config_path=cfg_path,
    )
    for warn in selection_warnings:
        print(f"警告: {warn}", file=sys.stderr)
    if kind == "code" and not author_model and not (existing_board_meta and existing_board_meta.get("author_model")):
        print(
            "警告: code 模式未指定 `--author-model`，作者厂商记为 unknown，所有席位将记为 peer，无法满足跨厂商独立 CR 法定票数。",
            file=sys.stderr,
        )
    out_of_scope_new = _parse_out_of_scope(args.out_of_scope)

    had_reviews_parent = reviews_base.parent.exists()
    had_reviews_base = reviews_base.exists()
    had_board_dir = board_dir.exists()
    had_board_json = (board_dir / "board.json").is_file()
    recovered_bid = str(pending_meta.get("board_id") or "") if isinstance(pending_meta, dict) else ""
    board_id = (
        str(existing_board_meta["board_id"])
        if existing_board_meta
        else (recovered_bid or allocate_board_id(state_root))
    )
    ensure_private_dir(board_dir)

    rollback_new_board_dir = False
    try:
        with board_lock(board_dir):
            reuse_aborted_round = False
            prev_rmeta: dict[str, Any] = {}
            resolved_base: ResolvedCodeBase | None = None
            had_locked_board_json = (board_dir / "board.json").is_file()
            if had_locked_board_json:
                board_meta = read_json(board_dir / "board.json")
                board_id = str(board_meta["board_id"])
                if board_meta.get("kind") != kind:
                    print(f"错误: 讨论区 '{alias}' 类型不匹配 ({board_meta.get('kind')} != {kind})", file=sys.stderr)
                    return 2
                cur_round = int(board_meta.get("current_round", 0))
                prev_rmeta = {}
                if cur_round >= 1:
                    cur_rdir = board_dir / f"round-{cur_round:02d}"
                    cur_rfile = cur_rdir / "round.json"
                    if cur_rfile.is_file():
                        prev_rmeta = read_json(cur_rfile)
                    if cur_rdir.is_dir() and not (cur_rdir / ".closed").exists():
                        if prev_rmeta.get("status") == "aborted:privacy" and prev_rmeta.get("board_id") == board_id:
                            reuse_aborted_round = True
                        else:
                            print(
                                f"错误: 讨论区 {board_id} ({alias}) 的第 {cur_round:02d} 轮尚未 close，同时只允许一个 open 轮次。",
                                file=sys.stderr,
                            )
                            return 2
                prev_mode = str(board_meta.get("decision_mode") or "auto")
                if prev_mode == "attended":
                    try:
                        verify_author_gate_access(
                            board_meta,
                            prev_rmeta,
                            caller_cli=author_cli,
                            caller_session=author_session,
                            gate_token=getattr(args, "gate_token", None),
                            require_gate_token=bool(prev_rmeta.get("author_gate_token")),
                        )
                    except PermissionError as exc:
                        print(f"错误: {exc}", file=sys.stderr)
                        return 2
                max_rounds = int(args.max_rounds if args.max_rounds is not None else board_meta.get("max_rounds", 4))
                next_round = cur_round if reuse_aborted_round else (cur_round + 1)
                if next_round > max_rounds and not args.force_extra_round:
                    print(
                        f"错误: 已达轮次上限 ({cur_round}/{max_rounds})，停止自动开新轮，请转人工决断（或显式传 --force-extra-round）。",
                        file=sys.stderr,
                    )
                    return 1
            else:
                cur_round = 0
                next_round = 1
                max_rounds = int(args.max_rounds if args.max_rounds is not None else 4)
                board_meta = {
                    "board_id": board_id,
                    "alias": alias,
                    "kind": kind,
                    "repo_root": str(main_root),
                    "source_worktree": str(live_top),
                    "targets": _normalized_plan_targets(plan_paths) if kind == "plan" else {},
                    "author_cli": author_cli,
                    "author_model": author_model,
                    "author_vendor": derive_vendor(author_model),
                    "author_session": author_session,
                    "current_round": 0,
                    "clean_streak": 0,
                    "require_clean": int(args.require_clean if args.require_clean is not None else 1),
                    "max_rounds": max_rounds,
                    "out_of_scope": out_of_scope_new,
                    "ingested_late_files": [],
                    "created_at": utc_now_iso(),
                }

            try:
                locked_seats_arg, new_pinned_seats = resolve_pinned_seats(
                    alias=alias,
                    existing_board_meta=board_meta if had_locked_board_json else None,
                    explicit_seats=vargs.explicit_seats,
                    allow_seat_drop=vargs.allow_seat_drop,
                )
                for sname in locked_seats_arg or []:
                    if sname not in (rev_cfg.get("seats") or {}):
                        raise ValueError(f"未在 reviewers 配置中找到席位 `{sname}`")
                locked_author_cli = author_cli or str(board_meta.get("author_cli") or "")
                locked_author_vendor = (
                    derive_vendor(author_model)
                    if author_model
                    else str(board_meta.get("author_vendor") or "unknown")
                )
                seat_names, fallback_names, _ = select_round_seats(
                    rev_cfg,
                    explicit_seats=locked_seats_arg,
                    no_fallback=contextual or bool(args.no_fallback),
                    author_cli=locked_author_cli,
                    author_vendor=locked_author_vendor,
                )
                if not seat_names:
                    raise ValueError("至少需要配置一个有效的评审席位")
                for sname in seat_names:
                    if sname not in (rev_cfg.get("seats") or {}):
                        raise ValueError(f"未在 reviewers 配置中找到席位 `{sname}`")
                if had_locked_board_json and bool(board_meta.get("with_context")) != contextual:
                    raise ValueError("同一讨论区不得切换续评模式，请核对 --with-context 或另选 --id")
                if contextual:
                    if not (author_session or board_meta.get("author_session")):
                        print("警告: 无作者会话 ID，续评仅按 CLI 和模型厂商排除自审。", file=sys.stderr)
                    bind_sessions(state_root, main_root, rev_cfg, seat_names, locked_author_cli,
                                  locked_author_vendor, author_session or board_meta.get("author_session") or "")
                    board_meta["with_context"] = True
                validate_roster_egress_ambiguity(
                    rev_cfg,
                    inherited_public_egress,
                    [*seat_names, *fallback_names],
                    explicit_config_path=cfg_path,
                )
                if kind == "code":
                    resolve_locked_snapshot_type(
                        alias=alias,
                        board_dir=board_dir,
                        board_meta=board_meta,
                        cur_round=cur_round,
                        next_round=next_round,
                        reuse_aborted_round=reuse_aborted_round,
                        requested_snapshot_type=snapshot_type,
                    )
                    resolved_base = resolve_round_code_base(
                        alias=alias,
                        live_top=live_top,
                        board_dir=board_dir,
                        board_meta=board_meta if had_locked_board_json else None,
                        had_board_json=had_locked_board_json,
                        cur_round=cur_round,
                        next_round=next_round,
                        reuse_aborted_round=reuse_aborted_round,
                        snapshot_type=snapshot_type,
                        cleaned_base_arg=vargs.cleaned_base_arg,
                        raw_head_arg=vargs.raw_head_arg,
                        allow_base_change=vargs.allow_base_change,
                    )
            except (ValueError, SnapshotError) as exc:
                rollback_new_board_dir = not had_board_json and not had_locked_board_json
                print(f"错误: {exc}", file=sys.stderr)
                return 2

            if had_locked_board_json:
                merged_oos = list(board_meta.get("out_of_scope") or [])
                for item in out_of_scope_new:
                    if item not in merged_oos:
                        merged_oos.append(item)
                board_meta["out_of_scope"] = merged_oos
                board_meta["max_rounds"] = max_rounds
                board_meta["source_worktree"] = str(live_top)
                if args.require_clean is not None:
                    board_meta["require_clean"] = int(args.require_clean)
                if author_cli:
                    board_meta["author_cli"] = author_cli
                if author_model:
                    board_meta["author_model"] = author_model
                    board_meta["author_vendor"] = derive_vendor(author_model)
                if author_session:
                    board_meta["author_session"] = author_session

            decision_mode = normalize_decision_mode(
                getattr(args, "decision_mode", None),
                attended_flag=bool(getattr(args, "attended", False)),
                fallback=str(board_meta.get("decision_mode") or "auto"),
            )
            board_meta["decision_mode"] = decision_mode

            round_dir = board_dir / f"round-{next_round:02d}"
            round_input_dir = round_dir / "input"
            if round_dir.exists() and not reuse_aborted_round:
                # Check if `round_dir` is an interrupted orphan round from an earlier `open` crash before `board.json` persisted!
                orphan_rfile = round_dir / "round.json"
                is_orphan_round = False
                if not (round_dir / ".closed").exists():
                    if pending_marker.is_file():
                        p_info = read_json(pending_marker)
                        if p_info.get("board_id") == board_id and int(p_info.get("pending_round") or 0) == next_round:
                            is_orphan_round = True
                    if orphan_rfile.is_file():
                        o_rmeta = read_json(orphan_rfile)
                        if o_rmeta.get("board_id") == board_id and int(o_rmeta.get("round") or 0) == next_round:
                            is_orphan_round = True
                if is_orphan_round:
                    orphan_wt = canonical_snapshot_worktree(state_root, board_id, next_round)
                    cleanup_snapshot_worktree(main_root, orphan_wt, orphan_wt, trusted_worktrees_root=wt_base)
                    shutil.rmtree(round_dir, ignore_errors=True)

            created_round_dir = not round_dir.exists()
            if reuse_aborted_round and round_input_dir.exists():
                shutil.rmtree(round_input_dir, ignore_errors=True)
            elif not reuse_aborted_round and round_dir.exists() and any(round_dir.iterdir()):
                print(f"错误: 轮次目录已存在且不可覆盖: {round_dir}", file=sys.stderr)
                return 2

            atomic_write_json(pending_marker, {"board_id": board_id, "pending_round": next_round, "started_at": utc_now_iso()})

            try:
                snapshot = create_round_snapshot(
                    kind=kind,
                    snapshot_type=snapshot_type,
                    live_top=live_top,
                    main_root=main_root,
                    state_root=state_root,
                    board_id=board_id,
                    round_num=next_round,
                    round_input_dir=round_input_dir,
                    plan_paths=plan_paths,
                    base_ref=resolved_base.effective_base_ref if (kind == "code" and resolved_base is not None) else "origin/main",
                    head_ref=vargs.raw_head_arg,
                    allow_dirty=bool(args.allow_dirty),
                    max_inline_bytes=vargs.max_inline_bytes,
                    allow_truncated=True if kind == "plan" else vargs.allow_truncated,
                    exclude_rel_prefixes=exclude_prefixes,
                )
            except (DirtyWorktreeError, InlineLimitExceededError, SnapshotError, OSError) as exc:
                canonical_wt = canonical_snapshot_worktree(state_root, board_id, next_round)
                cleanup_snapshot_worktree(main_root, canonical_wt, canonical_wt, trusted_worktrees_root=wt_base)
                if created_round_dir and round_dir.exists():
                    shutil.rmtree(round_dir, ignore_errors=True)
                if pending_marker.exists():
                    pending_marker.unlink()
                rollback_new_board_dir = not had_board_json and not had_locked_board_json and not (board_dir / "board.json").exists()
                print(f"错误: {exc}", file=sys.stderr)
                return 2

            ensure_private_dir(round_dir)
            for sub in ("reviews", "logs", "late", "input"):
                ensure_private_dir(round_dir / sub)

            reg_info = register_board(
                board_dir=board_dir,
                alias=alias,
                repo_root=main_root,
                kind=kind,
                forced_board_id=board_id,
                state_root=state_root,
            )
            board_id = str(reg_info["board_id"])
            board_meta["board_id"] = board_id

            deferred_md = (board_dir / "deferred.md").read_text(encoding="utf-8") if (board_dir / "deferred.md").is_file() else ""
            history_md = (board_dir / "history.md").read_text(encoding="utf-8") if (board_dir / "history.md").is_file() else ""
            prior_late, newly_ingested_late = _collect_uningested_late_notes(
                board_dir,
                next_round - 1,
                list(board_meta.get("ingested_late_files") or []),
            )

            request_md_text = build_request_markdown(
                board_meta=board_meta,
                round_num=next_round,
                snapshot=snapshot,
                deferred_md=deferred_md,
                history_md=history_md,
                prior_late_notes=prior_late,
                extra_probe_instruction=args.probe_instruction or "",
            )
            request_md_path = round_input_dir / "request.md"
            atomic_write_text(request_md_path, request_md_text, mode=0o600)

            hits = _scan_round_inputs(request_md_text, snapshot.get("full_scan_sources") or [])
            bypassed = False
            if hits and args.skip_scan:
                if kind == "code" and not args.i_know:
                    print(
                        "错误: code 模式命中隐私扫描规则；默认禁止跳过（如确认安全，必须同时传 `--skip-scan --i-know`）。",
                        file=sys.stderr,
                    )
                else:
                    bypassed = True
                    print(
                        f"警告: 已通过 --skip-scan 强制放行 {len(hits)} 处隐私扫描命中，已记录至 round.json！",
                        file=sys.stderr,
                    )

            author_vendor = str(board_meta.get("author_vendor") or "unknown")
            board_author_cli = str(board_meta.get("author_cli") or "")
            seats_roster: list[dict[str, Any]] = []
            for idx, sname in enumerate(seat_names, start=1):
                scfg = rev_cfg["seats"][sname]
                is_dsh = scfg.get("kind") == "dsh"
                same_cli = is_same_cli_seat(sname, scfg, board_author_cli)
                rec = build_seat_record(
                    seat_id=f"seat-{idx:02d}",
                    seat_key=sname,
                    display_name=sname,
                    origin="headless",
                    model=scfg.get("model"),
                    author_vendor=author_vendor,
                    egress=validate_egress_value(scfg["egress"], f"seats.{sname}.egress"),
                    delivered=snapshot["delivered_default"],
                    same_cli=same_cli,
                    extra={"author_vendor": author_vendor, "timeout_sec": seat_timeout(rev_cfg, sname)},
                )
                if contextual:
                    rec["session_fingerprint"] = fingerprint(rev_cfg["review_sessions"][sname])
                build_launch_spec(rec, scfg)
                if same_cli:
                    print(f"警告: 席位 `{sname}` 与作者使用同一 CLI ({board_author_cli})，记为 peer，不计入跨厂商独立票。", file=sys.stderr)
                elif kind == "plan" and rec["independence"] == "peer" and author_vendor != "unknown" and not is_dsh:
                    print(f"警告: 席位 `{sname}` ({rec['model'] or 'unpinned'}) 与作者同源或未钉模型，记为 peer。", file=sys.stderr)
                seats_roster.append(rec)

            canonical_wt = canonical_snapshot_worktree(state_root, board_id, next_round)
            blocked_by_privacy = bool(hits) and not bypassed
            if blocked_by_privacy:
                cleanup_snapshot_worktree(main_root, canonical_wt, canonical_wt, trusted_worktrees_root=wt_base)
                shutil.rmtree(round_input_dir, ignore_errors=True)
                round_input_dir.mkdir(parents=True, exist_ok=True)
            else:
                board_meta["ingested_late_files"] = list(board_meta.get("ingested_late_files") or []) + newly_ingested_late

            expect_ext = max(0, int(args.expect or 0))
            join_grace = float(args.join_grace) if args.join_grace is not None else 0.0
            if args.timeout is not None:
                timeout_mode = "explicit"
                timeout_sec = int(args.timeout)
                timeout_warnings = explicit_timeout_warnings(rev_cfg, seat_names, timeout_sec, fallback_names)
            else:
                timeout_mode = "auto"
                timeout_sec = compute_round_budget(rev_cfg, seat_names, fallback_names, join_grace_sec=join_grace)
                timeout_warnings = []
            for warn in timeout_warnings:
                print(f"警告: {warn}", file=sys.stderr)
            provisional_deadline = datetime.now(timezone.utc).timestamp() + timeout_sec

            prior_clean_streak = (
                0
                if (kind == "code" and resolved_base is not None and resolved_base.base_sha_changed)
                else int(board_meta.get("clean_streak", 0))
            )

            round_meta: dict[str, Any] = {
                "board_id": board_id,
                "round": next_round,
                "status": "aborted:privacy" if blocked_by_privacy else "open",
                "kind": kind,
                "source_worktree": str(live_top),
                "prior_clean_streak": prior_clean_streak,
                "snapshot_type": snapshot["snapshot_type"],
                "snapshot_id": snapshot["snapshot_id"],
                "snapshot_sha256": snapshot["snapshot_sha256"],
                "base_sha": snapshot.get("base_sha"),
                "head_sha": snapshot.get("head_sha"),
                "reviewed_head_sha": snapshot.get("reviewed_head_sha"),
                "endorsement_scope": snapshot["endorsement_scope"],
                "delivered_default": snapshot["delivered_default"],
                "payload_bytes": snapshot["payload_bytes"],
                "max_inline_bytes": snapshot["max_inline_bytes"],
                "snapshot_worktree": None if blocked_by_privacy else snapshot["snapshot_worktree"],
                "changed_files": snapshot["changed_files"],
                "reviewers_config": str(cfg_path) if cfg_path else None,
                "fallback_seats": fallback_names,
                "fallback_egress": {
                    fb: validate_egress_value(rev_cfg["seats"][fb]["egress"], f"seats.{fb}.egress")
                    for fb in fallback_names
                    if fb in (rev_cfg.get("seats") or {})
                },
                "fallback_triggered": False,
                "expect_external": expect_ext,
                "join_grace_sec": join_grace,
                "scheduling_version": SCHEDULING_VERSION,
                "window_generation": 0,
                "timeout_mode": timeout_mode,
                "timeout_sec": timeout_sec,
                "round_budget_sec": timeout_sec,
                "timeout_warnings": timeout_warnings,
                "deadline": epoch_to_iso(provisional_deadline, millis=False),
                "dispatch_started_at": None,
                "dispatch_started_epoch": None,
                "deadline_epoch": None,
                "sealed": blocked_by_privacy,
                "decision_mode": decision_mode,
                "wakeup_mode": getattr(args, "wakeup", "queue"),
                "seal_generation": 1,
                "sealed_at": utc_now_iso() if blocked_by_privacy else None,
                "consumed_by": None,
                "privacy_scan": {
                    "scanned_at": utc_now_iso(),
                    "passed": len(hits) == 0,
                    "bypassed": bypassed,
                    "hits": hits,
                },
                "seats": seats_roster,
                **({"with_context": True} if contextual else {}),
                "late_tickets": {},
                "late_submissions": [],
                "created_at": utc_now_iso(),
            }
            if kind == "code" and resolved_base is not None:
                round_meta["base_ref"] = resolved_base.display_base_ref
                round_meta["effective_base_ref"] = resolved_base.effective_base_ref
                round_meta["effective_base_sha"] = snapshot.get("effective_base_sha")
                round_meta["head_anc_sha"] = snapshot.get("head_anc_sha")
                if resolved_base.base_changed_from is not None:
                    round_meta["base_changed_from"] = resolved_base.base_changed_from

            if not (blocked_by_privacy and had_locked_board_json):
                board_meta["pinned_seats"] = new_pinned_seats
                if kind == "code" and resolved_base is not None:
                    if not blocked_by_privacy:
                        board_meta["snapshot_type"] = snapshot_type
                        board_meta["targets"] = {
                            "base": resolved_base.display_base_ref,
                            "base_sha": snapshot.get("base_sha"),
                            "effective_base_sha": snapshot.get("effective_base_sha"),
                            "head_anc_sha": snapshot.get("head_anc_sha"),
                            "head": vargs.raw_head_arg,
                        }
                        if resolved_base.base_sha_changed:
                            board_meta["clean_streak"] = 0
                        if not had_locked_board_json:
                            board_meta["explicit_id"] = explicit_id
                            if not explicit_id and default_alias_key:
                                board_meta["default_alias_key"] = default_alias_key
                        elif matched_legacy_default and not explicit_id and default_alias_key:
                            board_meta["explicit_id"] = False
                            board_meta["default_alias_key"] = default_alias_key
                    else:
                        board_meta["targets"] = {
                            "base": resolved_base.display_base_ref,
                            "head": vargs.raw_head_arg,
                        }
                        board_meta["explicit_id"] = explicit_id
                        if not explicit_id and default_alias_key:
                            board_meta["default_alias_key"] = default_alias_key

            if blocked_by_privacy:
                generated_gate_token = None
                if prev_rmeta.get("author_gate_token"):
                    round_meta["author_gate_token"] = str(prev_rmeta["author_gate_token"])
            else:
                generated_gate_token = ensure_round_gate_token(board_meta, round_meta)
            board_meta["current_round"] = next_round
            board_meta["updated_at"] = utc_now_iso()
            if not blocked_by_privacy:
                write_dispatch_config_snapshot(state_root, board_id, next_round, rev_cfg)
            atomic_write_json(round_dir / "round.json", round_meta)
            atomic_write_json(board_dir / "board.json", board_meta)
            if pending_marker.exists():
                try:
                    pending_marker.unlink()
                except OSError:
                    pass
    finally:
        if rollback_new_board_dir and board_dir.is_dir() and not (board_dir / "board.json").exists():
            lock_f = board_dir / ".lock"
            if lock_f.exists():
                try:
                    lock_f.unlink()
                except OSError:
                    pass
            if not had_board_dir and not any(board_dir.iterdir()):
                shutil.rmtree(board_dir, ignore_errors=True)
            if not had_reviews_base and reviews_base.is_dir() and not any(reviews_base.iterdir()):
                shutil.rmtree(reviews_base, ignore_errors=True)
            if not had_reviews_parent and reviews_base.parent.is_dir() and not any(reviews_base.parent.iterdir()):
                shutil.rmtree(reviews_base.parent, ignore_errors=True)

    if blocked_by_privacy:
        print(f"隐私闸门拦截: 快照内容命中 {len(hits)} 处敏感模式，已清理快照并中止本轮（修复后可直接重新运行 open）：", file=sys.stderr)
        for h in hits[:20]:
            print(f"  - {h['source']}:{h['line']} [{h['rule']}]: {h['excerpt']}", file=sys.stderr)
        return 2

    truncation_warning: str | None = None
    if str(snapshot["delivered_default"]).startswith("truncated:"):
        rec_bytes = ((int(snapshot["payload_bytes"]) // 100_000) + 1) * 100_000
        truncation_warning = (
            f"内联载荷 ({snapshot['payload_bytes']} 字节) 超出上限 ({snapshot['max_inline_bytes']} 字节)，"
            f"交付范围降级为 {snapshot['delivered_default']}（在 code 模式下截断席位不计入跨厂商独立 CR 法定票；"
            f"如需全量内联可传 `--max-inline-bytes {rec_bytes}`）。"
        )
        print(f"警告: {truncation_warning}", file=sys.stderr)

    from .web_server import ensure_board_server, maybe_open_board_browser

    srv = ensure_board_server(state_root, board_id)
    board_url = srv.get("url")
    if decision_mode == "attended" and board_url and not bool(getattr(args, "no_browser", False)):
        maybe_open_board_browser(board_url)

    out_payload: dict[str, Any] = {
        "board_id": board_id,
        "alias": alias,
        "round": next_round,
        **mode_summary(board_meta, round_meta),
        "board_url": board_url,
        "kind": kind,
        "snapshot_type": snapshot["snapshot_type"],
        "snapshot_id": snapshot["snapshot_id"],
        "board_dir": str(board_dir),
        "request_md": str(request_md_path),
        "snapshot_worktree": snapshot["snapshot_worktree"],
        "seats": [s["seat_id"] + ":" + s["display_name"] for s in seats_roster],
        **({"with_context": True} if contextual else {}),
        "pinned_seats": list(board_meta.get("pinned_seats") or []),
        "fallback_seats": fallback_names,
        "delivered_default": snapshot["delivered_default"],
        "payload_bytes": snapshot["payload_bytes"],
        "max_inline_bytes": snapshot["max_inline_bytes"],
        "timeout_mode": timeout_mode,
        "round_budget_sec": timeout_sec,
    }
    if kind == "code" and resolved_base is not None:
        out_payload["base_ref"] = resolved_base.display_base_ref
        out_payload["base_sha"] = snapshot.get("base_sha")
        out_payload["effective_base_sha"] = snapshot.get("effective_base_sha")
    if truncation_warning is not None:
        out_payload["truncation_warning"] = truncation_warning
    if generated_gate_token:
        out_payload["author_gate_token"] = generated_gate_token
    print(json.dumps(out_payload, ensure_ascii=False, indent=2))
    return 0
