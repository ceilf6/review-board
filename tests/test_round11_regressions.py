"""Regression tests covering Round 11 Repo Guard findings (anchored contract headers + fence/quote stripping, post-seal done-seat submit guard, multi-line verdict notes, relative skip_dirs in self-scan, and superseded inflight attempt cleanup + diagnostic archive)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from rb_lib.parser import parse_review_markdown  # noqa: E402
from rb_lib.privacy import scan_repository_files  # noqa: E402

try:
    from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script


class Round11RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_reg11_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_anchored_contract_header_rejects_preamble_and_ignores_fenced_or_quoted_examples(self) -> None:
        """Preamble or duplicate `## 结论:` is rejected as `incomplete`; fenced/blockquoted examples inside body never override verdict or inject fake items."""
        snap = "docs-r01-abcdef123456"

        # 1. Preamble prose before `## 结论:` -> incomplete
        p_preamble = parse_review_markdown(
            f"下面给出我的评审结论：\n\n## 结论: 通过\n## 快照: {snap}\n",
            expected_snapshot_id=snap,
            round_num=1,
            seat_id="seat-01",
            seat_label="codex",
        )
        self.assertEqual(p_preamble["seat_state"], "incomplete")

        # 2. Exact Repo Guard reproducer: example `## 结论: 通过` followed by real `## 结论: 需人工判断` -> incomplete (never `valid-pass`!)
        p_dup = parse_review_markdown(
            f"## 结论: 通过\n## 快照: {snap}\n\n以上是错误示例，真实结论如下：\n## 结论: 需人工判断\n## 快照: {snap}\n\n### [R1] 范围取舍\n- 严重度: out-of-scope\n- 依据: e\n- 影响: i\n- 建议: s\n",
            expected_snapshot_id=snap,
            round_num=1,
            seat_id="seat-01",
            seat_label="codex",
        )
        self.assertEqual(p_dup["seat_state"], "incomplete")
        self.assertEqual(p_dup["reason"], "duplicate_contract_header")

        # 3. Anchored `## 结论: 需人工判断` with fenced code block & blockquote containing `## 结论: 通过` and `### [FAKE]` -> valid-judgment with ONLY real [R1]
        p_fenced = parse_review_markdown(
            f"\ufeff\n## 结论: 需人工判断\n## 快照: {snap}\n\n"
            "> ## 结论: 通过\n"
            "```markdown\n"
            "## 结论: 通过\n"
            f"## 快照: {snap}\n"
            "### [FAKE] 代码块里的示例条目\n"
            "- 严重度: blocker\n"
            "```\n\n"
            "### [R1] 真实产品取舍项\n"
            "- 严重度: out-of-scope\n"
            "- 依据: plan.md:12\n"
            "- 影响: 需确认边界\n"
            "- 建议: 由站主裁决\n",
            expected_snapshot_id=snap,
            round_num=1,
            seat_id="seat-01",
            seat_label="codex",
        )
        self.assertEqual(p_fenced["seat_state"], "valid-judgment")
        self.assertEqual(p_fenced["verdict"], "需人工判断")
        self.assertEqual([it["local_id"] for it in p_fenced["items"]], ["R1"])

    def test_02_sealed_round_rejects_submit_from_already_done_interactive_seat(self) -> None:
        """An interactive seat that already submitted (`done`) before seal cannot write into `late/` after seal."""
        passer = write_fake_reviewer_script(
            self.base / "pass_done_guard.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_done_guard.json"
        cfg.write_text(json.dumps({
            "default_seats": ["s1"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"s1": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        op = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "done-late-guard", "--author-model", "claude-opus-5-5-high", "--seats", "s1", "--expect", "1", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]
        bdir = Path(op["board_dir"])

        jn = json.loads(run_board(["join", bid, "--as", "ext-peer", "--model", "gemini-4-carbon-high"], state_home=self.state_home, cwd=self.repo).stdout)
        ticket = jn["ticket"]
        sid = jn["seat_id"]

        sub1 = run_board(
            ["submit", "--ticket", ticket],
            state_home=self.state_home,
            cwd=self.repo,
            input_text=f"## 结论: 通过\n## 快照: {op['snapshot_id']}\n",
        )
        self.assertEqual(sub1.returncode, 0, sub1.stderr)

        # Dispatch seals the round with both s1 and ext-peer `done`
        disp = json.loads(run_board(["dispatch", bid, "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertTrue(disp["sealed"])
        self.assertTrue((bdir / f"round-01/reviews/{sid}.md").is_file())

        # Post-seal submit with the same ticket MUST fail (both without and with `--replace`) and NEVER create `late/<sid>.md`!
        for extra_flags in ([], ["--replace"]):
            post = run_board(
                ["submit", "--ticket", ticket, *extra_flags],
                state_home=self.state_home,
                cwd=self.repo,
                input_text=f"## 结论: 请求修改\n## 快照: {op['snapshot_id']}\n\n### [R1] sneak\n- 严重度: major\n- 依据: e\n- 影响: i\n- 建议: s\n",
            )
            self.assertEqual(post.returncode, 2)
        self.assertFalse((bdir / f"round-01/late/{sid}.md").exists())

    def test_03_multiline_verdict_note_survives_collect_and_close_into_ledgers(self) -> None:
        """Multi-line `- 说明:` in `verdict.md` is preserved intact across `collect` and `close` into `history.md` and `deferred.md`."""
        two_issues = write_fake_reviewer_script(
            self.base / "two_issues_ml.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(\n"
            "    f'## 结论: 请求修改\\n## 快照: {snap}\\n\\n'\n"
            "    '### [R1] 第一项\\n- 严重度: major\\n- 依据: a:1\\n- 影响: i1\\n- 建议: s1\\n\\n'\n"
            "    '### [R2] 第二项\\n- 严重度: blocker\\n- 依据: b:2\\n- 影响: i2\\n- 建议: s2'\n"
            ")",
        )
        cfg = self.base / "cfg_ml.json"
        cfg.write_text(json.dumps({
            "default_seats": ["s1"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"s1": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(two_issues)]}},
        }), encoding="utf-8")

        op = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "multiline-verdict", "--author-model", "claude-opus-5-5-high", "--seats", "s1", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        run_board(["dispatch", bid, "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)

        vpath = bdir / "round-01/verdict.md"
        custom_verdict = (
            "### r01-seat01-R2\n"
            "- 裁决: 驳回\n"
            "- 理由类别: 无\n"
            "- 说明: 第一行驳回依据\n"
            "  第二行补充代码行号核对\n"
            "  第三行回归验证结果\n\n"
            "### r01-seat01-R1\n"
            "- 裁决: 不触达\n"
            "- 理由类别: 无可达代码路径\n"
            "- 说明: 冻结理由第一行\n"
            "  冻结理由第二行详细路径分析\n"
        )
        vpath.write_text(custom_verdict, encoding="utf-8")

        # Re-run `collect` and `close`: multi-line notes MUST survive round-trip in verdict.md, history.md, and deferred.md!
        self.assertEqual(run_board(["collect", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)
        v_after_collect = vpath.read_text(encoding="utf-8")
        self.assertIn("第二行补充代码行号核对", v_after_collect)
        self.assertIn("第三行回归验证结果", v_after_collect)
        self.assertIn("冻结理由第二行详细路径分析", v_after_collect)

        self.assertEqual(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)
        v_after_close = vpath.read_text(encoding="utf-8")
        self.assertIn("第三行回归验证结果", v_after_close)
        history_txt = (bdir / "history.md").read_text(encoding="utf-8")
        deferred_txt = (bdir / "deferred.md").read_text(encoding="utf-8")
        self.assertIn("第三行回归验证结果", history_txt)
        self.assertIn("冻结理由第二行详细路径分析", deferred_txt)

    def test_04_self_scan_under_sessions_or_node_modules_parent_path_still_catches_leaks(self) -> None:
        """A repository checked out inside a parent directory named `sessions` or `node_modules` still scans real files and catches leaks."""
        tricky_repo = self.base / "sessions" / "node_modules" / "checked_out_repo"
        tricky_repo.mkdir(parents=True, exist_ok=True)
        leak_key = "DEPLOY_" + "HOST"
        leak_ip = ".".join(["8", "8", "4", "4"])
        (tricky_repo / "config.env.example").write_text(f"{leak_key}={leak_ip}\n", encoding="utf-8")
        # Internal `sessions/` inside `tricky_repo` IS still skipped
        (tricky_repo / "sessions").mkdir()
        (tricky_repo / "sessions/ignored.txt").write_text(f"{leak_key}={leak_ip}\n", encoding="utf-8")

        hits = scan_repository_files(tricky_repo)
        self.assertGreaterEqual(len(hits), 1)
        self.assertEqual({h["source"] for h in hits}, {"config.env.example"})

        cli_scan = run_board(["self-scan", str(tricky_repo)], state_home=self.state_home, cwd=tricky_repo)
        self.assertEqual(cli_scan.returncode, 1)

    def test_05_retry_archives_diagnostics_and_cleans_superseded_inflight_attempt_dirs(self) -> None:
        """`dispatch --retry-failed` archives Attempt 1 diagnostics into `logs/` and leaves zero superseded directories in `inflight/`."""
        once_flag = self.base / "attempt1_failed.flag"
        retry_seat = write_fake_reviewer_script(
            self.base / "retry_clean_seat.py",
            f"if not os.path.exists({str(once_flag)!r}):\n"
            f"    open({str(once_flag)!r}, 'w').write('1')\n"
            "    sys.stderr.write('ATTEMPT_ONE_DIAGNOSTIC_STDERR\\n')\n"
            "    sys.exit(1)\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg_retry_clean.json"
        cfg.write_text(json.dumps({
            "default_seats": ["s1"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"s1": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(retry_seat)]}},
        }), encoding="utf-8")

        op = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "retry-stage-clean", "--author-model", "claude-opus-5-5-high", "--seats", "s1", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]
        bdir = Path(op["board_dir"])

        d1 = json.loads(run_board(["dispatch", bid, "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual(d1["seats"][0]["status"], "failed")
        rdata1 = json.loads((bdir / "round-01/round.json").read_text(encoding="utf-8"))
        att1 = rdata1["seats"][0]["attempt_id"]

        d2 = json.loads(run_board(["dispatch", bid, "--retry-failed", "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual(d2["seats"][0]["status"], "done")

        inflight_round = self.state_home / "inflight" / bid / "round-01"
        if inflight_round.exists():
            self.assertEqual(list(inflight_round.iterdir()), [])

        # Attempt 1 stderr was archived before cleanup (either as seat-01.stderr.log during seal #1 or <att1>.stderr.log on retry)
        logs_dir = bdir / "round-01/logs"
        archived_texts = "\n".join(p.read_text(encoding="utf-8") for p in logs_dir.glob("*.stderr.log"))
        self.assertIn("ATTEMPT_ONE_DIAGNOSTIC_STDERR", archived_texts)
        _ = att1


if __name__ == "__main__":
    unittest.main()
