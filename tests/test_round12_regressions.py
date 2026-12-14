"""Regression tests covering Round 12 Repo Guard findings (`seal_generation` Codex wakeup on `--retry-failed` after `collect`, and unified `build_launch_spec`)."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from rb_lib.cli_specs import build_true_cli_command  # noqa: E402
from rb_lib.parser import translate_agy_json_to_markdown  # noqa: E402
from rb_lib.runners import build_launch_spec, build_seat_record  # noqa: E402

try:
    from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script


class Round12RegressionTests(unittest.TestCase):
    def test_claude_command_has_no_turn_limit(self) -> None:
        root = SCRIPTS_DIR.parent
        defaults = json.loads((root / "assets/reviewers.default.json").read_text(encoding="utf-8"))
        claude = defaults["seats"]["claude"]
        for overrides in ({}, {"max_turns": 25}):
            with self.subTest(overrides=overrides):
                argv, _ = build_true_cli_command(
                    seat_cfg={**claude, **overrides, "cli": sys.executable},
                    skill_root=root,
                    round_input_dir=self.base / "input",
                    snapshot_wt=self.repo,
                    codex_out_part=self.base / "unused.part",
                    seat_id="seat-01",
                )
                self.assertNotIn("--max-turns", argv)
                self.assertEqual(argv[argv.index("--model") + 1], claude["model"])
                self.assertEqual(argv[argv.index("--permission-mode") + 1], "plan")
        self.assertNotIn("max_turns", claude)

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_reg12_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_retry_failed_increments_seal_generation_and_wakes_codex_author_again_after_collect(self) -> None:
        """After first seal + wakeup + `collect`, `dispatch --retry-failed` advances `seal_generation` and invokes `codex queue --resume` a second time."""
        codex_home = self.base / "codex_home_gen"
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

        wake_log = self.base / "wake_gen_calls.log"
        fake_codex = self.base / "fake_codex_gen.py"
        fake_codex.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sqlite3, sys, uuid\n"
            "args = sys.argv[1:]\n"
            "if args and args[0] == 'queue':\n"
            "    th = args[args.index('--thread') + 1]\n"
            "    msg = args[args.index('--message') + 1]\n"
            f"    open({str(wake_log)!r}, 'a').write(msg + '\\n')\n"
            "    c = sqlite3.connect(os.path.join(os.environ['CODEX_HOME'], 'queue_1.sqlite'))\n"
            "    c.execute('INSERT INTO queued_items VALUES (?, ?, ?, 1, 0, 0)', (str(uuid.uuid4()), th, json.dumps({'message': msg})))\n"
            "    c.commit(); c.close()\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        fake_codex.chmod(0o755)

        fail_first_flag = self.base / "fail_first.flag"
        flaky_seat = write_fake_reviewer_script(
            self.base / "flaky_gen_seat.py",
            f"if not os.path.exists({str(fail_first_flag)!r}):\n"
            f"    open({str(fail_first_flag)!r}, 'w').write('1')\n"
            "    sys.stderr.write('egress/transient failure\\n')\n"
            "    sys.exit(1)\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_gen.json"
        cfg.write_text(json.dumps({
            "default_seats": ["s1"],
            "fallback_seats": [],
            "seats": {"s1": {"kind": "command", "model": "gemini-4-carbon-high", "egress": "none", "argv": [sys.executable, str(flaky_seat)]}},
        }), encoding="utf-8")

        op = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "retry-wake-gen", "--author-cli", "codex", "--author-session", "th-gen-77", "--author-model", "gpt-6.3-astra", "--seats", "s1", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]
        extra = {"CODEX_HOME": str(codex_home), "REVIEW_BOARD_CODEX_BIN": str(fake_codex)}

        # 1. First dispatch fails & seals (generation 1) -> wakes Codex author (#1)
        d1 = json.loads(run_board(["dispatch", bid, "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo, extra_env=extra).stdout)
        self.assertTrue(d1["sealed"])
        self.assertTrue(d1["wakeup"]["triggered"])
        self.assertIn(":g1]", d1["wakeup"]["wakeup_id"])
        self.assertEqual(len(wake_log.read_text(encoding="utf-8").splitlines()), 1)

        # 2. Codex author runs `collect` (populating `consumed_by` for generation 1)
        c1 = run_board(["collect", bid, "--author-cli", "codex", "--author-session", "th-gen-77"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(c1.returncode, 0, c1.stderr)

        # 3. Author runs `dispatch --retry-failed` -> advances to generation 2, succeeds, and MUST wake Codex author a SECOND time!
        d2 = json.loads(run_board(["dispatch", bid, "--retry-failed", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo, extra_env=extra).stdout)
        self.assertTrue(d2["sealed"])
        self.assertEqual(d2["seats"][0]["status"], "done")
        self.assertTrue(d2["wakeup"]["triggered"])
        self.assertFalse(d2["wakeup"].get("deduped", False))
        self.assertIn(":g2]", d2["wakeup"]["wakeup_id"])
        lines_after_retry = wake_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines_after_retry), 2)

        # 4. Subsequent plain `dispatch` (without `--retry-failed`) stays at generation 2 -> deduplicated, still 2 total calls!
        run_board(["dispatch", bid, "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo, extra_env=extra)
        self.assertEqual(len(wake_log.read_text(encoding="utf-8").splitlines()), 2)

        # 5. Verify `build_launch_spec` single-source-of-truth contract for both `dsh` and standard seats
        dsh_rec = build_seat_record(
            seat_id="seat-01",
            seat_key="dsh",
            display_name="dsh",
            origin="headless",
            model="deepseek-flash",
            author_vendor="anthropic",
            egress="run_with_proxy",
            delivered="full",
            extra={"author_vendor": "anthropic"},
        )
        spec = build_launch_spec(dsh_rec, {"kind": "dsh", "model": "deepseek-flash", "egress": "run_with_proxy"})
        self.assertFalse(spec["model_verified"])
        self.assertEqual(spec["independence"], "peer")
        self.assertEqual(dsh_rec["launch_spec"], spec)

    def test_02_agy_scoped_readonly_permissions_and_denied_actions_diagnostic(self) -> None:
        """`agy` headless command injects directory-scoped read-only `--settings`, `claude` includes `--allowedTools`, `denied_actions` surfaces clear error, and `request.md` forbids recursive skill loading."""
        fake_exe = write_fake_reviewer_script(self.base / "fake_cli.py", "print('{}')")
        wt = (self.base / "wt").resolve()
        inp = (self.base / "inp").resolve()
        wt.mkdir()
        inp.mkdir()
        skill_root = SCRIPTS_DIR.parent

        agy_argv, uses_stdin = build_true_cli_command(
            seat_cfg={"kind": "agy", "cli": str(fake_exe), "model": "gemini-4-carbon-high"},
            skill_root=skill_root,
            round_input_dir=inp,
            snapshot_wt=wt,
            codex_out_part=self.base / "codex.part",
            seat_id="seat-02",
        )
        self.assertFalse(uses_stdin)
        self.assertNotIn("--dangerously-skip-permissions", agy_argv)
        self.assertIn("--settings", agy_argv)
        settings_obj = json.loads(agy_argv[agy_argv.index("--settings") + 1])
        self.assertEqual(settings_obj["trustedWorkspaces"], [str(wt), str(inp)])
        allow_rules = settings_obj["permissions"]["allow"]
        self.assertEqual(
            set(allow_rules),
            {
                f"read_file({wt})",
                f"read_file({inp})",
                f"list_dir({wt})",
                f"list_dir({inp})",
                f"find_by_name({wt})",
                f"find_by_name({inp})",
                f"grep_search({wt})",
                f"grep_search({inp})",
            },
        )
        prompt_arg = next(tok for tok in agy_argv if tok.startswith("-p="))
        self.assertIn("【权限红线】", prompt_arg)
        self.assertIn("不超过 10 个", prompt_arg)
        self.assertIn(f"{wt}/<相对路径>", prompt_arg)

        claude_argv, claude_stdin = build_true_cli_command(
            seat_cfg={"kind": "claude", "cli": str(fake_exe), "model": "claude-opus-5-5-high"},
            skill_root=skill_root,
            round_input_dir=inp,
            snapshot_wt=wt,
            codex_out_part=self.base / "codex2.part",
            seat_id="seat-03",
        )
        self.assertTrue(claude_stdin)
        self.assertIn("--allowedTools", claude_argv)
        self.assertEqual(claude_argv[claude_argv.index("--allowedTools") + 1], "Read,Grep,Glob")

        denied_raw = json.dumps({
            "conversation_id": "conv-denied",
            "status": "SUCCESS",
            "response": "",
            "denied_actions": [{"action": "read_file", "display_name": "ReadFile"}],
        })
        with self.assertRaisesRegex(ValueError, "agy 无头权限拦截"):
            translate_agy_json_to_markdown(denied_raw)

        op = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "no-recurse-check"],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        req_text = Path(op["request_md"]).read_text(encoding="utf-8")
        self.assertIn("严禁加载 `review-board` 技能", req_text)


if __name__ == "__main__":
    unittest.main()
