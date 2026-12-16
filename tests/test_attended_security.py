"""Security and state-transition regression tests for attended review mode."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from tests.test_attended_gate import AttendedTestMixin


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


if __name__ == "__main__":
    unittest.main()
