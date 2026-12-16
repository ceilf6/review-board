"""Security and state-transition regression tests for attended review mode."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from tests.test_attended_gate import AttendedTestMixin
from tests.test_board_core import run_board


class AttendedSecurityTests(AttendedTestMixin, unittest.TestCase):
    def test_01_frozen_verdict_tamper_rejected_mode_roundtrip_unfreezes_and_cli_guards(self) -> None:
        self._set_reviewer_items(
            "请求修改",
            "### [R1] 边界条件核实\n- 严重度: major\n- 依据: src/app.py:1\n- 影响: 异常\n- 建议: 修改\n\n"
            "### [R2] 小建议备注留存\n- 严重度: minor\n- 依据: src/app.py:2\n- 影响: 轻微\n- 建议: 微调",
        )
        # 1) `release` on an `auto` round must fail with rc=2
        op_auto = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "auto-rel-guard",
            "--author-cli",
            "codex",
            "--author-model",
            "gpt-6.3-astra",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
        )
        assert op_auto is not None
        self.cli("dispatch", op_auto["board_id"], "--poll-interval", "0.05")
        self.cli("collect", op_auto["board_id"])
        self.cli("release", op_auto["board_id"], "--round", "1", "--draft-version", "0", rc=2)

        # 2) Attended round: bare `mode <bid>` without target mode must fail rc=2 without downgrading mode
        op = self.open_plan("--attended", "--wakeup", "wait")
        assert op is not None
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)
        self.cli("mode", bid, rc=2)
        self.assertEqual(json.loads((bdir / "round-01/round.json").read_text(encoding="utf-8"))["decision_mode"], "attended")

        # 3) Round-trip `attended -> auto -> attended` on unreleased round keeps draft editable
        self.cli("draft", bid, "--round", "1", "--set", "r01-seat01-R1=驳回", "--note", "r01-seat01-R1=用户确认无需修改")
        self.cli("mode", bid, "--decision-mode", "auto", rc=0)
        self.cli("mode", bid, "--decision-mode", "attended", rc=0)
        dr_editable = self.cli(
            "draft",
            bid,
            "--round",
            "1",
            "--set",
            "r01-seat01-R2=驳回",
            "--note",
            "r01-seat01-R2=保持原命名",
            rc=0,
        )
        assert dr_editable is not None
        self.assertFalse(dr_editable["draft"]["frozen"])

        # 4) Release freezes decisions; note hints survive subsequent `collect`; tampering in verdict.md fails check/close
        self.cli("release", bid, "--round", "1", "--draft-version", str(dr_editable["draft"]["version"]), rc=0)
        self.cli("collect", bid, rc=0)
        vpath = bdir / "round-01/verdict.md"
        vtext = vpath.read_text(encoding="utf-8")
        self.assertIn("用户确认无需修改", vtext)
        self.assertIn("保持原命名", vtext)

        tampered = (
            vtext.replace("- 裁决: 驳回", "- 裁决: 采纳", 1)
            .replace("- 说明: 待填写", "- 说明: 擅自篡改了用户已确认的裁决")
        )
        vpath.write_text(tampered, encoding="utf-8")
        chk_tamper = self.cli("check", bid, rc=1)
        assert chk_tamper is not None
        self.assertEqual(chk_tamper["status"], "needs_verdict")
        self.assertIn("r01-seat01-R1", chk_tamper["unresolved_ids"])
        self.cli("close", bid, rc=1)

        restored = tampered.replace("- 裁决: 采纳", "- 裁决: 驳回", 1)
        vpath.write_text(restored, encoding="utf-8")
        self.cli("close", bid, rc=0)

    def test_02_gate_token_not_bypassed_by_foreign_collect_and_open_downgrade_requires_auth(self) -> None:
        self._set_reviewer_items(
            "通过",
            "### [R1] 措辞微调\n- 严重度: minor\n- 依据: src/app.py:1\n- 影响: 轻微\n- 建议: 润色",
        )
        op_notok = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "tok-hijack-guard",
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
        )
        assert op_notok is not None
        bid_tok = op_notok["board_id"]
        tok_r1 = op_notok["author_gate_token"]
        self.cli("dispatch", bid_tok, "--poll-interval", "0.05", session=None)

        self.cli("collect", bid_tok, session="foreign-sess", rc=2)
        self.cli("collect", bid_tok, session=None, rc=0)
        self.cli("release", bid_tok, "--round", "1", "--draft-version", "0", session="foreign-sess", rc=2)
        self.cli("mode", bid_tok, "--decision-mode", "auto", session="foreign-sess", rc=2)

        self.cli("release", bid_tok, "--round", "1", "--draft-version", "0", "--gate-token", tok_r1, session=None, rc=0)
        self.cli("close", bid_tok, session=None, rc=0)

        # Foreign session cannot inject itself via inherited-attended `open` on a gate-token board
        self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "tok-hijack-guard",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session="foreign-sess",
            rc=2,
        )

        self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "tok-hijack-guard",
            "--decision-mode",
            "auto",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            rc=2,
        )
        self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "tok-hijack-guard",
            "--decision-mode",
            "auto",
            "--gate-token",
            "wrong-tok",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            rc=2,
        )
        op_r2_auto = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "tok-hijack-guard",
            "--decision-mode",
            "auto",
            "--gate-token",
            tok_r1,
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            rc=0,
        )
        assert op_r2_auto is not None
        self.assertEqual(op_r2_auto["decision_mode"], "auto")

        op_nat = self.open_plan("--attended", "--require-clean", "2", "--wakeup", "wait", session="owner-sess")
        assert op_nat is not None
        bid_nat = op_nat["board_id"]
        self.cli("dispatch", bid_nat, "--poll-interval", "0.05", session="owner-sess")
        self.cli("collect", bid_nat, session="owner-sess")
        self.cli("release", bid_nat, "--round", "1", "--draft-version", "0", session="owner-sess")
        self.cli("close", bid_nat, session="owner-sess")

        self.open_plan("--decision-mode", "auto", "--wakeup", "wait", session="", rc=2)
        self.open_plan("--decision-mode", "auto", "--wakeup", "wait", session="intruder-sess", rc=2)
        op_nat_r2 = self.open_plan("--decision-mode", "auto", "--wakeup", "wait", session="owner-sess", rc=0)
        assert op_nat_r2 is not None
        self.assertEqual(op_nat_r2["decision_mode"], "auto")

    def test_03_released_prefilled_decisions_stay_frozen_across_mode_switches_and_cli_file_errors(self) -> None:
        self._set_reviewer_items(
            "请求修改",
            "### [R1] 预填驳回的阻塞项\n- 严重度: major\n- 依据: src/app.py:1\n- 影响: 误报\n- 建议: 修改",
        )
        op = self.open_plan("--attended", "--wakeup", "wait")
        assert op is not None
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)

        # Missing --file prints clean error and returns rc=2 without Python traceback
        missing_res = run_board(
            ["analyze", bid, "--round", "1", "--file", str(self.base / "no-such-analysis.json")],
            state_home=self.state_home,
            cwd=self.repo,
            extra_env={"CODEX_THREAD_ID": "owner-sess"},
        )
        self.assertEqual(missing_res.returncode, 2)
        self.assertIn("读取分析文件失败", missing_res.stderr)
        self.assertNotIn("Traceback", missing_res.stderr)

        # Submit prefilled recommendation `驳回` without any explicit `draft --set`, then release
        an = self.cli(
            "analyze",
            bid,
            "--round",
            "1",
            input_text=json.dumps({
                "groups": [
                    {
                        "item_ids": ["r01-seat01-R1"],
                        "title": "预填驳回的阻塞项",
                        "verification": "已核对源码无此路径",
                        "recommended_decision": "驳回",
                        "recommendation_note": "src/app.py:1 不成立",
                    }
                ]
            }),
        )
        assert an is not None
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
            str(an["analysis_version"]),
        )

        # Switch to `auto`: prefilled decision confirmed at `release` MUST remain frozen against tampering!
        self.cli("mode", bid, "--decision-mode", "auto", rc=0)
        vpath = bdir / "round-01/verdict.md"
        vpath.write_text(
            "# 裁决单 — att-demo (Round 01)\n\n"
            "### r01-seat01-R1\n- 裁决: 采纳\n- 理由类别: 无\n- 说明: 切 auto 后试图篡改已放行的预填裁决\n",
            encoding="utf-8",
        )
        chk_tamper = self.cli("check", bid, rc=1)
        assert chk_tamper is not None
        self.assertEqual(chk_tamper["status"], "needs_verdict")
        self.assertIn("r01-seat01-R1", chk_tamper["unresolved_ids"])
        self.cli("close", bid, rc=1)

        # Switch back to `attended` on already-released round: round decision_mode syncs back to `attended` without re-gating!
        self.cli("mode", bid, "--decision-mode", "attended", rc=0)
        col_back = self.cli("collect", bid)
        assert col_back is not None
        self.assertEqual(col_back["decision_mode"], "attended")
        self.assertFalse(col_back["awaiting_release"])
        dr_back = self.cli("draft", bid, "--round", "1")
        assert dr_back is not None
        self.assertTrue(dr_back["draft"]["frozen"])

        # Restore confirmed `驳回` decision and close cleanly
        vpath.write_text(
            "# 裁决单 — att-demo (Round 01)\n\n"
            "### r01-seat01-R1\n- 裁决: 驳回\n- 理由类别: 无\n- 说明: src/app.py:1 已核实无需修改\n",
            encoding="utf-8",
        )
        self.cli("close", bid, rc=0)

    def test_04_analyze_blocked_in_auto_open_continuation_requires_prev_gate_token_and_stale_v0_rejected(self) -> None:
        # 1) r03-R1: After `release -> mode auto`, calling `analyze` is rejected (rc=2) and cannot unfreeze released decisions
        self._set_reviewer_items(
            "请求修改",
            "### [R1] 放行后不可借 analyze 解冻\n- 严重度: major\n- 依据: src/app.py:1\n- 影响: 风险\n- 建议: 修改",
        )
        op = self.open_plan("--attended", "--wakeup", "wait")
        assert op is not None
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)
        an_payload = json.dumps({
            "groups": [
                {
                    "item_ids": ["r01-seat01-R1"],
                    "title": "放行后不可借 analyze 解冻",
                    "verification": "已核实",
                    "recommended_decision": "驳回",
                    "recommendation_note": "无需改动",
                }
            ]
        })
        self.cli("analyze", bid, "--round", "1", input_text=an_payload, rc=0)
        dr = self.cli("draft", bid, "--round", "1")
        assert dr is not None
        self.cli("release", bid, "--round", "1", "--draft-version", str(dr["draft"]["version"]), "--analysis-version", "1")
        self.cli("mode", bid, "--decision-mode", "auto", rc=0)
        # `analyze` in `auto` mode must fail with rc=2!
        self.cli("analyze", bid, "--round", "1", input_text=an_payload, rc=2)
        vpath = bdir / "round-01/verdict.md"
        vpath.write_text(
            "# 裁决单 — att-demo (Round 01)\n\n"
            "### r01-seat01-R1\n- 裁决: 采纳\n- 理由类别: 无\n- 说明: 试图篡改\n",
            encoding="utf-8",
        )
        self.assertEqual(self.cli("check", bid, rc=1)["status"], "needs_verdict")
        vpath.write_text(
            "# 裁决单 — att-demo (Round 01)\n\n"
            "### r01-seat01-R1\n- 裁决: 驳回\n- 理由类别: 无\n- 说明: src/app.py:1 已核实\n",
            encoding="utf-8",
        )
        self.cli("close", bid, rc=0)

        # 2) r03-R2: Gate-token board continuation `open` (even keeping `attended`) requires previous round's `--gate-token`!
        self._set_reviewer_items(
            "通过",
            "### [R1] 小建议 A\n- 严重度: minor\n- 依据: src/app.py:1\n- 影响: 轻微\n- 建议: 微调",
        )
        op_gt = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "two-step-downgrade-guard",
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
        )
        assert op_gt is not None
        bid_gt = op_gt["board_id"]
        tok_r1 = op_gt["author_gate_token"]
        self.cli("dispatch", bid_gt, "--poll-interval", "0.05", session=None)
        self.cli("collect", bid_gt, session=None)

        # 3) r03-R3: After `--retry-failed` changes reports/generation, stale `--draft-version 0` cannot release!
        self._set_reviewer_items(
            "通过",
            "### [R1] 小建议 A\n- 严重度: minor\n- 依据: src/app.py:1\n- 影响: 轻微\n- 建议: 微调\n\n"
            "### [R2] 重试新增的小建议 B\n- 严重度: minor\n- 依据: src/app.py:2\n- 影响: 轻微\n- 建议: 补充",
        )
        self.cli("dispatch", bid_gt, "--retry-failed", "--poll-interval", "0.05", session=None)
        # Before collect/draft on new generation, `release --draft-version 0` must fail (rc=1)
        self.cli("release", bid_gt, "--round", "1", "--draft-version", "0", "--gate-token", tok_r1, session=None, rc=1)
        self.cli("collect", bid_gt, session=None)
        # Even after collect, version bumped from 0 -> 1 so stale `--draft-version 0` STILL fails (rc=1)!
        self.cli("release", bid_gt, "--round", "1", "--draft-version", "0", "--gate-token", tok_r1, session=None, rc=1)
        dr_gt = self.cli("draft", bid_gt, "--round", "1", session=None)
        assert dr_gt is not None
        self.assertEqual(dr_gt["draft"]["version"], 1)
        self.cli("release", bid_gt, "--round", "1", "--draft-version", "1", "--gate-token", tok_r1, session=None, rc=0)
        self.cli("close", bid_gt, session=None, rc=0)

        # Unauthenticated round-2 `open` (even without `--decision-mode auto`) must fail (rc=2) so two-step downgrade is blocked!
        self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "two-step-downgrade-guard",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            rc=2,
        )
        # Authorized round-2 `open --gate-token <tok_r1>` succeeds and issues fresh round-2 token
        op_gt_r2 = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "two-step-downgrade-guard",
            "--gate-token",
            tok_r1,
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            rc=0,
        )
        assert op_gt_r2 is not None
        self.assertTrue(op_gt_r2["author_gate_token"].startswith("gate-r02-"))

    def test_05_release_analyze_mode_auto_keeps_frozen_decisions_and_sessionless_reopen_paths(self) -> None:
        # 1) r04-R1: `release -> analyze (attended) -> mode auto` must still keep confirmed prefilled decisions frozen!
        self._set_reviewer_items(
            "请求修改",
            "### [R1] 预填决定经 analyze 后切 auto 仍不可篡改\n- 严重度: major\n- 依据: src/app.py:1\n- 影响: 风险\n- 建议: 修改",
        )
        op = self.open_plan("--attended", "--wakeup", "wait")
        assert op is not None
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)
        an_payload = json.dumps({
            "groups": [
                {
                    "item_ids": ["r01-seat01-R1"],
                    "title": "预填驳回",
                    "verification": "核对无问题",
                    "recommended_decision": "驳回",
                    "recommendation_note": "不成立",
                }
            ]
        })
        self.cli("analyze", bid, "--round", "1", input_text=an_payload, rc=0)
        dr = self.cli("draft", bid, "--round", "1")
        assert dr is not None
        self.cli("release", bid, "--round", "1", "--draft-version", str(dr["draft"]["version"]), "--analysis-version", "1")
        # Now run `analyze` again while still in `attended`, then immediately switch to `auto`
        self.cli("analyze", bid, "--round", "1", input_text=an_payload, rc=0)
        self.cli("mode", bid, "--decision-mode", "auto", rc=0)
        vpath = bdir / "round-01/verdict.md"
        vpath.write_text(
            "# 裁决单 — att-demo (Round 01)\n\n"
            "### r01-seat01-R1\n- 裁决: 采纳\n- 理由类别: 无\n- 说明: 试图借 analyze+mode auto 篡改预填确认决定\n",
            encoding="utf-8",
        )
        chk = self.cli("check", bid, rc=1)
        assert chk is not None
        self.assertEqual(chk["status"], "needs_verdict")
        self.assertIn("r01-seat01-R1", chk["unresolved_ids"])
        vpath.write_text(
            "# 裁决单 — att-demo (Round 01)\n\n"
            "### r01-seat01-R1\n- 裁决: 驳回\n- 理由类别: 无\n- 说明: src/app.py:1 已核实\n",
            encoding="utf-8",
        )
        self.cli("close", bid, rc=0)

        # 2) r04-R2(a): Sessionless `open --attended` aborted by privacy scan can recover and reopen once privacy hit is fixed!
        plan_file = self.repo / "site/sessions/plans/privacy-reopen.md"
        fake_gh_tok = "ghp_" + ("A" * 36)
        plan_file.write_text(f"# Plan\nToken: {fake_gh_tok}\n", encoding="utf-8")
        self.cli(
            "open",
            str(plan_file),
            "--id",
            "priv-recover",
            "--author-cli",
            "claude",
            "--author-model",
            "claude-opus-5-5",
            "--attended",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            rc=2,
        )
        plan_file.write_text("# Plan\nClean content without secrets.\n", encoding="utf-8")
        op_recovered = self.cli(
            "open",
            str(plan_file),
            "--id",
            "priv-recover",
            "--author-cli",
            "claude",
            "--author-model",
            "claude-opus-5-5",
            "--attended",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            rc=0,
        )
        assert op_recovered is not None
        self.assertTrue(op_recovered["author_gate_token"].startswith("gate-r01-"))

        # r05-R1: Round 1 holds token & closes -> Round 2 open aborts on privacy -> reopening Round 2 STILL requires Round 1's token!
        rec_bid = op_recovered["board_id"]
        rec_tok_r1 = op_recovered["author_gate_token"]
        self._set_reviewer_pass()
        self.cli("dispatch", rec_bid, "--poll-interval", "0.05", session=None)
        self.cli("collect", rec_bid, session=None)
        self.cli("close", rec_bid, session=None)
        # Re-open with require-clean / force round 2 containing a privacy hit
        plan_file.write_text(f"# Plan\nLeaked: {fake_gh_tok}\n", encoding="utf-8")
        self.cli(
            "open",
            str(plan_file),
            "--id",
            "priv-recover",
            "--author-cli",
            "claude",
            "--gate-token",
            rec_tok_r1,
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            rc=2,
        )
        plan_file.write_text("# Plan\nFixed secret for round 2.\n", encoding="utf-8")
        # Both unauthenticated `open --decision-mode auto` and unauthenticated `open` (attended) MUST be rejected (rc=2)!
        for extra_flags in (("--decision-mode", "auto"), ()):
            self.cli(
                "open",
                str(plan_file),
                "--id",
                "priv-recover",
                "--author-cli",
                "claude",
                *extra_flags,
                "--wakeup",
                "wait",
                "--reviewers-config",
                str(self.cfg_path),
                session=None,
                rc=2,
            )
        op_rec_r2 = self.cli(
            "open",
            str(plan_file),
            "--id",
            "priv-recover",
            "--author-cli",
            "claude",
            "--gate-token",
            rec_tok_r1,
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            rc=0,
        )
        assert op_rec_r2 is not None
        self.assertTrue(op_rec_r2["author_gate_token"].startswith("gate-r02-"))
        self.assertNotEqual(op_rec_r2["author_gate_token"], rec_tok_r1)

        # 3) r04-R2(b): Sessionless `auto` round closed -> `mode --attended` -> `open` round 2 succeeds and mints gate-r02!
        self._set_reviewer_pass()
        op_s_auto = self.cli(
            "open",
            str(plan_file),
            "--id",
            "inter-round-attended",
            "--author-cli",
            "claude",
            "--author-model",
            "claude-opus-5-5",
            "--require-clean",
            "2",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            rc=0,
        )
        assert op_s_auto is not None
        s_bid = op_s_auto["board_id"]
        self.cli("dispatch", s_bid, "--poll-interval", "0.05", session=None)
        self.cli("collect", s_bid, session=None)
        self.cli("close", s_bid, session=None)
        self.cli("mode", s_bid, "--attended", "--author-cli", "claude", session=None, rc=0)
        op_s_r2 = self.cli(
            "open",
            str(plan_file),
            "--id",
            "inter-round-attended",
            "--author-cli",
            "claude",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
            rc=0,
        )
        assert op_s_r2 is not None
        self.assertEqual(op_s_r2["round"], 2)
        self.assertEqual(op_s_r2["decision_mode"], "attended")
        self.assertTrue(op_s_r2["author_gate_token"].startswith("gate-r02-"))


if __name__ == "__main__":
    unittest.main()
