"""Self-command builder ensuring wakeup/resume/retry hints invoke the exact installed skill instance."""

from __future__ import annotations

from pathlib import Path
import shlex
import shutil
import sys

SKILL_ROOT = Path(__file__).resolve().parents[2]
BOARD_SCRIPT = (SKILL_ROOT / "scripts" / "board.py").resolve()


def self_board_command_argv(*subargs: str) -> list[str]:
    """Return argv invoking this skill's `board.py`, using bare `review-board` only when PATH resolves to it."""
    found = shutil.which("review-board")
    if found:
        try:
            if Path(found).resolve() == BOARD_SCRIPT:
                return ["review-board", *(str(a) for a in subargs)]
        except OSError:
            pass
    return [sys.executable, str(BOARD_SCRIPT), *(str(a) for a in subargs)]


def format_self_board_command(*subargs: str) -> str:
    """Serialize a shell-safe command string for wakeup, resume, and upgrade hints."""
    return shlex.join(self_board_command_argv(*subargs))
