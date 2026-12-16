"""Unit tests for attended (human-gated) review state machine, analysis/draft ledgers, and settlement gate."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script


class AttendedTestMixin:
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_attended_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)
        self.queue_log = self.base / "queue.log"
        self.fake_codex = write_fake_reviewer_script(
            self.base / "fake_codex.py",
            f"""
assert sys.argv[1] == 'queue' and '--resume' in sys.argv
with open({str(self.queue_log)!r}, 'a', encoding='utf-8') as fh:
    print(sys.argv[sys.argv.index('--message') + 1], file=fh)
""",
        )
        self.reviewer_py = self.base / "reviewer.py"
        self._set_reviewer_pass()
        self.cfg_path = self.base / "reviewers.json"
        self.cfg_path.write_text(
            json.dumps({
                "default_seats": ["s1"],
                "fallback_seats": [],
                "default_max_retries": 0,
                "seats": {
                    "s1": {
                        "kind": "command",
                        "model": "claude-opus-5-5",
                        "egress": "none",
                        "argv": [sys.executable, str(self.reviewer_py)],
                    }
                },
            }),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _set_reviewer_pass(self) -> None:
        write_fake_reviewer_script(
            self.reviewer_py,
            r"""
snap = re.search(r'snapshot_id:\s*(\S+)', sys.stdin.read()).group(1)
print(f'## 结论: 通过\n## 快照: {snap}')
""",
        )

    def _set_reviewer_items(self, verdict: str, items_md: str) -> None:
        write_fake_reviewer_script(
            self.reviewer_py,
            f"""
snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)
print(f'## 结论: {verdict}\\n## 快照: {{snap}}\\n')
print({items_md!r})
""",
        )

    def cli(
        self,
        *args: str,
        rc: int = 0,
        session: str | None = "owner-sess",
        extra_env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> dict | None:
        env = {
            "REVIEW_BOARD_CODEX_BIN": str(self.fake_codex),
            "CODEX_HOME": str(self.base / "codex_home"),
            "REVIEW_BOARD_NO_BROWSER": "1",
        }
        if session is not None:
            env["CODEX_THREAD_ID"] = session
        if extra_env:
            env.update(extra_env)
        res = run_board(list(args), state_home=self.state_home, cwd=self.repo, extra_env=env, input_text=input_text)
        self.assertEqual(res.returncode, rc, f"args={args}\nstdout={res.stdout}\nstderr={res.stderr}")
        return json.loads(res.stdout) if (rc == 0 or res.stdout.strip().startswith("{")) else None

    def open_plan(self, *extra: str, session: str | None = "owner-sess", rc: int = 0) -> dict | None:
        return self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "att-demo",
            "--author-cli",
            "codex",
            "--author-model",
            "gpt-6.3-astra",
            "--reviewers-config",
            str(self.cfg_path),
            *extra,
            rc=rc,
            session=session,
        )

class AttendedGateTests(AttendedTestMixin, unittest.TestCase):
    def test_01_default_auto_and_attended_inheritance_independent_of_wakeup(self) -> None:
        op_auto = self.open_plan("--wakeup", "wait")
        assert op_auto is not None
        self.assertEqual(op_auto["decision_mode"], "auto")
        self.assertEqual(op_auto["wakeup_mode"], "wait")
        bid = op_auto["board_id"]
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        col_auto = self.cli("collect", bid)
        assert col_auto is not None
        self.assertEqual(col_auto["decision_mode"], "auto")
        self.assertFalse(col_auto["awaiting_release"])
        self.cli("close", bid)

        # Conflicting flags rejected
        self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "conflict-board",
            "--attended",
            "--decision-mode",
            "auto",
            "--reviewers-config",
            str(self.cfg_path),
            rc=2,
        )

        # Open a new attended board (via `human` alias) with queue wakeup and require-clean=2 to test round 2 inheritance
        op_r1 = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "inh-board",
            "--author-cli",
            "codex",
            "--author-model",
            "gpt-6.3-astra",
            "--decision-mode",
            "human",
            "--require-clean",
            "2",
            "--reviewers-config",
            str(self.cfg_path),
        )
        assert op_r1 is not None
        inh_bid = op_r1["board_id"]
        self.assertEqual(op_r1["decision_mode"], "attended")
        self.assertEqual(op_r1["wakeup_mode"], "queue")
        disp_r1 = self.cli("dispatch", inh_bid, "--poll-interval", "0.05")
        assert disp_r1 is not None
        self.assertEqual(disp_r1["decision_mode"], "attended")
        wake_msg = self.queue_log.read_text(encoding="utf-8")
        self.assertIn("人工把关", wake_msg)
        self.assertNotIn("inbox.md", wake_msg)
        self.cli("collect", inh_bid, "--round", "1", "--if-generation", "1")
        self.cli("close", inh_bid)

        # Round 2 omits --decision-mode and switches --wakeup wait -> inherits attended!
        op_r2 = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "inh-board",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
        )
        assert op_r2 is not None
        self.assertEqual(op_r2["round"], 2)
        self.assertEqual(op_r2["decision_mode"], "attended")
        self.assertEqual(op_r2["wakeup_mode"], "wait")

    def test_02_no_findings_settles_normally_while_all_failed_stays_incomplete(self) -> None:
        op = self.open_plan("--attended", "--wakeup", "wait")
        assert op is not None
        bid = op["board_id"]
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        col = self.cli("collect", bid)
        assert col is not None
        self.assertFalse(col["awaiting_release"])
        chk = self.cli("check", bid)
        assert chk is not None
        self.assertTrue(chk["converged"])
        cls = self.cli("close", bid)
        assert cls is not None
        self.assertTrue(cls["converged"])

        # All seats fail -> incomplete (rc=2), never clean
        write_fake_reviewer_script(self.reviewer_py, "sys.exit(1)")
        op_fail = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "att-all-fail",
            "--attended",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
        )
        assert op_fail is not None
        fbid = op_fail["board_id"]
        self.cli("dispatch", fbid, "--poll-interval", "0.05")
        self.cli("collect", fbid)
        chk_f = self.cli("check", fbid, rc=2)
        assert chk_f is not None
        self.assertEqual(chk_f["status"], "incomplete")
        self.cli("close", fbid, rc=2)

    def test_03_minor_only_requires_release_and_blocks_check_and_close_without_disk_mutation(self) -> None:
        self._set_reviewer_items(
            "通过",
            "### [R1] 变量命名可更直观\n- 严重度: minor\n- 依据: src/app.py:1\n- 影响: 可读性一般\n- 建议: 改名",
        )
        op = self.open_plan("--attended", "--wakeup", "wait")
        assert op is not None
        bid = op["board_id"]
        rdir = Path(op["board_dir"]) / "round-01"
        self.cli("dispatch", bid, "--poll-interval", "0.05")

        # Even before collect, check & close must refuse unreleased round without mutating disk
        files_before = sorted(p.name for p in rdir.iterdir() if p.is_file())
        chk_pre = self.cli("check", bid, rc=1)
        assert chk_pre is not None
        self.assertEqual(chk_pre["status"], "awaiting_release")
        self.cli("close", bid, rc=1)
        self.assertEqual(sorted(p.name for p in rdir.iterdir() if p.is_file()), files_before)
        self.assertFalse((rdir / ".closed").exists())

        col = self.cli("collect", bid)
        assert col is not None
        self.assertTrue(col["awaiting_release"])
        self.assertEqual(col["blocking_count"], 0)
        self.assertEqual(col["non_blocking_count"], 1)

        dr = self.cli("draft", bid, "--round", "1")
        assert dr is not None
        rel = self.cli(
            "release",
            bid,
            "--round",
            "1",
            "--draft-version",
            str(dr["draft"]["version"]),
            "--analysis-version",
            str(dr["scope"]["analysis_version"]),
        )
        assert rel is not None
        self.assertTrue(rel["released"])

        chk_post = self.cli("check", bid, rc=0)
        assert chk_post is not None
        self.assertTrue(chk_post["converged"])
        cls_post = self.cli("close", bid, rc=0)
        assert cls_post is not None
        self.assertTrue(cls_post["converged"])
        self.assertIn("r01-seat01-R1", (Path(op["board_dir"]) / "backlog.md").read_text(encoding="utf-8"))

    def test_04_session_authorization_and_round_gate_token_for_sessionless_host(self) -> None:
        self._set_reviewer_items(
            "通过",
            "### [R1] 补充注释说明\n- 严重度: nit\n- 依据: src/app.py:1\n- 影响: 轻微\n- 建议: 补充约束",
        )
        # Case A: Native session registered -> empty or mismatched session rejected
        op = self.open_plan("--attended", "--wakeup", "wait", session="native-owner")
        assert op is not None
        bid = op["board_id"]
        self.assertIsNone(op.get("author_gate_token"))
        self.cli("dispatch", bid, "--poll-interval", "0.05", session="native-owner")
        self.cli("collect", bid, session="native-owner")
        dr = self.cli("draft", bid, "--round", "1", session="native-owner")
        assert dr is not None
        v = str(dr["draft"]["version"])
        self.cli("release", bid, "--round", "1", "--draft-version", v, session="", rc=2)
        self.cli("release", bid, "--round", "1", "--draft-version", v, session="intruder", rc=2)
        self.cli("mode", bid, "--decision-mode", "auto", session="", rc=2)
        self.cli("mode", bid, "--decision-mode", "auto", session="intruder", rc=2)
        self.cli("release", bid, "--round", "1", "--draft-version", v, session="native-owner", rc=0)
        self.cli("close", bid, session="native-owner")

        # Case B: Host without native session ID -> generates per-round author_gate_token
        op2 = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "no-native-sess",
            "--author-cli",
            "claude",
            "--author-model",
            "claude-opus-5-5",
            "--attended",
            "--require-clean",
            "2",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            extra_env={"CLAUDECODE": "1"},
        )
        assert op2 is not None
        bid2 = op2["board_id"]
        tok_r1 = op2.get("author_gate_token")
        self.assertTrue(tok_r1 and tok_r1.startswith("gate-r01-"))

        self.cli("dispatch", bid2, "--poll-interval", "0.05", session=None)
        col_anon = self.cli("collect", bid2, session=None)
        assert col_anon is not None
        # Anonymous collect must NOT leak author_gate_token
        self.assertNotIn("author_gate_token", col_anon)

        dr2 = self.cli("draft", bid2, "--round", "1", session=None)
        assert dr2 is not None
        v2 = str(dr2["draft"]["version"])
        # Missing token, wrong token, or foreign native session must all fail
        self.cli("release", bid2, "--round", "1", "--draft-version", v2, session=None, rc=2)
        self.cli("release", bid2, "--round", "1", "--draft-version", v2, "--gate-token", "wrong-token", session=None, rc=2)
        self.cli("release", bid2, "--round", "1", "--draft-version", v2, "--gate-token", tok_r1, session="foreign-codex", rc=2)
        # Valid round-1 token succeeds
        self.cli("release", bid2, "--round", "1", "--draft-version", v2, "--gate-token", tok_r1, session=None, rc=0)
        self.cli("close", bid2, session=None)

        # Round 2 requires round 1's gate token on open, then issues a distinct round 2 gate token
        self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "no-native-sess",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            rc=2,
        )
        op2_r2 = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "no-native-sess",
            "--gate-token",
            tok_r1,
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
        )
        assert op2_r2 is not None
        tok_r2 = op2_r2.get("author_gate_token")
        self.assertTrue(tok_r2 and tok_r2.startswith("gate-r02-"))
        self.assertNotEqual(tok_r1, tok_r2)
        self.cli("dispatch", bid2, "--poll-interval", "0.05", session=None)
        self.cli("collect", bid2, session=None)
        dr2_r2 = self.cli("draft", bid2, "--round", "2", session=None)
        assert dr2_r2 is not None
        self.cli(
            "release",
            bid2,
            "--round",
            "2",
            "--draft-version",
            str(dr2_r2["draft"]["version"]),
            "--gate-token",
            tok_r1,
            session=None,
            rc=2,
        )
        self.cli(
            "release",
            bid2,
            "--round",
            "2",
            "--draft-version",
            str(dr2_r2["draft"]["version"]),
            "--gate-token",
            tok_r2,
            session=None,
            rc=0,
        )

    def test_05_analyze_merges_root_causes_and_archives_snippets_rejecting_traversal_and_symlinks(self) -> None:
        self._set_reviewer_items(
            "请求修改",
            "### [R1] 加法缺少类型校验\n- 严重度: major\n- 依据: src/app.py:1\n- 影响: 运行期异常\n- 建议: 校验参数\n\n"
            "### [R2] add 入参未做检查\n- 严重度: major\n- 依据: src/app.py:2\n- 影响: 同上\n- 建议: 统一入口检查\n\n"
            "### [R3] 文档措辞微调\n- 严重度: minor\n- 依据: plan\n- 影响: 轻微\n- 建议: 润色",
        )
        op = self.open_plan("--attended", "--wakeup", "wait")
        assert op is not None
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        wt = Path(op["snapshot_worktree"])
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)

        # Plant symlinks inside round-01/input/ to verify symlink rejection (both file & dir symlink)
        outside_secret = self.base / "outside_secret.txt"
        outside_secret.write_text("TOP_SECRET_LINE\n", encoding="utf-8")
        input_dir = bdir / "round-01/input"
        (input_dir / "evil_link.txt").symlink_to(outside_secret)
        outside_dir = self.base / "outside_dir"
        outside_dir.mkdir()
        (outside_dir / "inner.txt").write_text("INNER_SECRET\n", encoding="utf-8")
        (input_dir / "dir_link").symlink_to(outside_dir)

        for bad_path in ("../outside_secret.txt", str(outside_secret), "input/evil_link.txt", "input/dir_link/inner.txt"):
            bad_payload = {
                "groups": [
                    {
                        "item_ids": ["r01-seat01-R1", "r01-seat01-R2"],
                        "title": "合并类型校验",
                        "verification": "已核对源码",
                        "recommended_decision": "驳回",
                        "recommendation_note": "由调用方保证",
                        "snippets": [{"path": bad_path, "start_line": 1, "end_line": 1}],
                    }
                ]
            }
            self.cli("analyze", bid, "--round", "1", input_text=json.dumps(bad_payload), rc=2)

        # Missing blocking item R2 in groups must also be rejected
        incomplete_payload = {
            "groups": [
                {
                    "item_ids": ["r01-seat01-R1"],
                    "title": "只覆盖了一条阻塞项",
                    "verification": "漏了 R2",
                    "recommended_decision": "驳回",
                    "recommendation_note": "漏项",
                }
            ]
        }
        self.cli("analyze", bid, "--round", "1", input_text=json.dumps(incomplete_payload), rc=2)

        # Valid grouped analysis referencing snapshot worktree + round input request.md; R3 minor auto-wrapped
        good_payload = {
            "groups": [
                {
                    "item_ids": ["r01-seat01-R1", "r01-seat01-R2"],
                    "title": "add 函数入参静态类型约定",
                    "verification": "核对 src/app.py:1-2，内部函数仅接收已校验 int",
                    "recommended_decision": "驳回",
                    "recommendation_note": "src/app.py:1 已有类型签名且上游已校验",
                    "options": [
                        {"label": "维持现状（推荐）", "description": "零额外运行期开销"},
                        {"label": "增加 isinstance 断言", "description": "防御非类型检查调用"},
                    ],
                    "snippets": [
                        {"path": "src/app.py", "start_line": 1, "end_line": 2},
                        {"path": "input/request.md", "start_line": 1, "end_line": 3},
                    ],
                }
            ]
        }
        an = self.cli("analyze", bid, "--round", "1", input_text=json.dumps(good_payload))
        assert an is not None
        self.assertEqual(an["analysis_version"], 1)
        self.assertEqual(len(an["groups"]), 2)  # 1 merged group + 1 auto-wrapped minor R3

        saved_analysis = json.loads((bdir / "round-01/analysis.json").read_text(encoding="utf-8"))
        g0 = saved_analysis["groups"][0]
        self.assertEqual(g0["item_ids"], ["r01-seat01-R1", "r01-seat01-R2"])
        self.assertIn("def add(a: int, b: int)", g0["snippets"][0]["content"])
        self.assertEqual(saved_analysis["groups"][1]["item_ids"], ["r01-seat01-R3"])
        self.assertEqual(saved_analysis["groups"][1]["recommended_decision"], "归档")

        # Release, fill verdict explanation, close (deleting snapshot_worktree), verify archived snippet persists
        dr = self.cli("draft", bid, "--round", "1")
        assert dr is not None
        self.cli(
            "release",
            bid,
            "--round",
            "1",
            "--draft-version",
            str(dr["draft"]["version"]),
            "--analysis-version",
            "1",
        )
        vpath = bdir / "round-01/verdict.md"
        vtext = vpath.read_text(encoding="utf-8")
        self.assertIn("- 裁决: 驳回", vtext)
        vpath.write_text(vtext.replace("- 说明: 待填写", "- 说明: src/app.py:1-2 已由调用层保证"), encoding="utf-8")
        self.cli("close", bid)
        self.assertFalse(wt.exists())
        after_close_analysis = json.loads((bdir / "round-01/analysis.json").read_text(encoding="utf-8"))
        self.assertIn("def add(a: int, b: int)", after_close_analysis["groups"][0]["snippets"][0]["content"])

    def test_06_draft_optimistic_locking_states_and_discuss_or_incomplete_deferred_blocks_release(self) -> None:
        self._set_reviewer_items(
            "请求修改",
            "### [R1] 离线缓存失效边界\n- 严重度: major\n- 依据: src/app.py:1\n- 影响: 极端态不一致\n- 建议: 增加版本号\n\n"
            "### [R2] 配色 token 命名\n- 严重度: minor\n- 依据: src/app.py:2\n- 影响: 轻微\n- 建议: 调整名称",
        )
        op = self.open_plan("--attended", "--wakeup", "wait")
        assert op is not None
        bid = op["board_id"]
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)
        self.cli(
            "analyze",
            bid,
            "--round",
            "1",
            input_text=json.dumps({
                "groups": [
                    {
                        "item_ids": ["r01-seat01-R1"],
                        "title": "离线缓存失效边界",
                        "verification": "核对源码无离线路径",
                        "recommended_decision": "驳回",
                        "recommendation_note": "无离线入口",
                    }
                ]
            }),
        )

        d0 = self.cli("draft", bid, "--round", "1")
        assert d0 is not None
        self.assertEqual(d0["items"]["r01-seat01-R1"]["state"], "recommended")
        self.assertEqual(d0["items"]["r01-seat01-R2"]["state"], "recommended")

        # Note-only state (`仅备注`)
        d1 = self.cli(
            "draft",
            bid,
            "--round",
            "1",
            "--note",
            "r01-seat01-R2=下次重构再看",
            "--expected-version",
            str(d0["draft"]["version"]),
        )
        assert d1 is not None
        self.assertEqual(d1["items"]["r01-seat01-R2"]["state"], "note_only")
        self.assertEqual(d1["items"]["r01-seat01-R2"]["effective_decision"], "归档")

        # Stale expected-version rejected
        self.cli(
            "draft",
            bid,
            "--round",
            "1",
            "--set",
            "r01-seat01-R1=采纳",
            "--expected-version",
            str(d0["draft"]["version"]),
            rc=1,
        )

        # `待讨论` state blocks release!
        d2 = self.cli(
            "draft",
            bid,
            "--round",
            "1",
            "--set",
            "r01-seat01-R1=待讨论",
            "--note",
            "r01-seat01-R1=确认一下移动端是否会触发？",
            "--expected-version",
            str(d1["draft"]["version"]),
        )
        assert d2 is not None
        self.assertEqual(d2["items"]["r01-seat01-R1"]["state"], "discuss")
        self.assertEqual(d2["pending_discussion_ids"], ["r01-seat01-R1"])
        self.cli(
            "release",
            bid,
            "--round",
            "1",
            "--draft-version",
            str(d2["draft"]["version"]),
            "--analysis-version",
            "1",
            rc=1,
        )

        # `不触达` without valid reason_category also blocks release!
        d3 = self.cli(
            "draft",
            bid,
            "--round",
            "1",
            "--set",
            "r01-seat01-R1=不触达",
            "--expected-version",
            str(d2["draft"]["version"]),
        )
        assert d3 is not None
        self.cli(
            "release",
            bid,
            "--round",
            "1",
            "--draft-version",
            str(d3["draft"]["version"]),
            "--analysis-version",
            "1",
            rc=1,
        )

        # Setting valid reason_category + `--bulk-accept` resolves and releases cleanly, then freezes draft
        d4 = self.cli(
            "draft",
            bid,
            "--round",
            "1",
            "--set",
            "r01-seat01-R1=不触达",
            "--reason-category",
            "r01-seat01-R1=无可达代码路径",
            "--bulk-accept",
            "--expected-version",
            str(d3["draft"]["version"]),
        )
        assert d4 is not None
        self.assertEqual(d4["items"]["r01-seat01-R1"]["state"], "selected")
        self.assertEqual(d4["items"]["r01-seat01-R2"]["state"], "selected")
        self.cli(
            "release",
            bid,
            "--round",
            "1",
            "--draft-version",
            str(d4["draft"]["version"]),
            "--analysis-version",
            "1",
            rc=0,
        )
        # Post-release mutation rejected (frozen)
        self.cli("draft", bid, "--round", "1", "--set", "r01-seat01-R1=采纳", rc=1)

    def test_07_retry_report_change_and_analysis_update_invalidate_prior_release(self) -> None:
        self._set_reviewer_items(
            "通过",
            "### [R1] 小建议\n- 严重度: minor\n- 依据: src/app.py:1\n- 影响: 轻微\n- 建议: 调整",
        )
        op = self.open_plan("--attended", "--wakeup", "wait")
        assert op is not None
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)

        an1 = self.cli("analyze", bid, "--round", "1", input_text=json.dumps({"groups": []}))
        assert an1 is not None
        d1 = self.cli("draft", bid, "--round", "1", "--set", "r01-seat01-R1=驳回")
        assert d1 is not None
        self.cli(
            "release",
            bid,
            "--round",
            "1",
            "--draft-version",
            str(d1["draft"]["version"]),
            "--analysis-version",
            str(an1["analysis_version"]),
        )

        # 1) Updating analysis bumps analysis_version -> invalidates prior release, preserves user choice `驳回`
        an2 = self.cli("analyze", bid, "--round", "1", input_text=json.dumps({"groups": []}))
        assert an2 is not None
        self.assertEqual(an2["analysis_version"], 2)
        self.assertEqual(self.cli("check", bid, rc=1)["status"], "awaiting_release")
        d2 = self.cli("draft", bid, "--round", "1")
        assert d2 is not None
        self.assertFalse(d2["draft"]["frozen"])
        self.assertEqual(d2["items"]["r01-seat01-R1"]["choice"], "驳回")

        # Re-release on analysis_version=2
        self.cli(
            "release",
            bid,
            "--round",
            "1",
            "--draft-version",
            str(d2["draft"]["version"]),
            "--analysis-version",
            "2",
        )

        # 2) Dispatch `--retry-failed` bumps seal_generation -> invalidates prior release even for identical report
        self.cli("dispatch", bid, "--retry-failed", "--poll-interval", "0.05")
        col_after_retry = self.cli("collect", bid)
        assert col_after_retry is not None
        self.assertTrue(col_after_retry["awaiting_release"])
        self.assertEqual(self.cli("check", bid, rc=1)["status"], "awaiting_release")

        # Re-release after retry
        d3 = self.cli("draft", bid, "--round", "1")
        assert d3 is not None
        self.cli(
            "release",
            bid,
            "--round",
            "1",
            "--draft-version",
            str(d3["draft"]["version"]),
            "--analysis-version",
            str(d3["scope"]["analysis_version"]),
        )
        self.assertEqual(self.cli("check", bid, rc=0)["status"], "converged")

        # 3) Mutating report file on disk changes report_digest -> invalidates prior release immediately
        rfile = bdir / "round-01/reviews/seat-01.md"
        rfile.write_text(rfile.read_text(encoding="utf-8").replace("调整", "重构命名"), encoding="utf-8")
        self.assertEqual(self.cli("check", bid, rc=1)["status"], "awaiting_release")
        self.cli("close", bid, rc=1)

    def test_08_mode_switch_preserves_explicit_choices_and_optional_minor_overflow_ledger(self) -> None:
        # 2 major + 4 minor (so 4th minor becomes overflow!)
        self._set_reviewer_items(
            "请求修改",
            "### [R1] 缺少空值保护\n- 严重度: major\n- 依据: src/app.py:1\n- 影响: 崩溃\n- 建议: 判空\n\n"
            "### [R2] 误判内部调用链\n- 严重度: major\n- 依据: src/app.py:2\n- 影响: 误报\n- 建议: 修改\n\n"
            "### [R3] 采纳的小建议\n- 严重度: minor\n- 依据: src/app.py:1\n- 影响: 轻微\n- 建议: 顺手修\n\n"
            "### [R4] 默认归档的小建议 A\n- 严重度: minor\n- 依据: src/app.py:1\n- 影响: 轻微\n- 建议: 留待办\n\n"
            "### [R5] 默认归档的小建议 B\n- 严重度: minor\n- 依据: src/app.py:1\n- 影响: 轻微\n- 建议: 留待办\n\n"
            "### [R6] 超额小建议被用户明确驳回\n- 严重度: minor\n- 依据: src/app.py:2\n- 影响: 轻微\n- 建议: 不必改",
        )
        op = self.open_plan("--attended", "--wakeup", "wait")
        assert op is not None
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        col = self.cli("collect", bid)
        assert col is not None
        self.assertEqual(col["blocking_count"], 2)
        self.assertEqual(col["non_blocking_count"], 3)
        self.assertEqual(col["overflow_count"], 1)

        # Author pre-fills recommendations: R1=采纳, R2=采纳 (but user will explicitly override R2=驳回, R3=采纳, R6=驳回, leaving R1 & R4 & R5 unselected)
        self.cli(
            "analyze",
            bid,
            "--round",
            "1",
            input_text=json.dumps({
                "groups": [
                    {
                        "item_ids": ["r01-seat01-R1"],
                        "title": "缺少空值保护",
                        "verification": "确实未判空",
                        "recommended_decision": "采纳",
                        "recommendation_note": "补充判空",
                    },
                    {
                        "item_ids": ["r01-seat01-R2"],
                        "title": "误判内部调用链",
                        "verification": "待确认",
                        "recommended_decision": "采纳",
                        "recommendation_note": "初看可改",
                    },
                ]
            }),
        )
        self.cli(
            "draft",
            bid,
            "--round",
            "1",
            "--set",
            "r01-seat01-R2=驳回",
            "--set",
            "r01-seat01-R3=采纳",
            "--set",
            "r01-seat01-R6=驳回",
            "--note",
            "r01-seat01-R6=与现有命名规范冲突，明确驳回",
        )

        # User says "切换无人值守": explicit user selections (R2=驳回, R3=采纳, R6=驳回) are preserved in verdict.md;
        # unselected R1 stays 待填写 for author agent to adjudicate; R4 & R5 stay default backlog
        sw = self.cli("mode", bid, "--decision-mode", "auto")
        assert sw is not None
        self.assertEqual(sw["decision_mode"], "auto")

        vpath = bdir / "round-01/verdict.md"
        vtext = vpath.read_text(encoding="utf-8")
        self.assertIn("### r01-seat01-R2", vtext)
        self.assertIn("### r01-seat01-R3", vtext)
        self.assertIn("### r01-seat01-R6", vtext)
        self.assertNotIn("### r01-seat01-R4", vtext)
        self.assertNotIn("### r01-seat01-R5", vtext)

        # Re-running collect MUST NOT wipe optional R3 & R6 from verdict.md!
        self.cli("collect", bid)
        vtext_after_col = vpath.read_text(encoding="utf-8")
        self.assertIn("### r01-seat01-R3", vtext_after_col)
        self.assertIn("### r01-seat01-R6", vtext_after_col)

        # Check fails until author fills R1 decision and notes for R1, R2, R3, R6 (no release gate since switched to auto)
        chk_unfilled = self.cli("check", bid, rc=1)
        assert chk_unfilled is not None
        self.assertEqual(chk_unfilled["status"], "needs_verdict")
        for expected_unresolved in ("r01-seat01-R1", "r01-seat01-R2", "r01-seat01-R3", "r01-seat01-R6"):
            self.assertIn(expected_unresolved, chk_unfilled["unresolved_ids"])

        # Author fills R1 + notes for R2, R3, R6
        vpath.write_text(
            "# 裁决单 — att-demo (Round 01)\n\n"
            "### r01-seat01-R1\n- 裁决: 采纳\n- 理由类别: 无\n- 说明: src/app.py:1 已补充空值检查\n\n"
            "### r01-seat01-R2\n- 裁决: 驳回\n- 理由类别: 无\n- 说明: src/app.py:2 上游已保证不触发\n\n"
            "### r01-seat01-R3\n- 裁决: 采纳\n- 理由类别: 无\n- 说明: src/app.py:1 顺手优化了命名\n\n"
            "### r01-seat01-R6\n- 裁决: 驳回\n- 理由类别: 无\n- 说明: 与仓库命名约定冲突，按用户决定驳回\n",
            encoding="utf-8",
        )
        cls1 = self.cli("close", bid, rc=0)
        assert cls1 is not None
        self.assertEqual(cls1["check_status"], "resolved_need_next_round")
        # Repeated close is idempotent and preserves optional entries in verdict.md and history.md
        self.cli("close", bid, rc=0)

        vtext_closed = vpath.read_text(encoding="utf-8")
        self.assertIn("### r01-seat01-R3", vtext_closed)
        self.assertIn("### r01-seat01-R6", vtext_closed)

        history_text = (bdir / "history.md").read_text(encoding="utf-8")
        self.assertEqual(history_text.count("r01-seat01-R3"), 1)
        self.assertEqual(history_text.count("r01-seat01-R6"), 1)

        backlog_text = (bdir / "backlog.md").read_text(encoding="utf-8")
        self.assertNotIn("r01-seat01-R3", backlog_text)
        self.assertNotIn("r01-seat01-R6", backlog_text)
        self.assertIn("r01-seat01-R4", backlog_text)
        self.assertIn("r01-seat01-R5", backlog_text)

        # Switching back to attended AFTER round 1 is closed does NOT re-open round 1, and takes effect on round 2!
        sw_back = self.cli("mode", bid, "--decision-mode", "attended")
        assert sw_back is not None
        self.assertEqual(sw_back["decision_mode"], "attended")

        # Round 2 has ONLY minor R1, user explicitly picks `采纳` -> optional item does NOT count as blocking, round converges!
        self._set_reviewer_items(
            "通过",
            "### [R1] 顺手修一个小细节\n- 严重度: minor\n- 依据: src/app.py:1\n- 影响: 轻微\n- 建议: 微调",
        )
        op_r2 = self.open_plan("--wakeup", "wait")
        assert op_r2 is not None
        self.assertEqual(op_r2["round"], 2)
        self.assertEqual(op_r2["decision_mode"], "attended")
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)
        d_r2 = self.cli("draft", bid, "--round", "2", "--set", "r02-seat01-R1=采纳")
        assert d_r2 is not None
        self.cli("release", bid, "--round", "2", "--draft-version", str(d_r2["draft"]["version"]))
        # Switching auto -> attended on an ALREADY released round must NOT un-release it!
        self.cli("mode", bid, "--decision-mode", "auto")
        self.cli("mode", bid, "--decision-mode", "attended")
        vpath_r2 = bdir / "round-02/verdict.md"
        vpath_r2.write_text(
            vpath_r2.read_text(encoding="utf-8").replace("- 说明: 待填写", "- 说明: src/app.py:1 已顺手微调"),
            encoding="utf-8",
        )
        cls2 = self.cli("close", bid, rc=0)
        assert cls2 is not None
        self.assertTrue(cls2["clean"])
        self.assertTrue(cls2["converged"])
        self.assertIn("r02-seat01-R1", (bdir / "history.md").read_text(encoding="utf-8"))
        self.assertNotIn("r02-seat01-R1", (bdir / "backlog.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
