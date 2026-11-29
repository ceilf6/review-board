"""Regression tests covering all 12 CR findings from Round 1 (codex R1-R8 + Repo Guard #1-#6)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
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
from rb_lib.snapshots import canonical_snapshot_worktree, cleanup_snapshot_worktree  # noqa: E402


class Round2RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_reg_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_r1_unowned_snapshot_path_never_chmodded_or_deleted_and_git_failure_preserves(self) -> None:
        """R1: round.json 若被篡改指向外部普通目录，close/cleanup 绝不修改其权限或删除文件；git 查询失败时保留现场。"""
        victim_dir = self.base / "innocent_dir"
        victim_dir.mkdir(parents=True, exist_ok=True)
        sentinel = victim_dir / "keep_me.txt"
        sentinel.write_text("DO_NOT_TOUCH\n", encoding="utf-8")
        os.chmod(sentinel, 0o400)
        os.chmod(victim_dir, 0o500)

        try:
            canonical = canonical_snapshot_worktree(self.state_home, "deadbeef", 1)
            res = cleanup_snapshot_worktree(
                self.repo,
                victim_dir,
                canonical,
                trusted_worktrees_root=self.state_home / "worktrees",
            )
            self.assertFalse(res["cleaned"])
            self.assertEqual(res["status"], "refused_unowned_path")
            self.assertTrue(sentinel.is_file())
            self.assertEqual(stat.S_IMODE(os.lstat(victim_dir).st_mode), 0o500)
            self.assertEqual(stat.S_IMODE(os.lstat(sentinel).st_mode), 0o400)

            # Also test git query failure (non-git repo_root) preserves canonical directory
            canonical.mkdir(parents=True, exist_ok=True)
            (canonical / "marker").write_text("x", encoding="utf-8")
            bad_git_root = self.base / "not_a_git_repo"
            bad_git_root.mkdir(parents=True, exist_ok=True)
            res_git_fail = cleanup_snapshot_worktree(
                bad_git_root,
                canonical,
                canonical,
                trusted_worktrees_root=self.state_home / "worktrees",
            )
            self.assertFalse(res_git_fail["cleaned"])
            self.assertEqual(res_git_fail["status"], "preserved_git_query_failed")
            self.assertTrue((canonical / "marker").is_file())
        finally:
            os.chmod(victim_dir, 0o700)
            os.chmod(sentinel, 0o600)

    def test_r2_untracked_symlinks_and_broken_symlinks_never_dereferenced(self) -> None:
        """R2: 未跟踪外部符号链接与断链既不会把目标敏感文本带入 target.diff，也不会使 open 崩溃。"""
        outside_secret = self.base / "outside_secret.txt"
        outside_secret.write_text("EXTERNAL_TARGET_CONTENT_NEVER_INLINE\n", encoding="utf-8")
        os.symlink(outside_secret, self.repo / "src/ext_link.txt")
        os.symlink(self.base / "nonexistent_target.txt", self.repo / "src/broken_link.txt")

        r_open = run_board(
            ["open", "--code", "--snapshot", "worktree", "--base", "HEAD", "--author-model", "claude-opus-5-5-high"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_open.returncode, 0, r_open.stderr)
        info = json.loads(r_open.stdout)
        bdir = Path(info["board_dir"])
        target_diff = (bdir / "round-01/input/target.diff").read_text(encoding="utf-8")
        req_md = Path(info["request_md"]).read_text(encoding="utf-8")
        self.assertNotIn("EXTERNAL_TARGET_CONTENT_NEVER_INLINE", target_diff)
        self.assertNotIn("EXTERNAL_TARGET_CONTENT_NEVER_INLINE", req_md)
        self.assertIn("untracked symlink skipped", target_diff)

    def test_r3_and_rg1_rg2_privacy_scans_beyond_inline_limit_and_recovers_on_reopen(self) -> None:
        """R3 + Repo Guard #1 & #2: 超出 max-inline-bytes 尾部的敏感串仍被拦截，且修复后同一讨论区可原地重开无死锁、无残留 worktree。"""
        big_plan = self.repo / "site/sessions/plans/big-plan.md"
        padding = "Safe architectural paragraph line.\n" * 120  # > 3000 bytes
        leaky_tail = "DEPLOY_" + "HOST=" + "198.18" + ".0.77\n"
        big_plan.write_text("# Big Plan\n\n" + padding + leaky_tail, encoding="utf-8")

        r_blocked = run_board(
            [
                "open",
                str(big_plan),
                "--id", "recover-test",
                "--max-inline-bytes", "1024",
                "--author-model", "claude-opus-5-5-high",
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_blocked.returncode, 2)
        self.assertIn("deploy_host", r_blocked.stderr)
        # Snapshot worktrees directory must have zero leaked round-01 directory!
        wt_root = self.state_home / "worktrees"
        if wt_root.exists():
            leaked = list(wt_root.rglob("round-01"))
            self.assertEqual(leaked, [])

        # Author removes sensitive tail and re-runs `open` on the SAME board -> succeeds on round 1!
        big_plan.write_text("# Big Plan\n\n" + padding + "All clean now.\n", encoding="utf-8")
        r_ok = run_board(
            [
                "open",
                str(big_plan),
                "--id", "recover-test",
                "--max-inline-bytes", "1024",
                "--author-model", "claude-opus-5-5-high",
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual(json.loads(r_ok.stdout)["round"], 1)

    def test_r4_early_collect_before_second_seat_blocker_cannot_bypass_close(self) -> None:
        """R4: 第一席通过后提前执行 collect，第二席随后提交 blocker 并封轮，check/close 必须拦住该未裁决 blocker。"""
        passer = write_fake_reviewer_script(
            self.base / "pass_r4.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_r4.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        o = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--expect", "1", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = o["board_id"]
        snap_id = o["snapshot_id"]

        # Interactive Seat B joins BEFORE dispatch seals
        jb = json.loads(run_board(["join", bid, "--as", "late-blocker", "--model", "gemini-4-carbon-high"], state_home=self.state_home, cwd=self.repo).stdout)

        # Premature collect & check while round is still unsealed -> check MUST return incomplete (rc=2)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)
        chk_early = run_board(["check", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(chk_early.returncode, 2)
        self.assertFalse(json.loads(chk_early.stdout)["converged"])

        # Seat B submits a blocker, then dispatch runs and seals the round
        b_blocker = (
            f"## 结论: 请求修改\n## 快照: {snap_id}\n\n"
            "### [R1] 致命竞态\n- 严重度: blocker\n- 依据: src/app.py:1\n- 影响: 数据丢失\n- 建议: 加锁\n"
        )
        self.assertEqual(run_board(["submit", "--ticket", jb["ticket"]], state_home=self.state_home, input_text=b_blocker).returncode, 0)
        self.assertEqual(run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo).returncode, 0)

        # Even WITHOUT re-running `collect`, `close` MUST refresh inbox and block on the un-verdicted blocker!
        cls_blocked = run_board(["close", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(cls_blocked.returncode, 1)
        self.assertIn("r01-seat02-R1", cls_blocked.stderr)

    def test_r5_linked_worktree_code_pr_compares_against_linked_worktree_head(self) -> None:
        """R5: 在 linked worktree 上开发的分支（主工作树仍停在 main）通过独立评审后，cr-summary.md 正确比对源工作树 HEAD 并给出『独立 CR 通过』。"""
        linked_wt = self.base / "linked_pr_wt"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-b", "feat/wt-pr", str(linked_wt), "main"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (linked_wt / "src/app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 10\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(linked_wt), "commit", "-am", "wt pr commit"], check=True, stdout=subprocess.PIPE)

        passer = write_fake_reviewer_script(
            self.base / "pass_r5.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_r5.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        o = json.loads(run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=linked_wt,
        ).stdout)
        bid = o["board_id"]
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=linked_wt)
        cls = json.loads(run_board(["close", bid], state_home=self.state_home, cwd=linked_wt).stdout)
        cr_txt = Path(cls["cr_summary_md"]).read_text(encoding="utf-8")
        self.assertIn("总体结论: 独立 CR 通过", cr_txt)

        # Now advance ONLY the linked_wt branch -> re-running close refreshes cr-summary and flags stale!
        (linked_wt / "src/app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 11\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(linked_wt), "commit", "-am", "wt post-review commit"], check=True, stdout=subprocess.PIPE)
        cls2 = json.loads(run_board(["close", bid], state_home=self.state_home, cwd=linked_wt).stdout)
        cr_txt2 = Path(cls2["cr_summary_md"]).read_text(encoding="utf-8")
        self.assertIn("新提交尚待复审", cr_txt2)
        self.assertNotIn("总体结论: 独立 CR 通过", cr_txt2)

    def test_r6_and_r7_dispatch_model_resync_and_require_clean_two_no_double_count(self) -> None:
        """R6 & R7: dispatch 换用同厂商模型时重算 peer 拒绝独立票；require_clean=2 时同一轮重复 check/close 仍为 1/2，第 2 轮才达 2/2。"""
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/r67"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (self.repo / "src/app.py").write_text("X = 67\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "r67"], check=True, stdout=subprocess.PIPE)

        passer = write_fake_reviewer_script(
            self.base / "pass_r6.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg_open = self.base / "cfg_open.json"
        cfg_open.write_text(json.dumps({
            "default_seats": ["s1"],
            "fallback_seats": [],
            "seats": {"s1": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")
        cfg_same_vendor = self.base / "cfg_same.json"
        cfg_same_vendor.write_text(json.dumps({
            "default_seats": ["s1"],
            "fallback_seats": [],
            "seats": {"s1": {"kind": "command", "model": "claude-sonnet-4-6", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        o = json.loads(run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_open)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = o["board_id"]
        # Override config at dispatch time to same-vendor Claude model -> must become `peer` and fail independent quorum!
        run_board(["dispatch", bid, "--poll-interval", "0.05", "--reviewers-config", str(cfg_same_vendor)], state_home=self.state_home, cwd=self.repo)
        chk_r6 = json.loads(run_board(["check", bid], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertFalse(chk_r6["quorum_met"])
        self.assertFalse(chk_r6["converged"])

        # R7: require_clean=2 across two distinct rounds
        o_clean = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "streak2", "--require-clean", "2", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_open)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid_s = o_clean["board_id"]
        run_board(["dispatch", bid_s, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["close", bid_s], state_home=self.state_home, cwd=self.repo)
        # Repeat check & close on Round 1 -> MUST remain 1/2 (not converged)!
        chk_again = json.loads(run_board(["check", bid_s], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual(chk_again["effective_clean_streak"], 1)
        self.assertFalse(chk_again["converged"])
        cls_again = json.loads(run_board(["close", bid_s], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertFalse(cls_again["converged"])

        # Open & run Round 2 -> reaches 2/2 and converges!
        run_board(["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "streak2", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_open)], state_home=self.state_home, cwd=self.repo)
        run_board(["dispatch", bid_s, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        cls_r2 = json.loads(run_board(["close", bid_s], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertTrue(cls_r2["converged"])

    def test_r8_and_rg3_rg4_orphan_diff_aborts_and_just_in_time_seat_not_marked_timeout(self) -> None:
        """R8 + Repo Guard #3 & #4: 无共同祖先的三点 diff 报错中止；合法空 diff 可正常开轮；deadline 前刚以 rc=0 退出的席位保留 done 而非 timeout。"""
        # Create an orphan branch with no common ancestor to main
        subprocess.run(["git", "-C", str(self.repo), "checkout", "--orphan", "orphan-br"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (self.repo / "src/app.py").write_text("ORPHAN = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "orphan root"], check=True, stdout=subprocess.PIPE)

        r_orphan = run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--author-model", "claude-opus-5-5-high"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_orphan.returncode, 2)

        # Legitimate empty diff (HEAD...HEAD on main) succeeds cleanly
        subprocess.run(["git", "-C", str(self.repo), "checkout", "main"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        r_empty_ok = run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "empty-ok", "--author-model", "claude-opus-5-5-high"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_empty_ok.returncode, 0, r_empty_ok.stderr)

        # Repo Guard #3 & #4: Seat 1 exits rc=0 at 0.35s while Seat 2 hangs past 1s deadline -> Seat 1 stays `done`, Seat 2 is `timeout`!
        jit_seat = write_fake_reviewer_script(
            self.base / "jit.py",
            "req = sys.stdin.read(); snap = re.search(r'snapshot_id:\\s*(\\S+)', req).group(1); time.sleep(0.75); print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        hang_seat = write_fake_reviewer_script(self.base / "hang.py", "time.sleep(10)")
        cfg_jit = self.base / "cfg_jit.json"
        cfg_jit.write_text(json.dumps({
            "default_seats": ["jit", "hang"],
            "fallback_seats": [],
            "seats": {
                "jit": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(jit_seat)]},
                "hang": {"kind": "command", "model": "gemini-4-carbon-high", "egress": "none", "argv": [sys.executable, str(hang_seat)]},
            },
        }), encoding="utf-8")

        o_jit = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "jit-board", "--timeout", "1", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_jit)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        time.sleep(0.2)
        disp_jit = json.loads(run_board(
            ["dispatch", o_jit["board_id"], "--timeout", "1", "--poll-interval", "0.6"],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        by_name = {s["display_name"]: s for s in disp_jit["seats"]}
        self.assertEqual(by_name["jit"]["status"], "done")
        self.assertEqual(by_name["jit"]["parse_state"], "valid-pass")
        self.assertEqual(by_name["hang"]["status"], "timeout")


if __name__ == "__main__":
    unittest.main()
