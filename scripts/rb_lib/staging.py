"""Per-seat staging directory ownership, high-fd kernel liveness locks, strict redaction manifests, and round sealing."""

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
from .parser import TERMINAL_SEAT_STATUSES
from .privacy import mask_literals, redact_text
from .retry import INSUFFICIENT_BUDGET, RETRYING_STATUS, archive_attempt, release_retry_plan
from .scheduling import as_epoch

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


def quarantine_file(stage_dir: Path, seat_id: str) -> Path:
    return Path(stage_dir) / f"{seat_id}.quarantined"


def mark_stage_quarantined(stage_dir: Path | None, seat_id: str) -> None:
    if stage_dir is None or not seat_id:
        return
    try:
        atomic_write_text(quarantine_file(Path(stage_dir), seat_id), "quarantined\n", mode=0o600)
    except OSError:
        pass


def is_stage_quarantined(
    stage_dir: Path | None,
    seat_id: str,
    seat_meta: dict[str, Any] | None = None,
) -> bool:
    if bool((seat_meta or {}).get("redaction_quarantined")):
        return True
    if stage_dir is None or not seat_id:
        return False
    qfile = quarantine_file(Path(stage_dir), seat_id)
    return qfile.exists() or qfile.is_symlink()


def is_redaction_manifest_required(
    stage_dir: Path | None,
    seat_id: str,
    *,
    origin: str | None = None,
) -> bool:
    """Interactive submissions never create `.redact.json` or `.launch.json`; every headless attempt requires `.redact.json`."""
    if stage_dir is not None and (Path(stage_dir) / f"{seat_id}.launch.json").exists():
        return True
    return str(origin or "").strip() != "interactive_join"


def write_redaction_literals(
    stage_dir: Path,
    seat_id: str,
    literals: list[str],
    secret_literals: list[str] | None = None,
) -> None:
    """Persist this attempt's mask lists (0600, outside the repo) so every later reader can apply them."""
    payload = {"literals": sorted(set(literals)), "secret_literals": sorted(set(secret_literals or []))}
    atomic_write_json(redaction_file(stage_dir, seat_id), payload, mode=0o600)


def load_redaction_manifest_strict(
    stage_dir: Path | None,
    seat_id: str,
    *,
    required: bool,
) -> tuple[list[str], list[str]] | None:
    """Return `(literals, secret_literals)` or `None` when missing (if required), symlinked, corrupt, or missing either key."""
    if stage_dir is None:
        return None if required else ([], [])
    rfile = redaction_file(Path(stage_dir), seat_id)
    if rfile.is_symlink():
        return None
    if not rfile.is_file():
        return None if required else ([], [])
    try:
        data = json.loads(rfile.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or "literals" not in data or "secret_literals" not in data:
        return None
    lits = data["literals"]
    sec_lits = data["secret_literals"]
    if not isinstance(lits, list) or not all(isinstance(x, str) for x in lits):
        return None
    if not isinstance(sec_lits, list) or not all(isinstance(x, str) for x in sec_lits):
        return None
    return list(lits), list(sec_lits)


def load_secret_literals_strict(stage_dir: Path, seat_id: str, *, required: bool = False) -> list[str] | None:
    """`None` = manifest unreadable, incomplete, or missing when `required=True`."""
    manifest = load_redaction_manifest_strict(stage_dir, seat_id, required=required)
    return None if manifest is None else manifest[1]


def is_empty_prefork_stage_dir(stage_dir: Path, seat_id: str) -> bool:
    """True only when `stage_dir` is unquarantined and contains nothing beyond an empty pre-fork `alive.lock`."""
    if is_stage_quarantined(stage_dir, seat_id):
        return False
    allowed = {f"{seat_id}.alive.lock"}
    try:
        return all(p.name in allowed for p in stage_dir.iterdir())
    except OSError:
        return False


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


def _infer_board_and_round(round_dir: Path, rdata: dict[str, Any] | None = None) -> tuple[str, int]:
    board_id = str((rdata or {}).get("board_id") or "")
    round_num = int((rdata or {}).get("round") or 0)
    bjson = round_dir.parent / "board.json"
    rjson = round_dir / "round.json"
    if (not board_id or round_num <= 0) and rjson.is_file():
        disk_rdata = json.loads(rjson.read_text(encoding="utf-8"))
        board_id = board_id or str(disk_rdata.get("board_id") or "")
        round_num = round_num if round_num > 0 else int(disk_rdata.get("round") or 0)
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
    if is_stage_quarantined(sdir_resolved, sid, seat):
        return None
    st_rev = sdir_resolved / f"{sid}.md"
    req = is_redaction_manifest_required(sdir_resolved, sid, origin=str(seat.get("origin") or ""))
    manifest = load_redaction_manifest_strict(sdir_resolved, sid, required=req)
    if st_rev.is_file() and manifest is not None:
        return mask_literals(st_rev.read_text(encoding="utf-8", errors="replace"), manifest[1])
    return None


def archive_and_remove_stage_dir(
    round_dir: Path,
    state_root: Path,
    board_id: str,
    round_num: int,
    seat_id: str,
    staged_dir_raw: Any,
    *,
    origin: str = "headless",
) -> bool:
    """Archive diagnostics (`stderr.log`, `raw.json`, `invalid.md`) from a superseded owned attempt dir and remove it."""
    sdir_resolved = validate_seat_stage_dir(state_root, board_id, round_num, seat_id, staged_dir_raw)
    if sdir_resolved is None or is_seat_pid_alive(None, sdir_resolved):
        return False
    if is_empty_prefork_stage_dir(sdir_resolved, seat_id):
        shutil.rmtree(sdir_resolved, ignore_errors=True)
        return True
    if is_stage_quarantined(sdir_resolved, seat_id):
        mark_stage_quarantined(sdir_resolved, seat_id)
        return False
    req = is_redaction_manifest_required(sdir_resolved, seat_id, origin=origin)
    manifest = load_redaction_manifest_strict(sdir_resolved, seat_id, required=req)
    if manifest is None:
        mark_stage_quarantined(sdir_resolved, seat_id)
        return False
    literals, _ = manifest
    logs_dir = round_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    att_name = sdir_resolved.name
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


def _unlink_if_missing_ok(path: Path | None) -> None:
    """Treat only `FileNotFoundError` as already deleted; propagate real `OSError`s so pending flags stay intact."""
    if path is not None:
        path.unlink(missing_ok=True)


def complete_pending_cap_archives(
    rdata: dict[str, Any],
    round_dir: Path,
    state_root: Path,
) -> bool:
    """Flush `pending_cap_archive` seats in-memory on `rdata` (caller persists `round.json` under lock)."""
    board_id, round_num = _infer_board_and_round(round_dir, rdata)
    if not board_id or round_num <= 0:
        return False
    mutated = False
    for srec in rdata.get("seats", []):
        if not srec.get("pending_cap_archive"):
            continue
        sid = str(srec.get("seat_id") or "")
        sdir = validate_seat_stage_dir(state_root, board_id, round_num, sid, srec.get("staged_dir"))
        staged_md = (sdir / f"{sid}.md") if sdir is not None else None
        published_md = round_dir / "reviews" / f"{sid}.md"

        if is_stage_quarantined(sdir, sid, srec):
            mark_stage_quarantined(sdir, sid)
            srec["redaction_quarantined"] = True
            _unlink_if_missing_ok(published_md)
            srec.pop("pending_cap_archive", None)
            mutated = True
            continue

        if srec.get("origin") == "interactive_join":
            late_dir = round_dir / "late"
            late_path = late_dir / f"{sid}.md"
            src_md = (
                staged_md
                if (staged_md is not None and staged_md.is_file())
                else (published_md if published_md.is_file() else None)
            )
            if src_md is not None:
                late_dir.mkdir(parents=True, exist_ok=True)
                if not late_path.is_file():
                    body = src_md.read_text(encoding="utf-8", errors="replace").rstrip() + "\n"
                    atomic_write_text(late_path, body, mode=0o600)
                _unlink_if_missing_ok(staged_md)
                _unlink_if_missing_ok(published_md)
            if late_path.is_file():
                late_subs = list(rdata.get("late_submissions") or [])
                if not any(item.get("seat_id") == sid for item in late_subs):
                    late_subs.append({
                        "seat_id": sid,
                        "display_name": srec.get("display_name", sid),
                        "path": str(late_path),
                        "submitted_at": srec.get("finished_at") or utc_now_iso(),
                    })
                    rdata["late_submissions"] = late_subs
            srec.pop("pending_cap_archive", None)
            mutated = True
            continue

        # Headless seat: require verified broad `literals` before writing any diagnostic `timed_out.md`
        manifest = load_redaction_manifest_strict(sdir, sid, required=True) if sdir is not None else None
        if staged_md is not None and staged_md.is_file():
            if manifest is None:
                mark_stage_quarantined(sdir, sid)
                srec["redaction_quarantined"] = True
                _unlink_if_missing_ok(published_md)
                srec.pop("pending_cap_archive", None)
                mutated = True
                continue
            logs_dir = round_dir / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            body = redact_text(staged_md.read_text(encoding="utf-8", errors="replace"), manifest[0]).rstrip() + "\n"
            atomic_write_text(logs_dir / f"{sid}.timed_out.md", body, mode=0o600)
            if sdir is not None:
                atomic_write_text(logs_dir / f"{sdir.name}.timed_out.md", body, mode=0o600)
            _unlink_if_missing_ok(staged_md)
            _unlink_if_missing_ok(published_md)
        elif published_md.is_file():
            logs_dir = round_dir / "logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            if manifest is not None:
                body = redact_text(published_md.read_text(encoding="utf-8", errors="replace"), manifest[0]).rstrip() + "\n"
            else:
                # Stage manifest already cleaned on a legacy state: never copy unmasked broad env literals into logs/.
                body = "[timed out after publish; stage manifest unavailable]\n"
            atomic_write_text(logs_dir / f"{sid}.timed_out.md", body, mode=0o600)
            att_id = str(srec.get("attempt_id") or "").strip()
            if att_id:
                atomic_write_text(logs_dir / f"{att_id}.timed_out.md", body, mode=0o600)
            _unlink_if_missing_ok(published_md)
        srec.pop("pending_cap_archive", None)
        mutated = True
    return mutated


def publish_persisted_staged_seats(
    round_dir: Path,
    seats: list[dict[str, Any]],
    state_root: Path,
    *,
    remove_stage: bool = True,
) -> None:
    """Publish validated per-seat staged files into `round_dir/{reviews,logs}/` and optionally clean owned dirs."""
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
        origin = str(s.get("origin") or "headless")
        sdir_raw = s.get("staged_dir")
        protected_sdir: Path | None = None
        if sdir_raw:
            raw_path = Path(str(sdir_raw))
            if not raw_path.exists() and not raw_path.is_symlink():
                s["staged_dir"] = None
            else:
                sdir_resolved = validate_seat_stage_dir(state_root, board_id, round_num, sid, sdir_raw)
                if sdir_resolved is not None:
                    if is_seat_pid_alive(s.get("pid"), sdir_resolved):
                        protected_sdir = sdir_resolved
                    elif is_empty_prefork_stage_dir(sdir_resolved, sid):
                        if remove_stage:
                            shutil.rmtree(sdir_resolved, ignore_errors=True)
                            s["staged_dir"] = None
                            s["pid"] = None
                    else:
                        quarantined = is_stage_quarantined(sdir_resolved, sid, s)
                        req = is_redaction_manifest_required(sdir_resolved, sid, origin=origin)
                        manifest = None if quarantined else load_redaction_manifest_strict(sdir_resolved, sid, required=req)
                        if manifest is None:
                            mark_stage_quarantined(sdir_resolved, sid)
                            s["redaction_quarantined"] = True
                            protected_sdir = sdir_resolved
                            if s.get("status") == "done":
                                s["status"] = "failed"
                                s["parse_state"] = "incomplete"
                                s["verdict"] = None
                                s["failure_reason"] = "redaction_list_unreadable"
                                s["redaction_verified"] = True
                                archive_attempt(s)
                        else:
                            literals, secret_literals = manifest
                            st_err = sdir_resolved / f"{sid}.stderr.log"
                            st_raw = sdir_resolved / f"{sid}.raw.json"
                            st_inv = sdir_resolved / f"{sid}.invalid.md"
                            st_rev = sdir_resolved / f"{sid}.md"
                            st_rc = sdir_resolved / f"{sid}.exit.rc"
                            att_name = sdir_resolved.name

                            if as_epoch(s.get("completed_epoch")) is None:
                                for cand in (st_rc, st_rev):
                                    if cand.is_file():
                                        s["completed_epoch"] = cand.stat().st_mtime
                                        break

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
                            if st_rev.is_file() and s.get("status") == "done":
                                atomic_write_text(
                                    reviews_dir / f"{sid}.md",
                                    mask_literals(st_rev.read_text(encoding="utf-8", errors="replace"), secret_literals),
                                    mode=0o600,
                                )

                            if remove_stage:
                                shutil.rmtree(sdir_resolved, ignore_errors=True)
                                s["staged_dir"] = None
                                s["pid"] = None
                            else:
                                protected_sdir = sdir_resolved

        if remove_stage:
            for hist_att in list(s.get("attempt_history") or []):
                cand = inflight_base / str(hist_att)
                if protected_sdir is not None and cand.exists() and cand.resolve() == protected_sdir:
                    continue
                if cand.is_dir():
                    archive_and_remove_stage_dir(round_dir, state_root, board_id, round_num, sid, cand, origin=origin)


def is_terminal_seat_status(status: str) -> bool:
    return status in TERMINAL_SEAT_STATUSES


def _seal_and_cleanup_stage_dirs(
    *,
    round_dir: Path,
    round_file: Path,
    state_root: Path,
    rdata: dict[str, Any],
    seal_reason: str,
) -> dict[str, Any]:
    """Publish keeping manifests until `sealed=True` is persisted, then clean stage dirs."""
    seats: list[dict[str, Any]] = rdata.get("seats", [])
    complete_pending_cap_archives(rdata, round_dir, state_root)
    publish_persisted_staged_seats(round_dir, seats, state_root, remove_stage=False)
    rdata["sealed"] = True
    rdata["sealed_at"] = utc_now_iso()
    rdata["seal_reason"] = seal_reason
    atomic_write_json(round_file, rdata)
    publish_persisted_staged_seats(round_dir, seats, state_root, remove_stage=True)
    atomic_write_json(round_file, rdata)
    return rdata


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
            complete_pending_cap_archives(rdata, round_dir, state_root)
            publish_persisted_staged_seats(round_dir, seats, state_root, remove_stage=True)
            atomic_write_json(round_file, rdata)
            return True, rdata

        join_grace = float(rdata.get("join_grace_sec", 0))
        expected_external = int(rdata.get("expect_external", 0))
        joined_external = sum(1 for s in seats if s.get("origin") == "interactive_join")

        if force_deadline:
            window_deadline = rdata.get("deadline_epoch")
            grace_fit = join_grace <= float(rdata.get("timeout_sec") or 0)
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
                cur_status = str(s.get("status") or "")
                if cur_status == RETRYING_STATUS:
                    release_retry_plan(s, INSUFFICIENT_BUDGET)
                elif not is_terminal_seat_status(cur_status):
                    was_running = cur_status == "running"
                    s["status"] = "timeout"
                    s["parse_state"] = "incomplete"
                    s["failure_reason"] = "deadline_timeout"
                    s["redaction_verified"] = True
                    s["finished_at"] = utc_now_iso()
                    if was_running and s.get("attempt_id"):
                        archived_ids = {a.get("attempt_id") for a in s.get("attempts") or []}
                        if s.get("attempt_id") not in archived_ids:
                            archive_attempt(s)
            seal_reason = "all_seats_terminal" if sealable_on_time else "deadline"
            return True, _seal_and_cleanup_stage_dirs(
                round_dir=round_dir, round_file=round_file, state_root=state_root, rdata=rdata, seal_reason=seal_reason
            )

        if joined_external < expected_external:
            return False, rdata

        if (time.monotonic() - dispatch_started_monotonic) < join_grace:
            return False, rdata

        if seats and all(is_terminal_seat_status(str(s.get("status", ""))) for s in seats):
            window_deadline = rdata.get("deadline_epoch")
            hit_window_deadline = window_deadline is not None and any(
                s.get("failure_reason") == "deadline_timeout"
                and s.get("attempt_round_deadline_epoch") == window_deadline
                for s in seats
            )
            seal_reason = "deadline" if hit_window_deadline else "all_seats_terminal"
            return True, _seal_and_cleanup_stage_dirs(
                round_dir=round_dir, round_file=round_file, state_root=state_root, rdata=rdata, seal_reason=seal_reason
            )

        return False, rdata
