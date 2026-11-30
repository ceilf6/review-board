"""Regression tests covering Round 3 Repo Guard & cross-vendor CR findings."""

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

try:
    from tests.test_board_core import BOARD_PY, init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import BOARD_PY, init_temp_git_repo, run_board, write_fake_reviewer_script

sys.path.insert(0, str(BOARD_PY.parent))
from rb_lib.privacy import scan_text  # noqa: E402
from rb_lib.runners import EgressScriptMissingError, load_reviewers_config, resolve_rwp_script  # noqa: E402


class Round4RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_reg4_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_open_snapshot_failure_rollback_on_round1_round2_and_worktree_bad_base(self) -> None:
        """SnapshotError on Round 1 or Round 2 cleans up half-built dirs so immediate retry on same alias succeeds; worktree rejects bad base."""
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/snap-rollback"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (self.repo / "src/app.py").write_text("X = 101\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "feat"], check=True, stdout=subprocess.PIPE)

        passer = write_fake_reviewer_script(
            self.base / "pass.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        # 1. Round 1 with nonexistent base -> fails and leaves no orphan board dir or registry entry
        r_fail1 = run_board(
            ["open", "--code", "--base", "nonexistent-branch", "--head", "HEAD", "--id", "retry-me", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_fail1.returncode, 2)
        self.assertFalse((self.repo / "sessions/reviews/retry-me").exists())

        # Immediate retry with valid base `main` on SAME alias -> succeeds on round 1!
        r_ok1 = run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "retry-me", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_ok1.returncode, 0, r_ok1.stderr)
        o1 = json.loads(r_ok1.stdout)
        self.assertEqual(o1["round"], 1)
        bid = o1["board_id"]
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)

        # 2. Round 2 with nonexistent base -> fails and cleans up round-02 so retry opens round 2 cleanly!
        r_fail2 = run_board(
            ["open", "--code", "--base", "still-nonexistent", "--head", "HEAD", "--id", "retry-me", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_fail2.returncode, 2)
        self.assertFalse((self.repo / "sessions/reviews/retry-me/round-02").exists())

        r_ok2 = run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "retry-me", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_ok2.returncode, 0, r_ok2.stderr)
        self.assertEqual(json.loads(r_ok2.stdout)["round"], 2)

        # 3. `--snapshot worktree` with unresolvable `--base` MUST fail closed instead of silently falling back to HEAD
        r_wt_bad = run_board(
            ["open", "--code", "--snapshot", "worktree", "--base", "bad-origin-main", "--id", "wt-bad", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_wt_bad.returncode, 2)

    def test_02_board_kind_and_target_mismatch_rejected_and_chinese_plans_distinct(self) -> None:
        """Chinese-named plan docs derive distinct default aliases; reopening a board with mismatched kind or explicit plan target fails."""
        plan_cn_a = self.repo / "site/sessions/plans/主题切换方案.md"
        plan_cn_b = self.repo / "site/sessions/plans/权限治理方案.md"
        plan_cn_a.write_text("# 主题切换\n", encoding="utf-8")
        plan_cn_b.write_text("# 权限治理\n", encoding="utf-8")

        oa = json.loads(run_board(["open", str(plan_cn_a), "--author-model", "claude-opus-5-5-high"], state_home=self.state_home, cwd=self.repo).stdout)
        ob = json.loads(run_board(["open", str(plan_cn_b), "--author-model", "claude-opus-5-5-high"], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertNotEqual(oa["board_id"], ob["board_id"])
        self.assertNotEqual(oa["alias"], ob["alias"])
        self.assertEqual(oa["round"], 1)
        self.assertEqual(ob["round"], 1)

        # Mismatched kind (`--code` on a `plan` alias) -> rejected
        r_kind_mismatch = run_board(
            ["open", "--code", "--base", "HEAD", "--head", "HEAD", "--id", oa["alias"], "--allow-dirty", "--author-model", "claude-opus-5-5-high"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_kind_mismatch.returncode, 2)

        # Mismatched plan target with explicit `--id` -> rejected
        r_target_mismatch = run_board(
            ["open", str(plan_cn_b), "--id", oa["alias"], "--author-model", "claude-opus-5-5-high"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_target_mismatch.returncode, 2)

    def test_03_close_persists_before_marker_and_heals_interrupted_closed(self) -> None:
        """Interrupted state where `.closed` exists before `round.json` persisted `sealed`/`settled_result` is healed on retry."""
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/heal-close"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (self.repo / "src/app.py").write_text("X = 202\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "feat2"], check=True, stdout=subprocess.PIPE)

        passer = write_fake_reviewer_script(
            self.base / "pass_c.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_c.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        o = json.loads(run_board(["open", "--code", "--base", "main", "--head", "HEAD", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        bid = o["board_id"]
        bdir = Path(o["board_dir"])
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)

        # Simulate half-crashed close: `.closed` exists, while `round.json` has sealed=False and no settled_result
        rfile = bdir / "round-01/round.json"
        rdata = json.loads(rfile.read_text(encoding="utf-8"))
        rdata["sealed"] = False
        rdata.pop("settled_result", None)
        rfile.write_text(json.dumps(rdata, indent=2), encoding="utf-8")
        (bdir / "round-01/.closed").write_text("closed_at=interrupted\n", encoding="utf-8")

        r_heal = run_board(["close", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_heal.returncode, 0, r_heal.stderr)
        healed = json.loads(rfile.read_text(encoding="utf-8"))
        self.assertTrue(healed["sealed"])
        self.assertIn("settled_result", healed)
        self.assertEqual(run_board(["check", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)
        self.assertIn("总体结论: 独立 CR 通过", (bdir / "cr-summary.md").read_text(encoding="utf-8"))

    def test_04_deep_merge_reviewers_ipv6_scan_full_rhs_redact_and_judgment_dup_guard(self) -> None:
        """Per-seat reviewers.json deep-merges; public IPv6 blocked while ::1/2001:db8::1 exempt; full RHS masked; judgment rejects 重复 D1."""
        override_f = self.base / "partial_reviewers.json"
        override_f.write_text(json.dumps({"seats": {"codex": {"rwp_script": "/custom/rwp.sh"}}}), encoding="utf-8")
        merged = load_reviewers_config(BOARD_PY.parent.parent, self.state_home, override_f)
        self.assertEqual(merged["seats"]["codex"]["kind"], "codex")
        self.assertEqual(merged["seats"]["codex"]["model"], "gpt-6.2-astra")
        self.assertEqual(merged["seats"]["codex"]["rwp_script"], "/custom/rwp.sh")

        # IPv6 public literal caught; exempt IPv6s pass
        pub_v6 = ":".join(["2001", "4860", "4860", "", "8888"])
        hits_v6 = scan_text(f"upstream = {pub_v6}\nloopback = ::1\ndoc = 2001:db8::1\nlink = fe80::1\n", "net.conf")
        self.assertEqual([h["rule"] for h in hits_v6], ["ipv6_literal"])

        # Full RHS redaction when secret contains dots/punctuation beyond 16 chars
        secret_line = "api_token" + "=" + "abcdefghijklmnop.SECRET_TAIL_JWT"
        hits_sec = scan_text(secret_line + "\n", "env")
        self.assertEqual(len(hits_sec), 1)
        self.assertNotIn("SECRET_TAIL_JWT", hits_sec[0]["excerpt"])

        # Judgment item cannot be bypassed via `重复 D1`
        judger = write_fake_reviewer_script(
            self.base / "judge.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 需人工判断\\n## 快照: {snap}')",
        )
        blocker = write_fake_reviewer_script(
            self.base / "block.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 请求修改\\n## 快照: {snap}\\n\\n### [R1] Edge\\n- 严重度: blocker\\n- 依据: a:1\\n- 影响: b\\n- 建议: c')",
        )
        cfg_r1 = self.base / "cfg_j1.json"
        cfg_r1.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(blocker)]}},
        }), encoding="utf-8")
        o1 = json.loads(run_board(["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "j-guard", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_r1)], state_home=self.state_home, cwd=self.repo).stdout)
        bid = o1["board_id"]
        bdir = Path(o1["board_dir"])
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)
        vf1 = bdir / "round-01/verdict.md"
        vf1.write_text(
            vf1.read_text(encoding="utf-8")
            .replace("- 裁决: 待填写", "- 裁决: 不触达")
            .replace("- 理由类别: 无", "- 理由类别: 无可达代码路径")
            .replace("- 说明: 待填写", "- 说明: 冻结 D1"),
            encoding="utf-8",
        )
        self.assertEqual(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)

        cfg_r2 = self.base / "cfg_j2.json"
        cfg_r2.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(judger)]}},
        }), encoding="utf-8")
        run_board(["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "j-guard", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_r2)], state_home=self.state_home, cwd=self.repo)
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)
        vf2 = bdir / "round-02/verdict.md"
        vf2.write_text(vf2.read_text(encoding="utf-8").replace("- 裁决: 待填写", "- 裁决: 重复 D1"), encoding="utf-8")
        self.assertEqual(run_board(["check", bid], state_home=self.state_home, cwd=self.repo).returncode, 1)

    def test_05_dispatch_crash_recovers_running_seat_no_duplicate_wakeup_and_submit_replace(self) -> None:
        """Killing dispatch while a seat is running preserves & recovers its report on re-dispatch; sealed re-dispatch skips duplicate wakeup; submit --replace works."""
        slow_passer = write_fake_reviewer_script(
            self.base / "slow_pass.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "time.sleep(1.2)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        wake_log = self.base / "wake_count.log"
        fake_codex = write_fake_reviewer_script(
            self.base / "fake_codex_wake.py",
            f"if sys.argv[1] == 'queue':\n    open({str(wake_log)!r}, 'a').write('wake\\n')\n",
        )
        cfg = self.base / "cfg_crash.json"
        cfg.write_text(json.dumps({
            "default_seats": ["agy"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"agy": {"kind": "command", "model": "gemini-4-carbon-high", "egress": "none", "argv": [sys.executable, str(slow_passer)]}},
        }), encoding="utf-8")

        o = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "crash-rec", "--expect", "1", "--author-cli", "codex", "--author-session", "th-1", "--author-model", "gpt-6.2-astra", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = o["board_id"]
        snap_id = o["snapshot_id"]

        # Interactive seat joins and tests `submit --replace`
        jb = json.loads(run_board(["join", bid, "--as", "b", "--model", "claude-opus-5-5-high"], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual(run_board(["submit", "--ticket", jb["ticket"]], state_home=self.state_home, input_text=f"## 结论: 请求修改\n## 快照: {snap_id}\n\n### [R1] Draft\n- 严重度: minor\n- 依据: x:1\n- 影响: y\n- 建议: z\n").returncode, 0)
        self.assertEqual(run_board(["submit", "--ticket", jb["ticket"], "--replace"], state_home=self.state_home, input_text=f"## 结论: 通过\n## 快照: {snap_id}\n").returncode, 0)

        # Start dispatch in background and kill ONLY the dispatch Python process after 0.35s while slow_passer is still sleeping
        env = os.environ.copy()
        env["REVIEW_BOARD_HOME"] = str(self.state_home)
        env["REVIEW_BOARD_CODEX_BIN"] = str(fake_codex)
        disp_proc = subprocess.Popen(
            [sys.executable, str(BOARD_PY), "dispatch", bid, "--poll-interval", "0.05"],
            cwd=str(self.repo),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        time.sleep(0.35)
        disp_proc.send_signal(signal.SIGKILL)
        disp_proc.communicate(timeout=5)

        # Re-run dispatch immediately -> adopts live/completed orphan seat, seals cleanly, and wakes once!
        r_rec = run_board(
            ["dispatch", bid, "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
            extra_env={"REVIEW_BOARD_CODEX_BIN": str(fake_codex)},
        )
        self.assertEqual(r_rec.returncode, 0, r_rec.stderr)
        rec_out = json.loads(r_rec.stdout)
        self.assertTrue(rec_out["sealed"])
        self.assertEqual(rec_out["seats"][0]["status"], "done", json.dumps(rec_out, ensure_ascii=False))
        self.assertEqual(rec_out["seats"][0]["parse_state"], "valid-pass")
        self.assertEqual(len(wake_log.read_text(encoding="utf-8").splitlines()), 1)

        # Running dispatch a second time on the ALREADY sealed round must NOT send a duplicate wakeup!
        r_again = run_board(
            ["dispatch", bid, "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
            extra_env={"REVIEW_BOARD_CODEX_BIN": str(fake_codex)},
        )
        self.assertEqual(r_again.returncode, 0)
        self.assertEqual(len(wake_log.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(run_board(["check", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)

    def test_06_pid_reuse_guard_missing_wakeup_backfill_sigkill_reap_and_egress_exc(self) -> None:
        """Recycled unrelated PID is never signaled/waited; sealed-without-wakeup backfills once; SIGTERM-ignoring seat reaped cleanly; EgressScriptMissingError typed."""
        # 1. Typed EgressScriptMissingError when no rwp_script exists
        old_rwp = os.environ.get("REVIEW_BOARD_RWP_SCRIPT")
        os.environ["REVIEW_BOARD_RWP_SCRIPT"] = str(self.base / "missing_rwp.sh")
        try:
            with self.assertRaises(EgressScriptMissingError):
                # Temporarily ensure fallback default path isn't used by patching DEFAULT_XDG_RWP_PATH
                import rb_lib.runners as rmod
                orig_xdg = rmod.DEFAULT_XDG_RWP_PATH
                rmod.DEFAULT_XDG_RWP_PATH = self.base / "also_missing.sh"
                try:
                    resolve_rwp_script({})
                finally:
                    rmod.DEFAULT_XDG_RWP_PATH = orig_xdg
        finally:
            if old_rwp is None:
                os.environ.pop("REVIEW_BOARD_RWP_SCRIPT", None)
            else:
                os.environ["REVIEW_BOARD_RWP_SCRIPT"] = old_rwp

        # 2. Forged unrelated live process PID in round.json -> NEVER killed or waited for!
        innocent = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            start_new_session=True,
        )
        try:
            passer = write_fake_reviewer_script(
                self.base / "pass_pid.py",
                "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
            )
            wake_log = self.base / "backfill_wake.log"
            fake_codex = write_fake_reviewer_script(
                self.base / "fake_codex_bf.py",
                f"if sys.argv[1] == 'queue':\n    open({str(wake_log)!r}, 'a').write('wake\\n')\n",
            )
            cfg = self.base / "cfg_pid.json"
            cfg.write_text(json.dumps({
                "default_seats": ["codex"],
                "default_max_retries": 0,
                "fallback_seats": [],
                "seats": {"codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
            }), encoding="utf-8")

            o = json.loads(run_board(
                ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "pid-guard", "--author-cli", "codex", "--author-session", "th-bf", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
                state_home=self.state_home,
                cwd=self.repo,
            ).stdout)
            bid = o["board_id"]
            bdir = Path(o["board_dir"])
            rfile = bdir / "round-01/round.json"
            fake_stage = self.state_home / "inflight" / bid / "round-01" / "seat-01-deadbeef"
            fake_stage.mkdir(parents=True, exist_ok=True)

            rdata = json.loads(rfile.read_text(encoding="utf-8"))
            rdata["seats"][0]["status"] = "running"
            rdata["seats"][0]["pid"] = innocent.pid
            rdata["seats"][0]["staged_dir"] = str(fake_stage)
            rfile.write_text(json.dumps(rdata, indent=2), encoding="utf-8")

            r_disp = run_board(
                ["dispatch", bid, "--timeout", "2", "--poll-interval", "0.05"],
                state_home=self.state_home,
                cwd=self.repo,
                extra_env={"REVIEW_BOARD_CODEX_BIN": str(fake_codex)},
            )
            self.assertEqual(r_disp.returncode, 0, r_disp.stderr)
            # Innocent process MUST still be alive (never received SIGTERM/SIGKILL)!
            self.assertIsNone(innocent.poll())
            # And seat-01 was cleanly relaunched and finished!
            self.assertEqual(json.loads(r_disp.stdout)["seats"][0]["status"], "done")

            # 3. Simulate crash between `sealed=True` and persisting `wakeup`: delete `wakeup` from round.json -> re-run dispatch backfills wakeup ONCE!
            wake_log.write_text("", encoding="utf-8")
            rdata2 = json.loads(rfile.read_text(encoding="utf-8"))
            self.assertTrue(rdata2["sealed"])
            rdata2.pop("wakeup", None)
            rfile.write_text(json.dumps(rdata2, indent=2), encoding="utf-8")

            run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo, extra_env={"REVIEW_BOARD_CODEX_BIN": str(fake_codex)})
            self.assertEqual(len(wake_log.read_text(encoding="utf-8").splitlines()), 1)
            run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo, extra_env={"REVIEW_BOARD_CODEX_BIN": str(fake_codex)})
            self.assertEqual(len(wake_log.read_text(encoding="utf-8").splitlines()), 1)
        finally:
            innocent.kill()
            innocent.wait(timeout=5)

        # 4. Seat ignoring SIGTERM (killed by SIGKILL at deadline) -> stderr.log published and inflight/ has zero leftover!
        stubborn = write_fake_reviewer_script(
            self.base / "stubborn.py",
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "sys.stderr.write('STUBBORN_STDERR_LINE\\n')\n"
            "sys.stderr.flush()\n"
            "time.sleep(30)",
        )
        cfg_stub = self.base / "cfg_stub.json"
        cfg_stub.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(stubborn)]}},
        }), encoding="utf-8")
        o_st = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "stubborn-b", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_stub)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid_st = o_st["board_id"]
        bdir_st = Path(o_st["board_dir"])
        run_board(["dispatch", bid_st, "--timeout", "1", "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        stderr_pub = bdir_st / "round-01/logs/seat-01.stderr.log"
        self.assertTrue(stderr_pub.is_file())
        self.assertIn("STUBBORN_STDERR_LINE", stderr_pub.read_text(encoding="utf-8"))
        inflight_st = self.state_home / "inflight" / bid_st / "round-01"
        if inflight_st.exists():
            self.assertEqual(list(inflight_st.iterdir()), [])

    def test_07_launch_stage_failure_spawns_fallback_and_done_stderr_does_not_false_fallback(self) -> None:
        """Missing primary CLI binary at launch triggers dsh(fallback) and converges; done seat with 429/capacity in stderr never triggers fallback."""
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/fb-launch"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (self.repo / "src/app.py").write_text("X = 777\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "fb"], check=True, stdout=subprocess.PIPE)

        noisy_passer = write_fake_reviewer_script(
            self.base / "noisy_pass.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "sys.stderr.write('info: line 429 capacity ok\\n')\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        fb_marker = self.base / "fb_ran.txt"
        fb_passer = write_fake_reviewer_script(
            self.base / "fb_pass.py",
            f"open({str(fb_marker)!r}, 'w').write('ran')\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )

        # 1. Done seat with `429` & `capacity` in stderr MUST NOT trigger fallback
        cfg_done = self.base / "cfg_done_noisy.json"
        cfg_done.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": ["dsh"],
            "seats": {
                "codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(noisy_passer)]},
                "dsh": {"kind": "command", "model": "deepseek-flash", "egress": "none", "argv": [sys.executable, str(fb_passer)]},
            },
        }), encoding="utf-8")
        o_done = json.loads(run_board(["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "noisy-ok", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_done)], state_home=self.state_home, cwd=self.repo).stdout)
        d_done = json.loads(run_board(["dispatch", o_done["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual(len(d_done["seats"]), 1)
        self.assertFalse(fb_marker.exists())

        # 2. Launch-stage failure (missing `agy` binary) triggers `dsh(fallback)` and converges in both plan and code modes!
        cfg_missing = self.base / "cfg_missing_cli.json"
        cfg_missing.write_text(json.dumps({
            "default_seats": ["agy"],
            "default_max_retries": 0,
            "fallback_seats": ["dsh"],
            "seats": {
                "agy": {"kind": "agy", "cli": "/nonexistent/bin/agy-missing", "model": "gemini-4-carbon-high", "egress": "none"},
                "dsh": {"kind": "command", "model": "deepseek-flash", "egress": "none", "argv": [sys.executable, str(fb_passer)]},
            },
        }), encoding="utf-8")
        for mode_args, alias in (
            (["site/sessions/plans/2026-11-28-theme-switching.md"], "launch-fb-plan"),
            (["--code", "--base", "main", "--head", "HEAD"], "launch-fb-code"),
        ):
            o_m = json.loads(run_board(["open", *mode_args, "--id", alias, "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_missing)], state_home=self.state_home, cwd=self.repo).stdout)
            d_m = json.loads(run_board(["dispatch", o_m["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo).stdout)
            self.assertEqual([s["display_name"] for s in d_m["seats"]], ["agy", "dsh(fallback)"])
            self.assertEqual(d_m["seats"][1]["status"], "done")
            self.assertEqual(run_board(["check", o_m["board_id"]], state_home=self.state_home, cwd=self.repo).returncode, 0)
            self.assertEqual(run_board(["close", o_m["board_id"]], state_home=self.state_home, cwd=self.repo).returncode, 0)


if __name__ == "__main__":
    unittest.main()
