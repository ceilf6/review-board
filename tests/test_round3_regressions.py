"""Regression tests covering Round 2 CR findings (codex R1-R8 + Repo Guard RG2-1..RG2-5)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

try:
    from tests.test_board_core import BOARD_PY, init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import BOARD_PY, init_temp_git_repo, run_board, write_fake_reviewer_script

sys.path.insert(0, str(BOARD_PY.parent))
from rb_lib.privacy import scan_text  # noqa: E402
from rb_lib.runners import trigger_author_wakeup  # noqa: E402


class Round3RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_reg3_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_rg2_1_dispatch_retry_failed_refuses_closed_round(self) -> None:
        """RG2-1: close 之后执行 `dispatch --retry-failed` 必须拒绝且保持 round.json、cr-summary.md、reviews/ 不变。"""
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/closed-guard"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (self.repo / "src/app.py").write_text("X = 99\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "feat"], check=True, stdout=subprocess.PIPE)

        passer = write_fake_reviewer_script(
            self.base / "pass.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        failer = write_fake_reviewer_script(self.base / "fail.py", "sys.exit(1)")
        cfg = self.base / "cfg.json"
        cfg.write_text(json.dumps({
            "default_seats": ["ok_s", "bad_s"],
            "fallback_seats": [],
            "seats": {
                "ok_s": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(passer)]},
                "bad_s": {"kind": "command", "model": "deepseek-flash", "egress": "none", "argv": [sys.executable, str(failer)]},
            },
        }), encoding="utf-8")

        o = json.loads(run_board(["open", "--code", "--base", "main", "--head", "HEAD", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        bid = o["board_id"]
        bdir = Path(o["board_dir"])
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        cls = json.loads(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertTrue(cls["converged"])

        round_before = (bdir / "round-01/round.json").read_text(encoding="utf-8")
        cr_before = (bdir / "cr-summary.md").read_text(encoding="utf-8")

        retry_res = run_board(["dispatch", bid, "--retry-failed"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(retry_res.returncode, 2)
        self.assertIn(".closed", retry_res.stderr)
        self.assertEqual((bdir / "round-01/round.json").read_text(encoding="utf-8"), round_before)
        self.assertEqual((bdir / "cr-summary.md").read_text(encoding="utf-8"), cr_before)

    def test_rg2_2_run_with_proxy_rc0_without_banner_is_blocked_egress(self) -> None:
        """RG2-2: run_with_proxy 包装器返回 rc=0 但未输出住宅通过横幅时，必须 fail-closed 判 blocked:egress，不计入法定票数。"""
        passer = write_fake_reviewer_script(
            self.base / "pass_silent.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        silent_rwp = self.base / "silent_rwp.sh"
        silent_rwp.write_text("run_with_proxy() {\n  exec \"$@\"\n}\n", encoding="utf-8")

        cfg = self.base / "cfg_silent.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "run_with_proxy", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        o = json.loads(run_board(["open", "docs/sessions/plans/input-validation.md", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        bid = o["board_id"]
        disp = json.loads(run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo, extra_env={"REVIEW_BOARD_RWP_SCRIPT": str(silent_rwp)}).stdout)
        self.assertEqual(disp["seats"][0]["status"], "blocked:egress")
        self.assertEqual(disp["seats"][0]["parse_state"], "incomplete")

        chk = run_board(["check", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(chk.returncode, 2)
        self.assertFalse(json.loads(chk.stdout)["quorum_met"])

    def test_rg2_5_late_ticket_reentry_and_wakeup_timeout_protection(self) -> None:
        """RG2-5: 对 late 凭据调用 `join --ticket` 返回 mode=late；codex queue 子进程挂起超时不会卡死。"""
        passer = write_fake_reviewer_script(
            self.base / "pass_fast.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_late.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        o = json.loads(run_board(["open", "docs/sessions/plans/input-validation.md", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        bid = o["board_id"]
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)

        # Join AFTER round is already sealed -> gets late ticket -> re-query via `join --ticket` succeeds!
        j_late = json.loads(run_board(["join", bid, "--as", "latecomer"], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual(j_late["mode"], "late")
        re_query = run_board(["join", "--ticket", j_late["ticket"]], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(re_query.returncode, 0, re_query.stderr)
        self.assertEqual(json.loads(re_query.stdout)["mode"], "late")

        # Wakeup timeout protection
        hung_codex = write_fake_reviewer_script(self.base / "hung_codex.py", "time.sleep(5)")
        old_bin = os.environ.get("REVIEW_BOARD_CODEX_BIN")
        os.environ["REVIEW_BOARD_CODEX_BIN"] = str(hung_codex)
        try:
            res = trigger_author_wakeup(
                {"board_id": bid, "alias": "t", "author_cli": "codex", "author_session": "s1"},
                1,
                Path(o["board_dir"]),
                timeout_sec=0.3,
            )
            self.assertFalse(res["triggered"])
            self.assertIn("timed out", res["error"])
        finally:
            if old_bin is None:
                os.environ.pop("REVIEW_BOARD_CODEX_BIN", None)
            else:
                os.environ["REVIEW_BOARD_CODEX_BIN"] = old_bin

    def test_r2_1_to_r2_7_alias_safety_missing_review_truncated_join_dup_ref_old_cr_redact_and_unignored_repo(self) -> None:
        """Covers codex Round 2 R1, R2, R3, R4, R5, R6, and R7 end-to-end."""
        # R1: Path traversal alias rejected; pre-existing non-board directory preserved
        bad_alias = run_board(["open", "docs/sessions/plans/input-validation.md", "--id", "../escape", "--author-model", "claude-opus-5-5-high"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(bad_alias.returncode, 2)

        preexisting = self.repo / "docs/sessions/reviews/user-folder/round-01/input"
        preexisting.mkdir(parents=True, exist_ok=True)
        (preexisting / "user_notes.txt").write_text("KEEP_USER_FILE\n", encoding="utf-8")
        refused = run_board(["open", "docs/sessions/plans/input-validation.md", "--id", "user-folder", "--author-model", "claude-opus-5-5-high"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(refused.returncode, 2)
        self.assertTrue((preexisting / "user_notes.txt").is_file())

        # R6: Full redaction of DEPLOY_HOST RHS value
        hits = scan_text("DEPLOY_" + "HOST=prod-box.internal\n", "test")
        self.assertEqual(len(hits), 1)
        self.assertNotIn("prod-box", hits[0]["excerpt"])
        self.assertNotIn("internal", hits[0]["excerpt"])

        # R7: Clean repo WITHOUT gitignore entry for sessions/reviews does NOT false-dirty itself on open --code!
        clean_repo = self.base / "unignored_repo"
        clean_repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main", str(clean_repo)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        subprocess.run(["git", "-C", str(clean_repo), "config", "user.name", "Bot"], check=True)
        subprocess.run(["git", "-C", str(clean_repo), "config", "user.email", "bot@example.invalid"], check=True)
        (clean_repo / "a.py").write_text("A = " + repr("x" * 2000) + "\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(clean_repo), "add", "a.py"], check=True)
        subprocess.run(["git", "-C", str(clean_repo), "commit", "-m", "init"], check=True, stdout=subprocess.PIPE)
        subprocess.run(["git", "-C", str(clean_repo), "checkout", "-b", "feat/clean"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (clean_repo / "a.py").write_text("A = " + repr("y" * 2000) + "\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(clean_repo), "commit", "-am", "change"], check=True, stdout=subprocess.PIPE)

        passer = write_fake_reviewer_script(
            self.base / "pass_r.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_r.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        # R3 + R7: Open with small max-inline-bytes (512) + --allow-truncated on unignored repo -> succeeds (only warns about gitignore + truncation), and interactive join inherits `truncated:512`!
        r_unig = run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "pr-unig", "--max-inline-bytes", "512", "--allow-truncated", "--expect", "1", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=clean_repo,
        )
        self.assertEqual(r_unig.returncode, 0, r_unig.stderr)
        o_unig = json.loads(r_unig.stdout)
        j_trunc = json.loads(run_board(["join", o_unig["board_id"], "--as", "b", "--model", "gemini-4-carbon-high"], state_home=self.state_home, cwd=clean_repo).stdout)
        self.assertEqual(j_trunc["delivered"], "truncated:512")
        run_board(["submit", "--ticket", j_trunc["ticket"]], state_home=self.state_home, input_text=f"## 结论: 通过\n## 快照: {o_unig['snapshot_id']}\n")
        run_board(["dispatch", o_unig["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=clean_repo)
        # Because both seats received `truncated:512`, quorum_met MUST be False!
        chk_trunc = json.loads(run_board(["check", o_unig["board_id"]], state_home=self.state_home, cwd=clean_repo).stdout)
        self.assertFalse(chk_trunc["quorum_met"])
        run_board(["close", o_unig["board_id"]], state_home=self.state_home, cwd=clean_repo)

        # R2 + R5 + R4: Round 2 on clean_repo with full inline bytes -> passes -> delete review file -> check fails (`R2`); restore & close Round 2 -> open Round 3 with blocker -> `重复 R99` rejected (`R4`) -> `close --round 2` does NOT overwrite root cr-summary.md (`R5`)!
        o_r2 = json.loads(run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "pr-unig", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=clean_repo,
        ).stdout)
        bid_u = o_unig["board_id"]
        bdir_u = Path(o_r2["board_dir"])
        run_board(["dispatch", bid_u, "--poll-interval", "0.05"], state_home=self.state_home, cwd=clean_repo)

        rev_f = bdir_u / "round-02/reviews/seat-01.md"
        saved_rev = rev_f.read_text(encoding="utf-8")
        rev_f.unlink()
        # R2: Missing review file on disk MUST invalidate cached valid-pass!
        self.assertEqual(run_board(["check", bid_u], state_home=self.state_home, cwd=clean_repo).returncode, 2)
        rev_f.write_text(saved_rev, encoding="utf-8")
        cls_r2 = json.loads(run_board(["close", bid_u], state_home=self.state_home, cwd=clean_repo).stdout)
        self.assertTrue(cls_r2["converged"])
        self.assertIn("总体结论: 独立 CR 通过", (bdir_u / "cr-summary.md").read_text(encoding="utf-8"))

        # Round 3 finds a blocker on the same HEAD
        blocker_s = write_fake_reviewer_script(
            self.base / "blk.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 请求修改\\n## 快照: {snap}\\n\\n### [R1] 新发现问题\\n- 严重度: blocker\\n- 依据: a.py:1\\n- 影响: 错误\\n- 建议: 修')",
        )
        cfg_blk = self.base / "cfg_blk.json"
        cfg_blk.write_text(json.dumps({
            "default_seats": ["codex"],
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(blocker_s)]}},
        }), encoding="utf-8")
        run_board(["open", "--code", "--base", "main", "--head", "HEAD", "--id", "pr-unig", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_blk)], state_home=self.state_home, cwd=clean_repo)
        run_board(["dispatch", bid_u, "--poll-interval", "0.05"], state_home=self.state_home, cwd=clean_repo)
        run_board(["collect", bid_u], state_home=self.state_home, cwd=clean_repo)

        # R4:Bogus `重复 R99` MUST be rejected!
        v3 = bdir_u / "round-03/verdict.md"
        v3.write_text(v3.read_text(encoding="utf-8").replace("- 裁决: 待填写", "- 裁决: 重复 R99"), encoding="utf-8")
        self.assertEqual(run_board(["close", bid_u], state_home=self.state_home, cwd=clean_repo).returncode, 1)

        # Proper verdict -> close Round 3 -> root cr-summary does NOT say 独立 CR 通过
        v3.write_text(v3.read_text(encoding="utf-8").replace("- 裁决: 重复 R99", "- 裁决: 采纳").replace("- 说明: 待填写", "- 说明: 待下一提交修"), encoding="utf-8")
        self.assertEqual(run_board(["close", bid_u], state_home=self.state_home, cwd=clean_repo).returncode, 0)
        self.assertNotIn("总体结论: 独立 CR 通过", (bdir_u / "cr-summary.md").read_text(encoding="utf-8"))

        # R5: Re-closing historical Round 2 MUST NOT overwrite root cr-summary.md with Round 2's pass!
        self.assertEqual(run_board(["close", bid_u, "--round", "2"], state_home=self.state_home, cwd=clean_repo).returncode, 0)
        self.assertNotIn("总体结论: 独立 CR 通过", (bdir_u / "cr-summary.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
