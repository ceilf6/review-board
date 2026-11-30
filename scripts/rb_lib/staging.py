"""Per-seat staging directory ownership, high-fd kernel liveness locks, and round sealing."""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import time
from typing import Any

from .locks import atomic_write_json, atomic_write_text, seal_and_board_lock, utc_now_iso
from .retry import archive_attempt
from .parser import TERMINAL_SEAT_STATUSES
from .privacy import mask_literals, redact_text

ALIVE_LOCK_MIN_FD = 199


def allocate_inflight_stage_dir(state_root: Path, board_id: str, round_num: int, seat_id: str) -> Path:
    """Allocate a canonical 0700 per-seat staging directory under `<state_root>/inflight/<board_id>/round-NN/`."""
    nonce = secrets.token_hex(8)
    stage_dir = state_root.resolve() / "inflight" / board_id / f"round-{int(round_num):02d}" / f"{seat_id}-{nonce}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(stage_dir, 0o700)
    return stage_dir.resolve()


def validate_seat_stage_dir(
    state_root: Path,
    board_id: str,
    round_num: int,
    seat_id: str,
    staged_dir_raw: Any,
) -> Path | None:
    """Verify `staged_dir_raw` is a non-symlink direct child `<seat_id>-<nonce>` of this round's inflight dir."""
    if not board_id or not seat_id or not staged_dir_raw or not isinstance(staged_dir_raw, (str, Path)):
        return None
    raw_str = str(staged_dir_raw).strip()
    if not raw_str:
        return None
    cand = Path(raw_str)
    if cand.is_symlink() or not cand.is_dir():
        return None
    inflight_base = (state_root.resolve() / "inflight" / board_id / f"round-{int(round_num):02d}").resolve()
    sdir_resolved = cand.resolve()
    prefix = f"{seat_id}-"
    if sdir_resolved.parent != inflight_base:
        return None
    if not sdir_resolved.name.startswith(prefix) or len(sdir_resolved.name) <= len(prefix):
        return None
    return sdir_resolved


def open_high_alive_lock_fd(alive_lock_file: Path) -> int:
    """Open and lock `alive_lock_file` duplicated onto an fd >= 199 so shell fd 3/4 redirects never close it."""
    raw_fd = os.open(str(alive_lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        high_fd = fcntl.fcntl(raw_fd, fcntl.F_DUPFD, ALIVE_LOCK_MIN_FD)
    finally:
        os.close(raw_fd)
    try:
        fcntl.flock(high_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.set_inheritable(high_fd, True)
        return high_fd
    except Exception:
        os.close(high_fd)
        raise


def redaction_file(stage_dir: Path, seat_id: str) -> Path:
    return Path(stage_dir) / f"{seat_id}.redact.json"


def write_redaction_literals(
    stage_dir: Path,
    seat_id: str,
    literals: list[str],
    secret_literals: list[str] | None = None,
) -> None:
    """Persist this attempt's mask lists (0600, outside the repo) so every later reader can apply them.

    `literals` (broad: incl. every explicit seat env value) masks diagnostics; `secret_literals` (narrow:
    credentials only) masks published review bodies.
    """
    payload = {"literals": sorted(set(literals)), "secret_literals": sorted(set(secret_literals or []))}
    atomic_write_json(redaction_file(stage_dir, seat_id), payload, mode=0o600)


def load_redaction_literals(stage_dir: Path | None, seat_id: str, key: str = "literals") -> list[str]:
    if stage_dir is None:
        return []
    rfile = redaction_file(Path(stage_dir), seat_id)
    if not rfile.is_file():
        return []
    try:
        data = json.loads(rfile.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    lits = data.get(key) if isinstance(data, dict) else None
    return [str(x) for x in lits] if isinstance(lits, list) else []


def load_secret_literals_strict(stage_dir: Path, seat_id: str) -> list[str] | None:
    """`None` = list exists but is unreadable; body must not be published. Missing file (interactive submit) = empty."""
    rfile = redaction_file(stage_dir, seat_id)
    if not rfile.is_file():
        return []
    try:
        data = json.loads(rfile.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    lits = data.get("secret_literals") if isinstance(data, dict) else None
    return [str(x) for x in lits] if isinstance(lits, list) else None


def redact_stage_text(text: str, stage_dir: Path | None, seat_id: str) -> str:
    return redact_text(text, load_redaction_literals(stage_dir, seat_id))


def is_pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def is_seat_stage_locked(stage_dir: Path | str | None) -> bool:
    """Return True if an active seat process (or child) still holds an exclusive flock on `alive.lock`."""
    if not stage_dir:
        return False
    sdir = Path(stage_dir)
    if not sdir.is_dir():
        return False
    for lock_p in sdir.glob("*.alive.lock"):
        try:
            fd = os.open(str(lock_p), os.O_RDWR)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    return False


def is_seat_pid_alive(pid: int | None, stage_dir: Path | str | None) -> bool:
    """Verify seat liveness via kernel-held `alive.lock` file descriptor inside `stage_dir`."""
    _ = pid
    return is_seat_stage_locked(stage_dir)


def read_persisted_seat_pgid(stage_dir: Path, seat_id: str, fallback_pid: int = 0) -> int:
    """Recover session/process-group ID written by wrapper (`<seat_id>.pgid`) before CLI exec when `alive.lock` is held."""
    if fallback_pid > 0:
        return fallback_pid
    pgid_file = stage_dir / f"{seat_id}.pgid"
    wait_deadline = time.monotonic() + 0.5
    while not pgid_file.is_file() and is_seat_stage_locked(stage_dir) and time.monotonic() < wait_deadline:
        time.sleep(0.02)
    if pgid_file.is_file():
        try:
            parsed = int(pgid_file.read_text(encoding="utf-8").strip(), 10)
            if parsed > 0:
                return parsed
        except (OSError, ValueError):
            return 0
    return 0


def extract_dsh_agent_default_model(dump_text: str) -> str | None:
    """Extract `config.model` under `- id: agent-default-model` from `dsh --dump-config` YAML output."""
    in_entry = False
    entry_indent = 0
    for line in dump_text.splitlines():
        m_id = re.match(r"^(\s*)-\s+id:\s*(['\"]?)([A-Za-z0-9._-]+)\2\s*$", line)
        if m_id:
            if m_id.group(3) == "agent-default-model":
                in_entry = True
                entry_indent = len(m_id.group(1))
            elif in_entry and len(m_id.group(1)) <= entry_indent:
                in_entry = False
            continue
        if in_entry:
            m_other = re.match(r"^(\s*)-\s+", line)
            if m_other and len(m_other.group(1)) <= entry_indent:
                in_entry = False
                continue
            m_mod = re.match(r"^\s+model:\s*(['\"]?)([A-Za-z0-9._:/-]+)\1\s*$", line)
            if m_mod:
                return m_mod.group(2)
    return None


def write_dsh_model_patch(*, model: str, provider: str, stage_dir: Path, seat_id: str) -> Path | None:
    """Write a Cordis `--patch` overlay file pinning `agent-default-model` without starting any process."""
    if not model:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._:/-]+", model) or not re.fullmatch(r"[A-Za-z0-9._:/-]+", provider):
        raise ValueError(f"非法 dsh 模型或 provider 标识符: model={model!r}, provider={provider!r}")
    patch_file = stage_dir / f"{seat_id}.dsh-model-patch.yml"
    patch_yaml = (
        "- id: agent-default-model\n"
        '  name: "@deepseek-ai/dsh-agent-default-model"\n'
        "  config:\n"
        f"    provider: {provider}\n"
        f"    model: {model}\n"
    )
    atomic_write_text(patch_file, patch_yaml, mode=0o600)
    return patch_file


def codex_receiver_has_wakeup(
    author_session: str,
    wakeup_token: str,
    round_meta: dict[str, Any] | None = None,
) -> str | None:
    """Check if the Codex receiver already consumed or queued `wakeup_token` for the current `seal_generation`."""
    if isinstance(round_meta, dict):
        cur_gen = int(round_meta.get("seal_generation") or 1)
        consumed = round_meta.get("consumed_by")
        if (
            isinstance(consumed, dict)
            and consumed.get("session") == author_session
            and int(consumed.get("seal_generation") or 1) == cur_gen
        ):
            return "already_consumed"

    codex_home_raw = os.environ.get("CODEX_HOME", "").strip()
    codex_home = Path(codex_home_raw).expanduser() if codex_home_raw else (Path.home() / ".codex")
    if not codex_home.is_dir():
        return None

    for qdb in sorted(codex_home.glob("queue_*.sqlite")):
        try:
            con = sqlite3.connect(f"file:{qdb}?mode=ro", uri=True, timeout=1.0)
            try:
                row = con.execute(
                    "SELECT 1 FROM queued_items WHERE thread_id = ? AND payload_json LIKE ? LIMIT 1",
                    (author_session, f"%{wakeup_token}%"),
                ).fetchone()
                if row is not None:
                    return "already_in_codex_queue"
            finally:
                con.close()
        except sqlite3.Error:
            continue

    sessions_dir = codex_home / "sessions"
    if sessions_dir.is_dir():
        for rollout in sessions_dir.rglob(f"*{author_session}*.jsonl"):
            try:
                if wakeup_token in rollout.read_text(encoding="utf-8", errors="replace"):
                    return "already_in_codex_rollout"
            except OSError:
                continue
    return None


def _infer_board_and_round(round_dir: Path) -> tuple[str, int]:
    board_id = ""
    round_num = 0
    bjson = round_dir.parent / "board.json"
    rjson = round_dir / "round.json"
    if rjson.is_file():
        rdata = json.loads(rjson.read_text(encoding="utf-8"))
        board_id = str(rdata.get("board_id") or "")
        round_num = int(rdata.get("round") or 0)
    if (not board_id) and bjson.is_file():
        board_id = str(json.loads(bjson.read_text(encoding="utf-8")).get("board_id") or "")
    if round_num <= 0 and round_dir.name.startswith("round-"):
        try:
            round_num = int(round_dir.name.split("-", 1)[1], 10)
        except ValueError:
            round_num = 0
    return board_id, round_num


def read_staged_seat_review_readonly(
    round_dir: Path,
    seat: dict[str, Any],
    state_root: Path,
    board_id: str,
    round_num: int,
) -> str | None:
    """Read a completed seat's staged review without mutating `reviews/`, `logs/`, or `inflight/`."""
    sid = str(seat.get("seat_id") or "")
    rfile = round_dir / "reviews" / f"{sid}.md"
    if rfile.is_file():
        return rfile.read_text(encoding="utf-8", errors="replace")
    if seat.get("status") != "done":
        return None
    sdir_resolved = validate_seat_stage_dir(state_root, board_id, round_num, sid, seat.get("staged_dir"))
    if sdir_resolved is None or is_seat_pid_alive(seat.get("pid"), sdir_resolved):
        return None
    st_rev = sdir_resolved / f"{sid}.md"
    secret_literals = load_secret_literals_strict(sdir_resolved, sid)
    if st_rev.is_file() and secret_literals is not None:
        return mask_literals(st_rev.read_text(encoding="utf-8", errors="replace"), secret_literals)
    return None


def archive_and_remove_stage_dir(
    round_dir: Path,
    state_root: Path,
    board_id: str,
    round_num: int,
    seat_id: str,
    staged_dir_raw: Any,
) -> bool:
    """Archive diagnostics (`stderr.log`, `raw.json`, `invalid.md`) from a superseded owned attempt dir and remove it."""
    sdir_resolved = validate_seat_stage_dir(state_root, board_id, round_num, seat_id, staged_dir_raw)
    if sdir_resolved is None or is_seat_pid_alive(None, sdir_resolved):
        return False
    logs_dir = round_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    att_name = sdir_resolved.name
    literals = load_redaction_literals(sdir_resolved, seat_id)
    for suffix in ("stderr.log", "raw.json", "invalid.md"):
        src_f = sdir_resolved / f"{seat_id}.{suffix}"
        if src_f.is_file() and src_f.stat().st_size > 0:
            atomic_write_text(
                logs_dir / f"{att_name}.{suffix}",
                redact_text(src_f.read_text(encoding="utf-8", errors="replace"), literals),
                mode=0o600,
            )
    shutil.rmtree(sdir_resolved, ignore_errors=True)
    return True


def publish_persisted_staged_seats(round_dir: Path, seats: list[dict[str, Any]], state_root: Path) -> None:
    """Publish validated per-seat staged files into `round_dir/{reviews,logs}/` and clean only owned dirs."""
    board_id, round_num = _infer_board_and_round(round_dir)
    if not board_id or round_num <= 0:
        return
    inflight_base = (state_root.resolve() / "inflight" / board_id / f"round-{round_num:02d}").resolve()
    reviews_dir = round_dir / "reviews"
    logs_dir = round_dir / "logs"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)

    for s in seats:
        sid = str(s.get("seat_id") or "")
        sdir_raw = s.get("staged_dir")
        active_sdir: Path | None = None
        if sdir_raw:
            raw_path = Path(str(sdir_raw))
            if not raw_path.exists() and not raw_path.is_symlink():
                s["staged_dir"] = None
            else:
                sdir_resolved = validate_seat_stage_dir(state_root, board_id, round_num, sid, sdir_raw)
                if sdir_resolved is not None:
                    if is_seat_pid_alive(s.get("pid"), sdir_resolved):
                        active_sdir = sdir_resolved
                    else:
                        st_err = sdir_resolved / f"{sid}.stderr.log"
                        st_raw = sdir_resolved / f"{sid}.raw.json"
                        st_inv = sdir_resolved / f"{sid}.invalid.md"
                        st_rev = sdir_resolved / f"{sid}.md"

                        att_name = sdir_resolved.name
                        literals = load_redaction_literals(sdir_resolved, sid)
                        if st_err.is_file():
                            err_txt = redact_text(st_err.read_text(encoding="utf-8", errors="replace"), literals)
                            if err_txt.strip():
                                atomic_write_text(logs_dir / f"{att_name}.stderr.log", err_txt, mode=0o600)
                                atomic_write_text(logs_dir / f"{sid}.stderr.log", err_txt, mode=0o600)
                            elif not (logs_dir / f"{sid}.stderr.log").exists():
                                atomic_write_text(logs_dir / f"{sid}.stderr.log", err_txt, mode=0o600)
                        if st_raw.is_file():
                            raw_txt = redact_text(st_raw.read_text(encoding="utf-8", errors="replace"), literals)
                            atomic_write_text(logs_dir / f"{att_name}.raw.json", raw_txt, mode=0o600)
                            atomic_write_text(logs_dir / f"{sid}.raw.json", raw_txt, mode=0o600)
                        if st_inv.is_file():
                            inv_txt = redact_text(st_inv.read_text(encoding="utf-8", errors="replace"), literals)
                            atomic_write_text(logs_dir / f"{att_name}.invalid.md", inv_txt, mode=0o600)
                            atomic_write_text(logs_dir / f"{sid}.invalid.md", inv_txt, mode=0o600)
                        secret_literals = load_secret_literals_strict(sdir_resolved, sid)
                        if st_rev.is_file() and s.get("status") == "done" and secret_literals is None:
                            s["status"] = "failed"
                            s["parse_state"] = "incomplete"
                            s["failure_reason"] = "redaction_list_unreadable"
                            continue
                        if st_rev.is_file() and s.get("status") == "done":
                            atomic_write_text(
                                reviews_dir / f"{sid}.md",
                                mask_literals(st_rev.read_text(encoding="utf-8", errors="replace"), secret_literals or []),
                                mode=0o600,
                            )

                        shutil.rmtree(sdir_resolved, ignore_errors=True)
                        s["staged_dir"] = None
                        s["pid"] = None

        # Also clean up any superseded attempt directories recorded in `attempt_history` for this seat
        for hist_att in list(s.get("attempt_history") or []):
            cand = inflight_base / str(hist_att)
            if active_sdir is not None and cand.resolve() == active_sdir:
                continue
            if cand.is_dir():
                archive_and_remove_stage_dir(round_dir, state_root, board_id, round_num, sid, cand)


def is_terminal_seat_status(status: str) -> bool:
    return status in TERMINAL_SEAT_STATUSES


def try_seal_round(
    *,
    board_dir: Path,
    round_dir: Path,
    round_file: Path,
    state_root: Path,
    dispatch_started_monotonic: float,
    force_deadline: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Atomically inspect roster under `.seal.lock` -> `<board>/.lock`, publish persisted staged outputs, and seal."""
    with seal_and_board_lock(round_dir, board_dir):
        rdata = json.loads(round_file.read_text(encoding="utf-8"))
        seats: list[dict[str, Any]] = rdata.get("seats", [])
        if rdata.get("sealed"):
            publish_persisted_staged_seats(round_dir, seats, state_root)
            atomic_write_json(round_file, rdata)
            return True, rdata

        join_grace = float(rdata.get("join_grace_sec", 0))
        expected_external = int(rdata.get("expect_external", 0))
        joined_external = sum(1 for s in seats if s.get("origin") == "interactive_join")

        if force_deadline:
            window_deadline = rdata.get("deadline_epoch")
            grace_fit = join_grace <= float(rdata.get("timeout_sec") or 0)
            # A forced seal still reports `all_seats_terminal` when the round was already sealable on time:
            # every seat terminal, expected external seats joined, grace elapsed within the window, and no
            # attempt of this window hit the round deadline.
            sealable_on_time = (
                bool(seats)
                and all(is_terminal_seat_status(str(s.get("status", ""))) for s in seats)
                and joined_external >= expected_external
                and grace_fit
                and not any(
                    s.get("failure_reason") == "deadline_timeout"
                    and (window_deadline is None or s.get("attempt_round_deadline_epoch") == window_deadline)
                    for s in seats
                )
            )
            for s in seats:
                if not is_terminal_seat_status(str(s.get("status", ""))):
                    s["status"] = "timeout"
                    s["parse_state"] = "incomplete"
                    s["failure_reason"] = "deadline_timeout"
                    s["finished_at"] = utc_now_iso()
                    archived_ids = {a.get("attempt_id") for a in s.get("attempts") or []}
                    if s.get("attempt_id") not in archived_ids:
                        archive_attempt(s)
            publish_persisted_staged_seats(round_dir, seats, state_root)
            rdata["sealed"] = True
            rdata["sealed_at"] = utc_now_iso()
            rdata["seal_reason"] = "all_seats_terminal" if sealable_on_time else "deadline"
            atomic_write_json(round_file, rdata)
            return True, rdata

        if joined_external < expected_external:
            return False, rdata

        if (time.monotonic() - dispatch_started_monotonic) < join_grace:
            return False, rdata

        if seats and all(is_terminal_seat_status(str(s.get("status", ""))) for s in seats):
            publish_persisted_staged_seats(round_dir, seats, state_root)
            rdata["sealed"] = True
            rdata["sealed_at"] = utc_now_iso()
            window_deadline = rdata.get("deadline_epoch")
            hit_window_deadline = window_deadline is not None and any(
                s.get("failure_reason") == "deadline_timeout"
                and s.get("attempt_round_deadline_epoch") == window_deadline
                for s in seats
            )
            rdata["seal_reason"] = "deadline" if hit_window_deadline else "all_seats_terminal"
            atomic_write_json(round_file, rdata)
            return True, rdata

        return False, rdata
