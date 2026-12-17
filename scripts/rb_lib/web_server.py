"""Local loopback HTTP review board server, same-origin draft API, and daemon lifecycle."""

from __future__ import annotations

import argparse
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import signal
import socketserver
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .attended import DraftConflictError, save_round_draft_locked
from .cmd_settle import build_or_refresh_inbox
from .locks import (
    BoardResolutionError,
    atomic_write_json,
    board_lock,
    file_lock,
    get_state_root,
    load_registry_unlocked,
    read_json,
    registry_lock,
    resolve_board,
    utc_now_iso,
)
from .snapshots import SnapshotError, find_repo_roots
from .wakeup import is_closed, privacy_blocked
from .web_projection import (
    WebBoardNotFoundError,
    build_board_round_payload,
    build_boards_index_payload,
    resolve_registered_board_dir,
)

SKILL_ROOT = Path(__file__).resolve().parents[2]
BOARD_UI_HTML_PATH = SKILL_ROOT / "assets/board_ui.html"
BOARD_INDEX_HTML_PATH = SKILL_ROOT / "assets/board_index.html"
BOARD_PY_PATH = SKILL_ROOT / "scripts/board.py"
MAX_DRAFT_POST_BYTES = 256_000
DEFAULT_PREFERRED_PORT = 18420
DEFAULT_IDLE_TIMEOUT_SEC = 1800.0
DEFAULT_MAX_KEEPALIVE_AGE_SEC = 7200.0
LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
def _watched_code_files() -> tuple[Path, ...]:
    lib_dir = Path(__file__).resolve().parent
    return (*sorted(lib_dir.glob("*.py")), BOARD_PY_PATH, BOARD_UI_HTML_PATH, BOARD_INDEX_HTML_PATH)


def _current_code_fingerprint() -> str:
    h = hashlib.sha256()
    for fpath in _watched_code_files():
        try:
            st = fpath.stat()
            h.update(f"{fpath.name}:{st.st_mtime_ns}:{st.st_size}\n".encode("utf-8"))
        except OSError:
            h.update(f"{fpath.name}:missing\n".encode("utf-8"))
    return h.hexdigest()[:16]


STARTUP_CODE_FINGERPRINT = _current_code_fingerprint()


def _max_keepalive_age_sec() -> float:
    raw = os.environ.get("REVIEW_BOARD_WEB_MAX_KEEPALIVE_SEC", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_MAX_KEEPALIVE_AGE_SEC

INDEX_PAGE_RE = re.compile(r"^/board/?$")
BOARDS_INDEX_API_RE = re.compile(r"^/api/boards/?$")
PAGE_ROUTE_RE = re.compile(r"^/board/([0-9a-f]{8})/?$")
BOARD_API_RE = re.compile(r"^/api/boards/([0-9a-f]{8})(?:/rounds/([1-9][0-9]*))?/?$")
DRAFT_API_RE = re.compile(r"^/api/boards/([0-9a-f]{8})/rounds/([1-9][0-9]*)/draft/?$")

HTML_CSP = (
    "default-src 'none'; "
    "style-src 'unsafe-inline'; "
    "script-src 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


def has_active_unclosed_rounds(state_root: Path) -> bool:
    """Keep the daemon alive while any registered board has a round in progress or awaiting close."""
    reg_file = state_root / "boards.json"
    if not reg_file.is_file():
        return False
    try:
        with registry_lock(state_root) as rf:
            reg = load_registry_unlocked(rf)
    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
        return False
    for entry in (reg.get("boards") or {}).values():
        if not isinstance(entry, dict) or not entry.get("path"):
            continue
        bdir = Path(str(entry["path"]))
        bjson = bdir / "board.json"
        if not bjson.is_file():
            continue
        try:
            bmeta = read_json(bjson)
            if not isinstance(bmeta, dict):
                continue
            cur = int(bmeta.get("current_round") or 0)
            if cur < 1:
                continue
            rdir = bdir / f"round-{cur:02d}"
            rfile = rdir / "round.json"
            if not rfile.is_file():
                continue
            if time.time() - rfile.stat().st_mtime > _max_keepalive_age_sec():
                continue
            rmeta = read_json(rfile)
            if not isinstance(rmeta, dict):
                continue
            if not is_closed(rdir, rmeta) and not privacy_blocked(rmeta):
                return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError, json.JSONDecodeError):
            continue
    return False


class _BoardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], state_root: Path):
        super().__init__(server_address, handler_cls)
        self.state_root = state_root
        self.last_activity_mono = time.monotonic()

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = int(self.server_address[1])

    def touch_activity(self) -> None:
        self.last_activity_mono = time.monotonic()


def _valid_loopback_host(host_header: str, server_port: int) -> str | None:
    cleaned = (host_header or "").strip().lower()
    if cleaned in (f"127.0.0.1:{server_port}", f"localhost:{server_port}"):
        return cleaned
    return None


def _coerce_str_map(raw: Any, field_name: str) -> dict[str, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"{field_name} 必须为对象")
    return {str(k): str(v) for k, v in raw.items()}


class _BoardRequestHandler(BaseHTTPRequestHandler):
    server: _BoardHTTPServer

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send_bytes(
        self,
        status: int,
        payload: bytes,
        content_type: str,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def _send_json(self, status: int, data: dict[str, Any]) -> None:
        body = (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8")

    def _check_host_and_client(self) -> str | None:
        if self.client_address[0] != "127.0.0.1":
            self._send_json(403, {"ok": False, "error": "loopback_only"})
            return None
        valid_host = _valid_loopback_host(self.headers.get("Host", ""), self.server.server_port)
        if not valid_host:
            self._send_json(403, {"ok": False, "error": "invalid_host"})
            return None
        return valid_host

    def _check_api_fetch_headers(self) -> bool:
        sfs = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs != "same-origin":
            self._send_json(403, {"ok": False, "error": "cross_site_rejected"})
            return False
        if (self.headers.get("X-Review-Board") or "").strip() != "1":
            self._send_json(403, {"ok": False, "error": "missing_custom_header"})
            return False
        return True

    def do_GET(self) -> None:
        valid_host = self._check_host_and_client()
        if not valid_host:
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path

        if path == "/api/health":
            self._send_json(200, {
                "ok": True,
                "service": "review-board",
                "port": self.server.server_port,
                "pid": os.getpid(),
                "code_fingerprint": STARTUP_CODE_FINGERPRINT,
            })
            return

        self.server.touch_activity()

        if path == "/":
            self._send_bytes(
                302,
                b"",
                "text/plain; charset=utf-8",
                extra_headers={"Location": "/board"},
            )
            return

        if INDEX_PAGE_RE.fullmatch(path):
            html_bytes = BOARD_INDEX_HTML_PATH.read_bytes()
            self._send_bytes(
                200,
                html_bytes,
                "text/html; charset=utf-8",
                extra_headers={"Content-Security-Policy": HTML_CSP},
            )
            return

        if BOARDS_INDEX_API_RE.fullmatch(path):
            if not self._check_api_fetch_headers():
                return
            payload = build_boards_index_payload(self.server.state_root)
            self._send_json(200, payload)
            return

        m_page = PAGE_ROUTE_RE.fullmatch(path)
        if m_page:
            board_id = m_page.group(1)
            try:
                resolve_registered_board_dir(self.server.state_root, board_id)
            except WebBoardNotFoundError:
                self._send_json(404, {"ok": False, "error": "not_found"})
                return
            html_bytes = BOARD_UI_HTML_PATH.read_bytes()
            self._send_bytes(
                200,
                html_bytes,
                "text/html; charset=utf-8",
                extra_headers={"Content-Security-Policy": HTML_CSP},
            )
            return

        m_api = BOARD_API_RE.fullmatch(path)
        if m_api:
            if not self._check_api_fetch_headers():
                return
            board_id = m_api.group(1)
            r_str = m_api.group(2)
            r_num = int(r_str) if r_str else None
            try:
                payload = build_board_round_payload(self.server.state_root, board_id, round_num=r_num)
            except WebBoardNotFoundError:
                self._send_json(404, {"ok": False, "error": "not_found"})
                return
            self._send_json(200, payload)
            return

        if DRAFT_API_RE.fullmatch(path):
            self._send_json(405, {"ok": False, "error": "method_not_allowed"})
            return

        self._send_json(404, {"ok": False, "error": "not_found"})

    def do_POST(self) -> None:
        valid_host = self._check_host_and_client()
        if not valid_host:
            return
        self.server.touch_activity()
        parsed = urllib.parse.urlsplit(self.path)
        m_draft = DRAFT_API_RE.fullmatch(parsed.path)
        if not m_draft:
            if (
                parsed.path in ("/", "/api/health")
                or INDEX_PAGE_RE.fullmatch(parsed.path)
                or BOARDS_INDEX_API_RE.fullmatch(parsed.path)
                or PAGE_ROUTE_RE.fullmatch(parsed.path)
                or BOARD_API_RE.fullmatch(parsed.path)
            ):
                self._send_json(405, {"ok": False, "error": "method_not_allowed"})
            else:
                self._send_json(404, {"ok": False, "error": "not_found"})
            return

        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin != f"http://{valid_host}":
            self._send_json(403, {"ok": False, "error": "invalid_origin"})
            return
        if not self._check_api_fetch_headers():
            return

        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json(415, {"ok": False, "error": "unsupported_media_type"})
            return

        try:
            length = int(self.headers.get("Content-Length") or "-1")
        except ValueError:
            self._send_json(400, {"ok": False, "error": "invalid_content_length"})
            return
        if length <= 0:
            self._send_json(400, {"ok": False, "error": "empty_body"})
            return
        if length > MAX_DRAFT_POST_BYTES:
            self._send_json(413, {"ok": False, "error": "payload_too_large"})
            return

        raw_body = self.rfile.read(length)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "error": "invalid_json"})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "error": "json_object_required"})
            return

        scope = payload.get("scope")
        version = payload.get("version")
        if not isinstance(scope, dict) or not isinstance(version, int) or isinstance(version, bool):
            self._send_json(400, {"ok": False, "error": "missing_scope_or_version"})
            return

        board_id = m_draft.group(1)
        round_num = int(m_draft.group(2))
        try:
            board_dir, _ = resolve_registered_board_dir(self.server.state_root, board_id)
        except WebBoardNotFoundError:
            self._send_json(404, {"ok": False, "error": "not_found"})
            return

        try:
            choice_updates = _coerce_str_map(payload.get("choice_updates"), "choice_updates")
            reason_updates = _coerce_str_map(payload.get("reason_updates"), "reason_updates")
            note_updates = _coerce_str_map(payload.get("note_updates"), "note_updates")
            replace_choices = payload.get("choices")
            if replace_choices is not None and not isinstance(replace_choices, dict):
                raise ValueError("choices 必须为对象")
            bulk_accept = bool(payload.get("bulk_accept", False))
        except ValueError as exc:
            self._send_json(400, {"ok": False, "error": str(exc)})
            return

        with board_lock(board_dir):
            board_meta = read_json(board_dir / "board.json")
            round_dir = board_dir / f"round-{round_num:02d}"
            round_file = round_dir / "round.json"
            if not round_file.is_file():
                self._send_json(404, {"ok": False, "error": "round_not_found"})
                return
            round_meta = read_json(round_file)
            if round_num != int(board_meta.get("current_round") or 0) or is_closed(round_dir, round_meta):
                self._send_json(409, {"ok": False, "error": "该轮次已结算关闭或非当前活跃轮，草稿只读"})
                return
            if privacy_blocked(round_meta) or not round_meta.get("sealed"):
                self._send_json(409, {"ok": False, "error": "该轮次尚未封轮"})
                return
            inbox_data, _ = build_or_refresh_inbox(
                board_dir, board_meta, round_dir, round_meta, publish=False, state_root=self.server.state_root
            )
            try:
                updated = save_round_draft_locked(
                    board_dir=board_dir,
                    board_meta=board_meta,
                    round_dir=round_dir,
                    round_meta=round_meta,
                    inbox_data=inbox_data,
                    expected_version=version,
                    expected_scope=scope,
                    choice_updates=choice_updates,
                    reason_updates=reason_updates,
                    note_updates=note_updates,
                    bulk_accept=bulk_accept,
                    replace_choices=replace_choices,
                )
            except DraftConflictError as exc:
                self._send_json(409, {"ok": False, "error": str(exc)})
                return
            except ValueError as exc:
                self._send_json(400, {"ok": False, "error": str(exc)})
                return

        self._send_json(200, {
            "ok": True,
            "version": updated["version"],
            "updated_at": updated["updated_at"],
        })

    def do_PUT(self) -> None:
        if self._check_host_and_client():
            self._send_json(405, {"ok": False, "error": "method_not_allowed"})

    def do_DELETE(self) -> None:
        if self._check_host_and_client():
            self._send_json(405, {"ok": False, "error": "method_not_allowed"})


def _probe_server_health(port: int, timeout: float = 0.4) -> dict[str, Any] | None:
    if port <= 0:
        return None
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/health", method="GET")
    try:
        with LOOPBACK_OPENER.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(data, dict) and data.get("ok") and data.get("service") == "review-board":
                return data
    except (OSError, ValueError, urllib.error.URLError):
        return None
    return None


def _bind_server_with_fallback(state_root: Path, preferred_port: int) -> _BoardHTTPServer:
    if preferred_port > 0:
        try:
            return _BoardHTTPServer(("127.0.0.1", preferred_port), _BoardRequestHandler, state_root)
        except OSError:
            pass
    return _BoardHTTPServer(("127.0.0.1", 0), _BoardRequestHandler, state_root)


def _format_board_url(port: int, board_id: str | None) -> str:
    if board_id:
        return f"http://127.0.0.1:{port}/board/{board_id}"
    return f"http://127.0.0.1:{port}/board"


def _resolve_preferred_port(state_root: Path, prev: dict[str, Any]) -> int:
    raw_env = os.environ.get("REVIEW_BOARD_WEB_PORT", "").strip()
    if raw_env:
        try:
            val = int(raw_env)
            if 0 <= val <= 65535:
                return val
        except ValueError:
            pass
    default_root = (Path.home() / ".review-board").resolve()
    if state_root.resolve() == default_root:
        return DEFAULT_PREFERRED_PORT
    return int(prev.get("preferred_port") or prev.get("port") or 0)


def _configured_idle_timeout(explicit: float | None = None) -> float:
    if explicit is not None and explicit > 0:
        return float(explicit)
    raw = os.environ.get("REVIEW_BOARD_WEB_IDLE_SEC", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            pass
    return DEFAULT_IDLE_TIMEOUT_SEC


def ensure_board_server(state_root: Path, board_id: str | None = None) -> dict[str, Any]:
    """Start or reuse the local loopback board server; degrade cleanly without raising on failure."""
    if os.environ.get("REVIEW_BOARD_DISABLE_WEB", "").strip() == "1":
        return {"ok": False, "url": None, "port": None, "reused": False, "error": "disabled"}

    meta_file = state_root / "web_server.json"
    try:
        with file_lock(state_root / ".web_server.lock"):
            prev = read_json(meta_file) if meta_file.is_file() else {}
            prev_port = int(prev.get("port") or 0) if prev.get("active") else 0
            expected_fp = _current_code_fingerprint()
            if prev_port > 0:
                health = _probe_server_health(prev_port)
                if health and (not prev.get("pid") or int(health.get("pid") or 0) == int(prev["pid"])):
                    if health.get("code_fingerprint") == expected_fp:
                        return {
                            "ok": True,
                            "port": prev_port,
                            "pid": health.get("pid"),
                            "reused": True,
                            "url": _format_board_url(prev_port, board_id),
                        }
                    old_pid = int(health.get("pid") or prev.get("pid") or 0)
                    if old_pid > 0 and old_pid != os.getpid():
                        try:
                            os.kill(old_pid, signal.SIGTERM)
                        except OSError:
                            pass
                        stop_deadline = time.monotonic() + 1.2
                        while time.monotonic() < stop_deadline:
                            try:
                                os.kill(old_pid, 0)
                            except OSError:
                                break
                            time.sleep(0.03)

            preferred_port = _resolve_preferred_port(state_root, prev if isinstance(prev, dict) else {})
            idle_sec = _configured_idle_timeout()
            ready_file = state_root / f".web_ready.{os.getpid()}.{secrets.token_hex(4)}.json"
            log_path = state_root / "web_server.log"
            log_fd = os.open(str(log_path), os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
            env = dict(os.environ)
            env["REVIEW_BOARD_HOME"] = str(state_root)
            try:
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        str(BOARD_PY_PATH),
                        "serve",
                        "--daemon-run",
                        "--preferred-port",
                        str(preferred_port),
                        "--idle-timeout",
                        str(idle_sec),
                        "--ready-file",
                        str(ready_file),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=log_fd,
                    stderr=log_fd,
                    cwd=str(SKILL_ROOT),
                    env=env,
                    start_new_session=True,
                    close_fds=True,
                )
            finally:
                os.close(log_fd)

            deadline = time.monotonic() + 3.0
            bound_port = 0
            while time.monotonic() < deadline:
                if ready_file.is_file():
                    try:
                        rinfo = read_json(ready_file)
                        bound_port = int(rinfo.get("port") or 0)
                    except (OSError, ValueError, json.JSONDecodeError):
                        bound_port = 0
                    if bound_port > 0 and _probe_server_health(bound_port):
                        break
                if proc.poll() is not None:
                    break
                time.sleep(0.03)

            if ready_file.exists():
                try:
                    ready_file.unlink()
                except OSError:
                    pass

            if bound_port <= 0 or not _probe_server_health(bound_port):
                raise RuntimeError("本地看板服务未在预期时限内就绪")

            atomic_write_json(
                meta_file,
                {
                    "active": True,
                    "pid": proc.pid,
                    "port": bound_port,
                    "preferred_port": bound_port,
                    "started_at": utc_now_iso(),
                },
                mode=0o600,
            )
            return {
                "ok": True,
                "port": bound_port,
                "pid": proc.pid,
                "reused": False,
                "url": _format_board_url(bound_port, board_id),
            }
    except Exception as exc:
        print(f"警告: 本地看板服务启动失败，已降级继续（{exc}）", file=sys.stderr)
        return {"ok": False, "url": None, "port": None, "reused": False, "error": str(exc)}


def stop_board_server(state_root: Path) -> dict[str, Any]:
    meta_file = state_root / "web_server.json"
    with file_lock(state_root / ".web_server.lock"):
        prev = read_json(meta_file) if meta_file.is_file() else {}
        pid = int(prev.get("pid") or 0) if prev.get("active") else 0
        preferred = int(prev.get("preferred_port") or prev.get("port") or 0)
        if pid > 0:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        if meta_file.is_file():
            atomic_write_json(
                meta_file,
                {
                    "active": False,
                    "pid": None,
                    "port": None,
                    "preferred_port": preferred,
                    "stopped_at": utc_now_iso(),
                },
                mode=0o600,
            )
    if pid > 0 or prev.get("port"):
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            pid_alive = False
            if pid > 0:
                try:
                    os.kill(pid, 0)
                    pid_alive = True
                except PermissionError:
                    pid_alive = True
                except OSError:
                    pid_alive = False
            port_alive = (
                _probe_server_health(int(prev["port"]), timeout=0.15) is not None
                if prev.get("port")
                else False
            )
            if not pid_alive and not port_alive:
                break
            time.sleep(0.03)
    return {"stopped": True, "preferred_port": preferred}


def maybe_open_board_browser(url: str | None) -> bool:
    if not url or os.environ.get("REVIEW_BOARD_NO_BROWSER", "").strip() == "1":
        return False
    try:
        if sys.platform == "darwin":
            subprocess.Popen(
                ["/usr/bin/open", url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            return True
        if sys.platform.startswith("linux"):
            subprocess.Popen(
                ["xdg-open", url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            return True
    except OSError:
        return False
    return False


def _run_daemon_server(state_root: Path, preferred_port: int, idle_timeout: float, ready_file: Path | None) -> int:
    srv = _bind_server_with_fallback(state_root, preferred_port)
    actual_port = srv.server_port
    my_pid = os.getpid()
    meta_file = state_root / "web_server.json"
    atomic_write_json(
        meta_file,
        {
            "active": True,
            "pid": my_pid,
            "port": actual_port,
            "preferred_port": actual_port,
            "started_at": utc_now_iso(),
        },
        mode=0o600,
    )
    if ready_file is not None:
        atomic_write_json(ready_file, {"port": actual_port, "pid": my_pid}, mode=0o600)

    stop_event = threading.Event()

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    signal.signal(signal.SIGINT, _handle_sigterm)

    def _watchdog() -> None:
        try:
            while not stop_event.wait(0.25):
                if not state_root.is_dir() or not meta_file.is_file():
                    stop_event.set()
                    break
                try:
                    cur_meta = read_json(meta_file)
                    if not isinstance(cur_meta, dict) or not cur_meta.get("active") or (
                        cur_meta.get("pid") and int(cur_meta["pid"]) != my_pid
                    ):
                        stop_event.set()
                        break
                except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
                    pass
                if time.monotonic() - srv.last_activity_mono >= idle_timeout:
                    if has_active_unclosed_rounds(state_root):
                        srv.touch_activity()
                        continue
                    try:
                        if state_root.is_dir() and meta_file.is_file():
                            with file_lock(state_root / ".web_server.lock"):
                                if meta_file.is_file():
                                    latest = read_json(meta_file)
                                    if isinstance(latest, dict) and latest.get("pid") == my_pid:
                                        atomic_write_json(
                                            meta_file,
                                            {
                                                "active": False,
                                                "pid": None,
                                                "port": None,
                                                "preferred_port": actual_port,
                                                "stopped_at": utc_now_iso(),
                                            },
                                            mode=0o600,
                                        )
                    except (OSError, ValueError, TypeError, AttributeError, json.JSONDecodeError):
                        pass
                    stop_event.set()
                    break
        finally:
            stop_event.set()
            srv.shutdown()

    threading.Thread(target=_watchdog, daemon=True).start()
    try:
        srv.serve_forever(poll_interval=0.2)
    finally:
        srv.server_close()
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    state_root = get_state_root()
    if getattr(args, "stop", False):
        info = stop_board_server(state_root)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    if getattr(args, "daemon_run", False):
        idle_sec = _configured_idle_timeout(getattr(args, "idle_timeout", None))
        rfile = Path(args.ready_file).resolve() if getattr(args, "ready_file", None) else None
        return _run_daemon_server(state_root, int(args.preferred_port or 0), idle_sec, rfile)

    target_bid: str | None = None
    if getattr(args, "board", None):
        repo_hint: Path | None = None
        try:
            _, repo_hint = find_repo_roots(Path.cwd())
        except SnapshotError:
            pass
        try:
            target_bid, _, _ = resolve_board(args.board, repo_hint=repo_hint, state_root=state_root)
        except BoardResolutionError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2

    res = ensure_board_server(state_root, target_bid)
    if not res.get("ok"):
        return 1
    print(json.dumps({
        "ok": True,
        "port": res["port"],
        "pid": res["pid"],
        "reused": res["reused"],
        "board_url": res["url"],
    }, ensure_ascii=False, indent=2))
    return 0
