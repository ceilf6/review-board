"""Codex wakeups: foreground waits, background handoff and delayed delivery."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
from pathlib import Path
import re
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

from tests.test_board_core import REPO_ROOT, init_temp_git_repo, run_board, write_fake_reviewer_script
from rb_lib.cmd_round import _deliver_wakeup_once
from rb_lib.entrypoint import BOARD_SCRIPT, format_self_board_command
from rb_lib.locks import file_lock


class WakeupDeliveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)
        self.log = self.base / "queue.log"
        fake = write_fake_reviewer_script(self.base / "queue.py", f"""
assert sys.argv[1] == 'queue' and '--resume' in sys.argv
with open({str(self.log)!r}, 'a') as log:
    print(sys.argv[sys.argv.index('--message') + 1], file=log)
""")
        self.env = {"REVIEW_BOARD_CODEX_BIN": str(fake), "CODEX_HOME": str(self.base / "fake"),
                    "REVIEW_BOARD_AUTHOR_SESSION": "", "CODEX_THREAD_ID": "owner"}
        reviewer = write_fake_reviewer_script(self.base / "review.py", r"""
snap = re.search(r'snapshot_id:\s*(\S+)', sys.stdin.read()).group(1)
print(f'## 结论: 通过\n## 快照: {snap}')
""")
        self.config = self.base / "reviewers.json"
        self.config.write_text(json.dumps({
            "default_seats": ["test"], "fallback_seats": [], "default_max_retries": 0,
            "seats": {"test": {"kind": "command", "model": "gemini-4-carbon-high",
                               "argv": [sys.executable, str(reviewer)], "egress": "none"}},
        }))

    def cli(self, *args, rc=0, session="owner"):
        result = run_board(list(args), state_home=self.base / "state", cwd=self.repo,
                           extra_env={**self.env, "CODEX_THREAD_ID": session})
        self.assertEqual(result.returncode, rc, result.stderr or result.stdout)
        return json.loads(result.stdout) if rc == 0 else None

    def start(self, *args):
        info = self.cli("open", "docs/sessions/plans/input-validation.md",
                        "--author-cli", "codex", "--author-model", "gpt-6", "--id", "demo",
                        "--reviewers-config", str(self.config), *args)
        self.bid = info["board_id"]
        self.directory = Path(info["board_dir"]) / f"round-{info['round']:02d}"
        self.meta = self.directory / "round.json"
        return info

    def dispatch(self, *args):
        return self.cli("dispatch", self.bid, "--poll-interval", "0.05", *args)

    def snapshot(self):
        return {p.name: (p.read_bytes(), p.stat().st_mtime_ns)
                for p in self.directory.iterdir() if p.is_file() and not p.name.startswith(".")}

    def test_wait_repeated_rounds_and_retry(self):
        for n in (1, 2):
            info = self.start("--wakeup", "wait", "--require-clean", "2")
            self.assertIn(f"--round {n} --wakeup queue", info["resume_command"])
            for flags in [(), (), ("--retry-failed",)]:
                r = self.dispatch(*flags)
                self.assertEqual(r["wakeup_mode"], "wait")
                self.assertFalse(r["wakeup"]["triggered"])
                self.assertEqual(r["wakeup"]["reason"], "wait")
            self.cli("collect", self.bid)
            self.cli("close", self.bid)
        self.assertFalse(self.log.exists())

    def test_delayed_notification_and_history(self):
        self.start()
        self.dispatch()
        msg = self.log.read_text()
        cmd_match = re.search(r"`([^`]+)`", msg)
        self.assertIsNotNone(cmd_match, msg)
        parsed_cmd = shlex.split(cmd_match.group(1))
        expected_tail = ["collect", self.bid, "--round", "1", "--if-generation", "1"]
        self.assertIn(
            parsed_cmd,
            (
                ["review-board", *expected_tail],
                [sys.executable, str(BOARD_SCRIPT), *expected_tail],
            ),
        )
        spaced_board = Path("/tmp/skill dir with spaces/scripts/board.py")
        with patch("rb_lib.entrypoint.BOARD_SCRIPT", spaced_board), patch("rb_lib.entrypoint.shutil.which", return_value=None):
            self.assertEqual(
                shlex.split(format_self_board_command(*expected_tail)),
                [sys.executable, str(spaced_board), *expected_tail],
            )
        with patch("rb_lib.entrypoint.shutil.which", return_value=str(BOARD_SCRIPT)):
            self.assertEqual(
                format_self_board_command(*expected_tail),
                f"review-board collect {self.bid} --round 1 --if-generation 1",
            )
        self.assertIn(f"[review-board:wakeup:{self.bid}:r01:g1]", msg)
        self.assertNotIn("inbox.md", msg)
        args = ("collect", self.bid, "--round", "1", "--if-generation", "1")
        before = self.snapshot()
        self.cli("collect", self.bid, session="other", rc=2)
        self.cli(*args, session="", rc=2)
        self.assertTrue(self.cli(*args[:-1], "2")["skipped"])
        self.assertEqual(before, self.snapshot())
        self.assertIsNone(self.cli("collect", self.bid, session="")["consumed_by"])
        self.assertFalse(self.cli(*args)["skipped"])
        before = self.snapshot()
        self.assertEqual(self.cli(*args)["reason"], "already_consumed")
        self.cli(*args, session="other", rc=2)
        self.assertEqual(before, self.snapshot())
        self.cli("close", self.bid)
        before = self.snapshot()
        self.assertEqual(self.cli(*args, session="other")["reason"], "closed")
        self.cli("collect", self.bid, "--round", "1", session="other")
        self.assertEqual(before, self.snapshot())

    def test_unsealed_private_and_invalid_requests_do_not_write(self):
        self.start()
        args = ("collect", self.bid)
        for private in (False, True):
            if private:
                data = json.loads(self.meta.read_text())
                data.update(sealed=True, status="aborted:privacy")
                self.meta.write_text(json.dumps(data))
            before = self.snapshot()
            self.cli(*args, rc=2)
            for flags in [("--round", "0"), ("--if-generation", "1"),
                          ("--round", "1", "--if-generation", "0")]:
                self.cli(*args, *flags, rc=2)
            r = self.cli(*args, "--round", "1", "--if-generation", "1")
            self.assertTrue(r["skipped"])
            self.assertNotIn("inbox_md", r)
            self.assertEqual(before, self.snapshot())

    def test_serial_handoff_and_switch_back(self):
        for n, sealed in enumerate((False, True), 1):
            with self.subTest(sealed=sealed):
                self.start("--wakeup", "wait", "--require-clean", "2")
                if sealed:
                    self.dispatch()
                flags = ("--round", str(n), "--wakeup", "queue")
                with ThreadPoolExecutor() as pool:
                    with file_lock(self.directory / ".dispatch.lock"):
                        task = pool.submit(self.dispatch, *flags)
                        self.cli("dispatch", self.bid, rc=2)
                        self.assertFalse(task.done())
                    self.assertTrue(task.result(timeout=15)["wakeup"]["triggered"])
                self.dispatch("--wakeup", "wait")
                self.dispatch(*flags)
                self.dispatch("--wakeup", "wait", "--retry-failed")
                self.assertEqual(len(self.log.read_text().splitlines()), n)
                before = self.snapshot()
                old = self.cli("collect", self.bid, "--round", str(n), "--if-generation", "1")
                self.assertEqual(old["reason"], "stale_generation")
                self.assertEqual(before, self.snapshot())
                self.cli("collect", self.bid)
                self.cli("close", self.bid)
                self.assertTrue(self.dispatch(*flags)["skipped"])

    def test_documented_anonymous_collect_clears_both_claude_ids(self):
        from argparse import Namespace
        from rb_lib.cmd_open import detect_author_defaults
        ids = {"CLAUDE_CODE_SESSION_ID": "native", "CLAUDE_SESSION_ID": "legacy"}
        with patch.dict(os.environ, ids, clear=True):
            self.assertEqual(detect_author_defaults(Namespace()), ("claude", "", "native"))
        self.start("--wakeup", "wait")
        self.dispatch()
        line = next(x for x in (REPO_ROOT / "SKILL.md").read_text().splitlines()
                    if x.startswith("env -u ") and "review-board collect" in x)
        command = shlex.split(line.split("review-board collect")[0])
        result = subprocess.run([*command, sys.executable, str(BOARD_SCRIPT), "collect", self.bid, "--round", "1"],
                                cwd=self.repo, env={**os.environ, **ids, "REVIEW_BOARD_HOME": str(self.base / "state")},
                                capture_output=True, text=True, check=True)
        self.assertIsNone(json.loads(result.stdout)["consumed_by"])
        self.assertIsNone(json.loads(self.meta.read_text())["consumed_by"])

    def test_legacy_round_and_anonymous_reread(self):
        self.start("--require-clean", "2")
        data = json.loads(self.meta.read_text())
        data.pop("wakeup_mode")
        self.meta.write_text(json.dumps(data))
        self.assertTrue(self.dispatch()["wakeup"]["triggered"])
        data = json.loads(self.meta.read_text())
        data["consumed_by"] = {"session": "owner", "cli": "codex", "seal_generation": 1, "at": "old"}
        self.meta.write_text(json.dumps(data))
        args = ("collect", self.bid, "--round", "1", "--if-generation", "1")
        first = self.cli(*args)
        self.assertFalse(first["skipped"])
        self.assertEqual(first["consumed_by"]["source"], "session")
        self.assertEqual(self.cli("collect", self.bid, session="")["consumed_by"], first["consumed_by"])
        self.assertTrue(self.cli(*args)["skipped"])
        self.cli("close", self.bid)
        self.start("--wakeup", "wait", "--require-clean", "2")
        before = self.snapshot()
        self.assertEqual(self.cli(*args)["reason"], "stale_round")
        self.assertEqual(before, self.snapshot())

    def test_closed_markers_independently(self):
        self.start("--wakeup", "wait")
        self.dispatch()
        self.cli("collect", self.bid)
        data = json.loads(self.meta.read_text())
        for marker in ({"closed_at": "old"}, {"status": "closed"}, {}):
            with self.subTest(marker=marker):
                self.meta.write_text(json.dumps({**data, **marker}))
                if not marker:
                    (self.directory / ".closed").touch()
                before = self.snapshot()
                r = self.cli("collect", self.bid, "--round", "1", "--if-generation", "1")
                self.assertEqual(r["reason"], "closed")
                self.assertNotIn("inbox_md", r)
                self.cli("collect", self.bid, session="other")
                self.assertEqual(before, self.snapshot())

    def test_skill_covers_legacy_tokens_and_retries(self):
        text = (REPO_ROOT / "SKILL.md").read_text()
        for fragment in ("[review-board:wakeup:<id>:rNN:gG]", "--round NN --if-generation G",
                         "--retry-failed --wakeup wait"):
            self.assertIn(fragment, text)

    def test_close_during_delivery_does_not_write_receipt(self):
        self.start("--wakeup", "wait")
        self.dispatch()
        data = json.loads(self.meta.read_text())
        data.pop("wakeup")
        data["wakeup_mode"] = "queue"
        self.meta.write_text(json.dumps(data))
        def close(*args, **kwargs):
            self.cli("close", self.bid)
            self.after_close = self.snapshot()
            return {"triggered": True}
        with patch("rb_lib.cmd_round.trigger_author_wakeup", side_effect=close) as send:
            for _ in range(2):
                _deliver_wakeup_once(self.directory.parent, self.meta, 1)
            send.assert_called_once()
        self.assertEqual(self.after_close, self.snapshot())
