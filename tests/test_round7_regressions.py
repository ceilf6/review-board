"""Regression tests covering Round 7 Repo Guard findings (missing exit.rc rejection, immutable launch_spec on adoption, and dsh model pinning + verification)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from rb_lib.runners import is_seat_stage_locked, spawn_seat  # noqa: E402

try:
    from tests.test_board_core import BOARD_PY, init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import BOARD_PY, init_temp_git_repo, run_board, write_fake_reviewer_script


class Round7RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_reg7_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_killed_seat_without_exit_rc_never_counted_as_valid_pass(self) -> None:
        """A seat that wrote a valid pass report and was SIGKILLed before `exit.rc` is marked `failed`, never `valid-pass`."""
        flushed_marker = self.base / "wrote_report.ready"
        victim = write_fake_reviewer_script(
            self.base / "victim_seat.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "sys.stdout.write(f'## 结论: 通过\\n## 快照: {snap}\\n')\n"
            "sys.stdout.flush()\n"
            f"open({str(flushed_marker)!r}, 'w').write('ready')\n"
            "time.sleep(30)\n",
        )
        seat_cfg = {
            "kind": "command",
            "model": "gpt-6.2-astra",
            "egress": "none",
            "argv": [sys.executable, str(victim)],
        }
        cfg = self.base / "cfg_kill_norc.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": seat_cfg},
        }), encoding="utf-8")

        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/kill-norc"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (self.repo / "src/app.py").write_text("VAL = 101\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "feat"], check=True, stdout=subprocess.DEVNULL)

        op = json.loads(run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "kill-norc", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        rdir = bdir / "round-01"
        rfile = rdir / "round.json"
        rdata = json.loads(rfile.read_text(encoding="utf-8"))

        srec = rdata["seats"][0]
        srec["status"] = "running"
        handle = spawn_seat(
            seat_meta=srec,
            seat_cfg=seat_cfg,
            skill_root=BOARD_PY.parents[1],
            state_root=self.state_home,
            board_id=bid,
            round_num=1,
            round_dir=rdir,
            snapshot_wt=Path(op["snapshot_worktree"]),
        )
        rfile.write_text(json.dumps(rdata, ensure_ascii=False, indent=2), encoding="utf-8")

        deadline = time.monotonic() + 3.0
        while not flushed_marker.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(flushed_marker.exists())
        self.assertTrue(handle.fd3_part.is_file() and handle.fd3_part.stat().st_size > 0)

        # SIGKILL the entire seat process group so outer supervisor bash never writes exit.rc!
        os.killpg(handle.pid, signal.SIGKILL)
        assert handle.proc is not None
        handle.proc.wait(timeout=3.0)
        reap_dl = time.monotonic() + 2.0
        while is_seat_stage_locked(handle.stage_dir) and time.monotonic() < reap_dl:
            time.sleep(0.05)
        self.assertFalse(handle.exit_rc_file.exists())

        # Restart dispatch: must NOT treat residual output as rc=0 pass!
        disp = run_board(["dispatch", bid, "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(disp.returncode, 0, disp.stderr)
        dout = json.loads(disp.stdout)
        self.assertEqual(dout["seats"][0]["status"], "failed")
        self.assertEqual(dout["seats"][0]["parse_state"], "incomplete")
        self.assertEqual(dout["seats"][0]["exit_code"], -9)
        self.assertFalse((rdir / "reviews/seat-01.md").exists())

        chk = run_board(["check", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(chk.returncode, 2)
        self.assertEqual(json.loads(chk.stdout)["status"], "incomplete")

    def test_02_crash_adoption_uses_persisted_launch_spec_not_modified_config(self) -> None:
        """If `reviewers.json` changes `egress` to `none` or changes `format`/`model` before crash adoption, adoption still enforces the original `launch.json` contract."""
        # Fake rwp that omits the required residential pass banner while letting inner command finish cleanly (rc=0)
        unverified_rwp = self.base / "unverified_rwp.sh"
        unverified_rwp.write_text(
            "run_with_proxy() {\n"
            '  echo "proxy bypassed without residential banner"\n'
            '  exec "$@"\n'
            "}\n",
            encoding="utf-8",
        )
        unverified_rwp.chmod(0o755)

        slow_passer = write_fake_reviewer_script(
            self.base / "slow_pass_adopt.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "time.sleep(0.9)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        orig_cfg = self.base / "cfg_orig.json"
        orig_cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "rwp_script": str(unverified_rwp),
            "seats": {
                "codex": {
                    "kind": "command",
                    "model": "gpt-6.2-astra",
                    "egress": "run_with_proxy",
                    "argv": [sys.executable, str(slow_passer)],
                }
            },
        }), encoding="utf-8")

        op = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "launch-spec", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(orig_cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]

        env = os.environ.copy()
        env["REVIEW_BOARD_HOME"] = str(self.state_home)
        p_disp = subprocess.Popen(
            [sys.executable, str(BOARD_PY), "dispatch", bid, "--reviewers-config", str(orig_cfg), "--poll-interval", "0.05"],
            cwd=str(self.repo),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        time.sleep(0.25)
        p_disp.send_signal(signal.SIGKILL)
        p_disp.communicate(timeout=5)

        # Now rewrite config to `egress: none` before running recovery dispatch!
        tampered_cfg = self.base / "cfg_tampered.json"
        tampered_cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {
                "codex": {
                    "kind": "command",
                    "model": "claude-opus-5-5-high",
                    "egress": "none",
                    "argv": [sys.executable, str(slow_passer)],
                }
            },
        }), encoding="utf-8")

        rec_disp = run_board(
            ["dispatch", bid, "--reviewers-config", str(tampered_cfg), "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(rec_disp.returncode, 0, rec_disp.stderr)
        dout = json.loads(rec_disp.stdout)
        # Must STILL enforce original `egress=run_with_proxy` -> `blocked:egress`!
        self.assertEqual(dout["seats"][0]["status"], "blocked:egress")
        self.assertEqual(dout["seats"][0]["parse_state"], "incomplete")

    def test_03_dsh_pins_and_verifies_model_or_downgrades_to_peer_in_code_quorum(self) -> None:
        """Unverified `dsh` is downgraded to `peer` and cannot pass code independent CR quorum; verified `dsh` (`--patch` + `--dump-config`) passes."""
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/dsh-quorum"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        (self.repo / "src/app.py").write_text("DSH_VAL = 42\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "dsh quorum"], check=True, stdout=subprocess.DEVNULL)

        # Case A: Unverified dsh (does not confirm agent-default-model on --dump-config) -> valid-pass, but independence=peer -> NO code quorum!
        unverified_dsh = write_fake_reviewer_script(
            self.base / "unverified_dsh.py",
            "if '--dump-config' in sys.argv:\n"
            "    print('# dump without agent-default-model')\n"
            "    sys.exit(0)\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg_unv = self.base / "cfg_dsh_unv.json"
        cfg_unv.write_text(json.dumps({
            "default_seats": ["dsh"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {
                "dsh": {"kind": "dsh", "cli": str(unverified_dsh), "model": "deepseek-flash", "egress": "none"},
            },
        }), encoding="utf-8")

        o_unv = json.loads(run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "dsh-unverified", "--author-model", "claude-opus-5-5-high", "--seats", "dsh", "--reviewers-config", str(cfg_unv)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        run_board(["dispatch", o_unv["board_id"], "--reviewers-config", str(cfg_unv)], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", o_unv["board_id"]], state_home=self.state_home, cwd=self.repo)
        chk_unv = run_board(["check", o_unv["board_id"]], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(chk_unv.returncode, 1)
        chk_unv_json = json.loads(chk_unv.stdout)
        self.assertEqual(chk_unv_json["status"], "missing_independent_quorum")
        self.assertFalse(chk_unv_json["converged"])

        cl_unv = json.loads(run_board(["close", o_unv["board_id"]], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertFalse(cl_unv["converged"])
        cr_unv = Path(cl_unv["cr_summary_md"]).read_text(encoding="utf-8")
        self.assertNotIn("独立 CR 通过", cr_unv)

        # Case B: Verified dsh (honors `--patch` in `--dump-config` AND requires `--patch` at execution time) -> independent quorum met!
        argv_log = self.base / "verified_dsh_argv.json"
        verified_dsh = write_fake_reviewer_script(
            self.base / "verified_dsh.py",
            "if '--patch' not in sys.argv:\n"
            "    sys.exit(2)\n"
            "p_idx = sys.argv.index('--patch')\n"
            "patch_txt = open(sys.argv[p_idx + 1], encoding='utf-8').read()\n"
            "m = re.search(r'model:\\s*(\\S+)', patch_txt)\n"
            "pinned = m.group(1) if m else 'unknown'\n"
            "if '--dump-config' in sys.argv:\n"
            "    print('- id: agent-default-model\\n  name: \"@deepseek-ai/dsh-agent-default-model\"\\n  config:\\n    provider: deepseek-official\\n    model: ' + pinned)\n"
            "    sys.exit(0)\n"
            f"open({str(argv_log)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'pinned': pinned}}))\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg_ver = self.base / "cfg_dsh_ver.json"
        cfg_ver.write_text(json.dumps({
            "default_seats": ["dsh"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {
                "dsh": {"kind": "dsh", "cli": str(verified_dsh), "model": "deepseek-reasoner", "egress": "none"},
            },
        }), encoding="utf-8")

        o_ver = json.loads(run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "dsh-verified", "--author-model", "claude-opus-5-5-high", "--seats", "dsh", "--reviewers-config", str(cfg_ver)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        run_board(["dispatch", o_ver["board_id"], "--reviewers-config", str(cfg_ver)], state_home=self.state_home, cwd=self.repo)
        recorded = json.loads(argv_log.read_text(encoding="utf-8"))
        self.assertEqual(recorded["pinned"], "deepseek-reasoner")
        self.assertIn("--patch", recorded["argv"])

        run_board(["collect", o_ver["board_id"]], state_home=self.state_home, cwd=self.repo)
        chk_ver = run_board(["check", o_ver["board_id"]], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(chk_ver.returncode, 0, chk_ver.stderr)
        self.assertTrue(json.loads(chk_ver.stdout)["converged"])

        cl_ver = json.loads(run_board(["close", o_ver["board_id"]], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertTrue(cl_ver["converged"])
        cr_ver = Path(cl_ver["cr_summary_md"]).read_text(encoding="utf-8")
        self.assertIn("独立 CR 通过", cr_ver)


if __name__ == "__main__":
    unittest.main()
