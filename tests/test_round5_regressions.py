"""Regression tests covering Round 5 Repo Guard findings (exec subshell supervisor, open pending recovery, etc.)."""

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


def write_exec_rwp_script(path: Path) -> Path:
    """Fake run_with_proxy.sh that prints the residential pass banner and `exec "$@"` just like real run_with_proxy."""
    script = (
        "run_with_proxy() {\n"
        '  echo "✓ 住宅代理出口校验通过"\n'
        '  exec "$@"\n'
        "}\n"
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


class Round5RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_reg5_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_egress_exec_crash_recovery_midflight_and_after_seat_exit(self) -> None:
        """With `egress='run_with_proxy'` that `exec`s inner command, outer subshell preserves PID identity + exit.rc across dispatch kills."""
        rwp = write_exec_rwp_script(self.base / "fake_rwp_exec.sh")
        run_count_file = self.base / "seat_invocations.log"
        slow_seat = write_fake_reviewer_script(
            self.base / "slow_egress_seat.py",
            f"open({str(run_count_file)!r}, 'a').write('1\\n')\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "time.sleep(1.1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_exec.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "fallback_seats": [],
            "rwp_script": str(rwp),
            "seats": {
                "codex": {
                    "kind": "command",
                    "model": "gpt-6.2-astra",
                    "egress": "run_with_proxy",
                    "argv": [sys.executable, str(slow_seat)],
                }
            },
        }), encoding="utf-8")

        # Case A: Kill dispatch mid-flight (at 0.3s) and immediately re-run dispatch while seat is STILL running
        oa = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "exec-mid", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        env = os.environ.copy()
        env["REVIEW_BOARD_HOME"] = str(self.state_home)
        p1 = subprocess.Popen(
            [sys.executable, str(BOARD_PY), "dispatch", oa["board_id"], "--poll-interval", "0.05"],
            cwd=str(self.repo),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        time.sleep(0.3)
        p1.send_signal(signal.SIGKILL)
        p1.communicate(timeout=5)

        r_adopt = run_board(["dispatch", oa["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_adopt.returncode, 0, r_adopt.stderr)
        out_a = json.loads(r_adopt.stdout)
        self.assertEqual(out_a["seats"][0]["status"], "done")
        # Must NOT have spawned a duplicate seat invocation!
        self.assertEqual(len(run_count_file.read_text(encoding="utf-8").splitlines()), 1)
        inflight_a = self.state_home / "inflight" / oa["board_id"] / "round-01"
        if inflight_a.exists():
            self.assertEqual(list(inflight_a.iterdir()), [])

        # Case B: Kill dispatch mid-flight, wait for seat to finish completely (`exit.rc` written), THEN re-run dispatch
        run_count_file.write_text("", encoding="utf-8")
        ob = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "exec-post", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        p2 = subprocess.Popen(
            [sys.executable, str(BOARD_PY), "dispatch", ob["board_id"], "--poll-interval", "0.05"],
            cwd=str(self.repo),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        time.sleep(0.3)
        p2.send_signal(signal.SIGKILL)
        p2.communicate(timeout=5)
        # Wait until child seat finishes and writes exit.rc while NO dispatcher is alive
        time.sleep(1.2)

        r_post = run_board(["dispatch", ob["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_post.returncode, 0, r_post.stderr)
        out_b = json.loads(r_post.stdout)
        self.assertEqual(out_b["seats"][0]["status"], "done")
        self.assertEqual(len(run_count_file.read_text(encoding="utf-8").splitlines()), 1)
        self.assertTrue((Path(ob["board_dir"]) / "round-01/reviews/seat-01.md").is_file())

    def test_02_open_interrupted_between_round_json_and_board_json_recovers_cleanly(self) -> None:
        """Interrupted first-open (before board.json) and interrupted Round 2 open (before current_round bump) both recover on retry."""
        passer = write_fake_reviewer_script(
            self.base / "pass_o.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_o.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        # 1. Simulate interrupted first open: `board.pending.json` + `round-01/round.json` exist, `board.json` missing
        bdir = self.repo / "site/sessions/reviews/orphan-open"
        (bdir / "round-01/input").mkdir(parents=True, exist_ok=True)
        (bdir / "board.pending.json").write_text(json.dumps({"board_id": "abcd1234", "pending_round": 1}), encoding="utf-8")
        (bdir / "round-01/round.json").write_text(json.dumps({"board_id": "abcd1234", "round": 1}), encoding="utf-8")

        r1 = run_board(["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "orphan-open", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        o1 = json.loads(r1.stdout)
        self.assertEqual(o1["round"], 1)
        self.assertFalse((bdir / "board.pending.json").exists())

        run_board(["dispatch", o1["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(run_board(["close", o1["board_id"]], state_home=self.state_home, cwd=self.repo).returncode, 0)

        # 2. Simulate interrupted Round 2 open: `round-02/round.json` written, `board.json.current_round` still 1
        (bdir / "round-02/input").mkdir(parents=True, exist_ok=True)
        (bdir / "board.pending.json").write_text(json.dumps({"board_id": o1["board_id"], "pending_round": 2}), encoding="utf-8")
        (bdir / "round-02/round.json").write_text(json.dumps({"board_id": o1["board_id"], "round": 2}), encoding="utf-8")

        r2 = run_board(["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "orphan-open", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["round"], 2)

    def test_03_worktree_unconverged_summary_cross_base_alias_dup_local_id_and_stage_scope(self) -> None:
        """Covers Finding 3 (worktree unconverged cr-summary), Finding 4 (same-repo cross-base alias), Finding 5 (dup [R1]), and cross-board stage scope."""
        # Finding 3: worktree code snapshot with adopted blocker -> cr-summary must NOT say `本地工作区评审完成`
        (self.repo / "src/app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 1\n", encoding="utf-8")
        blocker = write_fake_reviewer_script(
            self.base / "wt_block.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 请求修改\\n## 快照: {snap}\\n\\n### [R1] Bug\\n- 严重度: blocker\\n- 依据: app.py:2\\n- 影响: off by one\\n- 建议: remove +1')",
        )
        cfg_wt = self.base / "cfg_wt.json"
        cfg_wt.write_text(json.dumps({
            "default_seats": ["codex"],
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(blocker)]}},
        }), encoding="utf-8")
        o_wt = json.loads(run_board(["open", "--code", "--snapshot", "worktree", "--base", "HEAD", "--id", "wt-unconv", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_wt)], state_home=self.state_home, cwd=self.repo).stdout)
        bid_wt = o_wt["board_id"]
        bdir_wt = Path(o_wt["board_dir"])
        run_board(["dispatch", bid_wt, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid_wt], state_home=self.state_home, cwd=self.repo)
        vf = bdir_wt / "round-01/verdict.md"
        vf.write_text(vf.read_text(encoding="utf-8").replace("- 裁决: 待填写", "- 裁决: 采纳").replace("- 说明: 待填写", "- 说明: 下轮修"), encoding="utf-8")
        self.assertEqual(run_board(["close", bid_wt], state_home=self.state_home, cwd=self.repo).returncode, 0)
        cr_txt = (bdir_wt / "cr-summary.md").read_text(encoding="utf-8")
        self.assertNotIn("本地工作区评审完成", cr_txt)
        self.assertIn("未收敛", cr_txt)

        # Finding 4: Two plan docs in same repo under `site/sessions/plans/dup-stem.md` and `sessions/plans/dup-stem.md` auto-disambiguate
        p_site = self.repo / "site/sessions/plans/dup-stem.md"
        p_root = self.repo / "sessions/plans/dup-stem.md"
        p_site.parent.mkdir(parents=True, exist_ok=True)
        p_root.parent.mkdir(parents=True, exist_ok=True)
        p_site.write_text("# Site Plan\n", encoding="utf-8")
        p_root.write_text("# Root Plan\n", encoding="utf-8")
        o_s = json.loads(run_board(["open", str(p_site), "--expect", "1", "--author-model", "claude-opus-5-5-high"], state_home=self.state_home, cwd=self.repo).stdout)
        o_r = json.loads(run_board(["open", str(p_root), "--expect", "1", "--author-model", "claude-opus-5-5-high"], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertNotEqual(o_s["alias"], o_r["alias"])
        # Both aliases resolve unambiguously via `join`!
        js = run_board(["join", o_s["alias"], "--as", "b1", "--model", "gpt-6.2-astra"], state_home=self.state_home, cwd=self.repo)
        jr = run_board(["join", o_r["alias"], "--as", "b2", "--model", "gpt-6.2-astra"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(js.returncode, 0, js.stderr)
        self.assertEqual(jr.returncode, 0, jr.stderr)

        # Finding 5: Duplicate `[R1]` within same seat rejected by `submit`
        tk = json.loads(js.stdout)["ticket"]
        dup_md = (
            f"## 结论: 请求修改\n## 快照: {o_s['snapshot_id']}\n\n"
            "### [R1] First\n- 严重度: major\n- 依据: a:1\n- 影响: b\n- 建议: c\n\n"
            "### [R1] Duplicate\n- 严重度: blocker\n- 依据: a:2\n- 影响: d\n- 建议: e\n"
        )
        r_dup_sub = run_board(["submit", "--ticket", tk], state_home=self.state_home, input_text=dup_md)
        self.assertEqual(r_dup_sub.returncode, 2)
        self.assertIn("duplicate_local_id", r_dup_sub.stderr)

        # Cross-board `staged_dir` tampering guard: `collect` on `o_s` must NEVER copy or delete `o_r`'s stage directory
        foreign_stage = self.state_home / "inflight" / o_r["board_id"] / "round-01" / "seat-01-foreign"
        foreign_stage.mkdir(parents=True, exist_ok=True)
        (foreign_stage / "seat-01.md").write_text(f"## 结论: 通过\n## 快照: {o_s['snapshot_id']}\n", encoding="utf-8")
        rfile_s = Path(o_s["board_dir"]) / "round-01/round.json"
        rdata_s = json.loads(rfile_s.read_text(encoding="utf-8"))
        rdata_s["sealed"] = True
        rdata_s["seats"][0]["status"] = "done"
        rdata_s["seats"][0]["staged_dir"] = str(foreign_stage)
        rfile_s.write_text(json.dumps(rdata_s, indent=2), encoding="utf-8")

        run_board(["collect", o_s["board_id"]], state_home=self.state_home, cwd=self.repo)
        self.assertTrue((foreign_stage / "seat-01.md").is_file())
        self.assertFalse((Path(o_s["board_dir"]) / "round-01/reviews/seat-01.md").exists())


if __name__ == "__main__":
    unittest.main()
