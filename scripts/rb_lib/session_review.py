"""Opt-in native session reviews. Never derive a reviewer from ambient author IDs."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import uuid

from .scheduling import derive_vendor, is_same_origin_seat


def fingerprint(session: str) -> str:
    return hashlib.sha256(session.encode()).hexdigest()


def _exists(tool: str, session: str, env: dict) -> bool:
    home = Path(env.get("HOME", str(Path.home())))
    if tool == "codex":
        base = Path(env.get("CODEX_HOME", home / ".codex"))
        return sum(f.is_file() for f in (base / "sessions").glob(f"*/*/*/rollout-*-{session}.jsonl")) == 1
    if tool == "claude":
        base = Path(env.get("CLAUDE_CONFIG_DIR", home / ".claude"))
        return sum(f.is_file() for f in (base / "projects").glob(f"*/{session}.jsonl")) == 1
    return (home / ".gemini/antigravity-cli/conversations" / f"{session}.db").is_file()


def validate_sessions(sessions: dict, cfg: dict, names: list[str], author: str,
                      vendor: str, owner: str) -> None:
    if (not isinstance(sessions, dict) or author.lower() not in ("codex", "claude", "agy", "dsh", "mcode")
            or vendor == "unknown"):
        raise ValueError("续评需配置本仓库的 contexts.json、作者 CLI 和已知厂商模型")
    used = set()
    for name in names:
        seat = cfg["seats"][name]
        if (name not in ("codex", "claude", "agy") or name != seat.get("kind")
                or derive_vendor(seat.get("model")) == "unknown"
                or is_same_origin_seat(name, seat, author_cli=author, author_vendor=vendor)):
            raise ValueError(f"续评仅支持异厂商、异 CLI 的原生席位，无法使用 {name}")
        sid = sessions.get(name)
        try:
            valid = isinstance(sid, str) and str(uuid.UUID(sid)) == sid
        except ValueError:
            valid = False
        if not valid or sid in used or sid == owner.lower():
            raise ValueError(f"请检查 contexts.json 中 {name} 的 UUID，不能重复或与作者相同")
        used.add(sid)
        if not _exists(name, sid, {**os.environ, **(seat.get('env') or {})}):
            raise ValueError(f"找不到唯一的 {name} 本机会话，请核对绑定")


def bind_sessions(root: Path, repo: Path, cfg: dict, names: list[str], author: str,
                  vendor: str, owner: str) -> None:
    path = root / "contexts.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        sessions = data[str(repo.resolve())]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"请在 {path} 以主仓库路径 {repo} 为键配置续评会话") from exc
    validate_sessions(sessions, cfg, names, author, vendor, owner)
    for project, other in data.items():
        if project == str(repo.resolve()) or not isinstance(other, dict):
            continue
        if any(sessions[key] in other.values() for key in names):
            raise ValueError("同一续评会话不得绑定多个仓库")
    cfg["review_sessions"] = {key: sessions[key] for key in names}
    for name in names:
        cfg["seats"][name].update(max_retries=0, format="session-markdown")


def session_markdown(kind: str, expected: str, stdout: Path, last: Path) -> str:
    """Extract only visible Markdown after checking the native ID, never the whole envelope."""
    try:
        if kind == "codex":
            with stdout.open(encoding="utf-8") as stream:
                ids = [event["thread_id"] for event in map(json.loads, stream)
                       if event.get("type") == "thread.started"]
            if len(ids) != 1:
                raise ValueError
            sid = ids[0]
            body = last.read_text(encoding="utf-8")
        else:
            event = json.loads(stdout.read_text(encoding="utf-8"))
            if kind == "claude":
                if event.get("type") != "result" or event.get("subtype") != "success" or event.get("is_error") is not False:
                    raise ValueError
                sid, body = event["session_id"], event["result"]
            elif kind == "agy" and event.get("status") == "SUCCESS":
                sid, body = event["conversation_id"], event["response"]
            else:
                raise ValueError
        if fingerprint(sid) != expected or not isinstance(body, str) or not body.strip():
            raise ValueError
        return body
    except (ValueError, TypeError, KeyError, AttributeError, OSError) as exc:
        raise ValueError("原会话回执不匹配、失败或缺少可见正文") from exc


def check_frozen_context(cfg: dict, board: dict, metadata: dict) -> None:
    """Validate the complete roster before starting a window or launching any seat."""
    sessions = cfg.get("review_sessions")
    contextual = bool(metadata.get("with_context"))
    if contextual != bool(board.get("with_context")) or contextual != (sessions is not None):
        raise ValueError("续评模式与冻结配置不一致")
    if not contextual:
        return
    seats = [s for s in metadata["seats"] if s["origin"] == "headless"]
    names = [s["seat_key"] for s in seats]
    if not isinstance(sessions, dict) or set(names) != set(sessions) or metadata.get("fallback_seats"):
        raise ValueError("续评名册与冻结配置不一致")
    validate_sessions(sessions, cfg, names, board["author_cli"], board["author_vendor"], board.get("author_session") or "")
    for seat in seats:
        name = seat["seat_key"]
        scfg = cfg["seats"][name]
        if (scfg.get("format") != "session-markdown" or scfg.get("max_retries") != 0
                or fingerprint(sessions[name]) != seat.get("session_fingerprint")):
            raise ValueError("续评会话或输出格式与冻结配置不一致")


def session_error(kind: str, stdout: Path) -> str:
    """Extract error fields only. Do not pass event streams or envelopes to diagnostics."""
    fallback = "原会话 CLI 退出，未返回可识别的错误信息"
    try:
        with stdout.open(encoding="utf-8") as stream:
            events = map(json.loads, stream) if kind == "codex" else [json.load(stream)]
            for event in events:
                if not isinstance(event, dict):
                    continue
                if kind == "codex" and event.get("type") in ("error", "turn.failed"):
                    fields = ("message", "error")
                elif kind == "claude" and event.get("type") == "result" and event.get("is_error") is True:
                    fields = ("error", "message", "result")
                elif kind == "agy" and event.get("status") and event["status"] != "SUCCESS":
                    fields = ("error", "message")
                else:
                    continue
                for field in fields:
                    value = event.get(field)
                    if isinstance(value, dict):
                        value = value.get("message")
                    if isinstance(value, str) and value.strip():
                        return value.strip()
    except (OSError, ValueError):
        pass
    return fallback
