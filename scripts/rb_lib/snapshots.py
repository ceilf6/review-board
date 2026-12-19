"""Repository discovery, SHA/worktree snapshots, binary patch apply, and safe cleanup (§2, §3)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
from typing import Any

DEFAULT_MAX_INLINE_BYTES = 400_000
INLINE_HEADROOM_BYTES = 65_536
_HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
_HEAD_REL_REF_RE = re.compile(r"^(?:HEAD|@)(?:[~^].*)?$")


class SnapshotError(RuntimeError):
    """Raised when snapshot creation or git validation fails."""


class DirtyWorktreeError(SnapshotError):
    """Raised when code mode selects 'commits' on a dirty working tree without confirmation."""


class InlineLimitExceededError(SnapshotError):
    """Raised in code mode when diff exceeds `--max-inline-bytes` without `--allow-truncated`."""

    def __init__(self, payload_bytes: int, max_inline_bytes: int, alias: str = "") -> None:
        self.payload_bytes = int(payload_bytes)
        self.max_inline_bytes = int(max_inline_bytes)
        self.recommended_bytes = int(payload_bytes) + INLINE_HEADROOM_BYTES
        super().__init__(
            f"本轮完整 diff 共 {self.payload_bytes} 字节，超出 --max-inline-bytes {self.max_inline_bytes} 上限；"
            "code 模式下截断投递的席位不计入跨厂商 independent 法定收敛票。\n"
            f"请在原 open 命令追加 `--max-inline-bytes {self.recommended_bytes}` 重试"
            "（注意超过 400000 字节或含大段 --binary 二进制补丁时留意 128k 窗口席位上限），或拆分过大变更；"
            "若确需仅做截断预审，请显式追加 `--allow-truncated`。"
        )


GIT_REPO_LOCATOR_ENV_KEYS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_CEILING_DIRECTORIES",
    "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_PREFIX",
)


def _sanitized_git_probe_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in GIT_REPO_LOCATOR_ENV_KEYS}
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    return env


def _run_git(cwd: Path, args: list[str], input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        input=input_bytes,
        env=_sanitized_git_probe_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def _run_git_probe(cwd: Path, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return _run_git(cwd, args)


def find_repo_roots(cwd: Path) -> tuple[Path, Path]:
    """Return (live_worktree_toplevel, main_worktree_root) using --git-common-dir (§3)."""
    p_top = _run_git(cwd, ["rev-parse", "--show-toplevel"])
    if p_top.returncode != 0:
        raise SnapshotError(f"当前目录不在 Git 仓库中: {cwd}\n{p_top.stderr.decode('utf-8', 'replace').strip()}")
    live_top = Path(p_top.stdout.decode("utf-8").strip()).resolve()

    p_common = _run_git(cwd, ["rev-parse", "--git-common-dir"])
    if p_common.returncode != 0:
        raise SnapshotError(f"无法解析 git-common-dir: {p_common.stderr.decode('utf-8', 'replace').strip()}")
    raw_common = p_common.stdout.decode("utf-8").strip()
    common_dir = (Path(raw_common) if Path(raw_common).is_absolute() else (cwd / raw_common)).resolve()
    p_wt = subprocess.run(
        ["git", "--git-dir", str(common_dir), "config", "--get", "core.worktree"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if p_wt.returncode == 0 and p_wt.stdout.strip():
        wt_cfg = p_wt.stdout.decode("utf-8", "replace").strip()
        main_root = (Path(wt_cfg) if Path(wt_cfg).is_absolute() else (common_dir / wt_cfg)).resolve()
    else:
        main_root = common_dir.parent.resolve()
    return live_top, main_root


def is_git_ignored(main_root: Path, target_path: Path) -> bool:
    """Use `git check-ignore -q` so `.gitignore`, `.git/info/exclude`, and global excludes all count (§3)."""
    probe = target_path.resolve()
    res = _run_git(main_root, ["check-ignore", "-q", str(probe)])
    return res.returncode == 0


INFLIGHT_SEAT_ARTIFACT_NAMES = (
    "seat-01.md",
    "seat-01.md.part",
    "seat-01.raw.json",
    "seat-01.raw.json.part",
    "seat-01.codex-last.part",
    "seat-01.invalid.md",
    "seat-01.stderr.log",
    "seat-01.redact.json",
    "seat-01.launch.json",
    "seat-01.exit.rc",
    "seat-01.pgid",
    "seat-01.alive.lock",
    "seat-01.quarantined",
    "seat-01.dsh-dump.yml",
    "seat-01.dsh-probe.rc",
    "seat-01.dsh-model-patch.yml",
    ".mcode-tmp",
    ".mcode-tmp/probe.tmp",
)


def state_root_tracked_worktree(state_root: Path) -> Path | None:
    """Return the Git worktree that would track files under `state_root`, or None when it is outside/ignored.

    The state root holds secret-bearing files (dispatch config snapshots, per-attempt redaction lists,
    raw `.part` outputs, and egress logs), so when nested inside a Git worktree the directory itself must
    be ignored and no negation rule (`!pattern`) may re-expose any real artifact path or suffix.
    """
    probe_dir = state_root.resolve()
    top = _run_git(probe_dir, ["rev-parse", "--show-toplevel"])
    if top.returncode != 0:
        err_txt = top.stderr.decode("utf-8", "replace").lower()
        if "not a git repository" in err_txt:
            return None
        return probe_dir
    worktree = Path(top.stdout.decode("utf-8", "replace").strip()).resolve()
    tracked = _run_git(worktree, ["ls-files", "--", str(probe_dir)])
    if tracked.returncode != 0 or tracked.stdout.strip():
        return worktree
    # Require Git to classify the state_root directory itself as ignored (trailing `/` covers directory-only rules).
    dir_probe = f"{probe_dir}/"
    dir_ignored = _run_git(worktree, ["check-ignore", "-q", "--no-index", dir_probe])
    if dir_ignored.returncode != 0:
        return worktree
    tok = secrets.token_hex(6)
    inflight_att = probe_dir / "inflight" / tok / "round-01" / f"seat-01-{tok}"
    egress_rnd = probe_dir / "egress" / tok / "round-01"
    configs_bd = probe_dir / "configs" / tok
    probe_paths = [
        probe_dir / "boards.json",
        probe_dir / ".registry.lock",
        probe_dir / "reviewers.json",
        probe_dir / "reviewers.json.pre-preset.bak",
        probe_dir / ".config.lock",
        probe_dir / f"rb-probe-{tok}",
        probe_dir / f".rb-probe-{tok}",
        configs_bd / "round-01.dispatch-config.json",
        configs_bd / f"rb-probe-{tok}",
        egress_rnd / f"seat-01-{tok}.log",
        egress_rnd / "seat-01.log",
        egress_rnd / f".seat-01.{tok}.lnk",
        egress_rnd / f"rb-probe-{tok}",
        inflight_att / f"rb-probe-{tok}",
        inflight_att / f".rb-probe-{tok}",
        *(inflight_att / name for name in INFLIGHT_SEAT_ARTIFACT_NAMES),
    ]
    for probe_file in probe_paths:
        ignored = _run_git(worktree, ["check-ignore", "-q", "--no-index", str(probe_file)])
        if ignored.returncode != 0:
            return worktree
    return None


def compute_board_base_dir(
    main_root: Path,
    live_top: Path,
    kind: str,
    plan_paths: list[Path],
) -> Path:
    """Resolve `<main_root>/.../sessions/reviews` per §3 location rules."""
    if kind == "plan" and plan_paths:
        first_plan = plan_paths[0].resolve()
        for base_candidate in (live_top, main_root):
            try:
                rel = first_plan.relative_to(base_candidate)
            except ValueError:
                continue
            parts = rel.parts
            for idx in range(len(parts) - 1):
                if parts[idx] == "sessions" and idx + 1 < len(parts) and parts[idx + 1] == "plans":
                    prefix = Path(*parts[:idx]) if idx > 0 else Path()
                    return (main_root / prefix / "sessions" / "reviews").resolve()
    return (main_root / "sessions" / "reviews").resolve()


def canonical_snapshot_worktree(state_root: Path, board_id: str, round_num: int) -> Path:
    """Independently derive the canonical snapshot worktree path from trusted state_root + board_id + round."""
    if not board_id or "/" in board_id or "\\" in board_id or ".." in board_id:
        raise ValueError(f"非法 board_id: {board_id!r}")
    return (state_root.resolve() / "worktrees" / board_id / f"round-{int(round_num):02d}").resolve()


def chmod_readonly_recursive(root: Path) -> None:
    """Strip write permissions bottom-up (`chmod -R a-w`) so reviewers cannot mutate snapshot worktrees."""
    if not root.exists():
        return
    write_bits = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        dp = Path(dirpath)
        for fname in filenames:
            fp = dp / fname
            if fp.is_symlink():
                continue
            mode = stat.S_IMODE(os.lstat(fp).st_mode)
            os.chmod(fp, mode & ~write_bits)
        for dname in dirnames:
            sub = dp / dname
            if sub.is_symlink():
                continue
            mode = stat.S_IMODE(os.lstat(sub).st_mode)
            os.chmod(sub, mode & ~write_bits)
    if not root.is_symlink():
        mode = stat.S_IMODE(os.lstat(root).st_mode)
        os.chmod(root, mode & ~write_bits)


def chmod_owner_writable_recursive(root: Path) -> None:
    """Restore owner write permission top-down (`chmod -R u+w`) prior to git worktree removal."""
    if not root.exists():
        return
    if not root.is_symlink():
        mode = stat.S_IMODE(os.lstat(root).st_mode)
        os.chmod(root, mode | stat.S_IWUSR)
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        dp = Path(dirpath)
        for dname in dirnames:
            sub = dp / dname
            if sub.is_symlink():
                continue
            mode = stat.S_IMODE(os.lstat(sub).st_mode)
            os.chmod(sub, mode | stat.S_IWUSR)
        for fname in filenames:
            fp = dp / fname
            if fp.is_symlink():
                continue
            mode = stat.S_IMODE(os.lstat(fp).st_mode)
            os.chmod(fp, mode | stat.S_IWUSR)


def list_git_worktrees(repo_root: Path) -> dict[Path, dict[str, Any]] | None:
    """Parse `git worktree list --porcelain` keyed by resolved path; return None on git query error."""
    res = _run_git(repo_root, ["worktree", "list", "--porcelain"])
    if res.returncode != 0:
        return None
    entries: dict[Path, dict[str, Any]] = {}
    current_path: Path | None = None
    current_info: dict[str, Any] = {}
    for line in res.stdout.decode("utf-8", "replace").splitlines():
        if not line.strip():
            if current_path is not None:
                entries[current_path] = current_info
            current_path = None
            current_info = {}
            continue
        if line.startswith("worktree "):
            raw_p = line[len("worktree ") :].strip()
            p = Path(raw_p)
            current_path = p.resolve() if p.exists() else Path(os.path.abspath(raw_p))
            current_info = {"raw_path": raw_p, "locked": False}
        elif line == "locked" or line.startswith("locked "):
            current_info["locked"] = True
        elif line.startswith("HEAD "):
            current_info["head"] = line[5:].strip()
    if current_path is not None:
        entries[current_path] = current_info
    return entries


def cleanup_snapshot_worktree(
    repo_root: Path,
    wt_path: Path,
    expected_canonical_wt: str | Path,
    *,
    trusted_worktrees_root: Path | None = None,
    skip_chmod_for_test: bool = False,
) -> dict[str, Any]:
    """Safely remove snapshot worktree obeying §2.1 table and independent ownership verification."""
    wt_resolved = wt_path.resolve() if wt_path.exists() else Path(os.path.abspath(str(wt_path)))
    expected_resolved = (
        Path(expected_canonical_wt).resolve()
        if Path(expected_canonical_wt).exists()
        else Path(os.path.abspath(str(expected_canonical_wt)))
    )

    # Strict ownership check BEFORE touching permissions or deleting anything (R1)
    if wt_resolved != expected_resolved:
        return {
            "cleaned": False,
            "rc": -1,
            "status": "refused_unowned_path",
            "stderr": f"target {wt_resolved} != canonical {expected_resolved}",
        }
    if trusted_worktrees_root is not None:
        wt_base = trusted_worktrees_root.resolve()
        try:
            wt_resolved.relative_to(wt_base)
        except ValueError:
            return {
                "cleaned": False,
                "rc": -1,
                "status": "refused_outside_state_root",
                "stderr": f"target {wt_resolved} outside {wt_base}",
            }

    if not wt_path.exists():
        _run_git(repo_root, ["worktree", "prune"])
        return {"cleaned": True, "rc": 0, "status": "already_absent"}

    before_map = list_git_worktrees(repo_root)
    if before_map is None:
        # Git query failed -> fail closed and preserve directory untouched!
        return {
            "cleaned": False,
            "rc": -1,
            "status": "preserved_git_query_failed",
            "stderr": "git worktree list failed",
        }

    is_locked = bool(before_map.get(wt_resolved, {}).get("locked"))
    if not is_locked and not skip_chmod_for_test:
        chmod_owner_writable_recursive(wt_resolved)

    rem = _run_git(repo_root, ["worktree", "remove", "--force", str(wt_resolved)])
    stderr_txt = rem.stderr.decode("utf-8", "replace").strip()
    if rem.returncode == 0:
        _run_git(repo_root, ["worktree", "prune"])
        return {"cleaned": True, "rc": 0, "status": "removed", "stderr": stderr_txt}

    after_map = list_git_worktrees(repo_root)
    if after_map is None:
        return {
            "cleaned": False,
            "rc": rem.returncode,
            "status": "preserved_git_query_failed",
            "stderr": stderr_txt,
        }

    still_registered = wt_resolved in after_map
    if not still_registered:
        chmod_owner_writable_recursive(wt_resolved)
        shutil.rmtree(wt_resolved)
        _run_git(repo_root, ["worktree", "prune"])
        return {
            "cleaned": True,
            "rc": rem.returncode,
            "status": "fallback_removed_unregistered",
            "stderr": stderr_txt,
        }

    return {
        "cleaned": False,
        "rc": rem.returncode,
        "status": "preserved_locked_or_registered",
        "still_registered": True,
        "stderr": stderr_txt,
    }


def _populate_worktree_uncommitted(
    live_top: Path,
    wt_dir: Path,
    exclude_rel_prefixes: tuple[str, ...] = (),
) -> tuple[bytes, list[str], list[str]]:
    """Apply `git diff --binary HEAD` and copy regular untracked files; never dereference symlinks (R2)."""
    diff_res = _run_git(live_top, ["diff", "--binary", "HEAD"])
    if diff_res.returncode != 0:
        raise SnapshotError(f"生成二进制补丁失败: {diff_res.stderr.decode('utf-8', 'replace').strip()}")
    patch_bytes = diff_res.stdout
    if patch_bytes:
        apply_res = _run_git(wt_dir, ["apply", "--binary", "--whitespace=nowarn", "-"], input_bytes=patch_bytes)
        if apply_res.returncode != 0:
            err = apply_res.stderr.decode("utf-8", "replace").strip()
            raise SnapshotError(f"应用二进制工作区补丁失败 (rc={apply_res.returncode}): {err}")

    ls_res = _run_git(live_top, ["ls-files", "-z", "--others", "--exclude-standard"])
    if ls_res.returncode != 0:
        raise SnapshotError(f"读取未跟踪文件列表失败: {ls_res.stderr.decode('utf-8', 'replace').strip()}")

    raw_rels = [item.decode("utf-8") for item in ls_res.stdout.split(b"\x00") if item]
    copied_rels: list[str] = []
    skipped_symlinks: list[str] = []

    for rel in raw_rels:
        if any(rel == pfx or rel.startswith(pfx.rstrip("/") + "/") for pfx in exclude_rel_prefixes if pfx):
            continue
        src = live_top / rel
        if src.is_symlink():
            skipped_symlinks.append(rel)
            continue
        if not src.is_file():
            continue
        dst = (wt_dir / rel).resolve()
        try:
            dst.relative_to(wt_dir.resolve())
        except ValueError as exc:
            raise SnapshotError(f"拒绝越界未跟踪路径: {rel}") from exc
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied_rels.append(rel)

    return patch_bytes, copied_rels, skipped_symlinks


def get_current_head_sha(repo_dir: Path) -> str:
    res = _run_git(repo_dir, ["rev-parse", "HEAD"])
    if res.returncode != 0:
        raise SnapshotError(f"无法读取仓库当前 HEAD: {res.stderr.decode('utf-8', 'replace').strip()}")
    return res.stdout.decode("utf-8").strip()


def is_head_relative_ref(ref: str) -> bool:
    return bool(_HEAD_REL_REF_RE.fullmatch(str(ref or "").strip()))


def resolve_commit_sha(cwd: Path, ref: str, label: str = "base") -> str:
    cleaned = str(ref or "").strip()
    if not cleaned or cleaned.startswith("-"):
        raise SnapshotError(f"非法的 {label} 引用 {ref!r}（不得为空或以 '-' 开头）")
    res = _run_git(cwd, ["rev-parse", "--verify", "--quiet", f"{cleaned}^{{commit}}"])
    out = res.stdout.decode("utf-8", "replace").strip().lower()
    if res.returncode != 0 or not _HEX40_RE.fullmatch(out):
        detail = res.stderr.decode("utf-8", "replace").strip() or "未找到对应提交对象"
        hint = "（如本地无远端分支，请显式传 `--base HEAD` 或有效本地分支名）" if label == "base" else ""
        raise SnapshotError(f"无法解析 {label} 引用 {cleaned}: {detail}{hint}")
    return out


def try_resolve_merge_base_sha(cwd: Path, sha_a: str, sha_b: str) -> str | None:
    res = _run_git(cwd, ["merge-base", sha_a, sha_b])
    out = res.stdout.decode("utf-8", "replace").strip().lower()
    if res.returncode == 0 and _HEX40_RE.fullmatch(out):
        return out
    return None


def resolve_merge_base_sha(cwd: Path, base_sha: str, head_sha: str) -> str:
    mb = try_resolve_merge_base_sha(cwd, base_sha, head_sha)
    if mb is None:
        raise SnapshotError(f"无法计算 {base_sha[:8]} 与 {head_sha[:8]} 的共同祖先 (merge-base)")
    return mb


def is_commit_ancestor(cwd: Path, ancestor_sha: str, descendant_sha: str) -> bool:
    res = _run_git(cwd, ["merge-base", "--is-ancestor", ancestor_sha, descendant_sha])
    return res.returncode == 0


def is_working_tree_dirty(repo_dir: Path, exclude_rel_prefixes: tuple[str, ...] = ()) -> bool:
    res = _run_git(repo_dir, ["status", "--porcelain", "-z", "-uall"])
    if res.returncode != 0:
        raise SnapshotError(f"无法检查工作区状态: {res.stderr.decode('utf-8', 'replace').strip()}")
    if not res.stdout:
        return False
    entries = [e.decode("utf-8", "replace") for e in res.stdout.split(b"\x00") if e]
    idx = 0
    while idx < len(entries):
        entry = entries[idx]
        idx += 1
        if len(entry) < 4:
            continue
        status_xy = entry[:2]
        rel_path = entry[3:].rstrip("/")
        if status_xy[0] in ("R", "C") and idx < len(entries):
            idx += 1
        if any(rel_path == pfx.rstrip("/") or rel_path.startswith(pfx.rstrip("/") + "/") for pfx in exclude_rel_prefixes if pfx):
            continue
        return True
    return False


def create_round_snapshot(
    *,
    kind: str,
    snapshot_type: str,
    live_top: Path,
    main_root: Path,
    state_root: Path,
    board_id: str,
    round_num: int,
    round_input_dir: Path,
    plan_paths: list[Path] | None = None,
    base_ref: str = "origin/main",
    head_ref: str = "HEAD",
    allow_dirty: bool = False,
    max_inline_bytes: int = DEFAULT_MAX_INLINE_BYTES,
    allow_truncated: bool = True,
    exclude_rel_prefixes: tuple[str, ...] = ("sessions/reviews",),
) -> dict[str, Any]:
    """Create immutable snapshot + detached read-only worktree for round-NN (§2.1, §2.2, §8.1)."""
    wt_dir = canonical_snapshot_worktree(state_root, board_id, round_num)
    wt_base = state_root.resolve() / "worktrees"
    if wt_dir.exists():
        cleanup_snapshot_worktree(main_root, wt_dir, wt_dir, trusted_worktrees_root=wt_base)
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    round_input_dir.mkdir(parents=True, exist_ok=True)

    if kind == "plan":
        if not plan_paths:
            raise SnapshotError("plan 模式必须至少指定一个文档路径")
        hasher = hashlib.sha256()
        docs_info: list[dict[str, str]] = []
        inline_parts: list[str] = []
        full_scan_sources: list[tuple[str, str]] = []
        docs_snap_dir = round_input_dir / "docs"
        docs_snap_dir.mkdir(parents=True, exist_ok=True)

        for idx, p in enumerate(plan_paths, start=1):
            resolved = p.resolve()
            if not resolved.is_file():
                raise SnapshotError(f"方案文档不存在: {p}")
            raw = resolved.read_bytes()
            doc_sha = hashlib.sha256(raw).hexdigest()
            try:
                label = str(resolved.relative_to(live_top))
            except ValueError:
                label = resolved.name
            hasher.update(label.encode("utf-8") + b"\x00" + raw)
            snap_copy = docs_snap_dir / f"{idx:02d}-{resolved.name}"
            snap_copy.write_bytes(raw)
            text = raw.decode("utf-8", "replace")
            full_scan_sources.append((f"input/docs/{snap_copy.name}", text))
            docs_info.append({"path": label, "sha256": doc_sha, "snapshot_copy": str(snap_copy)})
            inline_parts.append(f"### 文档 `{label}` (sha256: `{doc_sha}`)\n\n{text}")

        combined_sha = hasher.hexdigest()
        head_sha = get_current_head_sha(live_top)
        add_res = _run_git(live_top, ["worktree", "add", "--detach", str(wt_dir), head_sha])
        if add_res.returncode != 0:
            raise SnapshotError(f"创建只读源码 worktree 失败: {add_res.stderr.decode('utf-8', 'replace').strip()}")

        try:
            if snapshot_type == "worktree":
                _populate_worktree_uncommitted(live_top, wt_dir, exclude_rel_prefixes)
            chmod_readonly_recursive(wt_dir)
        except SnapshotError:
            cleanup_snapshot_worktree(main_root, wt_dir, wt_dir, trusted_worktrees_root=wt_base)
            raise
        except Exception as exc:
            cleanup_snapshot_worktree(main_root, wt_dir, wt_dir, trusted_worktrees_root=wt_base)
            raise SnapshotError(f"初始化 plan 快照 worktree 失败: {exc}") from exc

        wt_resolved = wt_dir.resolve()
        snapshot_id = f"docs-r{round_num:02d}-{combined_sha[:12]}"
        full_inline = "\n\n---\n\n".join(inline_parts)
        full_inline_bytes = full_inline.encode("utf-8")
        payload_bytes = len(full_inline_bytes)
        truncated = payload_bytes > max_inline_bytes
        if truncated:
            encoded = full_inline_bytes[:max_inline_bytes]
            inline_body = encoded.decode("utf-8", "ignore") + "\n\n[... 文档超出内联上限，完整副本位于 input/docs/ ...]"
            delivered = f"truncated:{max_inline_bytes}"
        else:
            inline_body = full_inline
            delivered = "full"

        return {
            "kind": "plan",
            "snapshot_type": snapshot_type,
            "snapshot_id": snapshot_id,
            "snapshot_sha256": combined_sha,
            "base_sha": None,
            "head_sha": head_sha,
            "reviewed_head_sha": head_sha if snapshot_type != "worktree" else None,
            "endorsement_scope": "docs" if snapshot_type != "worktree" else "local-worktree-only",
            "snapshot_worktree": str(wt_resolved),
            "docs": docs_info,
            "inline_body": inline_body,
            "changed_files": [d["path"] for d in docs_info],
            "delivered_default": delivered,
            "payload_bytes": payload_bytes,
            "max_inline_bytes": max_inline_bytes,
            "full_scan_sources": full_scan_sources,
        }

    # code mode
    if snapshot_type == "commits":
        if is_working_tree_dirty(live_top, exclude_rel_prefixes) and not allow_dirty:
            raise DirtyWorktreeError(
                "检测到工作区存在未提交改动，但当前选择了 `--snapshot commits`（仅评审已提交的 base...head）。\n"
                "请先 git commit，或改用 `--snapshot worktree` 评审本地未提交改动，或显式传 `--allow-dirty` 确认只评已提交部分。"
            )
        base_sha = resolve_commit_sha(live_top, base_ref, "base")
        head_sha = resolve_commit_sha(live_top, head_ref, "head")
        head_anc_sha: str | None = resolve_merge_base_sha(live_top, base_sha, head_sha)
        effective_base_sha = head_anc_sha

        r_diff_bin = _run_git(live_top, ["diff", "--binary", f"{base_sha}...{head_sha}"])
        if r_diff_bin.returncode != 0:
            raise SnapshotError(f"无法计算 {base_sha[:8]}...{head_sha[:8]} 提交差异: {r_diff_bin.stderr.decode('utf-8', 'replace').strip()}")
        r_names = _run_git(live_top, ["diff", "--name-status", f"{base_sha}...{head_sha}"])
        if r_names.returncode != 0:
            raise SnapshotError(f"无法读取变更文件清单: {r_names.stderr.decode('utf-8', 'replace').strip()}")

        raw_diff_bytes = r_diff_bin.stdout
        if len(raw_diff_bytes) > max_inline_bytes and not allow_truncated:
            raise InlineLimitExceededError(len(raw_diff_bytes), max_inline_bytes)
        diff_txt = raw_diff_bytes.decode("utf-8", "replace")
        changed_files = [ln.strip() for ln in r_names.stdout.decode("utf-8", "replace").splitlines() if ln.strip()]

        add_res = _run_git(live_top, ["worktree", "add", "--detach", str(wt_dir), head_sha])
        if add_res.returncode != 0:
            raise SnapshotError(f"创建只读源码 worktree 失败: {add_res.stderr.decode('utf-8', 'replace').strip()}")
        try:
            chmod_readonly_recursive(wt_dir)
        except Exception as exc:
            cleanup_snapshot_worktree(main_root, wt_dir, wt_dir, trusted_worktrees_root=wt_base)
            raise SnapshotError(f"设置只读源码 worktree 权限失败: {exc}") from exc

        hasher = hashlib.sha256()
        hasher.update(b"commits-v1\x00" + base_sha.encode("utf-8") + b"\x00" + head_sha.encode("utf-8") + b"\x00" + raw_diff_bytes)
        diff_sha = hasher.hexdigest()
        snapshot_id = f"commits-r{round_num:02d}-{head_sha[:10]}-{diff_sha[:8]}"
        endorsement_scope = "commit"
        reviewed_head_sha: str | None = head_sha

    elif snapshot_type == "worktree":
        base_sha = resolve_commit_sha(live_top, base_ref, "base")
        head_sha = get_current_head_sha(live_top)
        head_anc_sha = try_resolve_merge_base_sha(live_top, base_sha, head_sha)
        effective_base_sha = base_sha

        add_res = _run_git(live_top, ["worktree", "add", "--detach", str(wt_dir), head_sha])
        if add_res.returncode != 0:
            raise SnapshotError(f"创建只读源码 worktree 失败: {add_res.stderr.decode('utf-8', 'replace').strip()}")

        try:
            _, copied_rels, skipped_symlinks = _populate_worktree_uncommitted(live_top, wt_dir, exclude_rel_prefixes)
            r_wt_diff_bin = _run_git(wt_dir, ["diff", "--binary", base_sha])
            if r_wt_diff_bin.returncode != 0:
                raise SnapshotError(
                    f"无法从快照 worktree 生成相对 {base_sha[:8]} 的差异: {r_wt_diff_bin.stderr.decode('utf-8', 'replace').strip()}"
                )
            r_wt_names = _run_git(wt_dir, ["diff", "--name-status", base_sha])
            if r_wt_names.returncode != 0:
                raise SnapshotError(
                    f"无法从快照 worktree 读取变更文件清单: {r_wt_names.stderr.decode('utf-8', 'replace').strip()}"
                )

            changed_files = [ln.strip() for ln in r_wt_names.stdout.decode("utf-8", "replace").splitlines() if ln.strip()]
            patch_chunks: list[bytes] = [r_wt_diff_bin.stdout] if r_wt_diff_bin.stdout else []

            # Build real `--binary` patches directly from already-copied regular files inside wt_dir (never dereferencing symlinks! R2)
            for rel in sorted(copied_rels):
                changed_files.append(f"A?\t{rel}")
                r_untracked = _run_git(wt_dir, ["diff", "--no-index", "--binary", "--", "/dev/null", rel])
                if r_untracked.returncode not in (0, 1):
                    raise SnapshotError(
                        f"生成未跟踪文件 {rel} 二进制补丁失败: {r_untracked.stderr.decode('utf-8', 'replace').strip()}"
                    )
                if r_untracked.stdout:
                    patch_chunks.append(r_untracked.stdout)
                else:
                    # 0-byte empty untracked file (`git diff --no-index /dev/null empty` emits diff header with 0 content)
                    empty_patch = f"diff --git a/{rel} b/{rel}\nnew file mode 100644\nindex 0000000..e69de29\n".encode("utf-8")
                    patch_chunks.append(empty_patch)

            for srel in sorted(skipped_symlinks):
                changed_files.append(f"S~\t{srel} (untracked symlink skipped)")
                patch_chunks.append(
                    f"# [untracked symlink skipped without dereferencing target: {srel}]\n".encode("utf-8")
                )

            raw_diff_bytes = b"".join((c if c.endswith(b"\n") else c + b"\n") for c in patch_chunks if c)
            if len(raw_diff_bytes) > max_inline_bytes and not allow_truncated:
                raise InlineLimitExceededError(len(raw_diff_bytes), max_inline_bytes)
            chmod_readonly_recursive(wt_dir)
        except SnapshotError:
            cleanup_snapshot_worktree(main_root, wt_dir, wt_dir, trusted_worktrees_root=wt_base)
            raise
        except Exception as exc:
            cleanup_snapshot_worktree(main_root, wt_dir, wt_dir, trusted_worktrees_root=wt_base)
            raise SnapshotError(f"初始化 worktree 快照失败: {exc}") from exc

        diff_txt = raw_diff_bytes.decode("utf-8", "replace")
        hasher = hashlib.sha256()
        hasher.update(b"worktree-v1\x00" + base_sha.encode("utf-8") + b"\x00" + head_sha.encode("utf-8") + b"\x00" + raw_diff_bytes)
        diff_sha = hasher.hexdigest()
        snapshot_id = f"worktree-r{round_num:02d}-{head_sha[:8]}-{diff_sha[:10]}"
        endorsement_scope = "local-worktree-only"
        reviewed_head_sha = None
    else:
        raise SnapshotError(f"未知的快照类型: {snapshot_type}")

    wt_resolved = wt_dir.resolve()
    full_diff_file = round_input_dir / "target.diff"
    full_diff_file.write_bytes(raw_diff_bytes)

    if len(raw_diff_bytes) > max_inline_bytes:
        clipped = raw_diff_bytes[:max_inline_bytes].decode("utf-8", "ignore")
        inline_body = (
            f"变更文件清单 ({len(changed_files)} 项):\n"
            + "\n".join(f"- {c}" for c in changed_files)
            + f"\n\n```diff\n{clipped}\n```\n\n"
            + f"[... diff 超出 {max_inline_bytes} 字节已截断；完整 diff 位于 {full_diff_file}，只读源码位于 {wt_resolved} ...]"
        )
        delivered = f"truncated:{max_inline_bytes}"
    else:
        inline_body = (
            f"变更文件清单 ({len(changed_files)} 项):\n"
            + ("\n".join(f"- {c}" for c in changed_files) if changed_files else "- (无文件变更)")
            + f"\n\n```diff\n{diff_txt}\n```"
        )
        delivered = "full"

    return {
        "kind": "code",
        "snapshot_type": snapshot_type,
        "snapshot_id": snapshot_id,
        "snapshot_sha256": diff_sha,
        "base_ref": base_ref,
        "head_ref": head_ref,
        "base_sha": base_sha,
        "effective_base_sha": effective_base_sha,
        "head_anc_sha": head_anc_sha,
        "head_sha": head_sha,
        "reviewed_head_sha": reviewed_head_sha,
        "endorsement_scope": endorsement_scope,
        "snapshot_worktree": str(wt_resolved),
        "inline_body": inline_body,
        "changed_files": changed_files,
        "delivered_default": delivered,
        "payload_bytes": len(raw_diff_bytes),
        "max_inline_bytes": max_inline_bytes,
        "full_scan_sources": [("input/target.diff", diff_txt)],
    }
