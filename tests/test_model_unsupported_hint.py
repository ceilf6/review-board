"""Seats whose CLI rejects the requested model (outdated CLI) skip the useless retry and surface an upgrade hint.

review-board never upgrades CLIs itself: it only tells the human via `cli_upgrade_hints` and stderr.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shlex
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from rb_lib.entrypoint import BOARD_SCRIPT  # noqa: E402
from rb_lib.observability import build_cli_upgrade_hints  # noqa: E402
from rb_lib.retry import decide_retry, is_model_unsupported_failure  # noqa: E402

try:
    from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script

PLAN = "docs/sessions/plans/input-validation.md"
PASS_BODY = (
    "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
    "print(f'## 结论: 通过\\n## 快照: {snap}')\n"
)
CODEX_OUTDATED_STDERR = (
    "warning: Model metadata for `gpt-6.3-astra` not found. Defaulting to fallback metadata.\\n"
    "ERROR: The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account.\\n"
)


class ModelUnsupportedDetectionTests(unittest.TestCase):
    def test_detects_known_cli_messages(self) -> None:
        self.assertTrue(is_model_unsupported_failure(
            "ERROR: The 'gpt-6.3-astra' model is not supported when using Codex with a ChatGPT account."
        ))
        self.assertTrue(is_model_unsupported_failure("Error: Unknown model: gemini-9"))
        self.assertTrue(is_model_unsupported_failure('{"error":{"code":"model_not_found"}}'))
        self.assertTrue(is_model_unsupported_failure("The model `x-1` does not exist"))
        self.assertTrue(is_model_unsupported_failure(
            "There's an issue with the selected model (claude-x). It may not exist or you may not have access to it."
        ))

    def test_ignores_unrelated_failures(self) -> None:
        self.assertFalse(is_model_unsupported_failure("boom"))
        self.assertFalse(is_model_unsupported_failure(""))
        self.assertFalse(is_model_unsupported_failure("warning: Model metadata for `x` not found."))
        self.assertFalse(is_model_unsupported_failure("this feature is not supported\nmodel loaded"))

    def test_model_unsupported_is_not_auto_retried(self) -> None:
        cfg = {"retry_backoff_sec": 5.0, "default_max_retries": 1, "seats": {"codex": {}}}
        seat = {"origin": "headless", "seat_key": "codex", "status": "failed"}
        self.assertTrue(decide_retry(seat, cfg, scheduling_v2=True, now_epoch=100.0, deadline_epoch=5000.0).retry)
        decision = decide_retry(
            {**seat, "model_unsupported": True}, cfg, scheduling_v2=True, now_epoch=100.0, deadline_epoch=5000.0
        )
        self.assertFalse(decision.retry)
        self.assertEqual(decision.reason, "non_retryable")

    def test_hints_only_for_flagged_seats(self) -> None:
        rdata = {"seats": [
            {"seat_id": "seat-01", "display_name": "codex", "model": "gpt-6.3-astra", "model_unsupported": True},
            {"seat_id": "seat-02", "display_name": "agy", "model": "carbon-high", "status": "failed"},
        ]}
        with mock.patch("rb_lib.entrypoint.shutil.which", return_value=None):
            hints = build_cli_upgrade_hints("demo", rdata)
        self.assertEqual([h["seat_id"] for h in hints], ["seat-01"])
        self.assertIn("gpt-6.3-astra", hints[0]["message"])
        cmds_fallback = re.findall(r"`([^`]+)`", hints[0]["message"])
        self.assertTrue(cmds_fallback)
        self.assertEqual(
            shlex.split(cmds_fallback[-1]),
            [sys.executable, str(BOARD_SCRIPT), "dispatch", "demo", "--retry-failed"],
        )

        spaced_board = Path("/tmp/skill dir with spaces/scripts/board.py")
        with (
            mock.patch("rb_lib.entrypoint.BOARD_SCRIPT", spaced_board),
            mock.patch("rb_lib.entrypoint.shutil.which", return_value=None),
        ):
            hints_spaced = build_cli_upgrade_hints("demo", rdata)
        cmds_spaced = re.findall(r"`([^`]+)`", hints_spaced[0]["message"])
        self.assertTrue(cmds_spaced)
        self.assertEqual(
            shlex.split(cmds_spaced[-1]),
            [sys.executable, str(spaced_board), "dispatch", "demo", "--retry-failed"],
        )

        with mock.patch("rb_lib.entrypoint.shutil.which", return_value=str(BOARD_SCRIPT)):
            hints_same = build_cli_upgrade_hints("demo", rdata)
        self.assertIn("`review-board dispatch demo --retry-failed`", hints_same[0]["message"])
        self.assertEqual(build_cli_upgrade_hints("demo", {"seats": rdata["seats"][1:]}), [])


class ModelUnsupportedDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_model_unsupported_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)
        self.passer = write_fake_reviewer_script(self.base / "pass.py", PASS_BODY)
        self.outdated = write_fake_reviewer_script(
            self.base / "outdated.py",
            f"sys.stdin.read(); sys.stderr.write({CODEX_OUTDATED_STDERR!r}); sys.exit(1)\n",
        )
        self.failer = write_fake_reviewer_script(
            self.base / "fail.py", "sys.stdin.read(); sys.stderr.write('boom\\n'); sys.exit(1)\n"
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seat(self, script: Path, model: str) -> dict:
        return {"kind": "command", "model": model, "egress": "none", "argv": [sys.executable, str(script)], "timeout_sec": 5}

    def _open_dispatch(self, primary: Path, board_id: str):  # type: ignore[no-untyped-def]
        cfg = self.base / f"{board_id}.json"
        cfg.write_text(json.dumps({
            "retry_backoff_sec": 0.3,
            "default_max_retries": 1,
            "default_seats": ["codex-like"],
            "fallback_seats": ["fb"],
            "seats": {
                "codex-like": self._seat(primary, "gpt-6.3-astra"),
                "fb": self._seat(self.passer, "deepseek-flash"),
            },
        }), encoding="utf-8")
        opened = run_board(
            ["open", PLAN, "--id", board_id, "--author-cli", "claude", "--author-model", "claude-opus-5-5",
             "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(opened.returncode, 0, opened.stderr)
        op = json.loads(opened.stdout)
        res = run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = json.loads((Path(op["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8"))
        return res, json.loads(res.stdout), rdata

    def test_outdated_cli_skips_retry_falls_back_and_hints_human(self) -> None:
        res, summary, rdata = self._open_dispatch(self.outdated, "outdated")
        primary = rdata["seats"][0]
        self.assertTrue(primary["model_unsupported"])
        self.assertEqual(len(primary["attempts"]), 1)
        self.assertTrue(primary["attempts"][0]["model_unsupported"])
        self.assertEqual(int(primary.get("auto_retries_used") or 0), 0)
        self.assertEqual(rdata["seats"][1]["status"], "done")

        self.assertEqual(len(summary["cli_upgrade_hints"]), 1)
        hint = summary["cli_upgrade_hints"][0]
        self.assertEqual(hint["model"], "gpt-6.3-astra")
        self.assertIn("--retry-failed", hint["message"])
        self.assertTrue(summary["seats"][0]["model_unsupported"])
        self.assertIn("需要升级 CLI", res.stderr)

    def test_generic_failure_keeps_retry_and_emits_no_hint(self) -> None:
        res, summary, rdata = self._open_dispatch(self.failer, "generic")
        primary = rdata["seats"][0]
        self.assertNotIn("model_unsupported", primary)
        self.assertEqual(len(primary["attempts"]), 2)
        self.assertEqual(summary["cli_upgrade_hints"], [])
        self.assertNotIn("需要升级 CLI", res.stderr)


if __name__ == "__main__":
    unittest.main()
