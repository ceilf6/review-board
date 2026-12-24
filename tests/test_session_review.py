"""End-to-end session review with recording CLIs and disposable native stores."""
import json
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
import uuid

from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
from rb_lib.egress_config import dispatch_config_snapshot_path
from rb_lib.locks import read_json
from rb_lib.session_review import fingerprint
from rb_lib.staging import open_high_alive_lock_fd


MODELS = {"codex": "gpt-test", "claude": "claude-test", "agy": "gemini-test"}
FAKE = r"""
from pathlib import Path
args = sys.argv[1:]
tool = Path(sys.argv[0]).name
flag = dict(codex="resume", claude="--resume", agy="--conversation")[tool]
sid = args[args.index(flag)+(2 if tool=="codex" else 1)]
if tool == "agy":
    arg = next(x for x in args if x.startswith("-p="))
    request = Path(re.search(r'(/[^\n ]+/request.md)', arg)[1]).read_text()
else:
    request = sys.stdin.read()
snap = re.search(r'snapshot_id:\s*(\S+)', request)[1]
out = Path.home()/tool
out.write_text(json.dumps(args))
if (Path.home()/"unsupported").exists():
    error = "Unknown model: " + sid
    envelope = {"codex": dict(type="turn.failed", error=dict(message=error)),
                "claude": dict(type="result", is_error=True, result=error),
                "agy": dict(status="ERROR", error=error)}[tool]
    print(json.dumps(dict(envelope, history="private_marker")))
    sys.exit(1)
print("diagnostic " + sid, file=sys.stderr)
if tool == 'agy':
    assert snap in arg and "JSON Schema" not in arg and "--json-schema" not in args
if (Path.home()/"missing").exists():
    sid = None
if (Path.home()/"mismatch").exists():
    sid = "wrong"
body = f'## 结论: 通过\n## 快照: {snap}'
if tool == 'codex':
    print(json.dumps(dict(type='thread.started',thread_id=sid)))
    Path(args[args.index('-o')+1]).write_text(body)
elif tool == 'claude':
    print(json.dumps(dict(type='result',subtype='success',is_error=False,result=body,session_id=sid)))
else:
    print(json.dumps(dict(status="SUCCESS",response=body,conversation_id=sid)))
"""


class SessionReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.state = self.home / "state"
        self.state.mkdir()
        self.repo = self.home / "repo"
        init_temp_git_repo(self.repo)
        self.ids = {k: str(uuid.uuid4()) for k in MODELS}
        self.bindings = self.state / "contexts.json"
        self.bindings.write_text(json.dumps({str(self.repo): self.ids}))
        paths = [
            f".codex/sessions/2026/01/01/rollout-test-{self.ids['codex']}.jsonl",
            f".claude/projects/test/{self.ids['claude']}.jsonl",
            f".gemini/antigravity-cli/conversations/{self.ids['agy']}.db",
        ]
        for path in paths:
            store = self.home / path
            store.parent.mkdir(parents=True)
            store.write_text(json.dumps(dict(cwd=str(self.repo)))+"\n")
        self.bin = self.home / "bin"
        self.bin.mkdir()
        cfg = {"seats": {}}
        for tool, model in MODELS.items():
            cli = write_fake_reviewer_script(self.bin / tool, FAKE)
            cfg["seats"][tool] = dict(model=model, cli=str(cli), egress="none")
        self.cfg = self.state / "reviewers.json"
        self.cfg.write_text(json.dumps(cfg))

    def rb(self, *args, ok=True):
        p = run_board(list(args), state_home=self.state, cwd=self.repo,
                      extra_env={"HOME": str(self.home), "CODEX_HOME": str(self.home / ".codex"),
                                 "CLAUDE_CONFIG_DIR": str(self.home / ".claude")})
        self.assertEqual(p.returncode, 0 if ok else 2, (args, p.stderr, p.stdout[:250]))
        return json.loads(p.stdout) if ok else p.stderr

    def start(self, author, *args, ok=True, context=True):
        return self.rb("open", "docs/sessions/plans/input-validation.md", "--author-cli", author,
                       "--author-model", MODELS[author], "--id", author, "--wakeup", "wait",
                       *(["--with-context"] if context else []), *args, ok=ok)

    def test_all_authors_and_private_frozen_bindings(self):
        for author in MODELS:
            with self.subTest(author=author):
                self.bindings.write_text(json.dumps({str(self.repo): self.ids}))
                info = self.start(author)
                seats = set(MODELS) - {author}
                self.assertEqual({s.split(":")[1] for s in info["seats"]}, seats)
                self.assertEqual(info["fallback_seats"], [])
                self.bindings.unlink()
                self.rb("dispatch", author, "--reviewers-config", str(self.cfg), ok=False)
                self.rb("dispatch", author, "--poll-interval", "0.05")
                rd = Path(info["board_dir"]) / "round-01"
                meta = read_json(rd / "round.json")
                self.assertEqual([s["parse_state"] for s in meta["seats"]], ["valid-pass"] * 2, meta)
                for tool in seats:
                    args = read_json(self.home / tool)
                    self.assertIn(self.ids[tool], args)
                    self.assertNotIn(self.ids[tool], json.dumps(meta)+json.dumps(info)+(rd / "input/request.md").read_text())
                    for path in rd.rglob("*"):
                        if path.is_file():
                            self.assertNotIn(self.ids[tool].encode(), path.read_bytes(), str(path))
                    self.assertFalse({"--fork-session", "--dangerously-skip-permissions", "--last", "--continue"} & set(args))
                    self.assertIn(dict(codex="read-only", claude="Read,Grep,Glob", agy="plan")[tool], args)
                self.rb("close", author)
                self.start(author, context=False, ok=False)

    def test_fail_closed_and_default_unchanged(self):
        self.start("codex", "--seats", "codex", ok=False)
        self.start("codex", "--author-session", self.ids["agy"], ok=False)
        for cfg in ({}, {str(self.repo): dict(self.ids, agy="--last")},
                    {str(self.repo): dict(self.ids, claude=str(uuid.uuid4()))}):
            self.bindings.write_text(json.dumps(cfg))
            self.start("codex", ok=False)
        self.bindings.write_text(json.dumps({str(self.repo): self.ids}))
        self.start("codex", "--seats", "agy", "--author-model", MODELS["agy"], ok=False)
        self.bindings.write_text(json.dumps({str(self.repo): self.ids, "/other": self.ids}))
        self.start("codex", ok=False)
        self.bindings.write_text(json.dumps({str(self.repo): self.ids}))
        self.rb("open", "docs/sessions/plans/input-validation.md", "--with-context",
                "--author-cli", "codex", "--author-model", MODELS["codex"], ok=False)
        duplicate = self.home / ".claude/projects/other" / (self.ids["claude"] + ".jsonl")
        duplicate.parent.mkdir()
        duplicate.touch()
        self.start("codex", ok=False)
        self.bindings.write_text("bad json")
        info = self.start("codex", context=False)
        self.assertEqual(info["fallback_seats"], ["dsh"])

    def test_wrong_receipts_then_manual_retry(self):
        info = self.start("agy")
        bad = self.home / "mismatch"
        bad.touch()
        self.rb("dispatch", "agy", "--poll-interval", "0.05")
        path = Path(info["board_dir"]) / "round-01/round.json"
        for seat in read_json(path)["seats"]:
            self.assertEqual(seat["status"], "failed")
            self.assertEqual(len(seat["attempts"]),1)
        bad.unlink()
        self.rb("dispatch", "agy", "--retry-failed", "--poll-interval", "0.05")
        self.assertTrue(all(s["parse_state"] == "valid-pass" for s in read_json(path)["seats"]))

    def test_same_session_exclusion_and_frozen_config_loss(self):
        info = self.start("claude", "--seats", "agy")
        locks = self.state / "session-locks"
        locks.mkdir()
        fd = open_high_alive_lock_fd(locks / (fingerprint(self.ids["agy"]) + ".lock"))
        try:
            self.rb("dispatch", "claude", "--poll-interval", "0.05")
            self.assertFalse((self.home / "agy").exists())
            seat = read_json(Path(info["board_dir"]) / "round-01/round.json")["seats"][0]
            self.assertIn("已有正在运行", seat["failure_reason"])
        finally:
            os.close(fd)
        self.rb("dispatch", "claude", "--retry-failed", "--poll-interval", "0.05")
        self.assertIn(self.ids["agy"], read_json(self.home / "agy"))
        self.rb("close", "claude")
        self.start("claude")
        frozen = dispatch_config_snapshot_path(self.state, info["board_id"], 2)
        self.assertEqual(frozen.stat().st_mode & 0o777, 0o600)
        data = read_json(frozen)
        self.assertEqual(data.pop("review_sessions"), {"agy": self.ids["agy"]})
        frozen.write_text(json.dumps(data))
        self.rb("dispatch", "claude", ok=False)

    def test_code_scope_and_summary(self):
        src = self.repo / "src/app.py"
        src.write_text(src.read_text() + "# change\n")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-qam", "change"], check=True)
        info = self.rb("open", "--code", "--base", "HEAD~1", "--id", "ctx-code",
                       "--author-cli", "codex", "--author-model", MODELS["codex"],
                       "--with-context", "--wakeup", "wait")
        self.rb("dispatch", "ctx-code", "--poll-interval", "0.05")
        self.assertTrue(self.rb("check", "ctx-code")["converged"])
        self.rb("close", "ctx-code")
        summary = (Path(info["board_dir"]) / "cr-summary.md").read_text()
        self.assertIn("原会话续评", summary)
        self.assertTrue(all(sid not in summary for sid in self.ids.values()))

    def test_orphan_requires_matching_receipt_and_never_silently_relaunches(self):
        script = Path(__file__).resolve().parents[1] / "scripts"
        crash = """
import os, sys
sys.path.insert(0, sys.argv.pop(1))
import board
from rb_lib import cmd_round
original = cmd_round.spawn_seat
def interrupt(**kwargs):
    if not os.getenv('BEFORE'):
        running = original(**kwargs)
        running.proc.wait(timeout=10)
    os._exit(17)
cmd_round.spawn_seat = interrupt
args = board.build_parser().parse_args(sys.argv[1:])
args.func(args)
"""
        for i, variant in enumerate(("normal", "missing", "mismatch", "prefork")):
            with self.subTest(variant=variant):
                alias = "recover-" + str(i)
                info = self.start("codex", "--seats", "claude", "--id", alias)
                env = dict(os.environ, HOME=str(self.home), REVIEW_BOARD_HOME=str(self.state),
                           CLAUDE_CONFIG_DIR=str(self.home / ".claude"))
                for key in ("CODEX_THREAD_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID",
                            "CLAUDECODE", "ANTIGRAVITY_CONVERSATION_ID", "REVIEW_BOARD_AUTHOR_SESSION"):
                    env.pop(key, None)
                if variant == "prefork":
                    env["BEFORE"] = "1"
                marker = self.home / variant
                marker.touch()
                result = subprocess.run([sys.executable, "-c", crash, str(script), "dispatch", alias],
                                        cwd=self.repo, env=env, timeout=20)
                self.assertEqual(result.returncode, 17)
                marker.unlink()
                (self.home / "claude").unlink(missing_ok=True)
                self.rb("dispatch", alias)
                self.assertFalse((self.home / "claude").exists())
                seat = read_json(Path(info["board_dir"]) / "round-01/round.json")["seats"][0]
                self.assertEqual(seat["status"], "done" if variant == "normal" else "failed", seat)

    def test_native_stdout_failure_is_actionable_and_redacted(self):
        (self.home / "unsupported").touch()
        for author in ("codex", "claude"):
            info = self.start(author)
            result = self.rb("dispatch", author, "--poll-interval", "0.05")
            self.assertTrue(result["cli_upgrade_hints"])
            data = read_json(Path(info["board_dir"]) / "round-01/round.json")
            for seat in data["seats"]:
                self.assertTrue(seat["model_unsupported"])
                self.assertNotIn(self.ids[seat["seat_key"]], json.dumps([result, data]))
            self.assertNotIn("private_marker", json.dumps([result, data]))
