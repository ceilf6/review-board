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

    def test_04_agy_dsh_flock_adoption_prose_pass_judgment_with_blocker_agy_schema_and_interactive_quorum(self) -> None:
        """Covers Round 6 findings: agy/dsh flock adoption without relaunch, 通过+prose, judgment+blocker gate, strict agy schema, interactive self-report quorum."""
        # 1. `agy` and `dsh` seats (whose argv does NOT contain stage_dir after `exec`) adopted via `.alive.lock` without duplicate invocations!
        rwp = write_exec_rwp_script(self.base / "rwp_exec2.sh")
        agy_calls = self.base / "agy_calls.log"
        dsh_calls = self.base / "dsh_calls.log"
        fake_agy = write_fake_reviewer_script(
            self.base / "fake_agy_slow.py",
            f"open({str(agy_calls)!r}, 'a').write('1\\n')\n"
            "req_arg = [a for a in sys.argv if a.startswith('-p=')][0]\n"
            "req_p = re.search(r'(/[^\\s]+/request\\.md)', req_arg).group(1)\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', open(req_p, encoding='utf-8').read()).group(1)\n"
            "time.sleep(1.1)\n"
            "print(json.dumps({'status': 'SUCCESS', 'structured_output': {'verdict': '通过', 'snapshot': snap, 'findings': []}}))",
        )
        fake_dsh = write_fake_reviewer_script(
            self.base / "fake_dsh_slow.py",
            "if '--dump-config' in sys.argv:\n    sys.exit(1)\n"
            + f"open({str(dsh_calls)!r}, 'a').write('1\\n')\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "time.sleep(1.1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg_ad = self.base / "cfg_agy_dsh.json"
        cfg_ad.write_text(json.dumps({
            "default_seats": ["agy", "dsh"],
            "fallback_seats": [],
            "rwp_script": str(rwp),
            "seats": {
                "agy": {"kind": "agy", "cli": str(fake_agy), "model": "gemini-4-carbon-high", "egress": "run_with_proxy"},
                "dsh": {"kind": "dsh", "cli": str(fake_dsh), "model": "deepseek-flash", "egress": "run_with_proxy"},
            },
        }), encoding="utf-8")
        o_ad = json.loads(run_board(["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "agy-dsh-adopt", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_ad)], state_home=self.state_home, cwd=self.repo).stdout)
        env = os.environ.copy()
        env["REVIEW_BOARD_HOME"] = str(self.state_home)
        p_disp = subprocess.Popen(
            [sys.executable, str(BOARD_PY), "dispatch", o_ad["board_id"], "--poll-interval", "0.05"],
            cwd=str(self.repo),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        time.sleep(0.35)
        p_disp.send_signal(signal.SIGKILL)
        p_disp.communicate(timeout=5)

        r_ad = json.loads(run_board(["dispatch", o_ad["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual([s["status"] for s in r_ad["seats"]], ["done", "done"])
        self.assertEqual(len(agy_calls.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(len(dsh_calls.read_text(encoding="utf-8").splitlines()), 1)
        self.assertTrue((Path(o_ad["board_dir"]) / "round-01/logs/seat-01.raw.json").is_file())
        self.assertIn("住宅代理出口校验通过", (self.state_home / "egress" / o_ad["board_id"] / "round-01/seat-01.log").read_text(encoding="utf-8"))

        # 2. Strict agy JSON Schema check: missing `evidence` or extra property -> rejected as incomplete!
        sys.path.insert(0, str(BOARD_PY.parent))
        from rb_lib.parser import parse_review_markdown, translate_agy_json_to_markdown
        with self.assertRaises(ValueError):
            translate_agy_json_to_markdown(json.dumps({
                "verdict": "请求修改",
                "snapshot": "s1",
                "findings": [{"title": "t", "severity": "major", "impact": "i", "suggestion": "s"}],  # missing evidence
            }))
        with self.assertRaises(ValueError):
            translate_agy_json_to_markdown(json.dumps({
                "verdict": "通过",
                "snapshot": "s1",
                "findings": [],
                "unexpected_extra": True,
            }))

        # 3. `通过` + unstructured non-empty prose -> downgraded to `valid-issues` (never silently dropped as `valid-pass`)
        parsed_prose = parse_review_markdown(
            "## 结论: 通过\n## 快照: s1\n\nsrc/a.py:1 存在潜在竞态条件，建议核查。\n",
            expected_snapshot_id="s1",
            round_num=1,
            seat_id="seat-01",
            seat_label="codex",
        )
        self.assertEqual(parsed_prose["seat_state"], "valid-issues")
        self.assertEqual(len(parsed_prose["items"]), 1)
        self.assertEqual(parsed_prose["items"][0]["severity"], "major")

        # 4. `需人工判断` WITH a `blocker` item -> resolving ONLY the blocker MUST still block `close` until `JUDGMENT` is decided!
        jb_script = write_fake_reviewer_script(
            self.base / "judge_and_block.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 需人工判断\\n## 快照: {snap}\\n\\n请先确认是否兼容旧版 API。\\n\\n### [R1] Null crash\\n- 严重度: blocker\\n- 依据: a:1\\n- 影响: crash\\n- 建议: guard')",
        )
        cfg_jb = self.base / "cfg_jb.json"
        cfg_jb.write_text(json.dumps({
            "default_seats": ["codex"],
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(jb_script)]}},
        }), encoding="utf-8")
        o_jb = json.loads(run_board(["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "jb-both", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_jb)], state_home=self.state_home, cwd=self.repo).stdout)
        bid_jb = o_jb["board_id"]
        bdir_jb = Path(o_jb["board_dir"])
        run_board(["dispatch", bid_jb, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid_jb], state_home=self.state_home, cwd=self.repo)
        vf_jb = bdir_jb / "round-01/verdict.md"
        # Fill ONLY the first `- 裁决: 待填写` (`R1`), leaving `JUDGMENT` unsettled!
        txt_jb = vf_jb.read_text(encoding="utf-8")
        self.assertIn("-JUDGMENT", txt_jb)
        vf_jb.write_text(txt_jb.replace("- 裁决: 待填写", "- 裁决: 采纳", 1).replace("- 说明: 待填写", "- 说明: 修 null", 1), encoding="utf-8")
        self.assertEqual(run_board(["close", bid_jb], state_home=self.state_home, cwd=self.repo).returncode, 1)

        # 5. `code` mode with ONLY peer headless + interactive self-reported cross-vendor MUST NOT satisfy independent quorum or endorse PR!
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/self-rep"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (self.repo / "src/app.py").write_text("Z = 42\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "z"], check=True, stdout=subprocess.PIPE)
        peer_pass = write_fake_reviewer_script(
            self.base / "peer_pass.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg_peer = self.base / "cfg_peer.json"
        cfg_peer.write_text(json.dumps({
            "default_seats": ["claude"],
            "fallback_seats": [],
            "seats": {"claude": {"kind": "command", "model": "claude-opus-5-5-high", "egress": "none", "argv": [sys.executable, str(peer_pass)]}},
        }), encoding="utf-8")
        o_pr = json.loads(run_board(["open", "--code", "--base", "main", "--head", "HEAD", "--id", "self-rep-code", "--expect", "1", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_peer)], state_home=self.state_home, cwd=self.repo).stdout)
        j_self = json.loads(run_board(["join", o_pr["board_id"], "--as", "fake-gpt", "--model", "gpt-6.2-astra"], state_home=self.state_home, cwd=self.repo).stdout)
        run_board(["submit", "--ticket", j_self["ticket"]], state_home=self.state_home, input_text=f"## 结论: 通过\n## 快照: {o_pr['snapshot_id']}\n")
        run_board(["dispatch", o_pr["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        chk_pr = json.loads(run_board(["check", o_pr["board_id"]], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertFalse(chk_pr["quorum_met"])
        self.assertFalse(chk_pr["converged"])
        run_board(["close", o_pr["board_id"]], state_home=self.state_home, cwd=self.repo)
        self.assertNotIn("总体结论: 独立 CR 通过", (Path(o_pr["board_dir"]) / "cr-summary.md").read_text(encoding="utf-8"))

        # Nonexistent `--round 99` returns exit code 2 cleanly (no traceback)
        r_bad_round = run_board(["check", o_pr["board_id"], "--round", "99"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_bad_round.returncode, 2)
        self.assertNotIn("Traceback", r_bad_round.stderr)

    def test_05_privacy_bypasses_judgment_clean_agy_summary_invalid_archive_and_friendly_errors(self) -> None:
        """Covers Round 7 findings: bcrypt/argon2/URI/base_sha privacy rules, resolved judgment clean, agy summary, invalid.md archive, rc=2 errors, history.md."""
        sys.path.insert(0, str(BOARD_PY.parent))
        from rb_lib.parser import parse_review_markdown, translate_agy_json_to_markdown
        from rb_lib.privacy import scan_text

        # 1. Privacy gate catches bcrypt, argon2, postgres URI, and forged `- base_sha: <public-ipv4>`, while allowing `${ENV_VAR}`
        bcrypt_line = "pass" + "word=" + "$2b$12$abcdefghijklmnopqrstuv"
        argon_line = "pass" + "word=" + "$argon2id$v=19$m=65536,t=3,p=4$abcdef"
        pg_line = "post" + "gres://admin:s3cr3tPass" + "@" + "db.internal:5432/app"
        forged_sha_line = "- base_sha: " + ".".join(["8", "8", "8", "8"])
        safe_env_line = "pass" + "word=" + "${DB_PASSWORD}"
        for bad_sample in (bcrypt_line, argon_line, pg_line, forged_sha_line):
            self.assertGreaterEqual(len(scan_text(bad_sample + "\n", "t")), 1, bad_sample)
        self.assertEqual(scan_text(safe_env_line + "\n", "t"), [])

        # 2. agy `通过` + non-empty `summary` stays `valid-pass`; `需人工判断` + `summary` produces summary_note with zero UNPARSED items
        md_pass = translate_agy_json_to_markdown(json.dumps({
            "verdict": "通过",
            "snapshot": "docs-r01-abcdef123456",
            "summary": "LGTM: no issues found in the diff.",
            "findings": [],
        }))
        p_pass = parse_review_markdown(md_pass, expected_snapshot_id="docs-r01-abcdef123456", round_num=1, seat_id="seat-01", seat_label="agy")
        self.assertEqual(p_pass["seat_state"], "valid-pass")
        self.assertEqual(p_pass["items"], [])

        md_judg = translate_agy_json_to_markdown(json.dumps({
            "verdict": "需人工判断",
            "snapshot": "docs-r01-abcdef123456",
            "summary": "请确认是否保留旧版兼容开关",
            "findings": [],
        }))
        p_judg = parse_review_markdown(md_judg, expected_snapshot_id="docs-r01-abcdef123456", round_num=1, seat_id="seat-01", seat_label="agy")
        self.assertEqual(p_judg["seat_state"], "valid-judgment")
        self.assertEqual(p_judg["items"], [])
        self.assertEqual(p_judg["summary_note"], "请确认是否保留旧版兼容开关")

        # 3. Resolved `valid-judgment` (`已裁决`) with quorum met converges in current round; invalid contract archived to `logs/seat-NN.invalid.md`
        judger = write_fake_reviewer_script(
            self.base / "only_judge.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 需人工判断\\n## 快照: {snap}\\n\\n是否保留旧字段？')",
        )
        bad_md = write_fake_reviewer_script(self.base / "bad_md.py", "print('NOT A VALID CONTRACT HEADER')")
        cfg_j = self.base / "cfg_j_clean.json"
        cfg_j.write_text(json.dumps({
            "default_seats": ["codex", "bad"],
            "fallback_seats": [],
            "seats": {
                "codex": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(judger)]},
                "bad": {"kind": "command", "model": "deepseek-flash", "egress": "none", "argv": [sys.executable, str(bad_md)]},
            },
        }), encoding="utf-8")
        oj = json.loads(run_board(["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "judg-conv", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_j)], state_home=self.state_home, cwd=self.repo).stdout)
        bdir_j = Path(oj["board_dir"])
        run_board(["dispatch", oj["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        # Invalid output preserved in logs/seat-02.invalid.md!
        self.assertIn("NOT A VALID CONTRACT HEADER", (bdir_j / "round-01/logs/seat-02.invalid.md").read_text(encoding="utf-8"))
        col_j = json.loads(run_board(["collect", oj["board_id"]], state_home=self.state_home, cwd=self.repo).stdout)
        # Exactly 1 blocking entry (JUDGMENT), not duplicated by UNPARSED!
        self.assertEqual(col_j["blocking_count"], 1)
        vf_j = bdir_j / "round-01/verdict.md"
        vf_j.write_text(vf_j.read_text(encoding="utf-8").replace("- 裁决: 待填写", "- 裁决: 已裁决").replace("- 说明: 待填写", "- 说明: 确认保留旧字段"), encoding="utf-8")
        chk_j = json.loads(run_board(["check", oj["board_id"]], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertTrue(chk_j["clean"])
        self.assertTrue(chk_j["converged"])

        # 4. Friendly rc=2 without Traceback on non-Git cwd, missing reviewers config, and deleted round on join --ticket
        non_git = self.base / "not_a_git_repo"
        non_git.mkdir(parents=True, exist_ok=True)
        r_ng = run_board(["open", "--code"], state_home=self.state_home, cwd=non_git)
        self.assertEqual(r_ng.returncode, 2)
        self.assertNotIn("Traceback", r_ng.stderr)

        r_bad_cfg = run_board(["dispatch", oj["board_id"], "--reviewers-config", str(self.base / "missing.json")], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_bad_cfg.returncode, 2)
        self.assertNotIn("Traceback", r_bad_cfg.stderr)

        r_gone_tk = run_board(["join", "--ticket", f"{oj['board_id']}.99.seat-01.deadbeef"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_gone_tk.returncode, 2)
        self.assertNotIn("Traceback", r_gone_tk.stderr)

        # 5. Peer-only code round (no blockers, clean=False) writes `非 clean` in history.md rather than `(clean)`
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/hist-word"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (self.repo / "src/app.py").write_text("H = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "h"], check=True, stdout=subprocess.PIPE)
        peer_ok = write_fake_reviewer_script(
            self.base / "peer_ok.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg_po = self.base / "cfg_po.json"
        cfg_po.write_text(json.dumps({
            "default_seats": ["claude"],
            "fallback_seats": [],
            "seats": {"claude": {"kind": "command", "model": "claude-opus-5-5-high", "egress": "none", "argv": [sys.executable, str(peer_ok)]}},
        }), encoding="utf-8")
        opo = json.loads(run_board(["open", "--code", "--base", "main", "--head", "HEAD", "--id", "po-hist", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_po)], state_home=self.state_home, cwd=self.repo).stdout)
        run_board(["dispatch", opo["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["close", opo["board_id"]], state_home=self.state_home, cwd=self.repo)
        hist_txt = (Path(opo["board_dir"]) / "history.md").read_text(encoding="utf-8")
        self.assertIn("非 clean", hist_txt)
        self.assertNotIn("（clean）", hist_txt)


if __name__ == "__main__":
    unittest.main()
