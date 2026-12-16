"""Passing review summaries and unstructured findings share the same report header."""

import json
from pathlib import Path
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

    def test_dismissing_ambiguous_prose_does_not_bypass_review(self):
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

        self.assertEqual(settle(), "resolved_need_next_round")
        self.assertEqual(settle("无意见。核对范围：\n- §1：并非完全一致。"), "resolved_need_next_round")
        self.assertEqual(settle("无意见。核对范围：\n- §2：尚未能验证通过。"), "resolved_need_next_round")
        self.assertEqual(settle("已知会覆盖数据，所以本轮不提意见。核对范围：\n- §1：一致。"),
                         "resolved_need_next_round")
        self.assertEqual(settle(note=""), "needs_verdict")
        self.assertEqual(settle(decision="待填写"), "needs_verdict")
        self.assertEqual(settle(decision="采纳"), "resolved_need_next_round")
        self.assertEqual(settle(kind="code"), "resolved_need_next_round")
        self.assertEqual(settle(verdict="请求修改"), "resolved_need_next_round")
        self.assertEqual(settle("写入会覆盖数据。"), "resolved_need_next_round")
        self.assertEqual(settle(COMMENTARY + "\n- 严重度: major"), "resolved_need_next_round")
        self.assertEqual(settle(COMMENTARY + "\n### R1 竞态"), "resolved_need_next_round")
        self.assertEqual(settle(COMMENTARY + "\n### [UNPARSED] 竞态\n- 严重度: major"),
                         "resolved_need_next_round")

    def test_claude_structured_summary_and_findings_are_separate(self):
        from rb_lib.parser import translate_claude_json_to_markdown, translate_agy_json_to_markdown

        payload = {"verdict": "通过", "snapshot": "docs-r01-test", "findings": []}
        data = {"type": "result", "subtype": "success", "is_error": False, "structured_output": payload}

        def translate():
            md = translate_claude_json_to_markdown(json.dumps(data))
            return parse_review_markdown(md, expected_snapshot_id="docs-r01-test", round_num=1,
                                         seat_id="seat-01", seat_label="claude")

        self.assertEqual(translate()["seat_state"], "valid-pass")
        payload["summary"] = "src/a.py:1 会覆盖用户数据"
        result = translate()
        self.assertEqual(result["seat_state"], "valid-issues")
        self.assertEqual(result["items"][0]["local_id"], "UNPARSED")
        self.assertIn(payload["summary"], result["items"][0]["raw_block"])
        payload["summary"] = CHECKS
        self.assertEqual(translate()["seat_state"], "valid-pass")
        agy_md = translate_agy_json_to_markdown(json.dumps(payload))
        self.assertEqual(parse_review_markdown(agy_md, expected_snapshot_id="docs-r01-test", round_num=1,
                                               seat_id="seat-01", seat_label="agy")["seat_state"], "valid-pass")
        payload["summary"] = "本轮不提意见。"
        result = translate()
        self.assertEqual(result["seat_state"], "valid-pass")
        self.assertEqual(result["summary_note"], payload["summary"])
        payload["findings"].append({"title": "竞态", "severity": "major", "evidence": "a:1",
                                   "impact": "覆盖数据", "suggestion": "加锁"})
        self.assertEqual(translate()["seat_state"], "valid-issues")
        payload["findings"][0]["severity"] = "nit"
        payload["summary"] = "src/a.py:1 会覆盖用户数据"
        result = translate()
        self.assertEqual(result["seat_state"], "valid-issues")
        self.assertEqual([(i["local_id"], i["severity"]) for i in result["items"]],
                         [("UNPARSED", "major"), ("R1", "nit")])
        payload["snapshot"] = "other"
        self.assertEqual(translate()["seat_state"], "incomplete")
        data["is_error"] = True
        with self.assertRaises(ValueError):
            translate()
        data["is_error"] = False
        del data["structured_output"]
        data["result"] = "通过"
        with self.assertRaises(ValueError):
            translate()

    def test_commentary_alone_does_not_force_another_round(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            init_temp_git_repo(repo)
            reviewer = write_fake_reviewer_script(root / "pass.py", (
                "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
                "assert sys.argv[sys.argv.index('--output-format') + 1] == 'json'\n"
                "schema = json.loads(sys.argv[sys.argv.index('--json-schema') + 1])\n"
                "assert 'findings' in schema['required']\n"
                "print(json.dumps(dict(type='result', subtype='success', is_error=False, "
                "structured_output=dict(verdict='通过', snapshot=snap, findings=[]))))"
            ))
            cfg = root / "reviewers.json"
            cfg.write_text(json.dumps({
                "default_seats": ["claude"], "fallback_seats": [], "default_max_retries": 0,
                "seats": {"claude": {"egress": "none", "cli": str(reviewer)}},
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
            round_dir = Path(board["board_dir"]) / "round-01"
            self.assertEqual(len((round_dir / "reviews/seat-01.md").read_text().splitlines()), 2)
            self.assertFalse(list((round_dir / "logs").glob("*.raw.json")))
