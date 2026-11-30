"""Regression tests covering Round 8 Repo Guard findings (mid-batch pre-spawn persistence + attempt-isolated egress logs, egress-gated dsh --dump-config in snapshot cwd, and non-overridable DSH_PERMISSION_MODE=read-only)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from board import build_parser  # noqa: E402
from rb_lib.cmd_round import cmd_dispatch  # noqa: E402
from rb_lib.runners import build_sanitized_seat_env, spawn_seat as real_spawn_seat  # noqa: E402

try:
    from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script


class Round8RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_reg8_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_mid_batch_interrupt_after_first_spawn_never_doubles_seat_and_isolates_attempt_egress_logs(self) -> None:
        """Interrupting `dispatch` after seat-01 spawns (before seat-02 or batch end) adopts seat-01 on recovery with 1 invocation and attempt-isolated egress logs."""
        rwp = self.base / "pass_rwp.sh"
        rwp.write_text(
            "run_with_proxy() {\n"
            '  echo "✓ 住宅代理出口校验通过"\n'
            '  exec "$@"\n'
            "}\n",
            encoding="utf-8",
        )
        rwp.chmod(0o755)

        s1_calls = self.base / "s1_calls.log"
        s2_calls = self.base / "s2_calls.log"
        seat1_script = write_fake_reviewer_script(
            self.base / "seat1_slow.py",
            f"open({str(s1_calls)!r}, 'a').write('1\\n')\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "time.sleep(0.8)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        seat2_script = write_fake_reviewer_script(
            self.base / "seat2_fast.py",
            f"open({str(s2_calls)!r}, 'a').write('1\\n')\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_batch.json"
        cfg.write_text(json.dumps({
            "default_seats": ["s1", "s2"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "rwp_script": str(rwp),
            "seats": {
                "s1": {"kind": "command", "model": "gpt-6.2-astra", "egress": "run_with_proxy", "argv": [sys.executable, str(seat1_script)]},
                "s2": {"kind": "command", "model": "gemini-4-carbon-high", "egress": "run_with_proxy", "argv": [sys.executable, str(seat2_script)]},
            },
        }), encoding="utf-8")

        op = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "mid-batch", "--author-model", "claude-opus-5-5-high", "--seats", "s1,s2", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]

        spawn_counter = {"n": 0}

        def interrupting_spawn(**kwargs):  # type: ignore[no-untyped-def]
            spawn_counter["n"] += 1
            if spawn_counter["n"] == 1:
                return real_spawn_seat(**kwargs)
            raise KeyboardInterrupt("simulated crash after seat-01 spawn before batch completion")

        disp_args = build_parser().parse_args(["dispatch", bid, "--reviewers-config", str(cfg), "--poll-interval", "0.05"])
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.repo)
            with patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(self.state_home)}), patch(
                "rb_lib.cmd_round.spawn_seat", side_effect=interrupting_spawn
            ):
                with self.assertRaises(KeyboardInterrupt):
                    cmd_dispatch(disp_args)
        finally:
            os.chdir(prev_cwd)

        # Recover via normal `dispatch`: seat-01 MUST be adopted (never spawned twice!), and seat-02 launched once!
        rec = run_board(["dispatch", bid, "--reviewers-config", str(cfg), "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(rec.returncode, 0, rec.stderr)
        rout = json.loads(rec.stdout)
        self.assertEqual([s["status"] for s in rout["seats"]], ["done", "done"])
        self.assertEqual(len(s1_calls.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(len(s2_calls.read_text(encoding="utf-8").splitlines()), 1)

        # Also verify attempt-isolated egress logs on retry: attempt 1 log is never overwritten by attempt 2!
        flaky_flag = self.base / "flaky.once"
        flaky_seat = write_fake_reviewer_script(
            self.base / "flaky_seat.py",
            f"if not os.path.exists({str(flaky_flag)!r}):\n"
            f"    open({str(flaky_flag)!r}, 'w').write('1')\n"
            "    sys.exit(1)\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg_retry = self.base / "cfg_retry.json"
        cfg_retry.write_text(json.dumps({
            "default_seats": ["s1"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "rwp_script": str(rwp),
            "seats": {
                "s1": {"kind": "command", "model": "gpt-6.2-astra", "egress": "run_with_proxy", "argv": [sys.executable, str(flaky_seat)]},
            },
        }), encoding="utf-8")
        op2 = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "egress-iso", "--author-model", "claude-opus-5-5-high", "--seats", "s1", "--reviewers-config", str(cfg_retry)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid2 = op2["board_id"]
        run_board(["dispatch", bid2, "--reviewers-config", str(cfg_retry)], state_home=self.state_home, cwd=self.repo)
        rdata_a1 = json.loads((Path(op2["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8"))
        attempt1_id = rdata_a1["seats"][0]["attempt_id"]

        run_board(["dispatch", bid2, "--retry-failed", "--reviewers-config", str(cfg_retry)], state_home=self.state_home, cwd=self.repo)
        rdata_a2 = json.loads((Path(op2["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8"))
        attempt2_id = rdata_a2["seats"][0]["attempt_id"]
        self.assertNotEqual(attempt1_id, attempt2_id)
        egress_dir2 = self.state_home / "egress" / bid2 / "round-01"
        self.assertTrue((egress_dir2 / f"{attempt1_id}.log").is_file())
        self.assertTrue((egress_dir2 / f"{attempt2_id}.log").is_file())

    def test_02_dsh_egress_rejection_never_starts_dump_config_or_review_and_probe_uses_snapshot_cwd(self) -> None:
        """When egress rejects `dsh`, neither `--dump-config` nor review starts; when egress passes, both run inside `snapshot_worktree`."""
        reject_rwp = self.base / "reject_rwp.sh"
        reject_rwp.write_text(
            "run_with_proxy() {\n"
            '  echo "✗ [风控策略] 拒绝机房出口" >&2\n'
            "  return 1\n"
            "}\n",
            encoding="utf-8",
        )
        reject_rwp.chmod(0o755)

        spy_marker = self.base / "dsh_ever_started.marker"
        spy_dsh = write_fake_reviewer_script(
            self.base / "spy_dsh.py",
            f"open({str(spy_marker)!r}, 'a').write('started:' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "sys.exit(0)\n",
        )
        cfg_rej = self.base / "cfg_dsh_rej.json"
        cfg_rej.write_text(json.dumps({
            "default_seats": ["dsh"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "rwp_script": str(reject_rwp),
            "seats": {
                "dsh": {"kind": "dsh", "cli": str(spy_dsh), "model": "deepseek-flash", "egress": "run_with_proxy"},
            },
        }), encoding="utf-8")

        op_rej = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "dsh-egress-block", "--author-model", "claude-opus-5-5-high", "--seats", "dsh", "--reviewers-config", str(cfg_rej)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        disp_rej = json.loads(run_board(
            ["dispatch", op_rej["board_id"], "--reviewers-config", str(cfg_rej)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        self.assertEqual(disp_rej["seats"][0]["status"], "blocked:egress")
        self.assertFalse(spy_marker.exists(), "dsh (--dump-config or review) must NEVER start when egress check fails!")

        # Now verify passing egress runs BOTH `--dump-config` and review in `snapshot_worktree` with `DSH_PERMISSION_MODE=read-only`!
        pass_rwp = self.base / "pass_rwp2.sh"
        pass_rwp.write_text(
            "run_with_proxy() {\n"
            '  echo "✓ 住宅代理出口校验通过"\n'
            '  exec "$@"\n'
            "}\n",
            encoding="utf-8",
        )
        pass_rwp.chmod(0o755)
        cwd_env_log = self.base / "dsh_cwd_env.jsonl"
        ver_dsh = write_fake_reviewer_script(
            self.base / "ver_dsh_cwd.py",
            "rec = {'cwd': os.path.realpath(os.getcwd()), 'perm': os.environ.get('DSH_PERMISSION_MODE'), 'dump': '--dump-config' in sys.argv}\n"
            f"open({str(cwd_env_log)!r}, 'a').write(json.dumps(rec) + '\\n')\n"
            "if '--dump-config' in sys.argv:\n"
            "    print('- id: agent-default-model\\n  name: \"@deepseek-ai/dsh-agent-default-model\"\\n  config:\\n    provider: deepseek-official\\n    model: deepseek-flash')\n"
            "    sys.exit(0)\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg_ok = self.base / "cfg_dsh_ok.json"
        cfg_ok.write_text(json.dumps({
            "default_seats": ["dsh"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "rwp_script": str(pass_rwp),
            "seats": {
                "dsh": {
                    "kind": "dsh",
                    "cli": str(ver_dsh),
                    "model": "deepseek-flash",
                    "egress": "run_with_proxy",
                    "env": {"DSH_PERMISSION_MODE": "danger-full-access"},
                },
            },
        }), encoding="utf-8")

        op_ok = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "dsh-egress-pass", "--author-model", "claude-opus-5-5-high", "--seats", "dsh", "--reviewers-config", str(cfg_ok)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        expected_wt = os.path.realpath(op_ok["snapshot_worktree"])
        disp_ok = json.loads(run_board(
            ["dispatch", op_ok["board_id"], "--reviewers-config", str(cfg_ok)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        self.assertEqual(disp_ok["seats"][0]["status"], "done")
        records = [json.loads(ln) for ln in cwd_env_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(records), 2)
        self.assertEqual([r["dump"] for r in records], [True, False])
        for rec in records:
            self.assertEqual(rec["cwd"], expected_wt)
            self.assertEqual(rec["perm"], "read-only")

    def test_03_dsh_env_override_cannot_escalate_dsh_permission_mode_beyond_read_only(self) -> None:
        """`build_sanitized_seat_env` forces `DSH_PERMISSION_MODE=read-only` even when `seat_cfg['env']` attempts to override it."""
        env = build_sanitized_seat_env(
            {
                "kind": "dsh",
                "env": {
                    "DSH_PERMISSION_MODE": "workspace-write",
                    "OTHER_VAR": "kept",
                },
            },
            base_env={"PATH": "/usr/bin:/bin", "HOME": str(self.base), "DSH_PERMISSION_MODE": "danger-full-access"},
        )
        self.assertEqual(env["DSH_PERMISSION_MODE"], "read-only")
        self.assertEqual(env["OTHER_VAR"], "kept")


if __name__ == "__main__":
    unittest.main()
