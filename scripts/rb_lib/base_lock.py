"""Cross-round full-diff base locking, stable code default alias discovery, and pinned_seats guards."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from typing import Any

from .locks import read_json
from .snapshots import (
    DEFAULT_MAX_INLINE_BYTES,
    SnapshotError,
    _run_git,
    get_current_head_sha,
    is_commit_ancestor,
    is_head_relative_ref,
    resolve_commit_sha,
    resolve_merge_base_sha,
    try_resolve_merge_base_sha,
)


def slugify_segment(raw: str) -> str:
    return re.sub(r"\.{2,}", "-", re.sub(r"[^A-Za-z0-9._-]+", "-", raw)).strip(".-")


@dataclass(frozen=True)
class ValidatedOpenArgs:
    max_inline_bytes: int
    raw_base_arg: str | None
    cleaned_base_arg: str | None
    raw_head_arg: str
    allow_base_change: bool
    allow_truncated: bool
    allow_seat_drop: bool
    explicit_seats: list[str] | None


def validate_open_args(args: argparse.Namespace, kind: str) -> ValidatedOpenArgs:
    raw_max = getattr(args, "max_inline_bytes", DEFAULT_MAX_INLINE_BYTES)
    max_inline_bytes = DEFAULT_MAX_INLINE_BYTES if raw_max is None else int(raw_max)
    if max_inline_bytes <= 0:
        raise ValueError("--max-inline-bytes 必须为正整数")

    allow_base_change = bool(getattr(args, "allow_base_change", False))
    allow_truncated = bool(getattr(args, "allow_truncated", False))
    allow_seat_drop = bool(getattr(args, "allow_seat_drop", False))

    raw_base = getattr(args, "base", None)
    cleaned_base: str | None = None
    if raw_base is not None:
        cleaned_base = str(raw_base).strip()
        if kind == "code" and (not cleaned_base or cleaned_base.startswith("-")):
            raise ValueError(f"非法的 base 引用 {raw_base!r}（不得为空或以 '-' 开头）")

    raw_head_val = getattr(args, "head", None)
    raw_head = "HEAD" if raw_head_val is None else str(raw_head_val).strip()
    if kind == "code" and (not raw_head or raw_head.startswith("-")):
        raise ValueError(f"非法的 head 引用 {raw_head_val!r}（不得为空或以 '-' 开头）")

    if allow_base_change and kind != "code":
        raise ValueError("--allow-base-change 仅适用于 --code 模式。")
    if allow_base_change and raw_base is None:
        raise ValueError("--allow-base-change 必须配合显式 --base <新基准> 使用。")

    explicit_seats: list[str] | None = None
    raw_seats = getattr(args, "seats", None)
    if raw_seats is not None:
        explicit_seats = list(dict.fromkeys(s.strip() for s in str(raw_seats).split(",") if s.strip()))
        if not explicit_seats:
            raise ValueError("至少需要配置一个有效的评审席位")

    return ValidatedOpenArgs(
        max_inline_bytes=max_inline_bytes,
        raw_base_arg=None if raw_base is None else str(raw_base),
        cleaned_base_arg=cleaned_base,
        raw_head_arg=raw_head or "HEAD",
        allow_base_change=allow_base_change,
        allow_truncated=allow_truncated,
        allow_seat_drop=allow_seat_drop,
        explicit_seats=explicit_seats,
    )


def derive_current_branch_slug(live_top: Path) -> str:
    res = _run_git(live_top, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch_raw = res.stdout.decode("utf-8", "replace").strip() if res.returncode == 0 else ""
    return slugify_segment(branch_raw or "detached") or "detached"


def build_code_default_alias_and_key(live_top: Path, snapshot_type: str, raw_head_arg: str) -> tuple[str, str]:
    branch = derive_current_branch_slug(live_top)
    h_short = slugify_segment(raw_head_arg)[:12] or "head"
    alias = f"{branch}-{snapshot_type}-{h_short}"
    key = f"code:{branch}:{snapshot_type}:{h_short}"
    return alias, key


def _latest_round_meta(board_dir: Path, upto_round: int) -> dict[str, Any] | None:
    for rnum in range(int(upto_round), 0, -1):
        rfile = board_dir / f"round-{rnum:02d}" / "round.json"
        if rfile.is_file():
            try:
                return read_json(rfile)
            except Exception:
                continue
    return None


def _latest_settled_round_meta(board_dir: Path, cur_round: int, reuse_aborted_round: bool) -> dict[str, Any] | None:
    upper = (cur_round - 1) if reuse_aborted_round else cur_round
    for rnum in range(int(upper), 0, -1):
        rdir = board_dir / f"round-{rnum:02d}"
        rfile = rdir / "round.json"
        if rfile.is_file():
            try:
                rmeta = read_json(rfile)
                if rmeta.get("status") != "aborted:privacy":
                    return rmeta
            except Exception:
                continue
    return None


def discover_default_code_alias(
    *,
    reviews_base: Path,
    main_root: Path,
    live_top: Path,
    snapshot_type: str,
    raw_head_arg: str,
) -> tuple[str, str, bool]:
    """Return `(alias, default_alias_key, matched_legacy)` when `--id` is omitted in `code` mode."""
    primary_alias, default_key = build_code_default_alias_and_key(live_top, snapshot_type, raw_head_arg)
    branch = derive_current_branch_slug(live_top)
    h_short = slugify_segment(raw_head_arg)[:12] or "head"

    key_matches: list[str] = []
    legacy_matches: list[str] = []
    if reviews_base.is_dir():
        for cand_dir in sorted(reviews_base.iterdir()):
            bfile = cand_dir / "board.json"
            if not cand_dir.is_dir() or not bfile.is_file():
                continue
            try:
                bmeta = read_json(bfile)
            except Exception:
                continue
            if bmeta.get("repo_root") != str(main_root) or bmeta.get("kind") != "code":
                continue
            if not bmeta.get("explicit_id") and bmeta.get("default_alias_key") == default_key:
                key_matches.append(cand_dir.name)
                continue
            if "default_alias_key" in bmeta or bmeta.get("explicit_id"):
                continue
            targets = bmeta.get("targets")
            if not isinstance(targets, dict):
                continue
            if str(targets.get("head") or "HEAD") != raw_head_arg:
                continue
            cur_r = int(bmeta.get("current_round") or 0)
            b_snap = bmeta.get("snapshot_type")
            if not b_snap and cur_r >= 1:
                latest_rm = _latest_round_meta(cand_dir, cur_r)
                b_snap = (latest_rm or {}).get("snapshot_type")
            if b_snap and b_snap != snapshot_type:
                continue
            b_short = slugify_segment(str(targets.get("base") or "origin/main"))[:12] or "base"
            expected_legacy = f"{branch}-{b_short}-{h_short}"
            if cand_dir.name == expected_legacy or re.fullmatch(
                re.escape(expected_legacy) + r"-(?:[0-9a-f]{8}|\d{9,})",
                cand_dir.name,
            ):
                legacy_matches.append(cand_dir.name)

    if len(key_matches) == 1:
        return key_matches[0], default_key, False
    if len(key_matches) > 1:
        raise ValueError(f"当前分支存在多个同键默认 code 讨论区 {key_matches}，请显式传入 `--id <alias>`。")
    if len(legacy_matches) == 1:
        return legacy_matches[0], default_key, True
    if len(legacy_matches) > 1:
        raise ValueError(f"当前分支存在多个旧版默认 code 讨论区 {legacy_matches}，请显式传入 `--id <alias>` 指定目标讨论区。")

    # 0 matches: ensure primary_alias is not already occupied by an explicit `--id` or different `snapshot_type` board
    cand_primary = reviews_base / primary_alias / "board.json"
    if cand_primary.is_file():
        try:
            occ = read_json(cand_primary)
        except Exception:
            occ = {}
        if occ.get("repo_root") == str(main_root) and (
            occ.get("explicit_id") or occ.get("kind") != "code" or (occ.get("snapshot_type") and occ.get("snapshot_type") != snapshot_type)
        ):
            short_h = hashlib.sha256(default_key.encode("utf-8")).hexdigest()[:8]
            return f"{primary_alias}-{short_h}", default_key, False
    return primary_alias, default_key, False


def resolve_pinned_seats(
    *,
    alias: str,
    existing_board_meta: dict[str, Any] | None,
    explicit_seats: list[str] | None,
    allow_seat_drop: bool,
) -> tuple[list[str] | None, list[str]]:
    """Return `(effective_explicit_seats, new_pinned_seats)` enforcing cross-round seat pinning."""
    if existing_board_meta is None:
        if allow_seat_drop:
            raise ValueError(f"讨论区 '{alias}' 为首次开启（Round 01），无需使用 --allow-seat-drop；请核对 --id 是否拼写正确。")
        new_pinned = list(explicit_seats) if explicit_seats is not None else []
        return explicit_seats, new_pinned

    prev_pinned = [str(s) for s in (existing_board_meta.get("pinned_seats") or []) if str(s).strip()]
    if allow_seat_drop:
        if not prev_pinned:
            raise ValueError(f"讨论区 '{alias}' 当前未锁定任何必选席位，无需使用 --allow-seat-drop。")
        if explicit_seats is not None:
            return list(explicit_seats), list(explicit_seats)
        return None, []

    if explicit_seats is None:
        if prev_pinned:
            return list(prev_pinned), list(prev_pinned)
        return None, []

    if not prev_pinned:
        return list(explicit_seats), list(explicit_seats)

    dropped = [s for s in prev_pinned if s not in explicit_seats]
    if dropped:
        suggested = ",".join([*prev_pinned, *(s for s in explicit_seats if s not in prev_pinned)])
        raise ValueError(
            f"讨论区 '{alias}' 已锁定必选评审席位 {prev_pinned}，但当前 --seats {explicit_seats} 移除了 {dropped}。\n"
            "严禁因中途某轮配额耗尽或限流在后续轮次踢出已指定席位（额度随时会刷新）；"
            f"请省略 --seats 自动沿用原席位，或在保留全部必选席位的基础上追加席位（如 `--seats {suggested}`）并配合 fallback_seats 自动补位。"
            "仅当用户明确要求更换评审阵容时才可显式追加 `--allow-seat-drop`。"
        )
    return list(explicit_seats), list(prev_pinned)


def resolve_locked_snapshot_type(
    *,
    alias: str,
    board_dir: Path,
    board_meta: dict[str, Any],
    cur_round: int,
    next_round: int,
    reuse_aborted_round: bool,
    requested_snapshot_type: str,
) -> str:
    if next_round < 2:
        return requested_snapshot_type
    locked = str(board_meta.get("snapshot_type") or "").strip()
    if not locked:
        prev_settled = _latest_settled_round_meta(board_dir, cur_round, reuse_aborted_round)
        locked = str((prev_settled or {}).get("snapshot_type") or "").strip()
    if locked and locked != requested_snapshot_type:
        raise ValueError(
            f"讨论区 '{alias}' 首轮快照类型为 `{locked}`，不能跨轮混用 `{requested_snapshot_type}`；请通过 `--id` 指定新讨论区。"
        )
    return requested_snapshot_type


@dataclass(frozen=True)
class ResolvedCodeBase:
    effective_base_ref: str
    display_base_ref: str
    base_sha_changed: bool
    base_changed_from: dict[str, Any] | None


def resolve_round_code_base(
    *,
    alias: str,
    live_top: Path,
    board_dir: Path,
    board_meta: dict[str, Any] | None,
    had_board_json: bool,
    cur_round: int,
    next_round: int,
    reuse_aborted_round: bool,
    snapshot_type: str,
    cleaned_base_arg: str | None,
    raw_head_arg: str,
    allow_base_change: bool,
) -> ResolvedCodeBase:
    if next_round == 1:
        if allow_base_change:
            raise ValueError(f"讨论区 '{alias}' 为首次开启（Round 01），无需使用 --allow-base-change；请核对 --id 是否拼写正确。")
        prev_t = (board_meta or {}).get("targets")
        fallback_base = str(prev_t.get("base") or "origin/main") if isinstance(prev_t, dict) else "origin/main"
        eff = cleaned_base_arg if cleaned_base_arg is not None else fallback_base
        return ResolvedCodeBase(effective_base_ref=eff, display_base_ref=eff, base_sha_changed=False, base_changed_from=None)

    assert board_meta is not None
    prev_targets = board_meta.get("targets") if isinstance(board_meta.get("targets"), dict) else {}
    prev_settled = _latest_settled_round_meta(board_dir, cur_round, reuse_aborted_round)

    curr_head_sha = (
        resolve_commit_sha(live_top, raw_head_arg, "head")
        if snapshot_type == "commits"
        else get_current_head_sha(live_top)
    )

    locked_base_ref = str(prev_targets.get("base") or "origin/main").strip()
    locked_base_sha = str(prev_targets.get("base_sha") or (prev_settled or {}).get("base_sha") or "").strip()
    if not locked_base_sha:
        locked_base_sha = resolve_commit_sha(live_top, locked_base_ref, "base")

    prev_settled_head_sha = str((prev_settled or {}).get("head_sha") or "").strip() or curr_head_sha
    history_rewritten = not is_commit_ancestor(live_top, prev_settled_head_sha, curr_head_sha)
    if history_rewritten and not allow_base_change:
        raise ValueError(
            f"讨论区 '{alias}' 检测到当前分支历史已变基或重写"
            f"（上一轮目标提交 {prev_settled_head_sha[:12]} 不再是当前目标 {curr_head_sha[:12]} 的祖先）；"
            "为防止静默混入上游或兄弟分支提交，请显式传入 `--base <新基准> --allow-base-change`（将更新锁定基准并重置连续 clean 计数）。"
        )
    if "head_anc_sha" in prev_targets:
        raw_h_anc = prev_targets.get("head_anc_sha")
        locked_head_anc_sha: str | None = str(raw_h_anc) if raw_h_anc else None
    else:
        locked_head_anc_sha = try_resolve_merge_base_sha(live_top, locked_base_sha, prev_settled_head_sha)

    locked_effective_base_sha = str(prev_targets.get("effective_base_sha") or "").strip()
    if not locked_effective_base_sha:
        if snapshot_type == "commits":
            locked_effective_base_sha = resolve_merge_base_sha(live_top, locked_base_sha, prev_settled_head_sha)
        else:
            locked_effective_base_sha = locked_base_sha

    if snapshot_type == "commits":
        def _anc(sha: str) -> str:
            return resolve_merge_base_sha(live_top, sha, curr_head_sha)

        if cleaned_base_arg is None:
            if is_head_relative_ref(locked_base_ref):
                resolve_commit_sha(live_top, locked_effective_base_sha, "base")
                if _anc(locked_effective_base_sha) != locked_effective_base_sha:
                    raise ValueError(
                        f"讨论区 '{alias}' 检测到分支已变基（原锁定分叉提交 {locked_effective_base_sha[:12]} 不再是当前 HEAD 的祖先）；"
                        "请显式传入 `--base <新基准> --allow-base-change` 确认切换基准。"
                    )
                return ResolvedCodeBase(locked_effective_base_sha, locked_base_ref, False, None)
            try:
                ref_now_sha = resolve_commit_sha(live_top, locked_base_ref, "base")
            except SnapshotError:
                ref_now_sha = None
            if ref_now_sha is not None:
                now_anc = _anc(ref_now_sha)
                if now_anc != locked_effective_base_sha:
                    raise ValueError(
                        f"讨论区 '{alias}' 检测到当前分支相对 `{locked_base_ref}` 已变基"
                        f"（共同祖先从 {locked_effective_base_sha[:12]} 变为 {now_anc[:12]}）；"
                        f"为防止混入上游提交或静默换基，请显式执行 `--base {locked_base_ref} --allow-base-change`。"
                    )
                return ResolvedCodeBase(locked_base_ref, locked_base_ref, False, None)
            resolve_commit_sha(live_top, locked_effective_base_sha, "base")
            if _anc(locked_effective_base_sha) != locked_effective_base_sha:
                raise ValueError(
                    f"讨论区 '{alias}' 原基准引用 `{locked_base_ref}` 已不存在且分支已变基；请显式传 `--base <新基准> --allow-base-change`。"
                )
            return ResolvedCodeBase(locked_effective_base_sha, locked_base_ref, False, None)

        cand_base_sha = resolve_commit_sha(live_top, cleaned_base_arg, "base")
        cand_eff_sha = _anc(cand_base_sha)
        if not allow_base_change:
            if cand_eff_sha == locked_effective_base_sha:
                return ResolvedCodeBase(cleaned_base_arg, locked_base_ref, False, None)
            raise ValueError(
                f"讨论区 '{alias}' 已锁定有效基准提交 {locked_effective_base_sha[:12]}（首轮 `--base {locked_base_ref}`），"
                f"但当前 `--base {cleaned_base_arg}` 的有效基准为 {cand_eff_sha[:12]}。\n"
                "为确保每轮均对最新完整全量 diff 进行评审（严禁将 --base 漂移为上一轮 HEAD 退化为局部增量 diff），跨轮复审默认锁定基准：\n"
                f"- 常规修复复审：请省略 `--base`（自动沿用锁定基准 {locked_effective_base_sha[:12]}），或传回原基准；\n"
                "- 变基（rebase）切换新基准：请显式追加 `--allow-base-change`（将更新锁定基准并重置连续 clean 计数）。"
            )
        changed = cand_eff_sha != locked_effective_base_sha or history_rewritten
        changed_from = (
            {
                "base": locked_base_ref,
                "base_sha": locked_base_sha,
                "effective_base_sha": locked_effective_base_sha,
                "prev_head_sha": prev_settled_head_sha,
            }
            if changed
            else None
        )
        return ResolvedCodeBase(cleaned_base_arg, cleaned_base_arg, changed, changed_from)

    # snapshot_type == "worktree" (two-dot diff against base_sha)
    def _try_anc(sha: str) -> str | None:
        return try_resolve_merge_base_sha(live_top, sha, curr_head_sha)

    if cleaned_base_arg is None:
        resolve_commit_sha(live_top, locked_effective_base_sha, "base")
        cur_lock_anc = _try_anc(locked_effective_base_sha)
        if cur_lock_anc != locked_head_anc_sha:
            raise ValueError(
                f"讨论区 '{alias}' 检测到当前分支历史已变基（与锁定基准 {locked_effective_base_sha[:12]} 的共同祖先发生变化）；"
                "请显式传 `--base <新基准> --allow-base-change` 确认更新基准。"
            )
        if not is_head_relative_ref(locked_base_ref):
            try:
                ref_now_sha = resolve_commit_sha(live_top, locked_base_ref, "base")
            except SnapshotError:
                ref_now_sha = None
            if ref_now_sha is not None:
                if _try_anc(ref_now_sha) != cur_lock_anc:
                    raise ValueError(
                        f"讨论区 '{alias}' 检测到当前分支已变基至 `{locked_base_ref}` 新分叉点；"
                        f"请显式执行 `--base {locked_base_ref} --allow-base-change`。"
                    )
                eff_ref = locked_base_ref if ref_now_sha == locked_effective_base_sha else locked_effective_base_sha
                return ResolvedCodeBase(eff_ref, locked_base_ref, False, None)
        return ResolvedCodeBase(locked_effective_base_sha, locked_base_ref, False, None)

    cand_base_sha = resolve_commit_sha(live_top, cleaned_base_arg, "base")
    cand_anc = _try_anc(cand_base_sha)
    cur_lock_anc = _try_anc(locked_effective_base_sha)
    locked_ref_now_sha: str | None = None
    if not is_head_relative_ref(locked_base_ref):
        try:
            locked_ref_now_sha = resolve_commit_sha(live_top, locked_base_ref, "base")
        except SnapshotError:
            locked_ref_now_sha = None

    if not allow_base_change:
        if cand_base_sha == locked_effective_base_sha and cand_anc == locked_head_anc_sha:
            return ResolvedCodeBase(cleaned_base_arg, locked_base_ref, False, None)
        if (
            cand_base_sha != locked_effective_base_sha
            and not is_head_relative_ref(cleaned_base_arg)
            and locked_ref_now_sha is not None
            and cand_base_sha == locked_ref_now_sha
            and is_commit_ancestor(live_top, locked_effective_base_sha, cand_base_sha)
            and cand_anc == cur_lock_anc == locked_head_anc_sha
        ):
            return ResolvedCodeBase(locked_effective_base_sha, locked_base_ref, False, None)
        raise ValueError(
            f"讨论区 '{alias}' (worktree 模式) 已锁定两点比较基准 {locked_effective_base_sha[:12]}（首轮 `--base {locked_base_ref}`），"
            f"当前传入 `--base {cleaned_base_arg}` 解析为 {cand_base_sha[:12]}（或分支已发生变基）。\n"
            "为确保每轮对最新完整全量 diff 进行评审、防止丢失已提交改动或混入其他分支差异：\n"
            "- 若未变基、仅希望沿用首轮锁定基准：请省略 `--base`；\n"
            "- 若已变基或确需切换两点比较基准：请显式追加 `--allow-base-change`（将更新基准并重置连续 clean 计数）。"
        )

    changed = cand_base_sha != locked_effective_base_sha or cand_anc != locked_head_anc_sha or history_rewritten
    changed_from = (
        {
            "base": locked_base_ref,
            "base_sha": locked_base_sha,
            "effective_base_sha": locked_effective_base_sha,
            "prev_head_sha": prev_settled_head_sha,
        }
        if changed
        else None
    )
    return ResolvedCodeBase(cleaned_base_arg, cleaned_base_arg, changed, changed_from)
