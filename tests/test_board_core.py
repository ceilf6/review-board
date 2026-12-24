"""Acceptance test suite covering DESIGN.md §11 items #1-#5, #7-#8, #10-#13, #16-#17."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
BOARD_PY = REPO_ROOT / "scripts/board.py"
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from rb_lib.snapshots import cleanup_snapshot_worktree  # noqa: E402


def init_temp_git_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(root)], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "Test Bot"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "bot@example.invalid"], check=True)
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "src/app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    (root / "docs/sessions/plans").mkdir(parents=True, exist_ok=True)
    (root / "docs/sessions/plans/input-validation.md").write_text(
        "# Input Validation Plan\n\n## §1 Overview\nValidate integer bounds in `src/app.py`.\n",
        encoding="utf-8",
    )
    (root / ".gitignore").write_text("node_modules/\n.env\n", encoding="utf-8")
    exclude = root / ".git/info/exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("docs/sessions/\nsessions/\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-m", "initial commit"], check=True, stdout=subprocess.PIPE)


def run_board(
    args: list[str],
    *,
    state_home: Path,
    cwd: Path | None = None,
    extra_env: dict[str, str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k
        not in (
            "ANTIGRAVITY_CONVERSATION_ID",
            "CODEX_THREAD_ID",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_SESSION_ID",
            "CLAUDECODE",
            "REVIEW_BOARD_RWP_SCRIPT",
        )
    }
    env["REVIEW_BOARD_HOME"] = str(state_home)
    env.setdefault("REVIEW_BOARD_NO_BROWSER", "1")
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(BOARD_PY), *args],
        cwd=str(cwd) if cwd else None,
        env=env,
        input=input_text,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def write_fake_reviewer_script(path: Path, body: str) -> Path:
    script = "#!/usr/bin/env python3\nimport json, os, re, signal, sys, time\n" + body + "\n"
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


class ReviewBoardCoreAcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_test_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_all_seats_timeout_never_clean(self) -> None:
        """§11.1: 全员失败/超时绝不显示通过，check 必须输出『评审未完成』且返回非 0。"""
        sleeper = write_fake_reviewer_script(self.base / "slow.py", "time.sleep(10)")
        cfg_file = self.base / "rev.json"
        cfg_file.write_text(json.dumps({
            "default_seats": ["s1", "s2"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {
                "s1": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(sleeper)]},
                "s2": {"kind": "command", "model": "gemini-4-carbon-high", "egress": "none", "argv": [sys.executable, str(sleeper)]},
            },
        }), encoding="utf-8")

        r_open = run_board(
            [
                "open",
                "docs/sessions/plans/input-validation.md",
                "--author-cli", "claude",
                "--author-model", "claude-opus-5-5-high",
                "--reviewers-config", str(cfg_file),
                "--timeout", "1",
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_open.returncode, 0, r_open.stderr)
        bid = json.loads(r_open.stdout)["board_id"]

        r_disp = run_board(["dispatch", bid, "--timeout", "1", "--poll-interval", "0.1"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_disp.returncode, 0, r_disp.stderr)
        disp_info = json.loads(r_disp.stdout)
        self.assertTrue(all(s["status"] == "timeout" for s in disp_info["seats"]))

        r_col = run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_col.returncode, 0, r_col.stderr)

        r_chk = run_board(["check", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_chk.returncode, 2)
        chk = json.loads(r_chk.stdout)
        self.assertEqual(chk["status"], "incomplete")
        self.assertFalse(chk["clean"])
        self.assertIn("评审未完成", chk["message"])

        r_cls = run_board(["close", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_cls.returncode, 2)

    def test_02_seal_race_deterministic_join_ownership(self) -> None:
        """§11.2: 封轮瞬间 join 必须有明确归属（要么进本轮被 dispatch 等到，要么当场得知走 late/，绝不撕裂）。"""
        fast_pass = write_fake_reviewer_script(
            self.base / "fast_pass.py",
            """
req = sys.stdin.read()
snap = re.search(r'snapshot_id:\\s*(\\S+)', req).group(1)
time.sleep(0.18)
print(f"## 结论: 通过\\n## 快照: {snap}\\n")
""",
        )
        cfg_file = self.base / "rev_race.json"
        cfg_file.write_text(json.dumps({
            "default_seats": ["s1"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {
                "s1": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(fast_pass)]},
            },
        }), encoding="utf-8")

        for idx in range(5):
            plan_p = self.repo / f"docs/sessions/plans/race-{idx}.md"
            plan_p.write_text(f"# Race {idx}\n", encoding="utf-8")
            r_open = run_board(
                ["open", str(plan_p), "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_file)],
                state_home=self.state_home,
                cwd=self.repo,
            )
            self.assertEqual(r_open.returncode, 0, r_open.stderr)
            info = json.loads(r_open.stdout)
            bid = info["board_id"]
            snap_id = info["snapshot_id"]

            disp_done = threading.Event()
            disp_result: dict[str, object] = {}

            def _run_disp() -> None:
                res = run_board(["dispatch", bid, "--poll-interval", "0.05", "--timeout", "5"], state_home=self.state_home, cwd=self.repo)
                disp_result["rc"] = res.returncode
                disp_result["out"] = json.loads(res.stdout)
                disp_done.set()

            t = threading.Thread(target=_run_disp)
            t.start()
            time.sleep(0.17 + (idx % 3) * 0.02)

            r_join = run_board(["join", bid, "--as", "b-agent", "--model", "claude-opus-5-5-high"], state_home=self.state_home, cwd=self.repo)
            self.assertEqual(r_join.returncode, 0, r_join.stderr)
            j_info = json.loads(r_join.stdout)

            if j_info["mode"] == "active_round":
                # Dispatch MUST NOT have exited before B submits!
                self.assertFalse(disp_done.is_set(), "B 拿到了 active_round，但 dispatch 却已提前退出！")
                b_md = f"## 结论: 通过\n## 快照: {snap_id}\n"
                r_sub = run_board(["submit", "--ticket", j_info["ticket"]], state_home=self.state_home, input_text=b_md)
                self.assertEqual(r_sub.returncode, 0, r_sub.stderr)
                self.assertEqual(json.loads(r_sub.stdout)["destination"], "reviews")
                t.join(timeout=5)
                self.assertTrue(disp_done.is_set())
                seats_out = disp_result["out"]["seats"]  # type: ignore[index]
                self.assertTrue(any(s["seat_id"] == j_info["seat_id"] and s["status"] == "done" for s in seats_out))
            else:
                self.assertEqual(j_info["mode"], "late")
                t.join(timeout=5)
                b_md = f"## 结论: 通过\n## 快照: {snap_id}\n"
                r_sub = run_board(["submit", "--ticket", j_info["ticket"]], state_home=self.state_home, input_text=b_md)
                self.assertEqual(r_sub.returncode, 0, r_sub.stderr)
                self.assertEqual(json.loads(r_sub.stdout)["destination"], "late")

    def test_03_two_repos_same_alias_pr65_join_from_third_dir(self) -> None:
        """§11.3: 两个仓库各自 open 得到同名别名 pr-65，从第三个目录分别 join 必须准确消歧并命中。"""
        repo_a = self.base / "repo_a"
        repo_b = self.base / "repo_b"
        third_dir = self.base / "neutral_cwd"
        third_dir.mkdir(parents=True, exist_ok=True)
        for rp, val in ((repo_a, "1"), (repo_b, "2")):
            init_temp_git_repo(rp)
            subprocess.run(["git", "-C", str(rp), "checkout", "-b", "feat/x"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            (rp / "src/app.py").write_text(f"X = {val}\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(rp), "commit", "-am", "feat"], check=True, stdout=subprocess.PIPE)

        o_a = json.loads(run_board(["open", "--code", "--base", "main", "--head", "HEAD", "--id", "pr-65", "--author-model", "claude-opus-5-5-high"], state_home=self.state_home, cwd=repo_a).stdout)
        o_b = json.loads(run_board(["open", "--code", "--base", "main", "--head", "HEAD", "--id", "pr-65", "--author-model", "claude-opus-5-5-high"], state_home=self.state_home, cwd=repo_b).stdout)
        self.assertNotEqual(o_a["board_id"], o_b["board_id"])

        # Ambiguous bare alias from third directory MUST fail closed and list both candidates
        ambig = run_board(["join", "pr-65", "--as", "rev"], state_home=self.state_home, cwd=third_dir)
        self.assertEqual(ambig.returncode, 2)
        self.assertIn(o_a["board_id"], ambig.stderr)
        self.assertIn(o_b["board_id"], ambig.stderr)

        # Joining from third_dir via each board_id (or repo_name:alias) hits each exact board
        j_a = json.loads(run_board(["join", o_a["board_id"], "--as", "rev-a", "--model", "gpt-6.3-astra"], state_home=self.state_home, cwd=third_dir).stdout)
        j_b = json.loads(run_board(["join", "repo_b:pr-65", "--as", "rev-b", "--model", "gpt-6.3-astra"], state_home=self.state_home, cwd=third_dir).stdout)
        self.assertEqual(j_a["snapshot_id"], o_a["snapshot_id"])
        self.assertEqual(j_b["snapshot_id"], o_b["snapshot_id"])

    def test_04_stale_sha_never_endorses_new_head(self) -> None:
        """§11.4: 评审了 commit A 通过后本地又提交了 commit B，cr-summary.md 必须标注新提交尚待复审且不写『独立 CR 通过』。"""
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/stale"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (self.repo / "src/app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "commit A"], check=True, stdout=subprocess.PIPE)
        sha_a = subprocess.check_output(["git", "-C", str(self.repo), "rev-parse", "HEAD"], text=True).strip()

        passer = write_fake_reviewer_script(
            self.base / "passer.py",
            """
req = sys.stdin.read()
snap = re.search(r'snapshot_id:\\s*(\\S+)', req).group(1)
print(f"## 结论: 通过\\n## 快照: {snap}\\n")
""",
        )
        cfg = self.base / "cfg4.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        o = json.loads(run_board(["open", "--code", "--base", "main", "--head", "HEAD", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        bid = o["board_id"]
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)

        # Author creates commit B AFTER review of commit A!
        (self.repo / "src/app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "commit B"], check=True, stdout=subprocess.PIPE)

        cls = json.loads(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).stdout)
        cr_text = Path(cls["cr_summary_md"]).read_text(encoding="utf-8")
        self.assertIn(f"reviewed_head_sha: `{sha_a}`", cr_text)
        self.assertIn("新提交尚待复审", cr_text)
        self.assertNotIn("总体结论: 独立 CR 通过", cr_text)

    def test_05_old_round_ticket_routes_to_old_late_not_new_round(self) -> None:
        """§11.5: B 在旧轮拿凭据超时后新轮已开，原凭据 submit 必须落旧轮 late/，绝不串入新轮；且已收报告拒绝无 --replace 覆盖。"""
        passer = write_fake_reviewer_script(
            self.base / "issue_maker.py",
            """
req = sys.stdin.read()
snap = re.search(r'snapshot_id:\\s*(\\S+)', req).group(1)
print(f"## 结论: 请求修改\\n## 快照: {snap}\\n\\n### [R1] 缺少边界说明\\n- 严重度: major\\n- 依据: §1\\n- 影响: 返工\\n- 建议: 补充")
""",
        )
        cfg = self.base / "cfg5.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        o1 = json.loads(run_board(["open", "docs/sessions/plans/input-validation.md", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg), "--expect", "1", "--timeout", "1"], state_home=self.state_home, cwd=self.repo).stdout)
        bid = o1["board_id"]
        bdir = Path(o1["board_dir"])

        # B joins Round 1, gets ticket, then fails to submit before Round 1 timeout
        j1 = json.loads(run_board(["join", bid, "--as", "slow-b", "--model", "gemini-4-carbon-high"], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual(j1["round"], 1)
        run_board(["dispatch", bid, "--timeout", "1", "--poll-interval", "0.1"], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)

        v1_path = bdir / "round-01/verdict.md"
        v1_txt = v1_path.read_text(encoding="utf-8").replace("- 裁决: 待填写", "- 裁决: 采纳").replace("- 说明: 待填写", "- 说明: 已补充")
        v1_path.write_text(v1_txt, encoding="utf-8")
        self.assertEqual(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)

        # Round 2 is now open!
        o2 = json.loads(run_board(["open", "docs/sessions/plans/input-validation.md", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual(o2["round"], 2)

        # B submits using its Round 1 ticket!
        late_md = f"## 结论: 通过\n## 快照: {o1['snapshot_id']}\n"
        sub_res = run_board(["submit", "--ticket", j1["ticket"]], state_home=self.state_home, input_text=late_md)
        self.assertEqual(sub_res.returncode, 0, sub_res.stderr)
        sub_info = json.loads(sub_res.stdout)
        self.assertEqual(sub_info["destination"], "late")
        self.assertEqual(sub_info["round"], 1)
        self.assertTrue((bdir / "round-01/late" / f"{j1['seat_id']}.md").is_file())
        self.assertEqual(list((bdir / "round-02/reviews").glob("*.md")), [])

        # Also verify active round overwrite protection without --replace
        j2 = json.loads(run_board(["join", bid, "--as", "active-b", "--model", "gemini-4-carbon-high"], state_home=self.state_home, cwd=self.repo).stdout)
        r2_md = f"## 结论: 通过\n## 快照: {o2['snapshot_id']}\n"
        self.assertEqual(run_board(["submit", "--ticket", j2["ticket"]], state_home=self.state_home, input_text=r2_md).returncode, 0)
        dup_sub = run_board(["submit", "--ticket", j2["ticket"]], state_home=self.state_home, input_text=r2_md)
        self.assertEqual(dup_sub.returncode, 2)
        self.assertIn("--replace", dup_sub.stderr)

    def test_07_idempotent_collect_close_and_mid_ledger_crash_recovery(self) -> None:
        """§11.7: 连续两次 collect + close 账本不重复；写完第一段账本后强制中断，重试后历史不重复且 .closed 正常落地。"""
        reviewer = write_fake_reviewer_script(
            self.base / "rev7.py",
            """
req = sys.stdin.read()
snap = re.search(r'snapshot_id:\\s*(\\S+)', req).group(1)
print(f"## 结论: 请求修改\\n## 快照: {snap}\\n\\n### [R1] 极端旧浏览器兼容\\n- 严重度: major\\n- 依据: §1\\n- 影响: 旧端闪烁\\n- 建议: 加垫片")
""",
        )
        cfg = self.base / "cfg7.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(reviewer)]}},
        }), encoding="utf-8")

        o = json.loads(run_board(["open", "docs/sessions/plans/input-validation.md", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        bid = o["board_id"]
        bdir = Path(o["board_dir"])
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)

        v_path = bdir / "round-01/verdict.md"
        edited = (
            v_path.read_text(encoding="utf-8")
            .replace("- 裁决: 待填写", "- 裁决: 不触达")
            .replace("- 理由类别: 无", "- 理由类别: 无设备环境可复现")
            .replace("- 说明: 待填写", "- 说明: 本机无 IE11 环境")
        )
        v_path.write_text(edited, encoding="utf-8")

        # Re-running collect MUST NOT clobber filled verdict
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)
        self.assertIn("- 裁决: 不触达", v_path.read_text(encoding="utf-8"))

        # Simulate crash right after history.md is written (before deferred.md and .closed)
        crashed = run_board(
            ["close", bid],
            state_home=self.state_home,
            cwd=self.repo,
            extra_env={"REVIEW_BOARD_CRASH_AFTER_FIRST_LEDGER": "1"},
        )
        self.assertNotEqual(crashed.returncode, 0)
        self.assertTrue((bdir / "history.md").is_file())
        self.assertFalse((bdir / "round-01/.closed").exists())

        # Retry close twice cleanly
        c1 = run_board(["close", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(c1.returncode, 0, c1.stderr)
        hist_once = (bdir / "history.md").read_text(encoding="utf-8")
        def_once = (bdir / "deferred.md").read_text(encoding="utf-8")
        round_once = json.loads((bdir / "board.json").read_text(encoding="utf-8"))["current_round"]

        c2 = run_board(["close", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(c2.returncode, 0, c2.stderr)
        self.assertEqual(hist_once, (bdir / "history.md").read_text(encoding="utf-8"))
        self.assertEqual(def_once, (bdir / "deferred.md").read_text(encoding="utf-8"))
        self.assertEqual(round_once, json.loads((bdir / "board.json").read_text(encoding="utf-8"))["current_round"])
        self.assertEqual(hist_once.count(f"board_id={bid} round=01"), 1)
        self.assertTrue((bdir / "round-01/.closed").is_file())

    def test_08_privacy_gate_allows_shas_and_blocks_deploy_host_on_open_dispatch_join(self) -> None:
        """§11.8: 正常 SHA/回环/示例邮箱通过扫描；含 DEPLOY_HOST=<IP> 时 open、dispatch、join 全部拦截。"""
        safe_plan = self.repo / "docs/sessions/plans/safe-plan.md"
        safe_plan.write_text(
            "# Safe Plan\nCommit `636c8e79c497ed1d731243d226e417b50823b80b`, sha256 `9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08`, "
            "dev `127.0.0.1:8000`, doc IP `192.0.2.10`, test mail `alice@example.invalid`.\n",
            encoding="utf-8",
        )
        ok_open = run_board(["open", str(safe_plan), "--author-model", "claude-opus-5-5-high"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(ok_open.returncode, 0, ok_open.stderr)

        leaky_plan = self.repo / "docs/sessions/plans/leaky-plan.md"
        # Construct non-exempt benchmarking IP literal dynamically for scanner test
        leaky_plan.write_text("# Leaky\nDEPLOY_" + "HOST=" + "198.18" + ".0.42\n", encoding="utf-8")
        bad_open = run_board(["open", str(leaky_plan), "--id", "leaky-board", "--author-model", "claude-opus-5-5-high"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(bad_open.returncode, 2)
        self.assertIn("deploy_host", bad_open.stderr)

        bad_disp = run_board(["dispatch", "leaky-board"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(bad_disp.returncode, 2)

        bad_join = run_board(["join", "leaky-board", "--as", "b"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(bad_join.returncode, 2)

    def test_10_killed_seat_distinguished_from_clean_pass_and_empty_output_fails(self) -> None:
        """§11.10: 杀掉席位进程、空输出、与干净通过三者在 round.json 中状态/退出码/stderr 可明确区分。"""
        crash_seat = write_fake_reviewer_script(
            self.base / "crash.py",
            "sys.stderr.write('fatalboom_marker\\n'); sys.stderr.flush(); os.kill(os.getpid(), signal.SIGKILL)",
        )
        empty_seat = write_fake_reviewer_script(self.base / "empty.py", "pass")
        clean_seat = write_fake_reviewer_script(
            self.base / "clean.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg10.json"
        cfg.write_text(json.dumps({
            "default_seats": ["killed", "empty", "clean"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {
                "killed": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(crash_seat)]},
                "empty": {"kind": "command", "model": "deepseek-flash", "egress": "none", "argv": [sys.executable, str(empty_seat)]},
                "clean": {"kind": "command", "model": "gemini-4-carbon-high", "egress": "none", "argv": [sys.executable, str(clean_seat)]},
            },
        }), encoding="utf-8")

        o = json.loads(run_board(["open", "docs/sessions/plans/input-validation.md", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        bid = o["board_id"]
        bdir = Path(o["board_dir"])
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)

        rdata = json.loads((bdir / "round-01/round.json").read_text(encoding="utf-8"))
        by_name = {s["display_name"]: s for s in rdata["seats"]}

        self.assertEqual(by_name["killed"]["status"], "failed")
        self.assertEqual(by_name["killed"]["parse_state"], "incomplete")
        self.assertNotEqual(by_name["killed"]["exit_code"], 0)
        self.assertIn("fatalboom_marker", by_name["killed"]["stderr_tail"])

        self.assertEqual(by_name["empty"]["status"], "failed")
        self.assertEqual(by_name["empty"]["parse_state"], "incomplete")
        self.assertEqual(by_name["empty"]["failure_reason"], "empty_output")

        self.assertEqual(by_name["clean"]["status"], "done")
        self.assertEqual(by_name["clean"]["parse_state"], "valid-pass")
        self.assertEqual(by_name["clean"]["exit_code"], 0)

    def test_11_agy_json_translation_raw_archive_and_malformed_json_incomplete(self) -> None:
        """§11.11: agy JSON envelope 正确转译为 §5 Markdown 且 raw.json 留档；不合 schema 时判 incomplete。"""
        good_agy = write_fake_reviewer_script(
            self.base / "good_agy.py",
            """
req_path = [a for a in sys.argv if a.startswith('-p=')][0]
m = re.search(r'(/[^\\s]+/request\\.md)', req_path)
req = open(m.group(1), encoding='utf-8').read()
snap = re.search(r'snapshot_id:\\s*(\\S+)', req).group(1)
env = {
    "status": "SUCCESS",
    "structured_output": {
        "verdict": "请求修改",
        "snapshot": snap,
        "findings": [{
            "title": "色彩对比度不足",
            "severity": "major",
            "evidence": "src/app.py:1",
            "impact": "不可读",
            "suggestion": "加深前景"
        }]
    }
}
print(json.dumps(env, ensure_ascii=False))
""",
        )
        bad_agy = write_fake_reviewer_script(
            self.base / "bad_agy.py",
            "print(json.dumps({'status': 'SUCCESS', 'structured_output': {'wrong_key': 123}}))",
        )
        cfg = self.base / "cfg11.json"
        cfg.write_text(json.dumps({
            "default_seats": ["agy_ok", "agy_bad"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {
                "agy_ok": {"kind": "agy", "cli": str(good_agy), "model": "gemini-4-carbon-high", "egress": "none", "format": "agy-json"},
                "agy_bad": {"kind": "agy", "cli": str(bad_agy), "model": "gemini-3.8-flash-high", "egress": "none", "format": "agy-json"},
            },
        }), encoding="utf-8")

        o = json.loads(run_board(["open", "docs/sessions/plans/input-validation.md", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        bid = o["board_id"]
        bdir = Path(o["board_dir"])
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)

        self.assertTrue((bdir / "round-01/logs/seat-01.raw.json").is_file())
        md1 = (bdir / "round-01/reviews/seat-01.md").read_text(encoding="utf-8")
        self.assertIn("## 结论: 请求修改", md1)
        self.assertIn("### [R1] 色彩对比度不足", md1)

        rdata = json.loads((bdir / "round-01/round.json").read_text(encoding="utf-8"))
        self.assertEqual(rdata["seats"][0]["parse_state"], "valid-issues")
        self.assertEqual(rdata["seats"][1]["parse_state"], "incomplete")
        self.assertFalse((bdir / "round-01/reviews/seat-02.md").exists())

    def test_12_and_13_worktree_excludes_gitignored_and_binary_image_byte_exact_and_cleanup(self) -> None:
        """§11.12 & §11.13: worktree 快照不含 node_modules/.env，已跟踪二进制图片字节一致，close 清理无残留，locked 保留现场。"""
        # Track a binary PNG-like file in git
        img_path = self.repo / "src/logo.png"
        original_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x01\x02\x03ORIGINAL"
        img_path.write_bytes(original_bytes)
        subprocess.run(["git", "-C", str(self.repo), "add", "src/logo.png"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "add binary logo"], check=True, stdout=subprocess.PIPE)

        # Create gitignored files (.env and node_modules) + uncommitted binary edit + untracked source file
        (self.repo / ".env").write_text("LOCAL_DUMMY_VAR=ignored_only\n", encoding="utf-8")
        (self.repo / "node_modules/pkg").mkdir(parents=True, exist_ok=True)
        (self.repo / "node_modules/pkg/index.js").write_text("module.exports = 1;\n", encoding="utf-8")
        updated_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\x00\xfe\x01UPDATED_BINARY\x00\xff"
        img_path.write_bytes(updated_bytes)
        (self.repo / "src/untracked_helper.py").write_text("HELPER = True\n", encoding="utf-8")

        passer = write_fake_reviewer_script(
            self.base / "pass_wt.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg12.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        o = json.loads(run_board(
            ["open", "--code", "--snapshot", "worktree", "--base", "HEAD", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        wt_dir = Path(o["snapshot_worktree"])
        bid = o["board_id"]

        # Verify gitignored paths are completely absent while untracked & binary edits are byte-for-byte exact!
        self.assertFalse((wt_dir / ".env").exists())
        self.assertFalse((wt_dir / "node_modules").exists())
        self.assertTrue((wt_dir / "src/untracked_helper.py").is_file())
        self.assertEqual((wt_dir / "src/logo.png").read_bytes(), updated_bytes)

        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)
        cls = json.loads(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertTrue(cls["worktree_cleanup"]["cleaned"])
        self.assertFalse(wt_dir.exists())

        # Verify worktree snapshot cr-summary NEVER endorses PR commit
        cr_md = Path(cls["cr_summary_md"]).read_text(encoding="utf-8")
        self.assertIn("不为任何 PR 提交背书", cr_md)
        self.assertNotIn("总体结论: 独立 CR 通过", cr_md)

        # Also verify locked worktree (rc=128) is preserved untouched without rm -rf (§2.1 table)
        locked_wt = (self.state_home / "worktrees/locked-test").resolve()
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--detach", str(locked_wt), "HEAD"], check=True, stdout=subprocess.PIPE)
        subprocess.run(["git", "-C", str(self.repo), "worktree", "lock", str(locked_wt)], check=True)
        res_lock = cleanup_snapshot_worktree(self.repo, locked_wt, locked_wt)
        self.assertFalse(res_lock["cleaned"])
        self.assertEqual(res_lock["status"], "preserved_locked_or_registered")
        self.assertTrue(locked_wt.exists())
        subprocess.run(["git", "-C", str(self.repo), "worktree", "unlock", str(locked_wt)], check=True)
        res_unlock = cleanup_snapshot_worktree(self.repo, locked_wt, locked_wt)
        self.assertTrue(res_unlock["cleaned"])
        self.assertFalse(locked_wt.exists())

    def test_16_code_mode_claude_only_refuses_independent_cr_pass_and_judgment_blocks_settle(self) -> None:
        """§11.16 & §5: code 模式只有同源 Claude 席位时拒绝写『独立 CR 通过』；valid-judgment 未裁决前禁止 close。"""
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/peer-only"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (self.repo / "src/app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-am", "feat peer"], check=True, stdout=subprocess.PIPE)

        passer = write_fake_reviewer_script(
            self.base / "claude_peer.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        judger = write_fake_reviewer_script(
            self.base / "judger.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 需人工判断\\n## 快照: {snap}\\n\\n是否允许破坏旧接口？')",
        )
        cfg = self.base / "cfg16.json"
        cfg.write_text(json.dumps({
            "default_seats": ["claude_seat", "judgment_seat"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {
                "claude_seat": {"kind": "command", "model": "claude-sonnet-4-6", "egress": "none", "argv": [sys.executable, str(passer)]},
                "judgment_seat": {"kind": "command", "model": "claude-opus-5-5-high", "egress": "none", "argv": [sys.executable, str(judger)]},
            },
        }), encoding="utf-8")

        o = json.loads(run_board(["open", "--code", "--base", "main", "--head", "HEAD", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        bid = o["board_id"]
        bdir = Path(o["board_dir"])
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)

        # Unsettled valid-judgment MUST block close!
        self.assertEqual(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).returncode, 1)

        # Resolve judgment, then close -> STILL must refuse `独立 CR 通过` because only Claude seats participated!
        v_path = bdir / "round-01/verdict.md"
        v_path.write_text(
            v_path.read_text(encoding="utf-8")
            .replace("- 裁决: 待填写", "- 裁决: 已裁决")
            .replace("- 说明: 待填写", "- 说明: 保持兼容旧接口"),
            encoding="utf-8",
        )
        chk = json.loads(run_board(["check", bid], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertFalse(chk["quorum_met"])
        self.assertFalse(chk["converged"])

        cls = json.loads(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).stdout)
        cr_md = Path(cls["cr_summary_md"]).read_text(encoding="utf-8")
        self.assertIn("未满足跨厂商独立 CR 门禁", cr_md)
        self.assertNotIn("总体结论: 独立 CR 通过", cr_md)

    def test_17_frozen_deferred_reworded_duplicate_and_sort_before_truncate(self) -> None:
        """§11.17 & §5: 排序后再截断确保第 9 条 blocker 不被前序 minor 挤掉；换说法重提冻结项提示疑似重复且可填『重复 D1』放行。"""
        r1_script = write_fake_reviewer_script(
            self.base / "r1_def.py",
            """
snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)
print(f"## 结论: 请求修改\\n## 快照: {snap}\\n\\n### [R1] Safari WebGL2 极端上下文丢失恢复\\n- 严重度: major\\n- 依据: AuroraCanvas\\n- 影响: 罕见黑屏\\n- 建议: 重建上下文")
""",
        )
        r2_script = write_fake_reviewer_script(
            self.base / "r2_dup_and_budget.py",
            """
snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)
lines = [f"## 结论: 请求修改", f"## 快照: {snap}", ""]
for i in range(1, 7):
    lines += [f"### [R{i}] 次要措辞微调 {i}", "- 严重度: minor", "- 依据: §1", "- 影响: 微小", "- 建议: 微调", ""]
lines += [
    "### [R9] WebGL2 在 Safari 上下文丢失后的恢复机制缺失",
    "- 严重度: blocker",
    "- 依据: AuroraCanvas",
    "- 影响: 崩溃",
    "- 建议: 处理 webglcontextlost",
]
print("\\n".join(lines))
""",
        )
        cfg1 = self.base / "cfg17_1.json"
        cfg1.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(r1_script)]}},
        }), encoding="utf-8")
        cfg2 = self.base / "cfg17_2.json"
        cfg2.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(r2_script)]}},
        }), encoding="utf-8")

        # Round 1: mark item as 不触达 -> freezes as D1
        o1 = json.loads(run_board(["open", "docs/sessions/plans/input-validation.md", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg1)], state_home=self.state_home, cwd=self.repo).stdout)
        bid = o1["board_id"]
        bdir = Path(o1["board_dir"])
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)
        v1 = bdir / "round-01/verdict.md"
        v1.write_text(
            v1.read_text(encoding="utf-8")
            .replace("- 裁决: 待填写", "- 裁决: 不触达")
            .replace("- 理由类别: 无", "- 理由类别: 修复成本高于风险且风险已记录")
            .replace("- 说明: 待填写", "- 说明: 静态背景无需热恢复"),
            encoding="utf-8",
        )
        self.assertEqual(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)
        self.assertIn("### [D1]", (bdir / "deferred.md").read_text(encoding="utf-8"))

        # Round 2: 6 minor items before [R9] blocker rewording D1
        run_board(["open", "docs/sessions/plans/input-validation.md", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg2)], state_home=self.state_home, cwd=self.repo)
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        col2 = json.loads(run_board(["collect", bid], state_home=self.state_home, cwd=self.repo).stdout)

        # Sort-before-truncate kept the 9th-position blocker + capped minor at 3 + saved 3 overflow items!
        self.assertEqual(col2["blocking_count"], 1)
        self.assertEqual(col2["non_blocking_count"], 3)
        self.assertEqual(col2["overflow_count"], 3)

        inbox2_txt = (bdir / "round-02/inbox.md").read_text(encoding="utf-8")
        self.assertIn("疑似重复 `D1`", inbox2_txt)
        self.assertIn("## 超额未计入（存档备查）", inbox2_txt)

        # Author marks `重复 D1` -> check passes as converged without modifying the plan!
        v2 = bdir / "round-02/verdict.md"
        v2.write_text(v2.read_text(encoding="utf-8").replace("- 裁决: 待填写", "- 裁决: 重复 D1"), encoding="utf-8")
        r_chk2 = run_board(["check", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_chk2.returncode, 0, r_chk2.stdout + r_chk2.stderr)
        self.assertTrue(json.loads(r_chk2.stdout)["converged"])


if __name__ == "__main__":
    unittest.main()
