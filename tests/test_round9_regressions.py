"""Regression tests covering Round 9 Repo Guard findings (fallback roster pre-persistence, wrapper `.pgid` recovery on `pid=None`, and Codex receiver-side wakeup deduplication)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from board import build_parser  # noqa: E402
from rb_lib.cmd_round import cmd_dispatch  # noqa: E402
from rb_lib.runners import (  # noqa: E402
    is_seat_stage_locked,
    spawn_seat as real_spawn_seat,
    trigger_author_wakeup as real_trigger_wakeup,
)

try:
    from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script


class Round9RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_reg9_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_fallback_spawn_interrupt_before_outer_save_adopts_fallback_once_and_counts_code_quorum(self) -> None:
        """Interrupting right after fallback seat spawns (before outer save) adopts the fallback seat once and counts its independent vote."""
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/fb-roster"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (self.repo / "src/app.py").write_text("FB_ROSTER = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "fb roster"], check=True, stdout=subprocess.DEVNULL)

        fail_primary = write_fake_reviewer_script(
            self.base / "fail_primary.py",
            "sys.stderr.write('HTTP 429 quota\\n'); sys.exit(1)\n",
        )
        fb_calls = self.base / "fb_calls.log"
        slow_dsh = write_fake_reviewer_script(
            self.base / "slow_dsh_fb.py",
            "if '--dump-config' in sys.argv:\n"
            "    print('- id: agent-default-model\\n  name: \"@deepseek-ai/dsh-agent-default-model\"\\n  config:\\n    provider: deepseek-official\\n    model: deepseek-reasoner')\n"
            "    sys.exit(0)\n"
            f"open({str(fb_calls)!r}, 'a').write('1\\n')\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "time.sleep(0.8)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_fb_int.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": ["dsh"],
            "seats": {
                "codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(fail_primary)]},
                "dsh": {"kind": "dsh", "cli": str(slow_dsh), "model": "deepseek-reasoner", "egress": "none"},
            },
        }), encoding="utf-8")

        op = json.loads(run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "fb-int", "--author-model", "claude-opus-5-5-high", "--seats", "codex", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]
        bdir = Path(op["board_dir"])

        def crash_after_fallback_spawn(**kwargs):  # type: ignore[no-untyped-def]
            running = real_spawn_seat(**kwargs)
            if kwargs["seat_meta"].get("is_fallback"):
                raise KeyboardInterrupt("simulated crash right after fallback spawn before outer round.json write")
            return running

        disp_args = build_parser().parse_args(["dispatch", bid, "--reviewers-config", str(cfg), "--poll-interval", "0.05"])
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.repo)
            with patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(self.state_home)}), patch(
                "rb_lib.cmd_round.spawn_seat", side_effect=crash_after_fallback_spawn
            ):
                with self.assertRaises(KeyboardInterrupt):
                    cmd_dispatch(disp_args)
        finally:
            os.chdir(prev_cwd)

        # Verify fallback WAS persisted in round.json before spawn!
        rdata_mid = json.loads((bdir / "round-01/round.json").read_text(encoding="utf-8"))
        self.assertTrue(rdata_mid["fallback_triggered"])
        self.assertEqual(len(rdata_mid["seats"]), 2)
        self.assertEqual(rdata_mid["seats"][1]["display_name"], "dsh(fallback)")

        # Recover via normal `dispatch`: must adopt fallback once (not launch a 2nd time) and pass independent CR!
        rec = run_board(["dispatch", bid, "--reviewers-config", str(cfg), "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(rec.returncode, 0, rec.stderr)
        self.assertEqual(len(fb_calls.read_text(encoding="utf-8").splitlines()), 1)
        self.assertTrue((bdir / "round-01/reviews/seat-02.md").is_file())

        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)
        chk = run_board(["check", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(chk.returncode, 0, chk.stderr)
        cl = json.loads(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertTrue(cl["converged"])
        self.assertIn("独立 CR 通过", Path(cl["cr_summary_md"]).read_text(encoding="utf-8"))

    def test_02_interrupt_before_parent_saves_pid_recovers_wrapper_pgid_and_terminates_at_deadline(self) -> None:
        """If parent crashes after `Popen` before saving `pid` (`pid=None` in `round.json`), recovery reads `.pgid` and kills the process group at deadline."""
        stubborn = write_fake_reviewer_script(
            self.base / "stubborn_pgid.py",
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "time.sleep(60)\n",
        )
        cfg = self.base / "cfg_pgid.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {
                "codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(stubborn)]},
            },
        }), encoding="utf-8")

        op = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "pgid-recover", "--author-model", "claude-opus-5-5-high", "--seats", "codex", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        rfile = bdir / "round-01/round.json"

        captured_stage: list[Path] = []

        def crash_before_pid_persisted(**kwargs):  # type: ignore[no-untyped-def]
            running = real_spawn_seat(**kwargs)
            captured_stage.append(running.stage_dir)
            # Clear pid on seat_meta and crash BEFORE `_launch_seat_record` persists post-spawn round.json!
            kwargs["seat_meta"]["pid"] = None
            raise KeyboardInterrupt("simulated crash before parent wrote pid to round.json")

        disp_args = build_parser().parse_args(["dispatch", bid, "--reviewers-config", str(cfg), "--poll-interval", "0.05"])
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.repo)
            with patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(self.state_home)}), patch(
                "rb_lib.cmd_round.spawn_seat", side_effect=crash_before_pid_persisted
            ):
                with self.assertRaises(KeyboardInterrupt):
                    cmd_dispatch(disp_args)
        finally:
            os.chdir(prev_cwd)

        rdata_pre = json.loads(rfile.read_text(encoding="utf-8"))
        self.assertIsNone(rdata_pre["seats"][0]["pid"])
        stage_dir = captured_stage[0]
        self.assertTrue(is_seat_stage_locked(stage_dir))

        # Now run recovery dispatch with 1s timeout: MUST recover `.pgid`, kill stubborn process group, and release flock before sealing!
        rec = run_board(
            ["dispatch", bid, "--reviewers-config", str(cfg), "--timeout", "1", "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(rec.returncode, 0, rec.stderr)
        rout = json.loads(rec.stdout)
        self.assertTrue(rout["sealed"])
        self.assertEqual(rout["seats"][0]["status"], "timeout")
        self.assertFalse(is_seat_stage_locked(stage_dir), "Adopted seat process group must be terminated before sealing!")

    def test_03_codex_wakeup_interrupt_after_receiver_accepts_never_delivers_twice(self) -> None:
        """If Codex accepts wakeup into `CODEX_HOME/queue_1.sqlite` and `dispatch` crashes before saving `wakeup`, recovery deduplicates without a 2nd delivery."""
        codex_home = self.base / "codex_home"
        codex_home.mkdir(parents=True, exist_ok=True)
        qdb = codex_home / "queue_1.sqlite"
        con = sqlite3.connect(str(qdb))
        con.execute(
            "CREATE TABLE queued_items ("
            "id TEXT PRIMARY KEY NOT NULL, "
            "thread_id TEXT NOT NULL, "
            "payload_json TEXT NOT NULL, "
            "queue_order INTEGER NOT NULL, "
            "created_at_ms INTEGER NOT NULL, "
            "updated_at_ms INTEGER NOT NULL)"
        )
        con.commit()
        con.close()

        wake_calls = self.base / "codex_wake_calls.log"
        fake_codex = self.base / "fake_codex_sqlite.py"
        fake_codex.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sqlite3, sys, uuid\n"
            "args = sys.argv[1:]\n"
            "if args and args[0] == 'queue':\n"
            "    th = args[args.index('--thread') + 1]\n"
            "    msg = args[args.index('--message') + 1]\n"
            f"    open({str(wake_calls)!r}, 'a').write(msg + '\\n')\n"
            "    ch = os.environ['CODEX_HOME']\n"
            "    c = sqlite3.connect(os.path.join(ch, 'queue_1.sqlite'))\n"
            "    c.execute('INSERT INTO queued_items VALUES (?, ?, ?, 1, 0, 0)', (str(uuid.uuid4()), th, json.dumps({'message': msg})))\n"
            "    c.commit(); c.close()\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        fake_codex.chmod(0o755)

        passer = write_fake_reviewer_script(
            self.base / "fast_pass_wake.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_wake_dedupe.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex_s"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {
                "codex_s": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(passer)]},
            },
        }), encoding="utf-8")

        op = json.loads(run_board(
            [
                "open",
                "site/sessions/plans/2026-11-28-theme-switching.md",
                "--id",
                "wake-dedupe",
                "--author-cli",
                "codex",
                "--author-session",
                "thread-uuid-999",
                "--author-model",
                "gpt-6.3-astra",
                "--seats",
                "codex_s",
                "--reviewers-config",
                str(cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]
        rfile = Path(op["board_dir"]) / "round-01/round.json"

        def crash_after_codex_accepts(*a, **kw):  # type: ignore[no-untyped-def]
            res = real_trigger_wakeup(*a, **kw)
            self.assertTrue(res["triggered"])
            raise KeyboardInterrupt("simulated crash after Codex accepted wakeup before round.json persisted wakeup")

        disp_args = build_parser().parse_args(["dispatch", bid, "--reviewers-config", str(cfg), "--poll-interval", "0.05"])
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.repo)
            with patch.dict(
                os.environ,
                {
                    "REVIEW_BOARD_HOME": str(self.state_home),
                    "CODEX_HOME": str(codex_home),
                    "REVIEW_BOARD_CODEX_BIN": str(fake_codex),
                },
            ), patch("rb_lib.cmd_round.trigger_author_wakeup", side_effect=crash_after_codex_accepts):
                with self.assertRaises(KeyboardInterrupt):
                    cmd_dispatch(disp_args)
        finally:
            os.chdir(prev_cwd)

        # Confirm round.json is sealed WITHOUT `wakeup` persisted, while receiver queue already accepted 1 message!
        rdata_mid = json.loads(rfile.read_text(encoding="utf-8"))
        self.assertTrue(rdata_mid["sealed"])
        self.assertNotIn("wakeup", rdata_mid)
        self.assertEqual(len(wake_calls.read_text(encoding="utf-8").splitlines()), 1)

        # Re-run dispatch: must detect existing item in receiver's `queue_1.sqlite` and NOT invoke `codex queue` again!
        rec = run_board(
            ["dispatch", bid, "--reviewers-config", str(cfg), "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
            extra_env={"CODEX_HOME": str(codex_home), "REVIEW_BOARD_CODEX_BIN": str(fake_codex)},
        )
        self.assertEqual(rec.returncode, 0, rec.stderr)
        rout = json.loads(rec.stdout)
        self.assertTrue(rout["wakeup"]["triggered"])
        self.assertTrue(rout["wakeup"].get("deduped"))
        self.assertEqual(len(wake_calls.read_text(encoding="utf-8").splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
