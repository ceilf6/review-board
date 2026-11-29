"""Cross-CLI seat runners, canonical seat builder, residential egress wrapper, and wakeups (§7, §8, §9)."""

from __future__ import annotations

from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import time
from typing import Any

from .locks import atomic_write_json, atomic_write_text, seal_and_board_lock, utc_now_iso
from .parser import (
    FAILURE_SEAT_STATUSES,
    RETRYABLE_FAILURE_STATUSES,
    TERMINAL_SEAT_STATUSES,
    parse_review_markdown,
    translate_agy_json_to_markdown,
)
from .privacy import strip_ip_literals


TRANSPARENT_BODY = 'exec "$@" >&3 2>&4 3>&- 4>&-'
DEFAULT_XDG_RWP_PATH = Path.home() / ".local/share/run-with-proxy/run-with-proxy.sh"


class EgressScriptMissingError(FileNotFoundError):
    """Raised when residential egress wrapper script is required (`egress == 'run_with_proxy'`) but missing."""


def derive_vendor(model: str | None) -> str:
    """Derive vendor strictly from effective pinned model string prefix (§8.3)."""
    if not model:
        return "unknown"
    m = model.strip().lower()
    if not m:
        return "unknown"
    if m.startswith("claude-"):
        return "anthropic"
    if m.startswith(("gpt-", "codex")) or re.match(r"^o\d", m):
        return "openai"
    if m.startswith("gemini-"):
        return "google"
    if m.startswith("deepseek-"):
        return "deepseek"
    return "unknown"


def compute_independence(author_vendor: str, seat_vendor: str) -> str:
    """Only explicitly pinned cross-vendor seats qualify as `independent` (§8.3)."""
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
        "independence": compute_independence(author_vendor, svendor),
        "egress": egress,
        "delivered": delivered,
        "status": status,
        "parse_state": None,
        "verdict": None,
        "staged_dir": None,
    }
    if is_fallback:
        record["is_fallback"] = True
    if extra:
        record.update(extra)
    return record


def sync_seat_config_fields(srec: dict[str, Any], scfg: dict[str, Any], author_vendor: str) -> None:
    """Re-synchronize model, vendor, independence, and egress when launching/retrying a headless seat."""
    clean_model = str(scfg.get("model") or "").strip() or None
    svendor = derive_vendor(clean_model)
    srec["model"] = clean_model
    srec["vendor"] = svendor
    srec["independence"] = compute_independence(author_vendor, svendor)
    srec["egress"] = str(scfg.get("egress") or "run_with_proxy")


def allocate_inflight_stage_dir(state_root: Path, board_id: str, round_num: int, seat_id: str) -> Path:
    nonce = secrets.token_hex(8)
    stage_dir = state_root / "inflight" / board_id / f"round-{round_num:02d}" / f"{seat_id}-{nonce}"
    stage_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(stage_dir, 0o700)
    return stage_dir.resolve()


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


def _merge_reviewer_cfg(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for top_key in ("default_seats", "fallback_seats", "rwp_script"):
        if top_key in override:
            merged[top_key] = override[top_key]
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


def resolve_cli_binary(cli_name: str) -> str | None:
    if os.path.sep in cli_name:
        p = Path(cli_name).expanduser()
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    found = shutil.which(cli_name)
    if found:
        return found
    for fallback_dir in (Path.home() / ".local/bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        cand = fallback_dir / cli_name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def build_sanitized_seat_env(
    seat_cfg: dict[str, Any],
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Strip shell startup hooks and inherited RUN_WITH_PROXY_BACKEND (§8.1, §9.2)."""
    src = dict(os.environ if base_env is None else base_env)
    keys_to_remove = [
        k for k in src
        if k in ("BASH_ENV", "ENV", "RUN_WITH_PROXY_BACKEND", "CLAUDECODE")
        or k.startswith("BASH_FUNC_")
    ]
    for k in keys_to_remove:
        src.pop(k, None)

    extra_paths = [str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    cur_path = src.get("PATH", "/usr/bin:/bin")
    path_parts = cur_path.split(":")
    for ep in reversed(extra_paths):
        if ep not in path_parts:
            path_parts.insert(0, ep)
    src["PATH"] = ":".join(path_parts)

    if seat_cfg.get("kind") == "dsh":
        src["DSH_PERMISSION_MODE"] = "read-only"
        if not src.get("DEEPSEEK_API_KEY", "").strip():
            key_file = Path(os.environ.get("REVIEW_BOARD_DSH_KEY_FILE") or (Path.home() / ".dsh/deepseek_api_key"))
            if key_file.is_file():
                key_val = key_file.read_text(encoding="utf-8").strip()
                if key_val:
                    src["DEEPSEEK_API_KEY"] = key_val

    for ek, ev in (seat_cfg.get("env") or {}).items():
        if ek in ("BASH_ENV", "ENV", "RUN_WITH_PROXY_BACKEND") or ek.startswith("BASH_FUNC_"):
            continue
        src[str(ek)] = str(ev)

    return src


def build_true_cli_command(
    *,
    seat_cfg: dict[str, Any],
    skill_root: Path,
    round_input_dir: Path,
    snapshot_wt: Path,
    codex_out_part: Path,
    seat_id: str,
) -> tuple[list[str], bool]:
    kind = seat_cfg.get("kind", "command")
    model = str(seat_cfg.get("model") or "").strip()
    request_md = round_input_dir / "request.md"

    if kind == "codex":
        exe = resolve_cli_binary(seat_cfg.get("cli", "codex"))
        if not exe:
            raise FileNotFoundError("未找到 codex 可执行文件")
        if not model:
            raise ValueError("codex 席位必须显式配置 model (-m)")
        argv = [
            exe,
            "exec",
            "-s",
            "read-only",
            "-m",
            model,
            "-C",
            str(snapshot_wt),
            "--skip-git-repo-check",
            "-o",
            str(codex_out_part),
            "-",
        ]
        return argv, True

    if kind == "agy":
        exe = resolve_cli_binary(seat_cfg.get("cli", "agy"))
        if not exe:
            raise FileNotFoundError("未找到 agy 可执行文件")
        if not model:
            raise ValueError("agy 席位必须显式配置 model (--model)")
        schema_path = skill_root / "assets/agy-review.schema.json"
        effort = str(seat_cfg.get("effort") or "high")
        short_prompt = (
            f"请读取 {request_md} 中的完整评审请求与快照，按需在只读源码快照 {snapshot_wt} 中抽样核对真实源码，"
            "并严格按 JSON Schema 输出评审结果（snapshot 字段必须原样回填请求中的 snapshot_id；"
            "若 verdict 为 '通过' 且无发现，findings 置为空数组且省略 summary 或置空字符串）。"
        )
        argv = [
            exe,
            "--model",
            model,
            "--effort",
            effort,
            "--mode",
            "plan",
            "--output-format",
            "json",
            "--json-schema",
            str(schema_path),
            "--add-dir",
            str(round_input_dir),
            "--add-dir",
            str(snapshot_wt),
            f"-p={short_prompt}",
        ]
        return argv, False

    if kind == "dsh":
        exe = resolve_cli_binary(seat_cfg.get("cli", "dsh"))
        if not exe:
            raise FileNotFoundError("未找到 dsh 可执行文件")
        return [exe, "--profile", "headless", "--approval-policy", "never", "-"], True

    if kind == "claude":
        exe = resolve_cli_binary(seat_cfg.get("cli", "claude"))
        if not exe:
            raise FileNotFoundError("未找到 claude 可执行文件")
        argv = [exe, "-p"]
        if model:
            argv.extend(["--model", model])
        max_turns = str(seat_cfg.get("max_turns") or 8)
        argv.extend([
            "--permission-mode",
            "plan",
            "--permission-prompts",
            "none",
            "--tools",
            "Read,Grep,Glob",
            "--add-dir",
            str(round_input_dir),
            "--add-dir",
            str(snapshot_wt),
            "--max-turns",
            max_turns,
            "--output-format",
            "text",
        ])
        return argv, True

    if kind == "command":
        raw_argv = seat_cfg.get("argv")
        if not isinstance(raw_argv, list) or not raw_argv:
            raise ValueError(f"command 席位 {seat_id} 缺少非空 argv 列表")
        mapping = {
            "{snapshot_wt}": str(snapshot_wt),
            "{input_dir}": str(round_input_dir),
            "{request_md}": str(request_md),
            "{model}": model,
            "{seat_id}": seat_id,
        }
        expanded = []
        for token in raw_argv:
            t = str(token)
            for k, v in mapping.items():
                t = t.replace(k, v)
            expanded.append(t)
        uses_stdin = bool(seat_cfg.get("stdin_request", True))
        return expanded, uses_stdin

    raise ValueError(f"未知的席位类型 kind={kind!r}")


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
    alive_lock_file: Path
    egress_log: Path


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
) -> RunningSeat:
    seat_id = seat_meta["seat_id"]
    fmt = seat_output_format(seat_cfg)
    egress_dir = state_root / "egress" / board_id / f"round-{round_num:02d}"
    egress_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(egress_dir, 0o700)
    return RunningSeat(
        seat_id=seat_id,
        seat_meta=seat_meta,
        seat_cfg=seat_cfg,
        proc=proc,
        pid=pid,
        started_at=started_at if started_at is not None else time.monotonic(),
        stage_dir=stage_dir,
        fd3_part=(stage_dir / f"{seat_id}.raw.json.part") if fmt == "agy-json" else (stage_dir / f"{seat_id}.md.part"),
        codex_out_part=stage_dir / f"{seat_id}.codex-last.part",
        staged_stderr=stage_dir / f"{seat_id}.stderr.log",
        staged_raw_json=stage_dir / f"{seat_id}.raw.json",
        staged_review=stage_dir / f"{seat_id}.md",
        exit_rc_file=stage_dir / f"{seat_id}.exit.rc",
        alive_lock_file=stage_dir / f"{seat_id}.alive.lock",
        egress_log=egress_dir / f"{seat_id}.log",
    )


def is_pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def is_seat_stage_locked(stage_dir: Path | str | None) -> bool:
    """Check kernel flock on `<stage_dir>/*.alive.lock` (inherited across `exec`, immune to PID reuse & argv changes)."""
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
) -> RunningSeat:
    """Spawn a seat in a disk-persisted staging directory outside <board> until seal."""
    egress_policy = str(seat_cfg.get("egress") or "run_with_proxy")
    if egress_policy not in ("run_with_proxy", "none"):
        raise ValueError(
            f"席位 {seat_meta['seat_id']} 配置了非法的 egress={egress_policy!r}（仅允许 'run_with_proxy' 或 'none'，§9.3）"
        )

    seat_id = seat_meta["seat_id"]
    stage_dir = allocate_inflight_stage_dir(state_root, board_id, round_num, seat_id)
    seat_meta["staged_dir"] = str(stage_dir)
    handle = build_running_seat_handle(
        seat_meta=seat_meta,
        seat_cfg=seat_cfg,
        state_root=state_root,
        board_id=board_id,
        round_num=round_num,
        stage_dir=stage_dir,
        proc=None,
        pid=0,
    )

    (round_dir / "reviews").mkdir(parents=True, exist_ok=True)
    (round_dir / "logs").mkdir(parents=True, exist_ok=True)

    true_argv, uses_stdin = build_true_cli_command(
        seat_cfg=seat_cfg,
        skill_root=skill_root,
        round_input_dir=round_dir / "input",
        snapshot_wt=snapshot_wt,
        codex_out_part=handle.codex_out_part,
        seat_id=seat_id,
    )
    child_env = build_sanitized_seat_env(seat_cfg)

    if egress_policy == "run_with_proxy":
        rwp_script = resolve_rwp_script(seat_cfg, global_rwp_script)
        # Run `run_with_proxy` inside a subshell `( ... )` so its internal `exec` replaces only the subshell,
        # preserving the outer supervisor bash (`pgid == pid`, `stage_dir` in argv) and writing `exit.rc`!
        outer_script = (
            'fd3_out="$1"; fd4_err="$2"; rc_out="$3"; rwp="$4"; shift 4\n'
            'exec 3>"$fd3_out" 4>"$fd4_err"\n'
            'rc=0\n'
            '( source "$rwp" && '
            f"run_with_proxy /bin/bash -c '{TRANSPARENT_BODY}' _ \"$@\" ) || rc=$?\n"
            'printf "%s\\n" "$rc" > "$rc_out"\n'
            'exit "$rc"\n'
        )
        launch_argv = [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            outer_script,
            "_",
            str(handle.fd3_part),
            str(handle.staged_stderr),
            str(handle.exit_rc_file),
            str(rwp_script),
            *true_argv,
        ]
    else:
        outer_script = (
            'fd3_out="$1"; fd4_err="$2"; rc_out="$3"; shift 3\n'
            'exec 3>"$fd3_out" 4>"$fd4_err"\n'
            'rc=0\n'
            f"/bin/bash --noprofile --norc -c '{TRANSPARENT_BODY}' _ \"$@\" || rc=$?\n"
            'printf "%s\\n" "$rc" > "$rc_out"\n'
            'exit "$rc"\n'
        )
        launch_argv = [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            outer_script,
            "_",
            str(handle.fd3_part),
            str(handle.staged_stderr),
            str(handle.exit_rc_file),
            *true_argv,
        ]

    egress_fd_raw = os.open(str(handle.egress_log), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    f_egress = os.fdopen(egress_fd_raw, "wb")
    open_handles: list[Any] = [f_egress]

    alive_lock_fd = os.open(str(handle.alive_lock_file), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(alive_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.set_inheritable(alive_lock_fd, True)

    if uses_stdin:
        f_stdin = open(round_dir / "input/request.md", "rb")
        open_handles.append(f_stdin)
        stdin_arg: Any = f_stdin
    else:
        stdin_arg = subprocess.DEVNULL

    try:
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
    handle.started_at = time.monotonic()
    return handle


def _tail_text(path: Path, max_chars: int = 600) -> str:
    if not path.is_file():
        return ""
    txt = path.read_text(encoding="utf-8", errors="replace").strip()
    if len(txt) <= max_chars:
        return strip_ip_literals(txt)
    return strip_ip_literals("..." + txt[-max_chars:])


def _fail_seat(
    seat: dict[str, Any],
    running: RunningSeat,
    status: str,
    reason: str,
) -> dict[str, Any]:
    seat["status"] = status
    seat["parse_state"] = "incomplete"
    seat["failure_reason"] = reason
    _cleanup_parts(running)
    return seat


def finalize_finished_seat(
    running: RunningSeat,
    rc: int,
    expected_snapshot_id: str,
    round_num: int,
    timed_out: bool = False,
) -> dict[str, Any]:
    """Validate and finalize seat output inside its disk-persisted stage_dir; fail-closed on missing egress banner."""
    elapsed = round(time.monotonic() - running.started_at, 2)
    seat = dict(running.seat_meta)
    seat["exit_code"] = rc
    seat["duration_sec"] = elapsed
    seat["finished_at"] = utc_now_iso()
    seat["stderr_tail"] = _tail_text(running.staged_stderr)

    egress_policy = str(running.seat_cfg.get("egress") or "run_with_proxy")
    egress_txt = running.egress_log.read_text(encoding="utf-8", errors="replace") if running.egress_log.is_file() else ""

    if timed_out:
        return _fail_seat(seat, running, "timeout", "deadline_timeout")

    if egress_policy == "run_with_proxy":
        passed_banner = "✓ 住宅代理出口校验通过" in egress_txt
        if not passed_banner:
            seat["egress_verified"] = False
            reason = strip_ip_literals(egress_txt.strip()[-500:] or f"missing residential egress verification banner (rc={rc})")
            return _fail_seat(seat, running, "blocked:egress", reason)
        seat["egress_verified"] = True
    else:
        seat["egress_verified"] = None

    if rc != 0:
        return _fail_seat(seat, running, "failed", f"exit_code={rc}: {seat['stderr_tail']}")

    fmt = seat_output_format(running.seat_cfg)
    try:
        if fmt == "agy-json":
            if not running.fd3_part.is_file():
                raise ValueError("agy 未产出 JSON 文件")
            raw_json = running.fd3_part.read_text(encoding="utf-8", errors="replace")
            os.replace(running.fd3_part, running.staged_raw_json)
            md_text = translate_agy_json_to_markdown(raw_json)
            atomic_write_text(running.staged_review, md_text)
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
            os.replace(running.staged_review, running.stage_dir / f"{seat['seat_id']}.invalid.md")
    return seat


def publish_persisted_staged_seats(round_dir: Path, seats: list[dict[str, Any]], state_root: Path) -> None:
    """Publish staged files recorded in `round.json` (`staged_dir`) into `round_dir/{reviews,logs}/` (crash-recoverable)."""
    board_id = ""
    bjson = round_dir.parent / "board.json"
    rjson = round_dir / "round.json"
    if bjson.is_file():
        board_id = str(json.loads(bjson.read_text(encoding="utf-8")).get("board_id") or "")
    elif rjson.is_file():
        board_id = str(json.loads(rjson.read_text(encoding="utf-8")).get("board_id") or "")
    inflight_base = (
        (state_root / "inflight" / board_id / round_dir.name).resolve()
        if board_id
        else (state_root / "inflight").resolve()
    )
    reviews_dir = round_dir / "reviews"
    logs_dir = round_dir / "logs"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)

    for s in seats:
        sdir_raw = s.get("staged_dir")
        if not sdir_raw:
            continue
        sdir = Path(str(sdir_raw))
        if not sdir.is_dir():
            s["staged_dir"] = None
            continue
        sdir_resolved = sdir.resolve()
        try:
            sdir_resolved.relative_to(inflight_base)
        except ValueError:
            continue

        if is_seat_pid_alive(s.get("pid"), sdir_resolved):
            continue

        sid = s["seat_id"]
        st_err = sdir_resolved / f"{sid}.stderr.log"
        st_raw = sdir_resolved / f"{sid}.raw.json"
        st_inv = sdir_resolved / f"{sid}.invalid.md"
        st_rev = sdir_resolved / f"{sid}.md"

        if st_err.is_file():
            atomic_write_text(logs_dir / f"{sid}.stderr.log", st_err.read_text(encoding="utf-8", errors="replace"))
        if st_raw.is_file():
            atomic_write_text(logs_dir / f"{sid}.raw.json", st_raw.read_text(encoding="utf-8", errors="replace"))
        if st_inv.is_file():
            atomic_write_text(logs_dir / f"{sid}.invalid.md", st_inv.read_text(encoding="utf-8", errors="replace"))
        if st_rev.is_file() and s.get("status") == "done":
            atomic_write_text(reviews_dir / f"{sid}.md", st_rev.read_text(encoding="utf-8", errors="replace"))

        shutil.rmtree(sdir_resolved, ignore_errors=True)
        s["staged_dir"] = None
        s["pid"] = None


def _cleanup_parts(running: RunningSeat) -> None:
    for p in (running.fd3_part, running.codex_out_part, running.exit_rc_file, running.alive_lock_file):
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def poll_running_seat(running: RunningSeat) -> int | None:
    """Return exit code if seat has terminated, or None if still running (verifies seat liveness via kernel flock)."""
    if running.proc is not None:
        return running.proc.poll()
    if is_seat_stage_locked(running.stage_dir):
        return None
    if running.exit_rc_file.is_file():
        try:
            return int(running.exit_rc_file.read_text(encoding="utf-8").strip())
        except ValueError:
            return 1
    if any(
        p.is_file() and p.stat().st_size > 0
        for p in (running.staged_review, running.staged_raw_json, running.fd3_part, running.codex_out_part)
    ):
        return 0
    return -9


def kill_running_seat(running: RunningSeat) -> None:
    """Terminate a verified live or adopted seat process group and reap owned child process."""
    if running.proc is not None and running.proc.poll() is not None:
        return
    pid = running.proc.pid if running.proc is not None else running.pid
    if pid <= 0:
        return
    if running.proc is None:
        if not is_seat_stage_locked(running.stage_dir) or not is_pid_alive(pid):
            return
        try:
            if os.getpgid(pid) != pid:
                return
        except OSError:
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
        if running.proc is not None and running.proc.poll() is not None:
            return
        if running.proc is None and not is_seat_pid_alive(pid, running.stage_dir):
            return
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        if running.proc is not None:
            running.proc.kill()
    if running.proc is not None:
        try:
            running.proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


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
) -> dict[str, Any]:
    """Deliver wake notification when author_cli == 'codex' with bounded timeout (§7, RG2-5)."""
    author_cli = str(board_meta.get("author_cli") or "").strip().lower()
    author_session = str(board_meta.get("author_session") or "").strip()
    if author_cli != "codex" or not author_session:
        return {"triggered": False, "channel": author_cli or "background_exit"}

    codex_bin = os.environ.get("REVIEW_BOARD_CODEX_BIN", "").strip() or resolve_cli_binary("codex")
    if not codex_bin:
        return {"triggered": False, "channel": "codex", "error": "codex binary not found"}

    msg = (
        f"[review-board] 讨论区 {board_meta['alias']} ({board_meta['board_id']}) 第 {round_num:02d} 轮评审已全部封轮。"
        f"请执行 `review-board collect {board_meta['board_id']}` 并消费 {board_dir / f'round-{round_num:02d}' / 'inbox.md'}。"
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
            "channel": "codex_queue_resume",
            "error": f"wakeup command timed out after {timeout_sec}s",
        }
    return {
        "triggered": res.returncode == 0,
        "channel": "codex_queue_resume",
        "rc": res.returncode,
        "stderr": res.stderr.decode("utf-8", "replace").strip()[:300],
    }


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
            for s in seats:
                if not is_terminal_seat_status(str(s.get("status", ""))):
                    s["status"] = "timeout"
                    s["parse_state"] = "incomplete"
                    s["failure_reason"] = "deadline_timeout"
                    s["finished_at"] = utc_now_iso()
            publish_persisted_staged_seats(round_dir, seats, state_root)
            rdata["sealed"] = True
            rdata["sealed_at"] = utc_now_iso()
            rdata["seal_reason"] = "deadline"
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
            rdata["seal_reason"] = "all_seats_terminal"
            atomic_write_json(round_file, rdata)
            return True, rdata

        return False, rdata
