"""Regression tests covering Round 10 Repo Guard findings (binary target.diff + base-sensitive worktree snapshot_id, failed Codex wakeup retry on sealed re-dispatch, and rejecting `--replace` on already-ingested late reports)."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

try:
    from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script


class Round10RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_reg10_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_binary_target_diff_and_base_dependent_worktree_snapshot_id(self) -> None:
        """`commits` and `worktree` `target.diff` contain usable `--binary` patches; changing `--base` with fixed HEAD + local edits changes `snapshot_id`."""
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/bin-snap"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        committed_bin = b"\x89PNG\r\n\x1a\n\x00\x01\x02\x03COMMITTED_BIN\xff\x00"
        (self.repo / "src/logo.bin").write_bytes(committed_bin)
        subprocess.run(["git", "-C", str(self.repo), "add", "src/logo.bin"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "add binary logo"], check=True, stdout=subprocess.DEVNULL)

        # 1. `commits` mode: `target.diff` must contain GIT binary patch and apply cleanly onto `main`
        op_c = json.loads(run_board(
            ["open", "--code", "--snapshot", "commits", "--base", "main", "--head", "HEAD", "--id", "bin-commits", "--author-model", "claude-opus-5-5-high"],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        commits_diff = (Path(op_c["board_dir"]) / "round-01/input/target.diff").read_bytes()
        self.assertIn(b"GIT binary patch", commits_diff)

        verify_wt_c = self.base / "verify_commits_apply"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--detach", str(verify_wt_c), "main"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ap_c = subprocess.run(["git", "-C", str(verify_wt_c), "apply", "--binary", "-"], input=commits_diff, capture_output=True)
        self.assertEqual(ap_c.returncode, 0, ap_c.stderr.decode("utf-8", "replace"))
        self.assertEqual((verify_wt_c / "src/logo.bin").read_bytes(), committed_bin)

        # 2. `worktree` mode: keep HEAD and local edits (tracked + untracked binary) fixed, vary `--base` (`main` vs `HEAD`)
        untracked_bin = b"\x00\xfe\xfdUNTRACKED_BIN_PAYLOAD\x00\x11"
        (self.repo / "src/app.py").write_text("LOCAL_EDIT = True\n", encoding="utf-8")
        (self.repo / "src/extra.bin").write_bytes(untracked_bin)

        op_w_main = json.loads(run_board(
            ["open", "--code", "--snapshot", "worktree", "--base", "main", "--id", "wt-base-main", "--author-model", "claude-opus-5-5-high"],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        op_w_head = json.loads(run_board(
            ["open", "--code", "--snapshot", "worktree", "--base", "HEAD", "--id", "wt-base-head", "--author-model", "claude-opus-5-5-high"],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)

        diff_w_main = (Path(op_w_main["board_dir"]) / "round-01/input/target.diff").read_bytes()
        diff_w_head = (Path(op_w_head["board_dir"]) / "round-01/input/target.diff").read_bytes()
        self.assertNotEqual(diff_w_main, diff_w_head)
        self.assertNotEqual(op_w_main["snapshot_id"], op_w_head["snapshot_id"])
        self.assertIn(b"GIT binary patch", diff_w_main)
        self.assertIn(b"GIT binary patch", diff_w_head)

        # Verify `diff_w_main` applies cleanly onto `main` reproducing BOTH `logo.bin` and `extra.bin`!
        verify_wt_m = self.base / "verify_wt_main_apply"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--detach", str(verify_wt_m), "main"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        ap_w = subprocess.run(["git", "-C", str(verify_wt_m), "apply", "--binary", "-"], input=diff_w_main, capture_output=True)
        self.assertEqual(ap_w.returncode, 0, ap_w.stderr.decode("utf-8", "replace"))
        self.assertEqual((verify_wt_m / "src/logo.bin").read_bytes(), committed_bin)
        self.assertEqual((verify_wt_m / "src/extra.bin").read_bytes(), untracked_bin)

    def test_02_failed_codex_wakeup_retries_once_on_sealed_redispatch(self) -> None:
        """If first `codex queue` fails (`triggered=False`, receiver empty), re-running `dispatch` on sealed round retries once and persists `triggered=True`."""
        codex_home = self.base / "codex_home_retry"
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

        attempts_log = self.base / "wake_attempts.log"
        fail_once_flag = self.base / "failed_once.marker"
        flaky_codex = self.base / "flaky_codex_queue.py"
        flaky_codex.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sqlite3, sys, uuid\n"
            "args = sys.argv[1:]\n"
            "if args and args[0] == 'queue':\n"
            f"    open({str(attempts_log)!r}, 'a').write('attempt\\n')\n"
            f"    if not os.path.exists({str(fail_once_flag)!r}):\n"
            f"        open({str(fail_once_flag)!r}, 'w').write('1')\n"
            "        sys.stderr.write('transient daemon socket error\\n')\n"
            "        sys.exit(1)\n"
            "    th = args[args.index('--thread') + 1]\n"
            "    msg = args[args.index('--message') + 1]\n"
            "    c = sqlite3.connect(os.path.join(os.environ['CODEX_HOME'], 'queue_1.sqlite'))\n"
            "    c.execute('INSERT INTO queued_items VALUES (?, ?, ?, 1, 0, 0)', (str(uuid.uuid4()), th, json.dumps({'message': msg})))\n"
            "    c.commit(); c.close()\n"
            "    sys.exit(0)\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        flaky_codex.chmod(0o755)

        passer = write_fake_reviewer_script(
            self.base / "pass_wretry.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_wretry.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex_s"],
            "fallback_seats": [],
            "seats": {"codex_s": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        op = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "wake-retry", "--author-cli", "codex", "--author-session", "th-retry-1", "--author-model", "gpt-6.3-astra", "--seats", "codex_s", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]
        extra = {"CODEX_HOME": str(codex_home), "REVIEW_BOARD_CODEX_BIN": str(flaky_codex)}

        # 1st dispatch: seals round, wakeup fails (`triggered == False`)
        d1 = json.loads(run_board(["dispatch", bid, "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo, extra_env=extra).stdout)
        self.assertTrue(d1["sealed"])
        self.assertFalse(d1["wakeup"]["triggered"])
        self.assertEqual(len(attempts_log.read_text(encoding="utf-8").splitlines()), 1)

        # 2nd dispatch on sealed round: retries failed wakeup and succeeds (`triggered == True`)
        d2 = json.loads(run_board(["dispatch", bid, "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo, extra_env=extra).stdout)
        self.assertTrue(d2["wakeup"]["triggered"])
        self.assertEqual(len(attempts_log.read_text(encoding="utf-8").splitlines()), 2)

        # 3rd dispatch: wakeup is now `triggered == True` -> zero extra calls!
        d3 = json.loads(run_board(["dispatch", bid, "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo, extra_env=extra).stdout)
        self.assertTrue(d3["wakeup"]["triggered"])
        self.assertEqual(len(attempts_log.read_text(encoding="utf-8").splitlines()), 2)

    def test_03_ingested_late_report_rejects_submit_replace(self) -> None:
        """Before next round opens, `submit --replace` on `late/` succeeds; once next round ingests `late/`, `submit --replace` is rejected (`rc=2`)."""
        blocker_seat = write_fake_reviewer_script(
            self.base / "blocker_late.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 请求修改\\n## 快照: {snap}\\n\\n### [R1] 需补校验\\n- 严重度: major\\n- 证据: doc:1\\n- 影响: i\\n- 建议: s')",
        )
        cfg = self.base / "cfg_late_ing.json"
        cfg.write_text(json.dumps({
            "default_seats": ["s1"],
            "fallback_seats": [],
            "seats": {"s1": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(blocker_seat)]}},
        }), encoding="utf-8")

        op1 = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "late-ingest-guard", "--author-model", "claude-opus-5-5-high", "--seats", "s1", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op1["board_id"]
        bdir = Path(op1["board_dir"])

        # Seal Round 1 first, then join Round 1 (gets a `late` ticket)
        run_board(["dispatch", bid, "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo)
        jn_late = json.loads(run_board(["join", bid, "--as", "late-b", "--model", "gemini-4-carbon-high"], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual(jn_late["mode"], "late")
        late_ticket = jn_late["ticket"]

        s_v1 = run_board(
            ["submit", "--ticket", late_ticket],
            state_home=self.state_home,
            cwd=self.repo,
            input_text=f"## 结论: 通过\n## 快照: {op1['snapshot_id']}\n",
        )
        self.assertEqual(s_v1.returncode, 0, s_v1.stderr)

        # Before Round 2 opens, `--replace` is allowed
        s_v2 = run_board(
            ["submit", "--ticket", late_ticket, "--replace"],
            state_home=self.state_home,
            cwd=self.repo,
            input_text=f"## 结论: 请求修改\n## 快照: {op1['snapshot_id']}\n\n### [L1] V2 late note\n- 严重度: minor\n- 证据: e\n- 影响: i\n- 建议: s\n",
        )
        self.assertEqual(s_v2.returncode, 0, s_v2.stderr)

        # Settle & close Round 1, then open Round 2 (ingesting `round-01/late/seat-late-01.md`)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)
        vpath = bdir / "round-01/verdict.md"
        vtxt = vpath.read_text(encoding="utf-8").replace("裁决: 待填写", "裁决: 采纳").replace("说明: 待填写", "说明: 已修")
        vpath.write_text(vtxt, encoding="utf-8")
        self.assertEqual(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)

        op2 = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "late-ingest-guard", "--author-model", "claude-opus-5-5-high", "--seats", "s1", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        self.assertEqual(op2["round"], 2)
        self.assertIn("V2 late note", Path(op2["request_md"]).read_text(encoding="utf-8"))

        # Now that Round 2 has ingested `round-01/late/seat-late-01.md`, `submit --replace` MUST fail with rc=2!
        s_v3 = run_board(
            ["submit", "--ticket", late_ticket, "--replace"],
            state_home=self.state_home,
            cwd=self.repo,
            input_text=f"## 结论: 通过\n## 快照: {op1['snapshot_id']}\n",
        )
        self.assertEqual(s_v3.returncode, 2)
        self.assertIn("已被后续轮次带入", s_v3.stderr)
        self.assertIn("V2 late note", (bdir / "round-01/late/seat-late-01.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
