"""Cross-CLI seat runners, model-prefix vendor derivation, residential egress wrapper, and wakeups (§7, §8, §9)."""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import time
from typing import Any

from .locks import atomic_write_json, atomic_write_text, seal_and_board_lock, utc_now_iso
from .parser import parse_review_markdown, translate_agy_json_to_markdown
from .privacy import strip_ip_literals


TRANSPARENT_BODY = 'exec "$@" >&3 2>&4 3>&- 4>&-'
DEFAULT_RWP_PATH = Path.home() / "Desktop/workspace/_private-clash-verge/shell/run-with-proxy.sh"

QUOTA_OR_TRANSIENT_PATTERNS = re.compile(
    r"(?i)(rate[ _-]?limit|429|quota|insufficient[_ -]?balance|overloaded|capacity|temporarily unavailable)"
)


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
    if "default_seats" in override:
        merged["default_seats"] = list(override["default_seats"])
    if "fallback_seats" in override:
        merged["fallback_seats"] = list(override["fallback_seats"])
    seats = dict(base.get("seats", {}))
    for k, v in (override.get("seats") or {}).items():
        seats[k] = v
    merged["seats"] = seats
    return merged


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

    # Ensure ~/.local/bin and /opt/homebrew/bin are reachable in non-login bash
    extra_paths = [str(Path.home() / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    cur_path = src.get("PATH", "/usr/bin:/bin")
    path_parts = cur_path.split(":")
    for ep in reversed(extra_paths):
        if ep not in path_parts:
            path_parts.insert(0, ep)
    src["PATH"] = ":".join(path_parts)

    if seat_cfg.get("kind") == "dsh":
        # Must live in Popen(env=...), NEVER as positional arg after `_` (§8.1)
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
    """Build `(true_cli_argv, uses_stdin_request)` obeying §8.1 view isolation (NEVER repo_root)."""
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
            "并严格按 JSON Schema 输出评审结果（snapshot 字段必须原样回填请求中的 snapshot_id）。"
        )
        # Note: omit --disable-slash-commands because agy warns it disables --mode plan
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
        argv = [
            exe,
            "--profile",
            "headless",
            "--approval-policy",
            "never",
            "-",
        ]
        return argv, True

    if kind == "claude":
        exe = resolve_cli_binary(seat_cfg.get("cli", "claude"))
        if not exe:
            raise FileNotFoundError("未找到 claude 可执行文件")
        argv = [exe, "-p"]
        if model:
            argv.extend(["--model", model])
        argv.extend(["--allowedTools", "Read,Grep,Glob", "--output-format", "text"])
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
    proc: subprocess.Popen[bytes]
    started_at: float
    fd3_part: Path
    codex_out_part: Path
    stderr_log: Path
    egress_log: Path
    raw_json_final: Path
    review_final: Path
    open_files: list[Any]

    def close_fds(self) -> None:
        for fh in self.open_files:
            try:
                fh.close()
            except OSError:
                pass
        self.open_files.clear()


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
) -> RunningSeat:
    """Spawn a single seat process via §9.2 transparent wrapper (`egress=run_with_proxy` or `none`)."""
    egress_policy = str(seat_cfg.get("egress") or "run_with_proxy")
    if egress_policy not in ("run_with_proxy", "none"):
        raise ValueError(
            f"席位 {seat_meta['seat_id']} 配置了非法的 egress={egress_policy!r}（仅允许 'run_with_proxy' 或 'none'，§9.3）"
        )

    seat_id = seat_meta["seat_id"]
    fmt = str(seat_cfg.get("format") or ("agy-json" if seat_cfg.get("kind") == "agy" else "markdown"))
    reviews_dir = round_dir / "reviews"
    logs_dir = round_dir / "logs"
    egress_dir = state_root / "egress" / board_id / f"round-{round_num:02d}"
    reviews_dir.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)
    egress_dir.mkdir(parents=True, exist_ok=True)

    review_final = reviews_dir / f"{seat_id}.md"
    raw_json_final = logs_dir / f"{seat_id}.raw.json"
    # §8.1: agy's fd 3 points directly to logs/seat-NN.raw.json.part, never reviews/
    fd3_part = (logs_dir / f"{seat_id}.raw.json.part") if fmt == "agy-json" else (reviews_dir / f"{seat_id}.md.part")
    codex_out_part = logs_dir / f"{seat_id}.codex-last.part"
    stderr_log = logs_dir / f"{seat_id}.stderr.log"
    egress_log = egress_dir / f"{seat_id}.log"

    true_argv, uses_stdin = build_true_cli_command(
        seat_cfg=seat_cfg,
        skill_root=skill_root,
        round_input_dir=round_dir / "input",
        snapshot_wt=snapshot_wt,
        codex_out_part=codex_out_part,
        seat_id=seat_id,
    )
    child_env = build_sanitized_seat_env(seat_cfg)

    if egress_policy == "run_with_proxy":
        rwp_override = os.environ.get("REVIEW_BOARD_RWP_SCRIPT", "").strip()
        rwp_script = Path(rwp_override) if rwp_override else DEFAULT_RWP_PATH
        if not rwp_script.is_file():
            raise FileNotFoundError(f"未找到住宅出口校验脚本: {rwp_script}")

        # Outer bash opens fd 3 & fd 4 cleanly, then invokes run_with_proxy with exact §9.2 TRANSPARENT_BODY
        outer_script = (
            'fd3_out="$1"; fd4_err="$2"; rwp="$3"; shift 3\n'
            'exec 3>"$fd3_out" 4>"$fd4_err"\n'
            'source "$rwp" || exit $?\n'
            f"run_with_proxy /bin/bash -c '{TRANSPARENT_BODY}' _ \"$@\"\n"
        )
        launch_argv = [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            outer_script,
            "_",
            str(fd3_part),
            str(stderr_log),
            str(rwp_script),
            *true_argv,
        ]
    else:
        outer_script = (
            'fd3_out="$1"; fd4_err="$2"; shift 2\n'
            'exec 3>"$fd3_out" 4>"$fd4_err"\n'
            f"{TRANSPARENT_BODY}\n"
        )
        launch_argv = [
            "/bin/bash",
            "--noprofile",
            "--norc",
            "-c",
            outer_script,
            "_",
            str(fd3_part),
            str(stderr_log),
            *true_argv,
        ]

    egress_fd_raw = os.open(str(egress_log), os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    f_egress = os.fdopen(egress_fd_raw, "wb")
    open_handles: list[Any] = [f_egress]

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
            start_new_session=True,
        )
    finally:
        for fh in open_handles:
            try:
                fh.close()
            except OSError:
                pass
        open_handles.clear()

    return RunningSeat(
        seat_id=seat_id,
        seat_meta=seat_meta,
        seat_cfg=seat_cfg,
        proc=proc,
        started_at=time.monotonic(),
        fd3_part=fd3_part,
        codex_out_part=codex_out_part,
        stderr_log=stderr_log,
        egress_log=egress_log,
        raw_json_final=raw_json_final,
        review_final=review_final,
        open_files=open_handles,
    )


def _tail_text(path: Path, max_chars: int = 600) -> str:
    if not path.is_file():
        return ""
    txt = path.read_text(encoding="utf-8", errors="replace").strip()
    if len(txt) <= max_chars:
        return strip_ip_literals(txt)
    return strip_ip_literals("..." + txt[-max_chars:])


def finalize_finished_seat(
    running: RunningSeat,
    rc: int,
    expected_snapshot_id: str,
    round_num: int,
    timed_out: bool = False,
) -> dict[str, Any]:
    """Finalize seat artifacts (.part -> os.replace) and classify status/parse_state (§5, §8.1, §9.3)."""
    running.close_fds()
    elapsed = round(time.monotonic() - running.started_at, 2)
    seat = dict(running.seat_meta)
    seat["exit_code"] = rc
    seat["duration_sec"] = elapsed
    seat["finished_at"] = utc_now_iso()
    seat["stderr_tail"] = _tail_text(running.stderr_log)

    egress_policy = str(running.seat_cfg.get("egress") or "run_with_proxy")
    egress_txt = running.egress_log.read_text(encoding="utf-8", errors="replace") if running.egress_log.is_file() else ""

    if timed_out:
        seat["status"] = "timeout"
        seat["parse_state"] = "incomplete"
        seat["failure_reason"] = "deadline_timeout"
        _cleanup_parts(running)
        return seat

    if egress_policy == "run_with_proxy":
        passed_banner = "✓ 住宅代理出口校验通过" in egress_txt
        if rc != 0 and not passed_banner:
            seat["status"] = "blocked:egress"
            seat["parse_state"] = "incomplete"
            seat["egress_verified"] = False
            seat["failure_reason"] = strip_ip_literals(egress_txt.strip()[-500:] or f"egress preflight failed (rc={rc})")
            _cleanup_parts(running)
            return seat
        seat["egress_verified"] = passed_banner
    else:
        seat["egress_verified"] = None

    if rc != 0:
        seat["status"] = "failed"
        seat["parse_state"] = "incomplete"
        seat["failure_reason"] = f"exit_code={rc}: {seat['stderr_tail']}"
        _cleanup_parts(running)
        return seat

    fmt = str(running.seat_cfg.get("format") or ("agy-json" if running.seat_cfg.get("kind") == "agy" else "markdown"))
    try:
        if fmt == "agy-json":
            if not running.fd3_part.is_file():
                raise ValueError("agy 未产出 JSON 文件")
            raw_json = running.fd3_part.read_text(encoding="utf-8", errors="replace")
            os.replace(running.fd3_part, running.raw_json_final)
            md_text = translate_agy_json_to_markdown(raw_json)
            atomic_write_text(running.review_final, md_text)
        else:
            # Prefer codex `-o` last-message file when non-empty; otherwise use fd 3 stream
            source_part = None
            if running.codex_out_part.is_file() and running.codex_out_part.stat().st_size > 0:
                source_part = running.codex_out_part
            elif running.fd3_part.is_file() and running.fd3_part.stat().st_size > 0:
                source_part = running.fd3_part

            if source_part is None:
                seat["status"] = "failed"
                seat["parse_state"] = "incomplete"
                seat["failure_reason"] = "empty_output"
                _cleanup_parts(running)
                return seat

            os.replace(source_part, running.review_final)
            _cleanup_parts(running)
    except Exception as exc:
        seat["status"] = "failed"
        seat["parse_state"] = "incomplete"
        seat["failure_reason"] = f"translation_or_io_error: {exc}"
        _cleanup_parts(running)
        return seat

    # Validate output contract immediately so parse_state & verdict are recorded on round.json
    md_content = running.review_final.read_text(encoding="utf-8", errors="replace")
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
    return seat


def _cleanup_parts(running: RunningSeat) -> None:
    for p in (running.fd3_part, running.codex_out_part):
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass


def kill_process_group(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except OSError:
        proc.terminate()
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.1)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        proc.kill()


def should_trigger_fallback(seat: dict[str, Any]) -> bool:
    """Return True if a primary seat failed / timed out / hit quota and fallback seat should step in."""
    if seat.get("parse_state") == "incomplete":
        return True
    if seat.get("status") in ("failed", "timeout", "blocked:egress", "invalid_contract"):
        return True
    if QUOTA_OR_TRANSIENT_PATTERNS.search(seat.get("stderr_tail") or ""):
        return True
    return False


def trigger_author_wakeup(board_meta: dict[str, Any], round_num: int, board_dir: Path) -> dict[str, Any]:
    """Deliver wake notification when author_cli == 'codex' via `codex queue --thread ... --resume` (§7)."""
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
    res = subprocess.run(
        [codex_bin, "queue", "--thread", author_session, "--message", msg, "--resume"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    return {
        "triggered": res.returncode == 0,
        "channel": "codex_queue_resume",
        "rc": res.returncode,
        "stderr": res.stderr.decode("utf-8", "replace").strip()[:300],
    }


def is_terminal_seat_status(status: str) -> bool:
    return status in ("done", "failed", "timeout", "blocked:egress", "invalid_contract", "skipped")


def try_seal_round(
    *,
    board_dir: Path,
    round_dir: Path,
    round_file: Path,
    dispatch_started_monotonic: float,
    force_deadline: bool = False,
) -> tuple[bool, dict[str, Any]]:
    """Atomically inspect roster under `.seal.lock` -> `<board>/.lock` and seal if complete (§3.2)."""
    with seal_and_board_lock(round_dir, board_dir):
        rdata = json.loads(round_file.read_text(encoding="utf-8"))
        if rdata.get("sealed"):
            return True, rdata

        join_grace = float(rdata.get("join_grace_sec", 0))
        expected_external = int(rdata.get("expect_external", 0))
        seats: list[dict[str, Any]] = rdata.get("seats", [])
        joined_external = sum(1 for s in seats if s.get("origin") == "interactive_join")

        if force_deadline:
            for s in seats:
                if not is_terminal_seat_status(str(s.get("status", ""))):
                    s["status"] = "timeout"
                    s["parse_state"] = "incomplete"
                    s["failure_reason"] = "deadline_timeout"
                    s["finished_at"] = utc_now_iso()
            rdata["sealed"] = True
            rdata["sealed_at"] = utc_now_iso()
            rdata["seal_reason"] = "deadline"
            atomic_write_json(round_file, rdata)
            return True, rdata

        # Wait until expected external seats have joined
        if joined_external < expected_external:
            return False, rdata

        # Wait until join_grace_sec has elapsed since dispatch start
        if (time.monotonic() - dispatch_started_monotonic) < join_grace:
            return False, rdata

        # Every registered seat (headless + any joined interactive seats) must be terminal
        if seats and all(is_terminal_seat_status(str(s.get("status", ""))) for s in seats):
            rdata["sealed"] = True
            rdata["sealed_at"] = utc_now_iso()
            rdata["seal_reason"] = "all_seats_terminal"
            atomic_write_json(round_file, rdata)
            return True, rdata

        return False, rdata
