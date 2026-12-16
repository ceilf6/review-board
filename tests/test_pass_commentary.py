"""Tests for shared JSON Schema across Claude, Codex, and agy seats."""

import json
from pathlib import Path
import tempfile
import unittest

from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
from rb_lib.parser import (
    parse_review_markdown,
    translate_agy_json_to_markdown,
    translate_claude_json_to_markdown,
    translate_codex_json_to_markdown,
)


COMMENTARY = """我只抽查了几处跟流程冲突有关的源码，没有发现会让方案出错或要返工的冲突，所以本轮不提意见。核对过的地方：

- §1 的入口与 `scripts/board.py:22` 一致，前后没有矛盾。
- §2 中小建议不计入阻塞项（`parser.py:590-657`），和原有的收敛规则一致。
- §3 的放行校验在结算前执行，不影响原有的复审、轮次上限规则（`parser.py:659-686`）。"""


class StructuredSchemaReviewTests(unittest.TestCase):
    def test_schema_requires_all_top_level_properties_for_openai_strict_mode(self) -> None:
        schema_path = Path(__file__).resolve().parents[1] / "assets/agy-review.schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertEqual(set(schema["required"]), set(schema["properties"].keys()))

    def test_claude_codex_and_agy_structured_pass_with_commentary(self) -> None:
        payload = {
            "verdict": "通过",
            "snapshot": "docs-r01-test",
            "summary": COMMENTARY,
            "findings": [],
        }
        claude_env = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "session_id": "sess-should-not-appear",
            "structured_output": payload,
        }
        claude_md = translate_claude_json_to_markdown(json.dumps(claude_env, ensure_ascii=False))
        self.assertNotIn("sess-should-not-appear", claude_md)
        for label, md in (
            ("claude", claude_md),
            ("codex", translate_codex_json_to_markdown(json.dumps(payload, ensure_ascii=False))),
            ("agy", translate_agy_json_to_markdown(json.dumps(payload, ensure_ascii=False))),
        ):
            with self.subTest(provider=label):
                res = parse_review_markdown(
                    md,
                    expected_snapshot_id="docs-r01-test",
                    round_num=1,
                    seat_id="seat-01",
                    seat_label=label,
                )
                self.assertEqual(res["seat_state"], "valid-pass")
                self.assertEqual(res["items"], [])
                self.assertEqual(res["summary_note"], " ".join(COMMENTARY.split()))

        # Structured findings and contract validation remain intact.
        payload_issue = {
            **payload,
            "findings": [{
                "title": "并发写覆盖状态",
                "severity": "major",
                "evidence": "src/a.py:1",
                "impact": "丢失字段",
                "suggestion": "加文件锁",
            }],
        }
        for label, md in (
            ("claude", translate_claude_json_to_markdown(json.dumps({**claude_env, "structured_output": payload_issue}))),
            ("codex", translate_codex_json_to_markdown(json.dumps(payload_issue))),
        ):
            res = parse_review_markdown(
                md,
                expected_snapshot_id="docs-r01-test",
                round_num=1,
                seat_id="seat-01",
                seat_label=label,
            )
            self.assertEqual(res["seat_state"], "valid-issues")
            self.assertEqual(len(res["items"]), 1)
            self.assertEqual(res["items"][0]["local_id"], "R1")

        with self.assertRaises(ValueError):
            translate_claude_json_to_markdown(json.dumps({**claude_env, "is_error": True}))
        with self.assertRaises(ValueError):
            translate_claude_json_to_markdown(
                json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "通过"})
            )
        with self.assertRaises(ValueError):
            translate_codex_json_to_markdown("")

    def test_e2e_claude_and_codex_schema_pass_with_commentary_converges(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            init_temp_git_repo(repo)
            fake_claude = write_fake_reviewer_script(root / "pass_claude.py", (
                "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
                "assert sys.argv[sys.argv.index('--output-format') + 1] == 'json'\n"
                "schema = json.loads(sys.argv[sys.argv.index('--json-schema') + 1])\n"
                "assert set(schema['required']) == {'verdict', 'snapshot', 'summary', 'findings'}\n"
                "print(json.dumps(dict(\n"
                "    type='result', subtype='success', is_error=False,\n"
                "    session_id='sess-e2e-private-id',\n"
                f"    structured_output=dict(verdict='通过', snapshot=snap, summary={COMMENTARY!r}, findings=[]),\n"
                "), ensure_ascii=False))"
            ))
            fake_codex = write_fake_reviewer_script(root / "pass_codex.py", (
                "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
                "schema_file = sys.argv[sys.argv.index('--output-schema') + 1]\n"
                "schema = json.loads(open(schema_file, encoding='utf-8').read())\n"
                "assert set(schema['required']) == {'verdict', 'snapshot', 'summary', 'findings'}\n"
                "out_file = sys.argv[sys.argv.index('-o') + 1]\n"
                f"open(out_file, 'w', encoding='utf-8').write(json.dumps(dict(verdict='通过', snapshot=snap, summary={COMMENTARY!r}, findings=[]), ensure_ascii=False))\n"
            ))
            cfg = root / "reviewers.json"
            cfg.write_text(json.dumps({
                "default_seats": ["claude", "codex"],
                "fallback_seats": [],
                "default_max_retries": 0,
                "seats": {
                    "claude": {"egress": "none", "cli": str(fake_claude)},
                    "codex": {"egress": "none", "cli": str(fake_codex)},
                },
            }), encoding="utf-8")

            def cli(*args: str) -> dict:
                result = run_board(list(args), state_home=root / "state", cwd=repo)
                self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
                return json.loads(result.stdout)

            board = cli(
                "open",
                "site/sessions/plans/2026-11-28-theme-switching.md",
                "--author-model",
                "gemini-4-carbon-high",
                "--reviewers-config",
                str(cfg),
                "--wakeup",
                "wait",
            )
            bid = board["board_id"]
            seats = cli("dispatch", bid, "--poll-interval", "0.05")["seats"]
            self.assertEqual([s["parse_state"] for s in seats], ["valid-pass", "valid-pass"])
            self.assertEqual(cli("collect", bid)["blocking_count"], 0)
            self.assertTrue(cli("check", bid)["converged"])
            self.assertTrue(cli("close", bid)["converged"])

            round_dir = Path(board["board_dir"]) / "round-01"
            for sid in ("seat-01", "seat-02"):
                review_text = (round_dir / f"reviews/{sid}.md").read_text(encoding="utf-8")
                self.assertIn(" ".join(COMMENTARY.split()), review_text)
                self.assertNotIn("sess-e2e-private-id", review_text)
            self.assertFalse(list((round_dir / "logs").glob("*.raw.json")))

    def test_claude_nonzero_exit_strips_envelope_metadata_from_diagnostics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            init_temp_git_repo(repo)
            failing = write_fake_reviewer_script(root / "fail_claude.py", (
                "sys.stdin.read()\n"
                "print(json.dumps({\n"
                "    'type': 'result',\n"
                "    'subtype': 'error_during_execution',\n"
                "    'is_error': True,\n"
                "    'result': \"The 'claude-opus-99' model is not supported\",\n"
                "    'session_id': 'sess-sensitive-998877',\n"
                "    'account': {'uuid': 'acct-sensitive-112233'},\n"
                "}))\n"
                "sys.exit(1)\n"
            ))
            cfg = root / "reviewers.json"
            cfg.write_text(json.dumps({
                "default_seats": ["claude"],
                "fallback_seats": [],
                "default_max_retries": 0,
                "seats": {"claude": {"egress": "none", "cli": str(failing)}},
            }), encoding="utf-8")

            board = json.loads(run_board([
                "open",
                "site/sessions/plans/2026-11-28-theme-switching.md",
                "--author-model",
                "gpt-6",
                "--reviewers-config",
                str(cfg),
                "--wakeup",
                "wait",
            ], state_home=root / "state", cwd=repo).stdout)
            disp = json.loads(run_board(
                ["dispatch", board["board_id"], "--poll-interval", "0.05"],
                state_home=root / "state",
                cwd=repo,
            ).stdout)
            seat = disp["seats"][0]
            self.assertEqual(seat["status"], "failed")
            self.assertTrue(seat.get("model_unsupported"))
            round_json_text = (Path(board["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8")
            self.assertIn("not supported", round_json_text)
            self.assertNotIn("sess-sensitive-998877", round_json_text)
            self.assertNotIn("acct-sensitive-112233", round_json_text)


if __name__ == "__main__":
    unittest.main()
