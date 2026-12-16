"""Passing review summaries and unstructured findings share the same report header."""

import json
from pathlib import Path
import sys
import tempfile
import unittest

from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
from rb_lib.parser import parse_review_markdown, validate_verdicts_and_convergence


CHECKS = """本轮不提意见。核对范围：
- §1：一致
- `scripts/board.py:22`：验证通过。"""

COMMENTARY = """我只抽查了几处跟流程冲突有关的源码，没有发现会让方案出错或要返工的冲突，所以本轮不提意见。核对过的地方：

- §1 的入口与 `scripts/board.py:22` 一致，前后没有矛盾。
- §2 中小建议不计入阻塞项（`parser.py:590-657`），和原有的收敛规则一致。
- §3 的放行校验在结算前执行，不影响原有的复审、轮次上限规则（`parser.py:659-686`）。"""


def parse(body, verdict="通过"):
    return parse_review_markdown(
        f"## 结论: {verdict}\n## 快照: docs-r01-test\n\n{body}\n",
        expected_snapshot_id="docs-r01-test", round_num=1, seat_id="seat-01", seat_label="claude",
    )


class PassCommentaryTests(unittest.TestCase):
    def test_explicit_no_findings_are_preserved_as_summary(self):
        for body in (CHECKS, "本轮不提意见。", "未发现需要修改的问题。", "无修改意见。"):
            with self.subTest(body=body):
                result = parse(body)
                self.assertEqual(result["seat_state"], "valid-pass")
                self.assertEqual(result["items"], [])
                self.assertEqual(result["summary_note"], body)

    def test_ambiguous_or_contradictory_body_remains_visible(self):
        for body in (
            COMMENTARY,
            "未能完成核对。",
            "无意见。核对说明：\n- 删除操作会覆盖用户数据，其余路径一致。",
            "无意见。核对范围：\n- §1：并非完全一致。",
            "无意见。核对范围：\n- §2：尚未能验证通过。",
            "我检查了重试会覆盖数据，未发现其他问题，所以本轮不提意见。",
            "本轮不提意见。核对范围：",
            "本轮不提意见。但 src/a.py:1 会覆盖数据。",
            "无修改意见。\n- 严重度: major",
            "不能说本轮不提意见。",
            "> 本轮不提意见。\n仍然存在竞态。",
            "本轮不提意见。核对过的地方：\n- src/a.py:1 存在潜在竞态条件，建议核查。",
            CHECKS + "\n- 两处校验结果不一致。",
            CHECKS + "\n- 实际行为不符合协议。",
            CHECKS + "\n- 不影响主流程，删除操作会覆盖数据。",
            CHECKS + "\n- 建议补充用例，保证行为一致。",
            CHECKS + "\n- 快照与实现并非一致。",
            CHECKS + "\n- [P1] 重试会损坏数据，正常路径一致。",
            CHECKS + "\n- 未验证通过。",
            CHECKS + "\n- 字段一致，但覆盖了用户数据。",
            CHECKS + "\n- 已验证读取会崩溃。",
            CHECKS + "\n- 失败路径仍会丢失数据，正常路径一致。",
            "我检查了入口但存在竞态，未发现其他问题，所以本轮不提意见。",
            CHECKS + "\n- 严重度: blocker",
            CHECKS + "\n- [R2] 仍需修复越界",
            CHECKS + "\n\n### R3 缺少锁",
        ):
            with self.subTest(body=body):
                result = parse(body)
                self.assertEqual(result["seat_state"], "valid-issues")
                self.assertEqual(result["items"][0]["local_id"], "UNPARSED")
                self.assertEqual(result["items"][0]["raw_block"], body)

    def test_structured_findings_and_other_verdicts_take_precedence(self):
        result = parse(CHECKS + "\n### [R1] 竞态\n- 严重度: blocker")
        self.assertEqual(result["seat_state"], "valid-issues")
        self.assertEqual(result["items"][0]["local_id"], "R1")
        self.assertEqual(parse(CHECKS, "请求修改")["seat_state"], "valid-issues")
        self.assertEqual(parse(CHECKS, "需人工判断")["seat_state"], "valid-judgment")
        self.assertEqual(parse(CHECKS + "\n## 结论: 通过")["seat_state"], "incomplete")

    def test_only_explicitly_dismissed_pass_commentary_can_settle(self):
        def settle(body=COMMENTARY, verdict="通过", decision="驳回", note="逐项核对，均为核对说明。", kind="plan"):
            parsed = parse(body, verdict)
            item, = parsed["items"]
            return validate_verdicts_and_convergence(
                board_meta={"kind": kind},
                round_meta={"sealed": True, "round": 1, "seats": [{
                    "seat_id": "seat-01", "status": "done", "verdict": verdict,
                    "parse_state": parsed["seat_state"], "independence": "independent", "delivered": "full",
                }]},
                inbox_data={"blocking_entries": [item]},
                verdicts={item["id"]: {"decision": decision, "reason_category": "", "note": note}},
                deferred_ids=set(),
            )["status"]

        self.assertEqual(settle(), "converged")
        self.assertEqual(settle(note=""), "needs_verdict")
        self.assertEqual(settle(decision="待填写"), "needs_verdict")
        self.assertEqual(settle(decision="采纳"), "resolved_need_next_round")
        self.assertEqual(settle(kind="code"), "missing_independent_quorum")
        self.assertEqual(settle(verdict="请求修改"), "resolved_need_next_round")
        self.assertEqual(settle("写入会覆盖数据。"), "resolved_need_next_round")
        self.assertEqual(settle(COMMENTARY + "\n- 严重度: major"), "resolved_need_next_round")
        self.assertEqual(settle(COMMENTARY + "\n### R1 竞态"), "resolved_need_next_round")
        self.assertEqual(settle(COMMENTARY + "\n### [UNPARSED] 竞态\n- 严重度: major"),
                         "resolved_need_next_round")

    def test_commentary_alone_does_not_force_another_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            init_temp_git_repo(repo)
            reviewer = write_fake_reviewer_script(root / "pass.py", (
                "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
                "print(f'## 结论: 通过\\n## 快照: {snap}\\n')\n"
                f"print({CHECKS!r})"
            ))
            cfg = root / "reviewers.json"
            cfg.write_text(json.dumps({
                "default_seats": ["one"], "fallback_seats": [],
                "seats": {"one": {"kind": "command", "model": "claude-opus-5-5",
                                  "egress": "none", "argv": [sys.executable, str(reviewer)]}},
            }))

            def cli(*args):
                result = run_board(list(args), state_home=root / "state", cwd=repo)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                return json.loads(result.stdout)

            board = cli("open", "site/sessions/plans/2026-11-28-theme-switching.md",
                        "--author-model", "gpt-6", "--reviewers-config", str(cfg), "--wakeup", "wait")
            bid = board["board_id"]
            seat = cli("dispatch", bid, "--poll-interval", "0.05")["seats"][0]
            self.assertEqual(seat["parse_state"], "valid-pass")
            self.assertEqual(cli("collect", bid)["blocking_count"], 0)
            self.assertTrue(cli("check", bid)["converged"])
            self.assertTrue(cli("close", bid)["converged"])
            self.assertIn(CHECKS, (Path(board["board_dir"]) / "round-01/reviews/seat-01.md").read_text())
