"""Round-scoped policy shared by dispatch and delayed Codex callbacks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .entrypoint import format_self_board_command


def is_closed(directory: Path, data: dict[str, Any]) -> bool:
    return bool(data.get("closed_at") or data.get("status") == "closed" or (directory / ".closed").is_file())


def privacy_blocked(data: dict[str, Any]) -> bool:
    scan = data.get("privacy_scan") or {}
    return data.get("status") == "aborted:privacy" or not (scan.get("passed") or scan.get("bypassed"))


def skip_reason(board: dict[str, Any], directory: Path, data: dict[str, Any],
                number: int, generation: int) -> str | None:
    """Check before consuming, and on both sides of an unlocked queue call."""
    if board["current_round"] != number:
        return "stale_round"
    if is_closed(directory, data):
        return "closed"
    if privacy_blocked(data):
        return "privacy"
    if not data.get("sealed"):
        return "not_sealed"
    if int(data.get("seal_generation") or 1) != generation:
        return "stale_generation"
    return None


def mode_summary(board: dict[str, Any], data: dict[str, Any]) -> dict[str, str]:
    mode = data.get("wakeup_mode", "queue")
    decision_mode = data.get("decision_mode") or board.get("decision_mode") or "auto"
    result = {"wakeup_mode": mode, "decision_mode": decision_mode}
    if mode == "wait" and board.get("author_cli") == "codex" and board.get("author_session"):
        result["resume_command"] = format_self_board_command(
            "dispatch", str(board["board_id"]), "--round", str(data["round"]), "--wakeup", "queue"
        )
    return result
