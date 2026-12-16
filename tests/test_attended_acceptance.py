"""End-to-end comparative acceptance suite (auto vs attended) covering Issue #21 final spec §4."""

from __future__ import annotations

import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

from tests.test_board_core import REPO_ROOT, init_temp_git_repo, run_board, write_fake_reviewer_script
from tests.test_web_board import http_request


class AttendedComparativeAcceptanceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_acc_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)
        self.reviewer_py = self.base / "reviewer.py"

    def tearDown(self) -> None:
        run_board(["serve", "--stop"], state_home=self.state_home, cwd=self.repo)
        self._tmp.cleanup()

    def _make_cfg(self, *, model: str = "claude-opus-5-5") -> Path:
        cfg = self.base / f"cfg-{model}.json"
        cfg.write_text(
            json.dumps({
                "default_seats": ["s1"],
                "fallback_seats": [],
                "default_max_retries": 0,
                "seats": {
                    "s1": {
                        "kind": "command",
                        "model": model,
                        "egress": "none",
                        "argv": [sys.executable, str(self.reviewer_py)],
                    }
                },
            }),
            encoding="utf-8",
        )
        return cfg

    def cli(
        self,
        *args: str,
        rc: int = 0,
        session: str | None = "owner-acc",
        extra_env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> dict | None:
        env: dict[str, str] = {"REVIEW_BOARD_NO_BROWSER": "1"}
        if session is not None:
            env["CODEX_THREAD_ID"] = session
        if extra_env:
            env.update(extra_env)
        res = run_board(list(args), state_home=self.state_home, cwd=self.repo, extra_env=env, input_text=input_text)
        self.assertEqual(res.returncode, rc, f"args={args}\nstdout={res.stdout}\nstderr={res.stderr}")
        return json.loads(res.stdout) if (res.stdout.strip().startswith("{")) else None

    def test_01_side_by_side_minor_only_waits_once_in_attended_and_excludes_processed_from_backlog(self) -> None:
        """Compare `auto` vs `attended` on identical minor+overflow report: attended waits once, processed excluded from backlog."""
        items_lines = []
        for idx in range(1, 6):
            items_lines.append(
                f"### [R{idx}] 非阻塞建议 {idx}\n"
                f"- 严重度: minor\n"
                f"- 依据: src/app.py:1\n"
                f"- 影响: 可读性 {idx}\n"
                f"- 建议: 微调 {idx}\n"
            )
        joined_md = "\n".join(items_lines)
        write_fake_reviewer_script(
            self.reviewer_py,
            f"""
snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)
print(f'## 结论: 通过\\n## 快照: {{snap}}\\n')
print({joined_md!r})
""",
        )
        cfg = self._make_cfg()
        plan = "site/sessions/plans/2026-11-28-theme-switching.md"

        # 1) Unattended (`auto`) settles directly without waiting; all 3 kept minors enter backlog.md
        op_auto = self.cli("open", plan, "--id", "cmp-minor-auto", "--wakeup", "wait", "--reviewers-config", str(cfg))
        assert op_auto is not None
        bid_a = op_auto["board_id"]
        self.assertIsNotNone(op_auto["board_url"])
        self.cli("dispatch", bid_a, "--poll-interval", "0.05")
        col_a = self.cli("collect", bid_a)
        assert col_a is not None
        self.assertFalse(col_a["awaiting_release"])
        self.assertEqual(col_a["non_blocking_count"], 3)
        self.assertEqual(col_a["overflow_count"], 2)
        chk_a = self.cli("check", bid_a, rc=0)
        assert chk_a is not None and chk_a["converged"]
        cls_a = self.cli("close", bid_a)
        assert cls_a is not None and cls_a["converged"]
        backlog_a = (Path(op_auto["board_dir"]) / "backlog.md").read_text(encoding="utf-8")
        for kept in ("r01-seat01-R1", "r01-seat01-R2", "r01-seat01-R3"):
            self.assertIn(kept, backlog_a)

        # 2) Attended (`attended`) on the EXACT same report blocks check/close once until human release
        op_att = self.cli(
            "open", plan, "--id", "cmp-minor-attended", "--attended", "--wakeup", "wait", "--reviewers-config", str(cfg)
        )
        assert op_att is not None
        bid_h = op_att["board_id"]
        bdir_h = Path(op_att["board_dir"])
        self.cli("dispatch", bid_h, "--poll-interval", "0.05")
        col_h = self.cli("collect", bid_h)
        assert col_h is not None
        self.assertTrue(col_h["awaiting_release"])
        chk_blocked = self.cli("check", bid_h, rc=1)
        assert chk_blocked is not None
        self.assertEqual(chk_blocked["status"], "awaiting_release")
        self.cli("close", bid_h, rc=1)

        # Author submits analysis; user adopts R1, rejects overflow R4 on web board, leaves R2/R3/R5 archived
        an = self.cli("analyze", bid_h, "--round", "1", input_text=json.dumps({"groups": []}))
        assert an is not None
        origin = op_att["board_url"].split("/board/")[0]
        proj = json.loads(http_request(f"{origin}/api/boards/{bid_h}", headers={"X-Review-Board": "1"})[2])
        st_post, _, saved_raw = http_request(
            f"{origin}/api/boards/{bid_h}/rounds/1/draft",
            method="POST",
            headers={"Origin": origin, "Content-Type": "application/json", "X-Review-Board": "1"},
            json_body={
                "scope": proj["scope"],
                "version": proj["draft"]["version"],
                "choice_updates": {"r01-seat01-R1": "采纳", "r01-seat01-R4": "驳回"},
                "note_updates": {"r01-seat01-R1": "顺手调整文案", "r01-seat01-R4": "无需改动"},
            },
        )
        self.assertEqual(st_post, 200, saved_raw)
        v_saved = json.loads(saved_raw)["version"]

        # User confirms -> author releases, updates plan doc for minor R1, fills explanations, settles without forced extra round!
        self.cli("release", bid_h, "--round", "1", "--draft-version", str(v_saved), "--analysis-version", "1")
        (self.repo / plan).write_text("# Theme Plan\n\n## §1 Overview\nRefined wording per R1.\n", encoding="utf-8")
        vpath_h = bdir_h / "round-01/verdict.md"
        vpath_h.write_text(
            vpath_h.read_text(encoding="utf-8").replace("- 说明: 待填写", "- 说明: §1 已按确认结果处理"),
            encoding="utf-8",
        )
        cls_h = self.cli("close", bid_h)
        assert cls_h is not None and cls_h["converged"]

        # Re-running collect + close is idempotent: R1 & R4 recorded once in history.md and absent from backlog.md
        self.cli("collect", bid_h)
        self.cli("close", bid_h)
        history_h = (bdir_h / "history.md").read_text(encoding="utf-8")
        backlog_h = (bdir_h / "backlog.md").read_text(encoding="utf-8")
        self.assertEqual(history_h.count("r01-seat01-R1"), 1)
        self.assertEqual(history_h.count("r01-seat01-R4"), 1)
        self.assertNotIn("r01-seat01-R1", backlog_h)
        self.assertNotIn("r01-seat01-R4", backlog_h)
        self.assertIn("r01-seat01-R2", backlog_h)
        self.assertIn("r01-seat01-R3", backlog_h)

    def test_02_side_by_side_zero_findings_and_all_failed_seats(self) -> None:
        """Neither mode waits when there are zero findings; all-failed seats remain incomplete in both modes."""
        cfg = self._make_cfg()
        plan = "site/sessions/plans/2026-11-28-theme-switching.md"

        # A) Zero findings -> neither waits
        write_fake_reviewer_script(
            self.reviewer_py,
            r"""
snap = re.search(r'snapshot_id:\s*(\S+)', sys.stdin.read()).group(1)
print(f'## 结论: 通过\n## 快照: {snap}')
""",
        )
        for mode_flags, alias in (([], "zero-auto"), (["--attended"], "zero-attended")):
            op = self.cli("open", plan, "--id", alias, *mode_flags, "--wakeup", "wait", "--reviewers-config", str(cfg))
            assert op is not None
            bid = op["board_id"]
            self.cli("dispatch", bid, "--poll-interval", "0.05")
            col = self.cli("collect", bid)
            assert col is not None
            self.assertFalse(col["awaiting_release"])
            self.assertTrue(self.cli("close", bid)["converged"])

        # B) All seats failed -> both stay `incomplete` (rc=2) and never pass
        write_fake_reviewer_script(self.reviewer_py, "sys.stderr.write('boom\\n'); sys.exit(2)")
        for mode_flags, alias in (([], "fail-auto"), (["--attended"], "fail-attended")):
            op = self.cli("open", plan, "--id", alias, *mode_flags, "--wakeup", "wait", "--reviewers-config", str(cfg))
            assert op is not None
            bid = op["board_id"]
            self.cli("dispatch", bid, "--poll-interval", "0.05")
            col = self.cli("collect", bid)
            assert col is not None
            self.assertFalse(col["awaiting_release"])
            chk = self.cli("check", bid, rc=2)
            assert chk is not None
            self.assertEqual(chk["status"], "incomplete")
            self.cli("close", bid, rc=2)

    def test_03_side_by_side_code_missing_quorum_and_head_changed(self) -> None:
        """Compare `auto` vs `attended` in `--code` mode for missing independent quorum and post-review HEAD change."""
        # Create feature branch with a code change commit A
        subprocess.run(["git", "-C", str(self.repo), "checkout", "-b", "feat/demo"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (self.repo / "src/app.py").write_text("def add(a: int, b: int) -> int:\n    return int(a) + int(b)\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "src/app.py"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "feat: cast ints"], check=True, stdout=subprocess.PIPE)
        sha_a = subprocess.run(
            ["git", "-C", str(self.repo), "rev-parse", "HEAD"], check=True, text=True, stdout=subprocess.PIPE
        ).stdout.strip()

        cfg = self._make_cfg(model="claude-opus-5-5")
        write_fake_reviewer_script(
            self.reviewer_py,
            r"""
snap = re.search(r'snapshot_id:\s*(\S+)', sys.stdin.read()).group(1)
print(f'## 结论: 通过\n## 快照: {snap}\n### [R1] 小提示\n- 严重度: minor\n- 依据: src/app.py:2\n- 影响: 轻微\n- 建议: 保持')
""",
        )

        # 1) Same-vendor author (`claude`) -> `missing_independent_quorum` in BOTH modes
        for mode_flags, alias in (([], "quorum-auto"), (["--attended"], "quorum-attended")):
            op = self.cli(
                "open",
                "--code",
                "--base",
                "main",
                "--head",
                "HEAD",
                "--id",
                alias,
                "--author-cli",
                "claude",
                "--author-model",
                "claude-opus-5-5",
                *mode_flags,
                "--wakeup",
                "wait",
                "--reviewers-config",
                str(cfg),
                session=None,
            )
            assert op is not None
            bid = op["board_id"]
            tok = op.get("author_gate_token")
            self.cli("dispatch", bid, "--poll-interval", "0.05", session=None)
            self.cli("collect", bid, session=None)
            if mode_flags:
                assert tok is not None
                dr = self.cli("draft", bid, "--round", "1", session=None)
                assert dr is not None
                self.cli("release", bid, "--round", "1", "--draft-version", str(dr["draft"]["version"]), "--gate-token", tok, session=None)
            cls = self.cli("close", bid, session=None)
            assert cls is not None
            self.assertEqual(cls["check_status"], "missing_independent_quorum")
            self.assertFalse(cls["converged"])
            cr_md = Path(cls["cr_summary_md"]).read_text(encoding="utf-8")
            self.assertNotIn("总体结论: 独立 CR 通过", cr_md)

        # 2) Independent author (`codex` / OpenAI) reviews commit A, then commit B changes HEAD -> `新提交尚待复审` in BOTH modes
        op_a = self.cli(
            "open", "--code", "--base", "main", "--head", "HEAD", "--id", "head-auto",
            "--author-cli", "codex", "--author-model", "gpt-6.3-astra", "--wakeup", "wait", "--reviewers-config", str(cfg),
        )
        op_h = self.cli(
            "open", "--code", "--base", "main", "--head", "HEAD", "--id", "head-attended",
            "--author-cli", "codex", "--author-model", "gpt-6.3-astra", "--attended", "--wakeup", "wait", "--reviewers-config", str(cfg),
        )
        assert op_a is not None and op_h is not None
        for bid in (op_a["board_id"], op_h["board_id"]):
            self.cli("dispatch", bid, "--poll-interval", "0.05")
            self.cli("collect", bid)

        dr_h = self.cli("draft", op_h["board_id"], "--round", "1")
        assert dr_h is not None
        self.cli("release", op_h["board_id"], "--round", "1", "--draft-version", str(dr_h["draft"]["version"]))

        # Commit B advances HEAD after snapshot A was reviewed
        (self.repo / "src/app.py").write_text("def add(a: int, b: int) -> int:\n    return int(a) + int(b) + 0\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.repo), "add", "src/app.py"], check=True)
        subprocess.run(["git", "-C", str(self.repo), "commit", "-m", "chore: touch after review"], check=True, stdout=subprocess.PIPE)

        for bid in (op_a["board_id"], op_h["board_id"]):
            cls = self.cli("close", bid)
            assert cls is not None
            cr_text = Path(cls["cr_summary_md"]).read_text(encoding="utf-8")
            self.assertIn(f"reviewed_head_sha: `{sha_a}`", cr_text)
            self.assertIn("总体结论: 新提交尚待复审", cr_text)
            self.assertNotIn("总体结论: 独立 CR 通过", cr_text)

    def test_04_side_by_side_max_rounds_cap(self) -> None:
        """Both `auto` and `attended` enforce `--max-rounds` cap identically after round resolution."""
        cfg = self._make_cfg()
        plan = "site/sessions/plans/2026-11-28-theme-switching.md"
        write_fake_reviewer_script(
            self.reviewer_py,
            r"""
snap = re.search(r'snapshot_id:\s*(\S+)', sys.stdin.read()).group(1)
print(f'## 结论: 请求修改\n## 快照: {snap}\n### [R1] 阻塞缺陷\n- 严重度: major\n- 依据: src/app.py:1\n- 影响: 错误\n- 建议: 修复')
""",
        )

        for mode_flags, alias in (([], "cap-auto"), (["--attended"], "cap-attended")):
            op = self.cli(
                "open", plan, "--id", alias, "--max-rounds", "1", *mode_flags, "--wakeup", "wait", "--reviewers-config", str(cfg)
            )
            assert op is not None
            bid = op["board_id"]
            bdir = Path(op["board_dir"])
            self.cli("dispatch", bid, "--poll-interval", "0.05")
            self.cli("collect", bid)
            if mode_flags:
                self.cli(
                    "analyze",
                    bid,
                    "--round",
                    "1",
                    input_text=json.dumps({
                        "groups": [{"item_ids": ["r01-seat01-R1"], "recommended_decision": "采纳", "recommendation_note": "修复"}]
                    }),
                )
                dr = self.cli("draft", bid, "--round", "1")
                assert dr is not None
                self.cli("release", bid, "--round", "1", "--draft-version", str(dr["draft"]["version"]), "--analysis-version", "1")
            vpath = bdir / "round-01/verdict.md"
            vpath.write_text(
                vpath.read_text(encoding="utf-8")
                .replace("- 裁决: 待填写", "- 裁决: 采纳")
                .replace("- 说明: 待填写", "- 说明: src/app.py:1 已修复"),
                encoding="utf-8",
            )
            cls = self.cli("close", bid)
            assert cls is not None
            self.assertEqual(cls["check_status"], "max_rounds_reached")
            self.assertFalse(cls["converged"])
            self.cli("open", plan, "--id", alias, "--wakeup", "wait", "--reviewers-config", str(cfg), rc=1)

    def test_05_sessionless_mode_switch_stale_page_round_history_and_port_fallback_recovery(self) -> None:
        """End-to-end sessionless attended -> stale page 409 -> switch auto preserving choice -> round 1 history & port recovery."""
        cfg = self._make_cfg()
        plan = "site/sessions/plans/2026-11-28-theme-switching.md"
        write_fake_reviewer_script(
            self.reviewer_py,
            r"""
snap = re.search(r'snapshot_id:\s*(\S+)', sys.stdin.read()).group(1)
print(
    f'## 结论: 请求修改\n## 快照: {snap}\n'
    '### [R1] 问题一\n- 严重度: major\n- 依据: src/app.py:1\n- 影响: 异常\n- 建议: 改 A\n\n'
    '### [R2] 问题二\n- 严重度: major\n- 依据: src/app.py:2\n- 影响: 异常\n- 建议: 改 B'
)
""",
        )

        op = self.cli(
            "open", plan, "--id", "e2e-recover", "--author-cli", "claude", "--author-model", "claude-opus-5-5",
            "--attended", "--wakeup", "wait", "--reviewers-config", str(cfg), session=None,
        )
        assert op is not None
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        tok = op["author_gate_token"]
        origin1 = op["board_url"].split("/board/")[0]
        port1 = int(origin1.rsplit(":", 1)[1])

        self.cli("dispatch", bid, "--poll-interval", "0.05", session=None)
        self.cli("collect", bid, session=None)
        self.cli(
            "analyze",
            bid,
            "--round",
            "1",
            "--gate-token",
            tok,
            session=None,
            input_text=json.dumps({
                "groups": [
                    {
                        "item_ids": ["r01-seat01-R1"],
                        "title": "问题一",
                        "verification": "核对第一行",
                        "recommended_decision": "采纳",
                        "snippets": [{"path": "src/app.py", "start_line": 1, "end_line": 2}],
                    },
                    {
                        "item_ids": ["r01-seat01-R2"],
                        "title": "问题二",
                        "verification": "核对第二行",
                        "recommended_decision": "采纳",
                    },
                ]
            }),
        )

        proj = json.loads(http_request(f"{origin1}/api/boards/{bid}", headers={"X-Review-Board": "1"})[2])
        v0 = proj["draft"]["version"]
        post_hdrs = {"Origin": origin1, "Content-Type": "application/json", "X-Review-Board": "1"}

        # User picks `驳回` on R1 via web UI; stale tab writing with old v0 is rejected (409)
        st1, _, raw1 = http_request(
            f"{origin1}/api/boards/{bid}/rounds/1/draft",
            method="POST",
            headers=post_hdrs,
            json_body={
                "scope": proj["scope"],
                "version": v0,
                "choice_updates": {"r01-seat01-R1": "驳回"},
                "note_updates": {"r01-seat01-R1": "用户明确驳回 R1"},
            },
        )
        self.assertEqual(st1, 200, raw1)
        st_stale, _, _ = http_request(
            f"{origin1}/api/boards/{bid}/rounds/1/draft",
            method="POST",
            headers=post_hdrs,
            json_body={"scope": proj["scope"], "version": v0, "choice_updates": {"r01-seat01-R1": "采纳"}},
        )
        self.assertEqual(st_stale, 409)

        # User requests switch to unattended (`auto`): sessionless continuation via `gate_token` preserves R1=`驳回`
        sw = self.cli("mode", bid, "--decision-mode", "auto", "--gate-token", tok, session=None)
        assert sw is not None
        self.assertEqual(sw["preserved_explicit_ids"], ["r01-seat01-R1"])
        proj_auto = json.loads(http_request(f"{origin1}/api/boards/{bid}", headers={"X-Review-Board": "1"})[2])
        self.assertFalse(proj_auto["editable"])

        # Author cannot tamper R1 away from user's `驳回`; fills R1 note & adjudicates R2=`采纳`, then closes Round 1
        vpath = bdir / "round-01/verdict.md"
        vtext = vpath.read_text(encoding="utf-8")
        self.assertIn("### r01-seat01-R1", vtext)
        self.assertIn("- 裁决: 驳回", vtext)
        vpath.write_text(
            vtext.replace("- 裁决: 待填写", "- 裁决: 采纳").replace("- 说明: 待填写", "- 说明: src/app.py:2 已处理"),
            encoding="utf-8",
        )
        self.cli("close", bid, session=None)
        self.assertFalse(Path(op["snapshot_worktree"]).exists())

        # Stop server, occupy port1, reopen Round 2 -> falls back to new port and recovers all Round 1 archived data!
        self.cli("serve", "--stop", session=None)
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(blocker.close)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", port1))
        blocker.listen(1)

        write_fake_reviewer_script(
            self.reviewer_py,
            r"""
snap = re.search(r'snapshot_id:\s*(\S+)', sys.stdin.read()).group(1)
print(f'## 结论: 通过\n## 快照: {snap}')
""",
        )
        op2 = self.cli("open", plan, "--id", "e2e-recover", "--wakeup", "wait", "--reviewers-config", str(cfg), session=None)
        assert op2 is not None
        self.assertEqual(op2["decision_mode"], "auto")
        origin2 = op2["board_url"].split("/board/")[0]
        port2 = int(origin2.rsplit(":", 1)[1])
        self.assertNotEqual(port2, port1)

        r1_hist = json.loads(http_request(f"{origin2}/api/boards/{bid}/rounds/1", headers={"X-Review-Board": "1"})[2])
        self.assertTrue(r1_hist["closed"])
        self.assertIn("def add(a: int, b: int)", r1_hist["cards"][0]["snippets"][0]["content"])
        self.assertEqual(r1_hist["cards"][0]["items"][0]["note"], "用户明确驳回 R1")
        self.assertEqual(r1_hist["cards"][0]["items"][0]["final_verdict"]["decision"], "驳回")

        _, _, html = http_request(op2["board_url"])
        self.assertIn("review-board serve --board", html)

    def test_06_docs_and_skill_cover_attended_commands_and_turn_boundary(self) -> None:
        """Verify SKILL.md, DESIGN.md, and README.md cover the attended workflow, local board, and legacy wakeup rules."""
        skill_md = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        for required in (
            "[review-board:wakeup:<id>:rNN:gG]",
            "--round NN --if-generation G",
            "--retry-failed --wakeup wait",
            "--attended",
            "board_url",
            "analyze",
            "draft",
            "release",
            "mode",
            "serve",
            "awaiting_release",
            "author_gate_token",
        ):
            self.assertIn(required, skill_md)

        design_md = (REPO_ROOT / "DESIGN.md").read_text(encoding="utf-8")
        for required in ("attended", "draft.json", "analysis.json", "127.0.0.1", "X-Review-Board"):
            self.assertIn(required, design_md)

        readme_md = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        for required in ("--attended", "analyze", "release", "mode"):
            self.assertIn(required, readme_md)


if __name__ == "__main__":
    unittest.main()
