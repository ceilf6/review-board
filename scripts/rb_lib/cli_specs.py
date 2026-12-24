"""CLI binary discovery, seat environment sanitization, command builders, and unified shell supervisor."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import sys
from typing import Any

from .egress_config import PUBLIC_DEFAULT_EGRESS, validate_egress_value

TRANSPARENT_BODY = 'exec "$@" >&3 2>&4 3>&- 4>&-'
_IMPORT_TIME_XDG_RWP_PATH = Path.home() / ".local/share/run-with-proxy/run-with-proxy.sh"
DEFAULT_XDG_RWP_PATH = _IMPORT_TIME_XDG_RWP_PATH
SYSTEM_FALLBACK_BIN_DIRS: tuple[Path, ...] = (
    Path("/opt/homebrew/bin"),
    Path("/usr/local/bin"),
)
STRIPPED_SEAT_ENV_KEYS = frozenset({
    "BASH_ENV",
    "ENV",
    "RUN_WITH_PROXY_BACKEND",
    "CLAUDECODE",
    "CODEX_THREAD_ID",
    "CLAUDE_SESSION_ID",
    "CLAUDE_CODE_SESSION_ID",
    "ANTIGRAVITY_CONVERSATION_ID",
    "REVIEW_BOARD_AUTHOR_SESSION",
})


# Whole `_`-delimited name tokens only: `AUTHOR`, `KEYBOARD`, `XAUTHORITY` must not count as credentials.
SENSITIVE_ENV_KEY_RE = re.compile(r"(?:^|_)(?:API_?KEY|KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?|AUTH)(?:_|$)")
# Credential-adjacent names whose values are paths/sockets, not secrets.
NON_SECRET_ENV_SUFFIX_RE = re.compile(r"_(?:FILE|PATH|DIR|SOCK)$")
MIN_EXPLICIT_ENV_SECRET_LEN = 4


def is_credential_env_name(name: str) -> bool:
    upper = name.upper()
    return bool(SENSITIVE_ENV_KEY_RE.search(upper)) and not NON_SECRET_ENV_SUFFIX_RE.search(upper)


def collect_secret_literals(child_env: dict[str, str]) -> list[str]:
    """Narrow set: values that are credentials by construction (dsh key, credential-named env vars).

    Used for review bodies, where masking ordinary words or IPs would alter legitimate findings.
    """
    found: set[str] = set()
    dsh_key = str(child_env.get("DEEPSEEK_API_KEY") or "").strip()
    if dsh_key:
        found.add(dsh_key)
    for k, v in child_env.items():
        sval = str(v).strip()
        if len(sval) >= MIN_EXPLICIT_ENV_SECRET_LEN and is_credential_env_name(str(k)):
            found.add(sval)
    return sorted(found)


def collect_redaction_literals(seat_cfg: dict[str, Any], child_env: dict[str, str]) -> list[str]:
    """Broad set for diagnostics: every credential literal plus all explicit `seat_cfg.env` values."""
    found = set(collect_secret_literals(child_env))
    for ev in (seat_cfg.get("env") or {}).values():
        sval = str(ev).strip()
        if len(sval) >= MIN_EXPLICIT_ENV_SECRET_LEN:
            found.add(sval)
    return sorted(found)


class EgressScriptMissingError(FileNotFoundError):
    """Raised when residential egress wrapper script is required (`egress == 'run_with_proxy'`) but missing."""


def dynamic_default_xdg_rwp_path() -> Path:
    return Path.home() / ".local/share/run-with-proxy/run-with-proxy.sh"


def resolve_rwp_script_shared(
    seat_cfg: dict[str, Any],
    global_rwp_script: str | None = None,
    *,
    default_xdg_path: Path | None = None,
) -> Path:
    xdg_path = default_xdg_path if default_xdg_path is not None else dynamic_default_xdg_rwp_path()
    candidates = [
        os.environ.get("REVIEW_BOARD_RWP_SCRIPT", "").strip(),
        str(seat_cfg.get("rwp_script") or "").strip(),
        str(global_rwp_script or "").strip(),
        str(xdg_path),
    ]
    for raw in candidates:
        if not raw:
            continue
        p = Path(raw).expanduser()
        if p.is_file():
            return p.resolve()
    raise EgressScriptMissingError(
        "未找到住宅出口校验脚本（已检查环境变量 REVIEW_BOARD_RWP_SCRIPT、~/.review-board/reviewers.json 的 rwp_script "
        f"以及默认路径 {xdg_path}）。请配置脚本路径，或在配置中显式设置 egress='none'。"
    )


def resolve_rwp_script(seat_cfg: dict[str, Any], global_rwp_script: str | None = None) -> Path:
    custom_xdg = DEFAULT_XDG_RWP_PATH if DEFAULT_XDG_RWP_PATH != _IMPORT_TIME_XDG_RWP_PATH else None
    return resolve_rwp_script_shared(seat_cfg, global_rwp_script, default_xdg_path=custom_xdg)


def resolve_cli_binary(cli_name: str, *, extra_dirs: tuple[Path, ...] = ()) -> str | None:
    if os.path.sep in cli_name:
        p = Path(cli_name).expanduser()
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    found = shutil.which(cli_name)
    if found:
        return found
    for fallback_dir in (
        Path.home() / ".local/bin",
        *extra_dirs,
        *SYSTEM_FALLBACK_BIN_DIRS,
    ):
        cand = fallback_dir / cli_name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def build_sanitized_seat_env(
    seat_cfg: dict[str, Any],
    base_env: dict[str, str] | None = None,
) -> dict[str, str]:
    """Strip shell startup hooks, author session IDs, and inherited RUN_WITH_PROXY_BACKEND; lock DSH read-only (§8.1, §9.2)."""
    src = dict(os.environ if base_env is None else base_env)
    keys_to_remove = [
        k for k in src
        if k in STRIPPED_SEAT_ENV_KEYS or k.startswith("BASH_FUNC_")
    ]
    for k in keys_to_remove:
        src.pop(k, None)

    extra_paths = [
        str(Path.home() / ".local/bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
    ]
    if seat_cfg.get("kind") == "mcode":
        extra_paths.insert(1, str(Path.home() / ".minimax-code/bin"))
    cur_path = src.get("PATH", "/usr/bin:/bin")
    path_parts = cur_path.split(":")
    for ep in reversed(extra_paths):
        if ep not in path_parts:
            path_parts.insert(0, ep)
    src["PATH"] = ":".join(path_parts)

    effective_egress = (
        validate_egress_value(seat_cfg["egress"], "seat.egress")
        if "egress" in seat_cfg
        else PUBLIC_DEFAULT_EGRESS
    )
    if seat_cfg.get("kind") in ("mcode", "dsh") and effective_egress == "none":
        for proxy_key in (
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "no_proxy",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
        ):
            src.pop(proxy_key, None)

    if seat_cfg.get("kind") == "mcode":
        # Prevent read-only git commands inside Seatbelt from trying to create .git/index.lock.
        src["GIT_OPTIONAL_LOCKS"] = "0"

    for ek, ev in (seat_cfg.get("env") or {}).items():
        if ek in STRIPPED_SEAT_ENV_KEYS or ek == "DSH_PERMISSION_MODE" or str(ek).startswith("BASH_FUNC_"):
            continue
        src[str(ek)] = str(ev)

    if seat_cfg.get("kind") == "dsh":
        src["DSH_PERMISSION_MODE"] = "read-only"
        if not src.get("DEEPSEEK_API_KEY", "").strip():
            key_file = Path(os.environ.get("REVIEW_BOARD_DSH_KEY_FILE") or (Path.home() / ".dsh/deepseek_api_key"))
            if key_file.is_file():
                key_val = key_file.read_text(encoding="utf-8").strip()
                if key_val:
                    src["DEEPSEEK_API_KEY"] = key_val

    return src


def _seatbelt_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def build_mcode_seatbelt_profile(
    *,
    snapshot_wt: Path,
    round_input_dir: Path,
    seat_tmp_dir: Path,
    protected_roots: tuple[Path, ...] = (),
    home_dir: Path | None = None,
) -> str:
    """Build a macOS Seatbelt profile restricting writes to per-seat TMPDIR and mcode runtime state only."""
    home = (home_dir or Path.home()).resolve()
    snap = snapshot_wt.resolve()
    inp = round_input_dir.resolve()
    stmp = seat_tmp_dir.resolve()
    state_allow = [
        str(home / ".minimax"),
        str(home / ".minimax-code/.mcode-active"),
    ]
    deny_subpaths = [
        str(snap),
        str(inp),
        str(home / ".minimax-code/bin"),
        str(home / ".minimax-code/releases"),
        *(str(Path(p).resolve()) for p in protected_roots),
    ]
    allow_state_clauses = [
        '(literal "/dev/null")',
        f'(literal "{_seatbelt_escape(str(home / ".minimax-code/.mcode-update.lock"))}")',
    ]
    allow_state_clauses.extend(f'(subpath "{_seatbelt_escape(p)}")' for p in state_allow)
    deny_clauses = [f'(subpath "{_seatbelt_escape(p)}")' for p in dict.fromkeys(deny_subpaths)]
    deny_clauses.append(f'(literal "{_seatbelt_escape(str(home / ".minimax-code/current"))}")')
    deny_clauses.append(f'(literal "{_seatbelt_escape(str(home / ".minimax-code/install.json"))}")')
    # Seatbelt uses last-match-wins: deny all -> allow mcode runtime state -> deny all protected
    # roots (snapshot, input, board, state_root, CLI bin) -> finally allow only per-seat TMPDIR.
    return (
        "(version 1)\n"
        "(allow default)\n"
        "(deny file-write*)\n"
        f"(allow file-write* {' '.join(allow_state_clauses)})\n"
        f"(deny file-write* {' '.join(deny_clauses)})\n"
        f'(allow file-write* (subpath "{_seatbelt_escape(str(stmp))}"))\n'
    )


def build_true_cli_command(
    *,
    seat_cfg: dict[str, Any],
    skill_root: Path,
    round_input_dir: Path,
    snapshot_wt: Path,
    codex_out_part: Path,
    seat_id: str,
    dsh_patch_file: Path | None = None,
    mcode_tmp_dir: Path | None = None,
    protected_roots: tuple[Path, ...] = (),
    search_path: str | None = None,
    review_session: str | None = None,
    review_snapshot: str = "",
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
        ]
        if seat_cfg.get("format") == "codex-json":
            argv.extend(["--output-schema", str(skill_root / "assets/agy-review.schema.json")])
        argv.extend(["-o", str(codex_out_part)])
        if review_session:
            argv.extend(["resume", "--json", review_session])
        argv.append("-")
        return argv, True

    if kind == "agy":
        exe = resolve_cli_binary(seat_cfg.get("cli", "agy"))
        if not exe:
            raise FileNotFoundError("未找到 agy 可执行文件")
        if not model:
            raise ValueError("agy 席位必须显式配置 model (--model)")
        schema_path = skill_root / "assets/agy-review.schema.json"
        effort = str(seat_cfg.get("effort") or "high")
        resolved_wt_path = snapshot_wt.resolve()
        resolved_inp_path = round_input_dir.resolve()
        resolved_wt = str(resolved_wt_path)
        resolved_inp = str(resolved_inp_path)
        resolved_req_md = str(resolved_inp_path / "request.md")
        agy_settings = json.dumps(
            {
                "trustedWorkspaces": [resolved_wt, resolved_inp],
                "permissions": {
                    "allow": [
                        f"read_file({resolved_wt})",
                        f"read_file({resolved_inp})",
                        f"list_dir({resolved_wt})",
                        f"list_dir({resolved_inp})",
                        f"find_by_name({resolved_wt})",
                        f"find_by_name({resolved_inp})",
                        f"grep_search({resolved_wt})",
                        f"grep_search({resolved_inp})",
                    ],
                },
            },
            ensure_ascii=False,
        )
        short_prompt = (
            f"请读取 {resolved_req_md} 中的完整评审请求与快照，在只读源码快照 {resolved_wt} 中最多定向抽样不超过 10 个最关键源码文件（切勿逐个遍历全仓文件以免超时），核对关键断言后立即收敛；"
            f"【权限红线】无头模式仅授权访问 {resolved_wt} 与 {resolved_inp} 两个目录，严禁对任何其他路径（包括原仓库主工作区路径）调用 read_file/list_dir/find_by_name/grep_search，否则会话会被立即强制中止，所有源码一律在 {resolved_wt}/<相对路径> 下读取；"
            "不要创建任何 artifact 或计划文档，不要加载 review-board 技能或执行任何命令，"
        )
        if review_session:
            short_prompt = f"本轮原会话续评 {review_snapshot}，历史仅作背景。" + short_prompt
        short_prompt += (
            "仅按请求中的 Markdown 契约输出评审正文。" if review_session else
            "直接严格按 JSON Schema 输出评审结果（snapshot 字段必须原样回填请求中的 snapshot_id；"
            "若 verdict 为 '通过' 且无发现，findings 置为空数组，summary 置空字符串或简短核对说明）。"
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
            *(["--conversation", review_session] if review_session else ["--json-schema", str(schema_path)]),
            "--add-dir",
            resolved_inp,
            "--add-dir",
            resolved_wt,
            "--settings",
            agy_settings,
            f"-p={short_prompt}",
        ]
        return argv, False

    if kind == "dsh":
        exe = resolve_cli_binary(seat_cfg.get("cli", "dsh"))
        if not exe:
            raise FileNotFoundError("未找到 dsh 可执行文件")
        argv = [exe, "--profile", "headless"]
        if dsh_patch_file is not None:
            argv.extend(["--patch", str(dsh_patch_file)])
        argv.extend(["--approval-policy", "never", "-"])
        return argv, True

    if kind == "mcode":
        exe = resolve_cli_binary(
            seat_cfg.get("cli", "mcode"),
            extra_dirs=(Path.home() / ".minimax-code/bin",),
        )
        if not exe:
            raise FileNotFoundError("未找到 mcode 可执行文件")
        if not model:
            raise ValueError("mcode 席位必须显式配置 model (--model)")
        readonly_guard = (
            f"只读评审模式：工作目录 {snapshot_wt} 为只读快照，"
            "严禁修改、创建或删除任何文件，严禁执行写操作命令，仅阅读文件并按提示词契约直接输出评审正文"
            "（首行必须以 `## 结论: ` 开头，紧接 `## 快照: <snapshot_id>`，不要加开场白或外层代码块围栏）。"
        )
        argv = [
            exe,
            "exec",
            "--input",
            "-",
            "--cwd",
            str(snapshot_wt),
            "--model",
            model,
            "--permission",
            "off",
            "--output-format",
            "text",
            "--append-system-prompt",
            readonly_guard,
        ]
        sandbox_exec = Path("/usr/bin/sandbox-exec")
        if sys.platform == "darwin" and sandbox_exec.is_file() and os.access(sandbox_exec, os.X_OK):
            seat_tmp = mcode_tmp_dir or (codex_out_part.parent / ".mcode-tmp")
            seat_tmp.mkdir(parents=True, exist_ok=True, mode=0o700)
            profile = build_mcode_seatbelt_profile(
                snapshot_wt=snapshot_wt,
                round_input_dir=round_input_dir,
                seat_tmp_dir=seat_tmp,
                protected_roots=protected_roots,
            )
            argv = [str(sandbox_exec), "-p", profile, *argv]
        elif not seat_cfg.get("allow_unsandboxed"):
            raise RuntimeError(
                "mcode 席位需要 macOS /usr/bin/sandbox-exec 只读沙箱以防止修改快照与主工作树；"
                "当前平台不支持该沙箱，已 fail-closed 拒绝启动（仅测试环境可显式设置 allow_unsandboxed=true）。"
            )
        return argv, True

    if kind == "claude":
        exe = resolve_cli_binary(seat_cfg.get("cli", "claude"))
        if not exe:
            raise FileNotFoundError("未找到 claude 可执行文件")
        argv = [exe, "-p"]
        if model:
            argv.extend(["--model", model])
        argv.extend([
            "--permission-mode",
            "plan",
            "--permission-prompts",
            "none",
            "--tools",
            "Read,Grep,Glob",
            "--allowedTools",
            "Read,Grep,Glob",
            "--add-dir",
            str(round_input_dir),
            "--add-dir",
            str(snapshot_wt),
        ])
        if review_session:
            argv.extend(["--output-format", "json", "--resume", review_session])
        elif seat_cfg.get("format") == "claude-json":
            schema = (skill_root / "assets/agy-review.schema.json").read_text(encoding="utf-8")
            argv.extend([
                "--output-format", "json", "--json-schema", schema,
                "--append-system-prompt",
                "用 StructuredOutput 按 JSON Schema 提交评审，忽略请求中的 Markdown 排版要求。"
                "snapshot 原样回填 snapshot_id；所有评审意见写入 findings，无意见时填空数组；"
                "summary 仅写无意见核对说明或需人工判断的背景，切勿将缺陷或修改要求写入 summary。",
            ])
        else:
            argv.extend(["--output-format", "text"])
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
        exe = expanded[0]
        if os.sep in exe or (os.altsep and os.altsep in exe):
            # Relative paths resolve against the seat's working directory (the snapshot worktree).
            candidate = Path(exe) if Path(exe).is_absolute() else snapshot_wt / exe
            if not (candidate.is_file() and os.access(candidate, os.X_OK)):
                raise FileNotFoundError(f"command 席位 {seat_id} 的可执行文件不存在: {exe}")
            expanded[0] = str(candidate)
        else:
            resolved = shutil.which(exe, path=search_path if search_path is not None else os.environ.get("PATH"))
            if resolved is None:
                raise FileNotFoundError(f"command 席位 {seat_id} 的可执行文件不存在: {exe}")
            expanded[0] = resolved
        uses_stdin = bool(seat_cfg.get("stdin_request", True))
        return expanded, uses_stdin

    raise ValueError(f"未知的席位类型 kind={kind!r}")


UNIFIED_OUTER_SCRIPT = (
    'mode="$1"; pgid_out="$2"; fd3_out="$3"; fd4_err="$4"; rc_out="$5"; '
    'rwp="$6"; egress_out="$7"; has_probe="$8"; dump_out="$9"; probe_rc_out="${10}"; '
    'dsh_exe="${11}"; dsh_patch="${12}"; shift 12\n'
    'printf "%s\\n" "$$" > "$pgid_out"\n'
    'run_step() {\n'
    '  if [ "$mode" = "rwp" ]; then\n'
    f"    ( source \"$rwp\" && run_with_proxy /bin/bash -c '{TRANSPARENT_BODY}' _ \"$@\" )\n"
    '  else\n'
    f"    /bin/bash --noprofile --norc -c '{TRANSPARENT_BODY}' _ \"$@\"\n"
    '  fi\n'
    '}\n'
    'if [ "$has_probe" = "1" ]; then\n'
    '  probe_rc=0\n'
    '  ( exec 3>"$dump_out" 4>>"$fd4_err"; run_step "$dsh_exe" --profile headless --patch "$dsh_patch" --dump-config </dev/null ) || probe_rc=$?\n'
    '  printf "%s\\n" "$probe_rc" > "$probe_rc_out"\n'
    '  if [ "$mode" = "rwp" ] && ! grep -q "✓ 住宅代理出口校验通过" "$egress_out" 2>/dev/null; then\n'
    '    rc="$probe_rc"\n'
    '    [ "$rc" -eq 0 ] && rc=1\n'
    '    printf "%s\\n" "$rc" > "$rc_out"\n'
    '    exit "$rc"\n'
    '  fi\n'
    '  [ "$mode" = "rwp" ] && : > "$egress_out"\n'
    '  exec 3>"$fd3_out" 4>>"$fd4_err"\n'
    'else\n'
    '  exec 3>"$fd3_out" 4>"$fd4_err"\n'
    'fi\n'
    'rc=0\n'
    'run_step "$@" || rc=$?\n'
    'printf "%s\\n" "$rc" > "$rc_out"\n'
    'exit "$rc"\n'
)


def build_seat_wrapper_argv(
    *,
    egress_policy: str,
    rwp_script: Path | None,
    pgid_file: Path,
    fd3_part: Path,
    staged_stderr: Path,
    exit_rc_file: Path,
    egress_log: Path,
    dsh_exe: str | None,
    dsh_patch_file: Path | None,
    dsh_dump_file: Path,
    dsh_probe_rc_file: Path,
    true_argv: list[str],
    session_lock_fd: int | None = None,
) -> list[str]:
    """Build the single unified bash supervisor argv supporting optional `run_with_proxy` and `dsh` config probe."""
    mode = "rwp" if egress_policy == "run_with_proxy" else "direct"
    has_probe = "1" if (dsh_exe is not None and dsh_patch_file is not None) else "0"
    script = UNIFIED_OUTER_SCRIPT
    if session_lock_fd is not None:
        # Keep this lock in the waiting supervisor, never the CLI or its descendants.
        script = script.replace('run_step "$@" ||', f'(exec {int(session_lock_fd)}>&- && run_step "$@") ||')
    return [
        "/bin/bash",
        "--noprofile",
        "--norc",
        "-c",
        script,
        "_",
        mode,
        str(pgid_file),
        str(fd3_part),
        str(staged_stderr),
        str(exit_rc_file),
        str(rwp_script) if rwp_script is not None else "",
        str(egress_log),
        has_probe,
        str(dsh_dump_file),
        str(dsh_probe_rc_file),
        dsh_exe or "",
        str(dsh_patch_file) if dsh_patch_file is not None else "",
        *true_argv,
    ]
