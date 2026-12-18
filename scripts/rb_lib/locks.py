"""Atomic file I/O, lock hierarchy, global board registry, and submission tickets."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import secrets
import subprocess
from typing import Any, Iterator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def ensure_private_dir(path: Path) -> Path:
    """Create directory if missing and enforce 0700 permissions regardless of process umask."""
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def resolve_state_root_path(
    state_root: Path | None = None,
    *,
    env: dict[str, str] | None = None,
    reject_leaf_symlink: bool = False,
) -> Path:
    """Resolve `REVIEW_BOARD_HOME` (or explicit `state_root`) consistently across runtime and `apply_preset.py`.

    Walks path components left-to-right so intermediate symlinks followed by `..` match `Path.resolve()`
    filesystem semantics rather than lexical `os.path.abspath()`, while optionally rejecting a symlink leaf.
    """
    cur_env = os.environ if env is None else env
    if state_root is not None:
        raw = Path(state_root).expanduser()
    else:
        override = cur_env.get("REVIEW_BOARD_HOME", "").strip()
        raw = Path(override).expanduser() if override else (Path.home() / ".review-board")
    if not raw.is_absolute():
        raw = Path.cwd() / raw
    parts = list(raw.parts)
    cur = Path(parts[0])
    for idx, part in enumerate(parts[1:], start=1):
        is_last = idx == len(parts) - 1
        if part in ("", "."):
            continue
        if part == "..":
            cur = cur.resolve().parent
            continue
        nxt = cur / part
        if is_last and reject_leaf_symlink and os.path.islink(nxt):
            raise ValueError(f"拒绝在符号链接状态目录中写入配置: {nxt}")
        if os.path.islink(nxt) or nxt.exists():
            cur = nxt.resolve()
        else:
            cur = cur.resolve() / part
    if reject_leaf_symlink and os.path.islink(cur):
        raise ValueError(f"拒绝在符号链接状态目录中写入配置: {cur}")
    return cur


def get_state_root() -> Path:
    return ensure_private_dir(resolve_state_root_path())


def atomic_write_bytes(path: Path, data: bytes, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.parent / f"{path.name}.{os.getpid()}.{secrets.token_hex(3)}.part"
    open_mode = mode if mode is not None else 0o666
    fd = os.open(
        str(part),
        os.O_CREAT | os.O_WRONLY | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
        open_mode,
    )
    fd_owned = True
    try:
        fh = os.fdopen(fd, "wb")
        fd_owned = False
        with fh:
            fh.write(data)
            fh.flush()
            if mode is not None and hasattr(os, "fchmod"):
                os.fchmod(fh.fileno(), mode)
            os.fsync(fh.fileno())
        if mode is not None and not hasattr(os, "fchmod"):
            os.chmod(part, mode)
        os.replace(part, path)
    finally:
        if fd_owned:
            os.close(fd)
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass


def atomic_write_text(path: Path, text: str, mode: int | None = None) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def atomic_write_json(path: Path, payload: Any, mode: int | None = 0o600) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    atomic_write_text(path, text, mode=mode)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive blocking fcntl.flock on lock_path."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextmanager
def try_file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive non-blocking fcntl.flock on lock_path (raises BlockingIOError if held)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locked = True
        yield
    finally:
        try:
            if locked:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


@contextmanager
def registry_lock(state_root: Path | None = None) -> Iterator[Path]:
    root = state_root or get_state_root()
    with file_lock(root / ".registry.lock"):
        yield root / "boards.json"


@contextmanager
def board_lock(board_dir: Path) -> Iterator[None]:
    with file_lock(board_dir / ".lock"):
        yield


@contextmanager
def seal_and_board_lock(round_dir: Path, board_dir: Path) -> Iterator[None]:
    """Enforce strict lock hierarchy: .seal.lock -> <board>/.lock (§3.2)."""
    with file_lock(round_dir / ".seal.lock"):
        with file_lock(board_dir / ".lock"):
            yield


def generate_board_id(existing: dict[str, Any]) -> str:
    for _ in range(64):
        candidate = secrets.token_hex(4)
        if candidate not in existing:
            return candidate
    raise RuntimeError("Failed to allocate unique 8-hex board_id")


def load_registry_unlocked(reg_file: Path) -> dict[str, Any]:
    if not reg_file.is_file():
        return {"boards": {}}
    data = read_json(reg_file)
    if not isinstance(data, dict) or not isinstance(data.get("boards"), dict):
        return {"boards": {}}
    return data


def allocate_board_id(state_root: Path | None = None) -> str:
    """Allocate a fresh unused 8-hex board_id without mutating boards.json yet."""
    with registry_lock(state_root) as reg_file:
        reg = load_registry_unlocked(reg_file)
        return generate_board_id(reg["boards"])


def register_board(
    board_dir: Path,
    alias: str,
    repo_root: Path,
    kind: str,
    forced_board_id: str | None = None,
    state_root: Path | None = None,
) -> dict[str, Any]:
    """Register or update a board in ~/.review-board/boards.json under .registry.lock."""
    board_dir_str = str(board_dir.resolve())
    repo_root_str = str(repo_root.resolve())
    with registry_lock(state_root) as reg_file:
        reg = load_registry_unlocked(reg_file)
        boards = reg["boards"]
        for bid, entry in boards.items():
            if entry.get("path") == board_dir_str:
                aliases = list(entry.get("aliases") or [])
                if alias and alias not in aliases:
                    aliases.append(alias)
                entry["aliases"] = aliases
                entry["updated_at"] = utc_now_iso()
                atomic_write_json(reg_file, reg, mode=0o600)
                return {"board_id": bid, **entry}

        bid = forced_board_id if (forced_board_id and forced_board_id not in boards) else generate_board_id(boards)
        now = utc_now_iso()
        entry = {
            "path": board_dir_str,
            "repo_root": repo_root_str,
            "aliases": [alias] if alias else [],
            "kind": kind,
            "created_at": now,
            "updated_at": now,
        }
        boards[bid] = entry
        atomic_write_json(reg_file, reg, mode=0o600)
        return {"board_id": bid, **entry}


class BoardResolutionError(RuntimeError):
    """Raised when a board reference is missing or ambiguous."""


def _normalize_repo_hint_candidates(repo_hint: Path) -> set[str]:
    """Expand a repo_hint (main repo, linked worktree, subdirectory, or submodule) into candidate roots."""
    resolved = repo_hint.expanduser().resolve()
    candidates = {str(resolved)}
    if not resolved.exists():
        return candidates
    probe_cwd = resolved if resolved.is_dir() else resolved.parent
    p_top = subprocess.run(
        ["git", "-C", str(probe_cwd), "rev-parse", "--show-toplevel"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if p_top.returncode == 0 and p_top.stdout.strip():
        candidates.add(str(Path(p_top.stdout.decode("utf-8", "replace").strip()).resolve()))
    p_common = subprocess.run(
        ["git", "-C", str(probe_cwd), "rev-parse", "--git-common-dir"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if p_common.returncode == 0 and p_common.stdout.strip():
        raw_common = p_common.stdout.decode("utf-8", "replace").strip()
        common_dir = (Path(raw_common) if Path(raw_common).is_absolute() else (probe_cwd / raw_common)).resolve()
        p_wt = subprocess.run(
            ["git", "--git-dir", str(common_dir), "config", "--get", "core.worktree"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if p_wt.returncode == 0 and p_wt.stdout.strip():
            wt_cfg = p_wt.stdout.decode("utf-8", "replace").strip()
            candidates.add(str((Path(wt_cfg) if Path(wt_cfg).is_absolute() else (common_dir / wt_cfg)).resolve()))
        else:
            candidates.add(str(common_dir.parent.resolve()))
    return candidates


def resolve_board(
    ref: str,
    repo_hint: Path | None = None,
    state_root: Path | None = None,
) -> tuple[str, Path, dict[str, Any]]:
    """Resolve board_id, path, or human alias to (board_id, board_dir, entry).

    When an alias matches multiple boards and repo_hint does not disambiguate,
    raises BoardResolutionError listing all candidates (board_id, repo_root, created_at).
    """
    ref_clean = ref.strip()
    if not ref_clean:
        raise BoardResolutionError("讨论区标识不能为空")

    direct_path = Path(ref_clean).expanduser()
    if direct_path.is_dir() and (direct_path / "board.json").is_file():
        bmeta = read_json(direct_path / "board.json")
        return str(bmeta["board_id"]), direct_path.resolve(), bmeta

    with registry_lock(state_root) as reg_file:
        reg = load_registry_unlocked(reg_file)
        boards = reg["boards"]

    if ref_clean in boards:
        entry = boards[ref_clean]
        bdir = Path(entry["path"])
        if not (bdir / "board.json").is_file():
            raise BoardResolutionError(f"讨论区目录不存在或已损坏: {bdir}")
        return ref_clean, bdir, entry

    # Support `<repo_name>:<alias>` explicit disambiguation as well
    repo_name_filter = None
    alias_key = ref_clean
    if ":" in ref_clean and not Path(ref_clean).is_absolute():
        prefix, rest = ref_clean.split(":", 1)
        if prefix and rest:
            repo_name_filter = prefix
            alias_key = rest

    matches: list[tuple[str, dict[str, Any]]] = []
    for bid, entry in boards.items():
        aliases = entry.get("aliases") or []
        if alias_key in aliases:
            bdir = Path(entry.get("path", ""))
            if (bdir / "board.json").is_file():
                if repo_name_filter and Path(entry.get("repo_root", "")).name != repo_name_filter:
                    continue
                matches.append((bid, entry))

    if not matches:
        raise BoardResolutionError(f"未找到讨论区: {ref_clean}")

    if len(matches) == 1:
        bid, entry = matches[0]
        return bid, Path(entry["path"]), entry

    if repo_hint is not None:
        candidate_hints = _normalize_repo_hint_candidates(repo_hint)
        scoped = []
        for bid, e in matches:
            if e.get("repo_root") in candidate_hints:
                scoped.append((bid, e))
                continue
            bjson = Path(e.get("path", "")) / "board.json"
            if bjson.is_file():
                bmeta_e = read_json(bjson)
                if bmeta_e.get("source_worktree") in candidate_hints:
                    scoped.append((bid, e))
        if len(scoped) == 1:
            bid, entry = scoped[0]
            return bid, Path(entry["path"]), entry

    lines = [f"别名 '{ref_clean}' 命中多个讨论区，请改用唯一 board_id（或 --repo <path>）："]
    for bid, entry in sorted(matches, key=lambda x: x[1].get("created_at", "")):
        lines.append(
            f"  - board_id={bid}  repo={entry.get('repo_root')}  created_at={entry.get('created_at')}  path={entry.get('path')}"
        )
    raise BoardResolutionError("\n".join(lines))


def make_ticket(board_id: str, round_num: int, seat_id: str) -> tuple[str, str]:
    secret = secrets.token_hex(8)
    ticket = f"{board_id}.{round_num:02d}.{seat_id}.{secret}"
    return ticket, secret


def parse_ticket(ticket: str) -> tuple[str, int, str, str]:
    parts = ticket.strip().split(".")
    if len(parts) != 4:
        raise ValueError(f"无效的提交凭据格式: {ticket}")
    board_id, round_str, seat_id, secret = parts
    try:
        round_num = int(round_str, 10)
    except ValueError as exc:
        raise ValueError(f"凭据轮次号无效: {ticket}") from exc
    if not board_id or round_num < 1 or not seat_id.startswith("seat-") or not secret:
        raise ValueError(f"凭据字段不合法: {ticket}")
    return board_id, round_num, seat_id, secret
