"""Cross-CLI seat runners, canonical seat builder, residential egress wrapper, and wakeups (§7, §8, §9)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
from typing import Any

from .cli_specs import (
    DEFAULT_XDG_RWP_PATH as _SPEC_DEFAULT_XDG_RWP_PATH,
    STRIPPED_SEAT_ENV_KEYS,
    TRANSPARENT_BODY,
    EgressScriptMissingError,
    build_sanitized_seat_env,
    build_seat_wrapper_argv,
    build_true_cli_command,
    collect_redaction_literals,
    collect_secret_literals,
    resolve_cli_binary,
)
from .locks import atomic_write_json, atomic_write_text, utc_now_iso
from .retry import is_model_unsupported_failure, is_transient_egress_failure
from .parser import (
    FAILURE_SEAT_STATUSES,
    RETRYABLE_FAILURE_STATUSES,
    TERMINAL_SEAT_STATUSES,
    parse_review_markdown,
    translate_agy_json_to_markdown,
    translate_claude_json_to_markdown,
    translate_codex_json_to_markdown,
)
from .privacy import redact_text
from .scheduling import as_epoch, derive_vendor, is_same_cli_seat
from .staging import (
    ALIVE_LOCK_MIN_FD,
    allocate_inflight_stage_dir,
    archive_and_remove_stage_dir,
    codex_receiver_has_wakeup,
    extract_dsh_agent_default_model,
    is_pid_alive,
    is_redaction_manifest_required,
    is_seat_pid_alive,
    is_seat_stage_locked,
    is_stage_quarantined,
    is_terminal_seat_status,
    load_redaction_manifest_strict,
    mark_stage_quarantined,
    open_high_alive_lock_fd,
    publish_persisted_staged_seats,
    read_persisted_seat_pgid,
    try_seal_round,
    validate_seat_stage_dir,
    write_dsh_model_patch,
    write_redaction_literals,
)


DEFAULT_XDG_RWP_PATH = _SPEC_DEFAULT_XDG_RWP_PATH


def compute_independence(author_vendor: str, seat_vendor: str, same_cli: bool = False) -> str:
    """Only explicitly pinned cross-vendor seats on a CLI other than the author's qualify as `independent` (§8.3)."""
    if same_cli:
        return "peer"
    if author_vendor == "unknown" or seat_vendor == "unknown":
        return "peer"
    return "independent" if seat_vendor != author_vendor else "peer"


def seat_output_format(seat_cfg: dict[str, Any]) -> str:
    return str(seat_cfg.get("format") or ("agy-json" if seat_cfg.get("kind") == "agy" else "markdown"))


def build_seat_record(
    *,
    seat_id: str,
    seat_key: str,
    display_name: str,
    origin: str,
    model: str | None,
    author_vendor: str,
    egress: str,
    delivered: str,
    status: str = "pending",
    is_fallback: bool = False,
    same_cli: bool = False,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Single canonical factory for seat dictionaries across open, dispatch, fallback, and join."""
    clean_model = (model or "").strip() or None
    svendor = derive_vendor(clean_model)
    record: dict[str, Any] = {
        "seat_id": seat_id,
        "seat_key": seat_key,
        "display_name": display_name,
        "origin": origin,
        "model": clean_model,
        "vendor": svendor,
        "independence": compute_independence(author_vendor, svendor, same_cli),
        "egress": egress,
        "delivered": delivered,
        "status": status,
        "parse_state": None,
        "verdict": None,
        "staged_dir": None,
    }
    if is_fallback:
        record["is_fallback"] = True
    if same_cli:
        record["same_cli"] = True
    if extra:
        record.update(extra)
    return record


def sync_seat_config_fields(
    srec: dict[str, Any],
    scfg: dict[str, Any],
    author_vendor: str,
    author_cli: str | None = None,
) -> None:
    """Re-synchronize model, vendor, independence, and egress when launching/retrying a headless seat."""
    clean_model = str(scfg.get("model") or "").strip() or None
    svendor = derive_vendor(clean_model)
    # Recompute from the current config whenever the author CLI is known; keep the recorded flag otherwise.
    if author_cli:
        same_cli = is_same_cli_seat(str(srec.get("seat_key") or ""), scfg, author_cli)
    else:
        same_cli = bool(srec.get("same_cli"))
    srec["model"] = clean_model
    srec["vendor"] = svendor
    srec["author_vendor"] = author_vendor
    if same_cli:
        srec["same_cli"] = True
    else:
        srec.pop("same_cli", None)
    srec["independence"] = compute_independence(author_vendor, svendor, same_cli)
    srec["egress"] = str(scfg.get("egress") or "run_with_proxy")


def build_launch_spec(seat_meta: dict[str, Any], seat_cfg: dict[str, Any]) -> dict[str, Any]:
    """Single source of truth for seat `model_verified`/`independence` gating and immutable `launch_spec`."""
    kind = str(seat_cfg.get("kind") or "command")
    egress_policy = str(seat_cfg.get("egress") or seat_meta.get("egress") or "run_with_proxy")
    if kind == "dsh":
        seat_meta["model_verified"] = False
        seat_meta["independence"] = "peer"
    else:
        seat_meta["model_verified"] = bool(str(seat_cfg.get("model") or seat_meta.get("model") or "").strip())
    spec = {
        "kind": kind,
        "egress": egress_policy,
        "format": seat_output_format(seat_cfg),
        "model": seat_meta.get("model"),
        "vendor": seat_meta.get("vendor"),
        "author_vendor": seat_meta.get("author_vendor"),
        "independence": seat_meta.get("independence"),
        "model_verified": seat_meta.get("model_verified"),
        "same_cli": bool(seat_meta.get("same_cli")),
    }
    seat_meta["launch_spec"] = dict(spec)
    return spec


def load_reviewers_config(skill_root: Path, state_root: Path, explicit_path: Path | None = None) -> dict[str, Any]:
    default_cfg = json.loads((skill_root / "assets/reviewers.default.json").read_text(encoding="utf-8"))
    if explicit_path is not None:
        override = json.loads(explicit_path.read_text(encoding="utf-8"))
        return _merge_reviewer_cfg(default_cfg, override)
    user_cfg_path = state_root / "reviewers.json"
    if user_cfg_path.is_file():
        override = json.loads(user_cfg_path.read_text(encoding="utf-8"))
        return _merge_reviewer_cfg(default_cfg, override)
    return default_cfg


MERGEABLE_TOP_LEVEL_KEYS = (
    "candidate_seats",
    "default_seat_count",
    "default_seats",
    "fallback_seats",
    "rwp_script",
    "default_seat_timeout_sec",
    "default_max_retries",
    "retry_backoff_sec",
)


def _merge_reviewer_cfg(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for top_key in MERGEABLE_TOP_LEVEL_KEYS:
        if top_key in override:
            merged[top_key] = override[top_key]
    if "default_seats" in override and "candidate_seats" not in override:
        # Legacy static override: an explicit `default_seats` list disables inherited dynamic selection.
        merged.pop("candidate_seats", None)
    seats = {k: (dict(v) if isinstance(v, dict) else v) for k, v in (base.get("seats") or {}).items()}
    for k, v in (override.get("seats") or {}).items():
        base_seat = seats.get(k)
        if isinstance(v, dict) and isinstance(base_seat, dict) and ("kind" not in v or v.get("kind") == base_seat.get("kind")):
            combined = dict(base_seat)
            combined.update(v)
            seats[k] = combined
        else:
            seats[k] = v
    merged["seats"] = seats
    return merged


def dispatch_config_snapshot_path(state_root: Path, board_id: str, round_num: int) -> Path:
    return state_root.resolve() / "configs" / board_id / f"round-{int(round_num):02d}.dispatch-config.json"


def write_dispatch_config_snapshot(state_root: Path, board_id: str, round_num: int, cfg: dict[str, Any]) -> Path:
    """Freeze the effective reviewers config for this round outside the repo (0600) for crash re-entry."""
    snap = dispatch_config_snapshot_path(state_root, board_id, round_num)
    for d in (snap.parent.parent, snap.parent):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
    atomic_write_json(snap, cfg, mode=0o600)
    return snap


def read_dispatch_config_snapshot(state_root: Path, board_id: str, round_num: int) -> dict[str, Any] | None:
    snap = dispatch_config_snapshot_path(state_root, board_id, round_num)
    if not snap.exists() and not snap.is_symlink():
        return None
    try:
        data = json.loads(snap.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"第 {int(round_num):02d} 轮冻结配置快照读取失败或已损坏 ({snap}): {exc}（可通过 --reviewers-config 显式覆盖恢复）") from exc
    if not isinstance(data, dict):
        raise ValueError(f"第 {int(round_num):02d} 轮冻结配置快照顶层不是 JSON 对象 ({snap})（可通过 --reviewers-config 显式覆盖恢复）")
    return data


def remove_dispatch_config_snapshot(state_root: Path, board_id: str, round_num: int) -> None:
    snap = dispatch_config_snapshot_path(state_root, board_id, round_num)
    try:
        snap.unlink()
    except FileNotFoundError:
        pass
    try:
        snap.parent.rmdir()
    except OSError:
        pass


def resolve_rwp_script(seat_cfg: dict[str, Any], global_rwp_script: str | None = None) -> Path:
    candidates = [
        os.environ.get("REVIEW_BOARD_RWP_SCRIPT", "").strip(),
        str(seat_cfg.get("rwp_script") or "").strip(),
        str(global_rwp_script or "").strip(),
        str(DEFAULT_XDG_RWP_PATH),
    ]
    for raw in candidates:
        if not raw:
            continue
        p = Path(raw).expanduser()
        if p.is_file():
            return p.resolve()
    raise EgressScriptMissingError(
        "未找到住宅出口校验脚本（已检查环境变量 REVIEW_BOARD_RWP_SCRIPT、~/.review-board/reviewers.json 的 rwp_script "
        f"以及默认路径 {DEFAULT_XDG_RWP_PATH}）。请配置脚本路径，或在本地测试席位显式设置 egress='none'。"
    )


def load_persisted_launch_spec(stage_dir: Path, seat_meta: dict[str, Any]) -> dict[str, Any]:
    """Load the immutable per-attempt launch specification (`egress`, `format`, `model`, `independence`) for crash adoption."""
    sid = str(seat_meta.get("seat_id") or "")
    launch_file = stage_dir / f"{sid}.launch.json"
    spec: dict[str, Any] | None = None
    if launch_file.is_file():
        try:
            loaded = json.loads(launch_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                spec = loaded
        except (OSError, ValueError):
            spec = None
    if spec is None and isinstance(seat_meta.get("launch_spec"), dict):
        spec = dict(seat_meta["launch_spec"])
    if spec is None:
        has_raw_json = (stage_dir / f"{sid}.raw.json.part").exists() or (stage_dir / f"{sid}.raw.json").exists()
        inferred_fmt = (
            ("claude-json" if seat_meta.get("seat_key") == "claude" else "agy-json")
            if has_raw_json
            else "markdown"
        )
        spec = {
            "kind": "command",
            "egress": str(seat_meta.get("egress") or "run_with_proxy"),
            "format": inferred_fmt,
            "model": seat_meta.get("model"),
            "vendor": seat_meta.get("vendor"),
            "author_vendor": seat_meta.get("author_vendor"),
            "independence": seat_meta.get("independence"),
            "model_verified": seat_meta.get("model_verified"),
        }
    for key in ("model", "vendor", "author_vendor", "independence", "egress", "model_verified"):
        if key in spec:
            seat_meta[key] = spec[key]
    if "same_cli" in spec:
        if spec["same_cli"]:
            seat_meta["same_cli"] = True
        else:
            seat_meta.pop("same_cli", None)
    seat_meta["launch_spec"] = dict(spec)
    return spec


@dataclass
class RunningSeat:
    seat_id: str
    seat_meta: dict[str, Any]
    seat_cfg: dict[str, Any]
    proc: subprocess.Popen[bytes] | None
    pid: int
    started_at: float
    stage_dir: Path
    fd3_part: Path
    codex_out_part: Path
    staged_stderr: Path
    staged_raw_json: Path
    staged_review: Path
    exit_rc_file: Path
    pgid_file: Path
    alive_lock_file: Path
    egress_log: Path
    seat_deadline_mono: float | None = None


def build_running_seat_handle(
    *,
    seat_meta: dict[str, Any],
    seat_cfg: dict[str, Any],
    state_root: Path,
    board_id: str,
    round_num: int,
    stage_dir: Path,
    proc: subprocess.Popen[bytes] | None,
    pid: int,
    started_at: float | None = None,
    seat_deadline_mono: float | None = None,
) -> RunningSeat:
    seat_id = seat_meta["seat_id"]
    fmt = seat_output_format(seat_cfg)
    egress_dir = state_root / "egress" / board_id / f"round-{round_num:02d}"
    egress_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(egress_dir, 0o700)
    attempt_egress_name = f"{stage_dir.name}.log" if stage_dir.name.startswith(f"{seat_id}-") else f"{seat_id}.log"
    return RunningSeat(
        seat_id=seat_id,
        seat_meta=seat_meta,
        seat_cfg=seat_cfg,
        proc=proc,
        pid=pid,
        started_at=started_at if started_at is not None else time.monotonic(),
        stage_dir=stage_dir,
        fd3_part=(
            (stage_dir / f"{seat_id}.raw.json.part")
            if fmt in ("agy-json", "claude-json")
            else (stage_dir / f"{seat_id}.md.part")
        ),
        codex_out_part=stage_dir / f"{seat_id}.codex-last.part",
        staged_stderr=stage_dir / f"{seat_id}.stderr.log",
        staged_raw_json=stage_dir / f"{seat_id}.raw.json",
        staged_review=stage_dir / f"{seat_id}.md",
        exit_rc_file=stage_dir / f"{seat_id}.exit.rc",
        pgid_file=stage_dir / f"{seat_id}.pgid",
        alive_lock_file=stage_dir / f"{seat_id}.alive.lock",
        egress_log=egress_dir / attempt_egress_name,
        seat_deadline_mono=seat_deadline_mono,
    )


def spawn_seat(
    *,
    seat_meta: dict[str, Any],
    seat_cfg: dict[str, Any],
    skill_root: Path,
    state_root: Path,
    board_id: str,
    round_num: int,
    round_dir: Path,
    snapshot_wt: Path,
    global_rwp_script: str | None = None,
    stage_dir: Path | None = None,
    attempt_mono: float | None = None,
    seat_deadline_mono: float | None = None,
    protected_roots: tuple[Path, ...] = (),
) -> RunningSeat:
    """Spawn a seat in a disk-persisted staging directory outside <board> until seal.

    `attempt_mono`/`seat_deadline_mono` come from the same paired clock sample that was persisted into
    `round.json` before spawning, so online kills and crash-adoption checks share one start point.
    """
    seat_id = seat_meta["seat_id"]
    if stage_dir is None:
        stage_dir = allocate_inflight_stage_dir(state_root, board_id, round_num, seat_id)
    seat_meta["attempt_id"] = stage_dir.name
    seat_meta["staged_dir"] = str(stage_dir)

    child_env = build_sanitized_seat_env(seat_cfg)
    write_redaction_literals(
        stage_dir,
        seat_id,
        collect_redaction_literals(seat_cfg, child_env),
        collect_secret_literals(child_env),
    )

    egress_policy = str(seat_cfg.get("egress") or "run_with_proxy")
    if egress_policy not in ("run_with_proxy", "none"):
        raise ValueError(
            f"席位 {seat_meta['seat_id']} 配置了非法的 egress={egress_policy!r}（仅允许 'run_with_proxy' 或 'none'，§9.3）"
        )

    handle = build_running_seat_handle(
        seat_meta=seat_meta,
        seat_cfg=seat_cfg,
        state_root=state_root,
        board_id=board_id,
        round_num=round_num,
        stage_dir=stage_dir,
        proc=None,
        pid=0,
        started_at=attempt_mono,
        seat_deadline_mono=seat_deadline_mono,
    )

    (round_dir / "reviews").mkdir(parents=True, exist_ok=True)
    (round_dir / "logs").mkdir(parents=True, exist_ok=True)

    kind = str(seat_cfg.get("kind") or "command")
    dsh_patch_file: Path | None = None
    dsh_exe: str | None = None
    if kind == "dsh":
        dsh_exe = resolve_cli_binary(seat_cfg.get("cli", "dsh"))
        if not dsh_exe:
            raise FileNotFoundError("未找到 dsh 可执行文件")
        dsh_patch_file = write_dsh_model_patch(
            model=str(seat_cfg.get("model") or "").strip(),
            provider=str(seat_cfg.get("dsh_provider") or "deepseek-official").strip(),
            stage_dir=stage_dir,
            seat_id=seat_id,
        )

    mcode_tmp_dir: Path | None = None
    if kind == "mcode":
        mcode_tmp_dir = stage_dir / ".mcode-tmp"
        mcode_tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        child_env["TMPDIR"] = str(mcode_tmp_dir)

    launch_spec = build_launch_spec(seat_meta, seat_cfg)
    atomic_write_json(stage_dir / f"{seat_id}.launch.json", launch_spec, mode=0o600)

    true_argv, uses_stdin = build_true_cli_command(
        seat_cfg=seat_cfg,
        skill_root=skill_root,
        round_input_dir=round_dir / "input",
        snapshot_wt=snapshot_wt,
        codex_out_part=handle.codex_out_part,
        seat_id=seat_id,
        dsh_patch_file=dsh_patch_file,
        mcode_tmp_dir=mcode_tmp_dir,
        protected_roots=(state_root, round_dir.parent, *protected_roots),
        search_path=child_env.get("PATH"),
    )

    dsh_dump_file = stage_dir / f"{seat_id}.dsh-dump.yml"
    dsh_probe_rc_file = stage_dir / f"{seat_id}.dsh-probe.rc"
    rwp_script = resolve_rwp_script(seat_cfg, global_rwp_script) if egress_policy == "run_with_proxy" else None
    launch_argv = build_seat_wrapper_argv(
        egress_policy=egress_policy,
        rwp_script=rwp_script,
        pgid_file=handle.pgid_file,
        fd3_part=handle.fd3_part,
        staged_stderr=handle.staged_stderr,
        exit_rc_file=handle.exit_rc_file,
        egress_log=handle.egress_log,
        dsh_exe=dsh_exe if (kind == "dsh" and dsh_patch_file is not None) else None,
        dsh_patch_file=dsh_patch_file if kind == "dsh" else None,
        dsh_dump_file=dsh_dump_file,
        dsh_probe_rc_file=dsh_probe_rc_file,
        true_argv=true_argv,
    )

    egress_fd_raw = os.open(str(handle.egress_log), os.O_CREAT | os.O_WRONLY | os.O_TRUNC | os.O_APPEND, 0o600)
    latest_egress_link = handle.egress_log.parent / f"{seat_id}.log"
    if latest_egress_link != handle.egress_log:
        tmp_lnk = handle.egress_log.parent / f".{seat_id}.{os.getpid()}.lnk"
        try:
            if tmp_lnk.exists() or tmp_lnk.is_symlink():
                tmp_lnk.unlink()
            tmp_lnk.symlink_to(handle.egress_log.name)
            os.replace(tmp_lnk, latest_egress_link)
        except OSError:
            if tmp_lnk.exists() or tmp_lnk.is_symlink():
                try:
                    tmp_lnk.unlink()
                except OSError:
                    pass
    f_egress = os.fdopen(egress_fd_raw, "wb")
    open_handles: list[Any] = [f_egress]
    alive_lock_fd: int | None = None

    try:
        alive_lock_fd = open_high_alive_lock_fd(handle.alive_lock_file)
        if uses_stdin:
            f_stdin = open(round_dir / "input/request.md", "rb")
            open_handles.append(f_stdin)
            stdin_arg: Any = f_stdin
        else:
            stdin_arg = subprocess.DEVNULL

        proc = subprocess.Popen(
            launch_argv,
            stdin=stdin_arg,
            stdout=f_egress,
            stderr=subprocess.STDOUT,
            cwd=str(snapshot_wt),
            env=child_env,
            pass_fds=(alive_lock_fd,),
            start_new_session=True,
        )
    finally:
        if alive_lock_fd is not None:
            try:
                os.close(alive_lock_fd)
            except OSError:
                pass
        for fh in open_handles:
            try:
                fh.close()
            except OSError:
                pass

    seat_meta["pid"] = proc.pid
    handle.proc = proc
    handle.pid = proc.pid
    if attempt_mono is None:
        handle.started_at = time.monotonic()
    return handle


def _tail_text(path: Path, max_chars: int = 600, literals: list[str] | None = None) -> str:
    if not path.is_file():
        return ""
    # Redact before truncating so a secret straddling the cut can never leak a partial literal.
    txt = redact_text(path.read_text(encoding="utf-8", errors="replace").strip(), literals)
    if len(txt) <= max_chars:
        return txt
    return "..." + txt[-max_chars:]


def _claude_json_error_tail(path: Path, max_chars: int = 600, literals: list[str] | None = None) -> str:
    """Extract only whitelisted error message fields from a `claude-json` stdout envelope."""
    if not path.is_file():
        return ""
    raw = path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw:
        return ""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        txt = "claude-json malformed error output" if raw.startswith("{") else redact_text(raw, literals)
    else:
        parts: list[str] = []
        if isinstance(data, dict):
            for key in ("subtype", "result", "error", "message"):
                val = data.get(key)
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
                elif isinstance(val, dict) and isinstance(val.get("message"), str) and val["message"].strip():
                    parts.append(val["message"].strip())
            errs = data.get("errors")
            if isinstance(errs, list):
                parts.extend(str(e).strip() for e in errs if isinstance(e, (str, int, float)) and str(e).strip())
        txt = redact_text(": ".join(parts) or "claude-json non-zero exit", literals)
    return txt if len(txt) <= max_chars else "..." + txt[-max_chars:]


def exit_receipt_epoch(running: RunningSeat) -> float | None:
    """Wall-clock time the wrapper recorded the child's exit code (`<seat_id>.exit.rc` mtime)."""
    try:
        return running.exit_rc_file.stat().st_mtime
    except OSError:
        return None


def late_exit_reason(seat_meta: dict[str, Any], receipt_epoch: float | None) -> str | None:
    """Classify a self-exited attempt whose exit receipt landed after its seat or window deadline."""
    if receipt_epoch is None:
        return None
    exceeded: list[tuple[float, str]] = []
    for field, reason in (("seat_deadline_epoch", "seat_timeout"), ("attempt_round_deadline_epoch", "deadline_timeout")):
        dl = as_epoch(seat_meta.get(field))
        if dl is not None and receipt_epoch > dl:
            exceeded.append((dl, reason))
    # The earliest exceeded deadline is the one that would have killed the attempt online.
    return min(exceeded)[1] if exceeded else None


def _fail_seat(
    seat: dict[str, Any],
    running: RunningSeat,
    status: str,
    reason: str,
) -> dict[str, Any]:
    seat["status"] = status
    seat["parse_state"] = "incomplete"
    seat["failure_reason"] = reason
    if running.staged_review.exists():
        try:
            running.staged_review.unlink()
        except OSError:
            pass
    _cleanup_parts(running)
    return seat


def finalize_finished_seat(
    running: RunningSeat,
    rc: int,
    expected_snapshot_id: str,
    round_num: int,
    timed_out: bool = False,
    timeout_reason: str | None = None,
) -> dict[str, Any]:
    """Finalize a finished attempt fail-closed: enforce `.redact.json` / `.quarantined` before reading any output."""
    seat = dict(running.seat_meta)
    receipt_epoch = exit_receipt_epoch(running)
    completed_ep = receipt_epoch if receipt_epoch is not None else time.time()
    started_epoch = as_epoch(seat.get("started_epoch"))
    if receipt_epoch is not None and started_epoch is not None and receipt_epoch >= started_epoch:
        elapsed = round(receipt_epoch - started_epoch, 2)
    else:
        elapsed = round(time.monotonic() - running.started_at, 2)

    reason = timeout_reason or ("deadline_timeout" if timed_out else None)
    if reason is None:
        reason = late_exit_reason(seat, receipt_epoch)

    quarantined = is_stage_quarantined(running.stage_dir, running.seat_id, seat)
    req = is_redaction_manifest_required(running.stage_dir, running.seat_id, origin=str(seat.get("origin") or ""))
    manifest = None if quarantined else load_redaction_manifest_strict(running.stage_dir, running.seat_id, required=req)
    if manifest is None:
        mark_stage_quarantined(running.stage_dir, running.seat_id)
        seat["exit_code"] = rc
        seat["duration_sec"] = elapsed
        seat["completed_epoch"] = completed_ep
        seat["finished_at"] = utc_now_iso()
        seat["stderr_tail"] = ""
        seat["verdict"] = None
        seat["parse_state"] = "incomplete"
        seat["redaction_quarantined"] = True
        seat["redaction_verified"] = True
        if reason is not None:
            seat["status"] = "timeout"
            seat["failure_reason"] = reason
        else:
            seat["status"] = "failed"
            seat["failure_reason"] = "redaction_list_unreadable"
        return seat

    literals, _ = manifest
    seat = _finalize_finished_seat_with_literals(
        seat=seat,
        running=running,
        rc=rc,
        elapsed=elapsed,
        reason=reason,
        literals=literals,
        expected_snapshot_id=expected_snapshot_id,
        round_num=round_num,
    )
    for field in ("failure_reason", "stderr_tail"):
        if isinstance(seat.get(field), str):
            seat[field] = redact_text(seat[field], literals)
    seat["completed_epoch"] = completed_ep
    seat["redaction_verified"] = True
    return seat


def _finalize_finished_seat_with_literals(
    *,
    seat: dict[str, Any],
    running: RunningSeat,
    rc: int,
    elapsed: float,
    reason: str | None,
    literals: list[str],
    expected_snapshot_id: str,
    round_num: int,
) -> dict[str, Any]:
    """Idempotently validate and finalize seat output inside its disk-persisted stage_dir with verified `literals`."""
    seat["exit_code"] = rc
    seat["duration_sec"] = elapsed
    seat["finished_at"] = utc_now_iso()
    fmt = seat_output_format(running.seat_cfg)
    seat["stderr_tail"] = _tail_text(running.staged_stderr, literals=literals)
    if rc != 0 and not seat["stderr_tail"]:
        if fmt == "claude-json":
            seat["stderr_tail"] = _claude_json_error_tail(running.fd3_part, literals=literals)
        else:
            # Some CLIs (e.g. `claude -p`) print failures to stdout, which lands in the fd3/codex part files.
            for part in (running.codex_out_part, running.fd3_part):
                tail = _tail_text(part, literals=literals)
                if tail:
                    seat["stderr_tail"] = tail
                    break

    egress_policy = str(running.seat_cfg.get("egress") or "run_with_proxy")
    egress_txt = running.egress_log.read_text(encoding="utf-8", errors="replace") if running.egress_log.is_file() else ""

    if reason is not None:
        return _fail_seat(seat, running, "timeout", reason)

    if egress_policy == "run_with_proxy":
        passed_banner = "✓ 住宅代理出口校验通过" in egress_txt
        if not passed_banner:
            seat["egress_verified"] = False
            seat["egress_transient"] = is_transient_egress_failure(egress_txt)
            # Redact the full log before truncating so a cut can never expose a partial secret literal.
            reason = redact_text(egress_txt.strip(), literals)[-500:] or f"missing residential egress verification banner (rc={rc})"
            return _fail_seat(seat, running, "blocked:egress", reason)
        seat["egress_verified"] = True
    else:
        seat["egress_verified"] = None

    if rc != 0:
        if is_model_unsupported_failure(seat["stderr_tail"]):
            # Same binary would fail again: skip auto-retry and surface a "please upgrade the CLI" hint instead.
            seat["model_unsupported"] = True
        if running.proc is None and not running.exit_rc_file.is_file():
            return _fail_seat(seat, running, "failed", f"missing_exit_receipt (rc={rc}): {seat['stderr_tail']}")
        return _fail_seat(seat, running, "failed", f"exit_code={rc}: {seat['stderr_tail']}")

    if str(running.seat_cfg.get("kind") or "") == "dsh":
        expected_model = str(seat.get("model") or "").strip()
        dsh_probe_rc = running.stage_dir / f"{seat['seat_id']}.dsh-probe.rc"
        dsh_dump = running.stage_dir / f"{seat['seat_id']}.dsh-dump.yml"
        verified = False
        if expected_model and dsh_probe_rc.is_file() and dsh_dump.is_file():
            if dsh_probe_rc.read_text(encoding="utf-8", errors="replace").strip() == "0":
                eff_m = extract_dsh_agent_default_model(dsh_dump.read_text(encoding="utf-8", errors="replace"))
                verified = eff_m == expected_model
        seat["model_verified"] = verified
        seat["independence"] = (
            compute_independence(
                str(seat.get("author_vendor") or "unknown"),
                str(seat.get("vendor") or "unknown"),
                bool(seat.get("same_cli")),
            )
            if verified
            else "peer"
        )

    invalid_md_path = running.stage_dir / f"{seat['seat_id']}.invalid.md"
    already_staged = running.staged_review.is_file() and running.staged_review.stat().st_size > 0

    try:
        if already_staged:
            _cleanup_parts(running)
        elif invalid_md_path.is_file() and invalid_md_path.stat().st_size > 0 and not running.fd3_part.is_file() and not running.codex_out_part.is_file():
            os.replace(invalid_md_path, running.staged_review)
            _cleanup_parts(running)
        elif fmt == "codex-json":
            source_part = (
                running.codex_out_part
                if running.codex_out_part.is_file() and running.codex_out_part.stat().st_size > 0
                else running.fd3_part
            )
            if not source_part.is_file() or source_part.stat().st_size == 0:
                raise ValueError("codex 未产出 JSON 文件")
            raw_json = source_part.read_text(encoding="utf-8", errors="replace")
            md_text = translate_codex_json_to_markdown(raw_json)
            atomic_write_text(running.staged_review, md_text, mode=0o600)
            _cleanup_parts(running)
        elif fmt == "claude-json":
            if not running.fd3_part.is_file() or running.fd3_part.stat().st_size == 0:
                raise ValueError("claude 未产出 JSON 文件")
            # Claude's envelope contains session and account metadata outside the review.
            raw_json = running.fd3_part.read_text(encoding="utf-8", errors="replace")
            md_text = translate_claude_json_to_markdown(raw_json)
            atomic_write_text(running.staged_review, md_text, mode=0o600)
            _cleanup_parts(running)
        elif fmt == "agy-json":
            if running.fd3_part.is_file():
                raw_json = running.fd3_part.read_text(encoding="utf-8", errors="replace")
                os.replace(running.fd3_part, running.staged_raw_json)
            elif running.staged_raw_json.is_file():
                raw_json = running.staged_raw_json.read_text(encoding="utf-8", errors="replace")
            else:
                raise ValueError("agy 未产出 JSON 文件")
            md_text = translate_agy_json_to_markdown(raw_json)
            atomic_write_text(running.staged_review, md_text, mode=0o600)
            _cleanup_parts(running)
        else:
            source_part = None
            if running.codex_out_part.is_file() and running.codex_out_part.stat().st_size > 0:
                source_part = running.codex_out_part
            elif running.fd3_part.is_file() and running.fd3_part.stat().st_size > 0:
                source_part = running.fd3_part

            if source_part is None:
                return _fail_seat(seat, running, "failed", "empty_output")

            os.replace(source_part, running.staged_review)
            _cleanup_parts(running)
    except Exception as exc:
        return _fail_seat(seat, running, "failed", f"translation_or_io_error: {exc}")

    md_content = running.staged_review.read_text(encoding="utf-8", errors="replace")
    parsed = parse_review_markdown(
        md_content,
        expected_snapshot_id=expected_snapshot_id,
        round_num=round_num,
        seat_id=seat["seat_id"],
        seat_label=seat.get("display_name", seat["seat_id"]),
    )
    seat["status"] = "done" if parsed["seat_state"] != "incomplete" else "invalid_contract"
    seat["parse_state"] = parsed["seat_state"]
    seat["verdict"] = parsed["verdict"]
    if parsed["seat_state"] == "incomplete":
        seat["failure_reason"] = parsed["reason"]
        if running.staged_review.exists():
            os.replace(running.staged_review, invalid_md_path)
    return seat


def _cleanup_parts(running: RunningSeat) -> None:
    """Remove transient `.part` files while keeping `exit.rc` and staged artifacts for crash-safe idempotency."""
    for p in (running.fd3_part, running.codex_out_part):
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def poll_running_seat(running: RunningSeat) -> int | None:
    """Return exit code if seat has terminated, or None if still running (requires persisted `exit.rc` on orphan adoption)."""
    if running.proc is not None:
        return running.proc.poll()
    if is_seat_stage_locked(running.stage_dir):
        return None
    if running.exit_rc_file.is_file():
        try:
            lines = [ln.strip() for ln in running.exit_rc_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
            return int(lines[-1], 10) if lines else 1
        except ValueError:
            return 1
    return -9


def kill_running_seat(running: RunningSeat) -> None:
    """Terminate a verified live or adopted seat process group (recovering `.pgid` if parent died before saving PID) and reap."""
    proc_done = running.proc is None or running.proc.poll() is not None
    if proc_done and not is_seat_stage_locked(running.stage_dir):
        return
    pid = (
        running.proc.pid
        if running.proc is not None
        else read_persisted_seat_pgid(running.stage_dir, running.seat_id, running.pid)
    )
    if pid <= 0:
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        if running.proc is not None:
            try:
                running.proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
        return
    except OSError:
        if running.proc is not None:
            running.proc.terminate()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        proc_done = running.proc is None or running.proc.poll() is not None
        if proc_done and not is_seat_stage_locked(running.stage_dir):
            return
        time.sleep(0.05)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        if running.proc is not None and running.proc.poll() is None:
            running.proc.kill()
    if running.proc is not None:
        try:
            running.proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass
    reap_deadline = time.monotonic() + 1.5
    while is_seat_stage_locked(running.stage_dir) and time.monotonic() < reap_deadline:
        time.sleep(0.05)


def should_trigger_fallback(seat: dict[str, Any]) -> bool:
    if seat.get("status") == "done" and seat.get("parse_state") != "incomplete":
        return False
    if seat.get("parse_state") == "incomplete":
        return True
    if seat.get("status") in FAILURE_SEAT_STATUSES:
        return True
    return False


def trigger_author_wakeup(
    board_meta: dict[str, Any],
    round_num: int,
    board_dir: Path,
    timeout_sec: float = 15.0,
    round_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Idempotently deliver wake notification when author_cli == 'codex', deduplicating via receiver queue & receipt (§7)."""
    author_cli = str(board_meta.get("author_cli") or "").strip().lower()
    author_session = str(board_meta.get("author_session") or "").strip()
    if author_cli != "codex" or not author_session:
        return {"triggered": False, "channel": author_cli or "background_exit"}

    seal_gen = int((round_meta or {}).get("seal_generation") or 1)
    wakeup_token = f"[review-board:wakeup:{board_meta['board_id']}:r{round_num:02d}:g{seal_gen}]"
    dedupe_reason = codex_receiver_has_wakeup(author_session, wakeup_token, round_meta)
    if dedupe_reason is not None:
        return {
            "triggered": True,
            "deduped": True,
            "reason": dedupe_reason,
            "wakeup_id": wakeup_token,
            "channel": "codex_queue_resume",
        }

    codex_bin = os.environ.get("REVIEW_BOARD_CODEX_BIN", "").strip() or resolve_cli_binary("codex")
    if not codex_bin:
        return {"triggered": False, "channel": "codex", "error": "codex binary not found"}

    attended = (round_meta or {}).get("decision_mode") == "attended"
    action_tail = (
        "仅成功且未跳过时读取返回的 inbox_md，按人工把关模式提交核实分析；awaiting_release=true 时交付预填建议与看板链接后结束当前回合等待用户消息，禁止自行修改或结算。"
        if attended
        else "仅成功且未跳过时读取返回的 inbox_md 并裁决。"
    )
    msg = (
        f"{wakeup_token} 讨论区 {board_meta['alias']} ({board_meta['board_id']}) 第 {round_num:02d} 轮评审已全部封轮。"
        f"请先单独执行 `review-board collect {board_meta['board_id']} --round {round_num} --if-generation {seal_gen}`。"
        f"若 skipped=true 则静默结束，不再读取或汇报。{action_tail}"
    )
    try:
        res = subprocess.run(
            [codex_bin, "queue", "--thread", author_session, "--message", msg, "--resume"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {
            "triggered": False,
            "wakeup_id": wakeup_token,
            "channel": "codex_queue_resume",
            "error": f"wakeup command timed out after {timeout_sec}s",
        }
    return {
        "triggered": res.returncode == 0,
        "wakeup_id": wakeup_token,
        "channel": "codex_queue_resume",
        "rc": res.returncode,
        "stderr": res.stderr.decode("utf-8", "replace").strip()[:300],
    }
