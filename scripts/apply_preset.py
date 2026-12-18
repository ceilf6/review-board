#!/usr/bin/env python3
"""Apply a built-in optional preset to `<REVIEW_BOARD_HOME>/reviewers.json` without touching symlinks."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from rb_lib.egress_config import (  # noqa: E402
    merge_and_materialize_reviewers_cfg,
    read_validated_config_file,
    validate_raw_reviewers_dict,
)
from rb_lib.locks import (  # noqa: E402
    atomic_write_bytes,
    atomic_write_json,
    ensure_private_dir,
    resolve_state_root_path,
)
from rb_lib.snapshots import INFLIGHT_SEAT_ARTIFACT_NAMES, _run_git_probe  # noqa: E402

ALLOWED_PRESETS = frozenset({"residential-egress"})
SAFE_PRESET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
BACKUP_FILENAME = "reviewers.json.pre-preset.bak"
CONFIG_LOCK_FILENAME = ".config.lock"
BUILTIN_SEAT_KEYS = ("codex", "claude", "agy", "mcode", "dsh")


def _run_git(cwd: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return _run_git_probe(cwd, args)


def _find_enclosing_git_worktree(target_dir: Path) -> Path | None:
    """Locate enclosing Git worktree even before `target_dir` is created on disk."""
    probe = target_dir
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            return None
        probe = parent
    probe_dir = probe if probe.is_dir() else probe.parent
    res = _run_git(probe_dir, ["rev-parse", "--show-toplevel"])
    if res.returncode != 0:
        err_txt = res.stderr.decode("utf-8", "replace").lower()
        if "not a git repository" in err_txt:
            return None
        raise ValueError(f"无法验证状态目录是否受 Git 跟踪 ({probe_dir}): {res.stderr.decode('utf-8', 'replace').strip()}")
    return Path(res.stdout.decode("utf-8", "replace").strip()).resolve()


def _verify_not_git_trackable(state_root: Path) -> None:
    """Reject writing config, temp `.part`, backup, or lock files inside an unignored Git worktree."""
    worktree = _find_enclosing_git_worktree(state_root)
    if worktree is None:
        return
    resolved_root = Path(os.path.abspath(str(state_root)))
    if resolved_root == worktree:
        raise ValueError(f"拒绝在 Git 工作树根目录直接写入状态配置: {resolved_root}")

    tracked = _run_git(worktree, ["ls-files", "--", str(resolved_root)])
    if tracked.returncode != 0 or tracked.stdout.strip():
        raise ValueError(f"状态目录 {resolved_root} 位于 Git 工作树 {worktree} 内且包含已跟踪文件")

    dir_ignored = _run_git(worktree, ["check-ignore", "-q", "--no-index", f"{resolved_root}/"])
    if dir_ignored.returncode != 0:
        raise ValueError(f"状态目录 {resolved_root} 位于 Git 工作树 {worktree} 内且未被 Git 忽略")

    candidates = [
        resolved_root / "reviewers.json",
        resolved_root / ".reviewers.json.tmp.part",
        resolved_root / BACKUP_FILENAME,
        resolved_root / f".{BACKUP_FILENAME}.tmp.part",
        resolved_root / CONFIG_LOCK_FILENAME,
        resolved_root / "boards.json",
        resolved_root / "configs/probe/round-01.dispatch-config.json",
        resolved_root / "egress/probe/round-01/seat-01.log",
        *(resolved_root / "inflight/probe/round-01/seat-01" / name for name in INFLIGHT_SEAT_ARTIFACT_NAMES),
    ]
    for cand in candidates:
        chk = _run_git(worktree, ["check-ignore", "-q", "--no-index", str(cand)])
        if chk.returncode != 0:
            raise ValueError(f"目标路径 {cand} 在 Git 工作树 {worktree} 内未被忽略规则覆盖（可能存在 ! 白名单例外）")
        ls_chk = _run_git(worktree, ["ls-files", "--error-unmatch", "--", str(cand)])
        if ls_chk.returncode == 0:
            raise ValueError(f"目标路径 {cand} 已被 Git 跟踪，拒绝写入")


def _resolve_preset_file(raw_name: str, skill_root: Path) -> tuple[str, Path]:
    name = (raw_name or "").strip()
    if (
        not name
        or "/" in name
        or "\\" in name
        or ".." in name
        or not SAFE_PRESET_NAME_RE.fullmatch(name)
        or name not in ALLOWED_PRESETS
    ):
        allowed = ", ".join(sorted(ALLOWED_PRESETS))
        raise ValueError(f"未知或非法的预设名称 {raw_name!r}（受支持的内置预设: {allowed}）")
    presets_dir = (skill_root / "presets").resolve()
    preset_path = (presets_dir / f"{name}.json").resolve()
    if preset_path.parent != presets_dir or not preset_path.is_file():
        raise FileNotFoundError(f"预设文件不存在: {preset_path}")
    return name, preset_path


def _read_existing_non_symlink_config(target: Path) -> tuple[bool, bytes, dict[str, Any]]:
    try:
        lst = os.lstat(target)
    except FileNotFoundError:
        return False, b"", {}
    except OSError as exc:
        raise ValueError(f"无法访问配置文件 ({target}): {exc.strerror or type(exc).__name__}") from exc

    if stat.S_ISLNK(lst.st_mode):
        raise ValueError(f"拒绝修改符号链接目标配置文件: {target}")
    if not stat.S_ISREG(lst.st_mode):
        raise ValueError(f"配置文件路径不是普通文件: {target}")

    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        raise ValueError(f"读取配置文件失败 ({target}): {exc.strerror or type(exc).__name__}") from exc

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except ValueError as exc:
        raise ValueError(f"配置文件 JSON 格式损坏 ({target}): line {getattr(exc, 'lineno', '?')}") from exc

    validate_raw_reviewers_dict(parsed, "reviewers.json")
    return True, raw_bytes, parsed


def _open_safe_lock_file(lock_path: Path):
    if os.path.islink(lock_path):
        raise ValueError(f"拒绝打开符号链接锁文件: {lock_path}")
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError as exc:
        raise ValueError(f"无法安全打开锁文件 ({lock_path}): {exc.strerror or type(exc).__name__}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"锁文件路径不是普通文件: {lock_path}")
        if st.st_nlink != 1:
            raise ValueError(f"拒绝使用存在硬链接的锁文件 (nlink={st.st_nlink}): {lock_path}")
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
    except Exception:
        os.close(fd)
        raise
    return os.fdopen(fd, "r+", encoding="utf-8")


def apply_preset(preset_name: str, *, state_root: Path | None = None, skill_root: Path = SKILL_ROOT) -> dict[str, Any]:
    """Validate and merge a built-in preset into `<state_root>/reviewers.json` with 0600 atomic backup & write."""
    canonical_name, preset_file = _resolve_preset_file(preset_name, skill_root)
    preset_data = read_validated_config_file(preset_file, allow_missing=False, source_label=f"预设 {canonical_name}")
    assert preset_data is not None
    base_file = (skill_root / "assets/reviewers.default.json").resolve()
    base_data = read_validated_config_file(base_file, allow_missing=False, source_label="默认 reviewers")
    assert base_data is not None

    resolved_state = resolve_state_root_path(state_root, reject_leaf_symlink=True)
    if resolved_state.exists() and not resolved_state.is_dir():
        raise ValueError(f"状态目录路径不是目录: {resolved_state}")

    _verify_not_git_trackable(resolved_state)
    ensure_private_dir(resolved_state)

    lock_path = resolved_state / CONFIG_LOCK_FILENAME
    target = resolved_state / "reviewers.json"
    backup_path = resolved_state / BACKUP_FILENAME

    with _open_safe_lock_file(lock_path) as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        try:
            had_existing, raw_bytes, existing = _read_existing_non_symlink_config(target)

            for pkey, pval in preset_data.items():
                if pkey in existing and existing[pkey] != pval:
                    raise ValueError(
                        f"配置冲突: reviewers.json 已显式声明 `{pkey}={existing[pkey]!r}`，"
                        f"与预设 `{canonical_name}` 要求的 `{pkey}={pval!r}` 相反，已中止且未修改文件"
                    )

            updated = dict(existing)
            changed = False
            for pkey, pval in preset_data.items():
                if pkey not in updated:
                    updated[pkey] = pval
                    changed = True

            effective_cfg, _ = merge_and_materialize_reviewers_cfg(base_data, updated)

            backup_created = False
            if had_existing and changed:
                try:
                    bk_lstat = os.lstat(backup_path)
                    if stat.S_ISLNK(bk_lstat.st_mode) or not stat.S_ISREG(bk_lstat.st_mode):
                        raise ValueError(f"备份路径存在但不是普通文件: {backup_path}")
                except FileNotFoundError:
                    atomic_write_bytes(backup_path, raw_bytes, mode=0o600)
                    backup_created = True

            if changed or not had_existing:
                atomic_write_json(target, updated, mode=0o600)

            has_backup = False
            try:
                bk_st = os.lstat(backup_path)
                has_backup = stat.S_ISREG(bk_st.st_mode)
            except FileNotFoundError:
                has_backup = False

            builtin_summary = {
                k: effective_cfg["seats"][k]["egress"]
                for k in BUILTIN_SEAT_KEYS
                if k in (effective_cfg.get("seats") or {})
            }
            return {
                "preset": canonical_name,
                "status": "applied" if (changed or not had_existing) else "already_active",
                "default_egress": effective_cfg["default_egress"],
                "builtin_seat_egress": builtin_summary,
                "backup_created": backup_created,
                "backup_path": str(backup_path) if has_backup else None,
            }
        finally:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] in ("-h", "--help"):
        out = sys.stdout if (len(args) == 1 and args[0] in ("-h", "--help")) else sys.stderr
        print("用法: python3 scripts/apply_preset.py <preset-name>（支持: residential-egress）", file=out)
        return 0 if (len(args) == 1 and args[0] in ("-h", "--help")) else 2
    try:
        summary = apply_preset(args[0])
    except Exception as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
