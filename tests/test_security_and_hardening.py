"""Security & resource hardening tests: `state_root` directory ignore gate, two-key `.redact.json`
fail-closed quarantine, Git-ignore-aware `self-scan`, and raw `alive_lock_fd` cleanup."""

from __future__ import annotations

import builtins
import errno
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from board import build_parser  # noqa: E402
from rb_lib.cmd_round import cmd_dispatch  # noqa: E402
from rb_lib.privacy import scan_repository_files  # noqa: E402
from rb_lib.runners import open_high_alive_lock_fd as real_open_lock, spawn_seat  # noqa: E402
from rb_lib.snapshots import state_root_tracked_worktree  # noqa: E402
from rb_lib.staging import load_redaction_manifest_strict  # noqa: E402

try:
    from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script

PLAN = "site/sessions/plans/2026-11-28-theme-switching.md"
PASS_BODY = (
    "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
    "print(f'## 结论: 通过\\n## 快照: {snap}')\n"
)


class SecurityAndHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_sec_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)
        self.passer = write_fake_reviewer_script(self.base / "pass.py", PASS_BODY)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cfg(self, payload: dict, name: str = "cfg.json") -> Path:
        payload = {"retry_backoff_sec": 0.2, "default_max_retries": 0, **payload}
        path = self.base / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _cmd(self, script: Path, model: str = "gpt-6.3-astra", timeout: float = 10.0, **extra) -> dict:  # type: ignore[no-untyped-def]
        seat = {"kind": "command", "model": model, "egress": "none", "argv": [sys.executable, str(script)], "timeout_sec": timeout}
        seat.update(extra)
        return seat

    def _open(self, cfg: Path, *extra: str) -> dict:
        res = run_board(
            ["open", PLAN, "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--reviewers-config", str(cfg), *extra],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def _dispatch_inproc(self, argv: list[str]) -> int:
        args = build_parser().parse_args(["dispatch", *argv])
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.repo)
            with patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(self.state_home)}):
                return cmd_dispatch(args)
        finally:
            os.chdir(prev_cwd)

    def _round(self, op: dict, rnum: int = 1) -> dict:
        return json.loads((Path(op["board_dir"]) / f"round-{rnum:02d}/round.json").read_text(encoding="utf-8"))

    def test_01_state_root_ignore_requires_directory_and_rejects_whitelist_negation(self) -> None:
        nested = self.repo / "rbstate"
        nested.mkdir()
        (self.repo / ".gitignore").write_text(
            "rbstate/configs/\nrbstate/inflight/\nrbstate/egress/\nrbstate/boards.json\nrbstate/.registry.lock\nrbstate/*probe*\nrbstate/.*probe*\n",
            encoding="utf-8",
        )
        self.assertIsNotNone(state_root_tracked_worktree(nested))

        (self.repo / ".gitignore").write_text("rbstate/*\n!rbstate/**/\n!*.md\n", encoding="utf-8")
        self.assertIsNotNone(state_root_tracked_worktree(nested))

        (self.repo / ".gitignore").write_text("rbstate/\n", encoding="utf-8")
        self.assertIsNone(state_root_tracked_worktree(nested))

    def test_02_redaction_manifest_two_key_fail_closed_quarantine_and_part_preservation(self) -> None:
        sd = self.base / "manifest_unit"
        sd.mkdir()
        (sd / "seat-01.redact.json").write_text(json.dumps({"literals": ["abc"]}), encoding="utf-8")
        self.assertIsNone(load_redaction_manifest_strict(sd, "seat-01", required=True))
        (sd / "seat-01.redact.json").write_text(json.dumps({"literals": [123], "secret_literals": []}), encoding="utf-8")
        self.assertIsNone(load_redaction_manifest_strict(sd, "seat-01", required=True))

        # Startup exception containing custom env credential literal (`r03-seat01-R3`)
        secret_val = "PlainPwd77"
        cfg_exc = self._cfg({
            "default_seats": ["badbin"],
            "fallback_seats": [],
            "seats": {
                "badbin": {
                    "kind": "command",
                    "model": "gpt-6.3-astra",
                    "egress": "none",
                    "argv": [str(self.base / f"missing-{secret_val}-bin")],
                    "env": {"APP_PASSWORD": secret_val},
                    "timeout_sec": 5,
                }
            },
        }, name="exc_redact.json")
        op_exc = self._open(cfg_exc)
        disp_exc = run_board(["dispatch", op_exc["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(disp_exc.returncode, 0)
        self.assertNotIn(secret_val, disp_exc.stdout)
        r_exc_txt = (Path(op_exc["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8")
        self.assertNotIn(secret_val, r_exc_txt)
        self.assertIn("<REDACTED>", r_exc_txt)

        # Deadline kill when `.redact.json` corrupted preserves `deadline_timeout` & `seal_reason == "deadline"` (`r02-seat02-R1`)
        corrupt_hang = write_fake_reviewer_script(
            self.base / "corrupt_hang.py",
            "from pathlib import Path\n"
            "for p in Path(os.environ['STAGE_ROOT']).rglob('*.redact.json'):\n"
            "    p.write_text('{broken')\n"
            f"sys.stderr.write({secret_val!r} + '\\n'); sys.stderr.flush(); time.sleep(30)\n",
        )
        cfg_dl = self._cfg({
            "default_seats": ["s"],
            "fallback_seats": [],
            "seats": {"s": self._cmd(corrupt_hang, "gpt-6.3-astra", 30, env={"APP_PASSWORD": secret_val, "STAGE_ROOT": str(self.state_home)})},
        }, name="dl_corrupt.json")
        op_dl = self._open(cfg_dl, "--id", "dl-corrupt", "--timeout", "1")
        run_board(["dispatch", op_dl["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        rd_dl = self._round(op_dl)
        self.assertEqual(rd_dl["seal_reason"], "deadline")
        self.assertEqual(rd_dl["seats"][0]["status"], "timeout")
        self.assertEqual(rd_dl["seats"][0]["failure_reason"], "deadline_timeout")
        self.assertTrue(rd_dl["seats"][0]["redaction_quarantined"])
        self.assertNotIn(secret_val, json.dumps(rd_dl))

        # Only `.part` non-empty + corrupt `.redact.json` -> auto-retry succeeds -> Attempt 1 `.part` preserved byte-for-byte (`r02-seat01-R7`)
        once_flag = self.base / "corrupt_once"
        part_corrupt = write_fake_reviewer_script(
            self.base / "part_corrupt.py",
            "from pathlib import Path\n"
            f"f = Path({str(once_flag)!r})\n"
            "if not f.exists():\n"
            "    f.write_text('1')\n"
            "    for p in Path(os.environ['STAGE_ROOT']).rglob('*.redact.json'):\n"
            "        p.write_text('{corrupt')\n"
            f"    print('RAW_PART_WITH_' + {secret_val!r}); sys.exit(0)\n" + PASS_BODY,
        )
        cfg_part = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["s"],
            "fallback_seats": [],
            "seats": {"s": self._cmd(part_corrupt, "gpt-6.3-astra", 10, env={"APP_PASSWORD": secret_val, "STAGE_ROOT": str(self.state_home)})},
        }, name="part_corrupt.json")
        op_p = self._open(cfg_part, "--id", "part-keep")
        run_board(["dispatch", op_p["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        rd_p = self._round(op_p)
        self.assertEqual(rd_p["seats"][0]["status"], "done")
        att1_dir = self.state_home / "inflight" / op_p["board_id"] / "round-01" / rd_p["seats"][0]["attempt_history"][0]
        self.assertTrue((att1_dir / "seat-01.quarantined").is_file())
        self.assertIn(f"RAW_PART_WITH_{secret_val}", (att1_dir / "seat-01.md.part").read_text(encoding="utf-8"))
        self.assertNotIn(secret_val, (Path(op_p["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8"))

        # `r04-seat01-R4` & `r03-seat01-R5`: `.quarantined` while `round.json` still `running` + restored `.redact.json` never re-consumes `.part`
        cfg_q = self._cfg({"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(self.passer, "gpt-6.3-astra", 10)}}, name="q.json")
        op_q = self._open(cfg_q, "--id", "quar-idem")
        bid_q = op_q["board_id"]
        rdir_q = Path(op_q["board_dir"]) / "round-01"
        rfile_q = rdir_q / "round.json"
        rd_q = json.loads(rfile_q.read_text(encoding="utf-8"))
        qdir = self.state_home / "inflight" / bid_q / "round-01" / "seat-01-9999888877776666"
        qdir.mkdir(parents=True, exist_ok=True)
        part_bytes = f"## 结论: 通过\n## 快照: {op_q['snapshot_id']}\nQuarantinedOriginal\n".encode("utf-8")
        (qdir / "seat-01.md.part").write_bytes(part_bytes)
        (qdir / "seat-01.exit.rc").write_text("0\n", encoding="utf-8")
        (qdir / "seat-01.pgid").write_text("666666\n", encoding="utf-8")
        (qdir / "seat-01.quarantined").write_text("quarantined\n", encoding="utf-8")
        (qdir / "seat-01.redact.json").write_text(json.dumps({"literals": [], "secret_literals": []}), encoding="utf-8")
        now_q = time.time()
        rd_q.update({"dispatch_started_epoch": now_q - 5.0, "deadline_epoch": now_q + 60.0, "window_generation": 1})
        rd_q["seats"][0].update({
            "status": "running",
            "attempt_id": qdir.name,
            "staged_dir": str(qdir),
            "started_epoch": now_q - 4.0,
            "seat_deadline_epoch": now_q + 30.0,
            "attempt_round_deadline_epoch": now_q + 60.0,
            "attempt_window_generation": 1,
        })
        rfile_q.write_text(json.dumps(rd_q), encoding="utf-8")
        self.assertEqual(self._dispatch_inproc([bid_q, "--poll-interval", "0.05"]), 0)
        self.assertEqual((qdir / "seat-01.md.part").read_bytes(), part_bytes)
        self.assertFalse((rdir_q / "reviews/seat-01.md").exists())
        self.assertEqual(self._round(op_q)["seats"][0]["failure_reason"], "redaction_list_unreadable")

        # `r03-seat01-R4`: sealed headless seat with unpublished staged `.md` and deleted `.redact.json` -> `check` refuses readonly read
        (qdir / "seat-01.quarantined").unlink()
        (qdir / "seat-01.redact.json").unlink()
        (qdir / "seat-01.md").write_text(f"## 结论: 通过\n## 快照: {op_q['snapshot_id']}\n", encoding="utf-8")
        rd_ro = self._round(op_q)
        rd_ro["seats"][0].update({"status": "done", "parse_state": "valid-pass", "verdict": "通过", "staged_dir": str(qdir)})
        rd_ro["seats"][0].pop("redaction_quarantined", None)
        raw_before = json.dumps(rd_ro, indent=2)
        rfile_q.write_text(raw_before, encoding="utf-8")
        chk_ro = run_board(["check", bid_q], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(chk_ro.returncode, 2)
        self.assertEqual(json.loads(chk_ro.stdout)["status"], "incomplete")
        self.assertEqual(rfile_q.read_text(encoding="utf-8"), raw_before)

        # `r03-seat01-R5`: tightened `--timeout 1` on quarantined seat never writes `timed_out.md` or deletes `seat-01.md`
        (qdir / "seat-01.quarantined").write_text("quarantined\n", encoding="utf-8")
        (qdir / "seat-01.redact.json").write_text(json.dumps({"literals": [], "secret_literals": []}), encoding="utf-8")
        md_orig = (qdir / "seat-01.md").read_bytes()
        rd_ro["sealed"] = False
        rd_ro["seats"][0]["redaction_quarantined"] = True
        rd_ro["seats"][0]["completed_epoch"] = now_q + 5.0
        rfile_q.write_text(json.dumps(rd_ro), encoding="utf-8")
        self.assertEqual(self._dispatch_inproc([bid_q, "--timeout", "1", "--poll-interval", "0.05"]), 0)
        self.assertFalse((rdir_q / "logs/seat-01.timed_out.md").exists())
        self.assertEqual((qdir / "seat-01.md").read_bytes(), md_orig)

    def test_03_self_scan_git_ignore_fallbacks_and_spawn_seat_raw_fd_no_leak(self) -> None:
        mail = "alice" + "@" + "personal-domain.org"
        (self.repo / ".git/info/exclude").write_text("exported-session.jsonl\nignored_sub/\n", encoding="utf-8")
        (self.repo / "exported-session.jsonl").write_text(f"Author <{mail}>\n", encoding="utf-8")
        self.assertEqual(scan_repository_files(self.repo), [])

        # `r01-seat02-R2`: explicitly scanning a gitignored target subdir OR missing `git` binary falls back to `rglob`!
        ignored_sub = self.repo / "ignored_sub"
        ignored_sub.mkdir()
        (ignored_sub / "secret.txt").write_text(f"Author <{mail}>\n", encoding="utf-8")
        self.assertEqual([h["source"] for h in scan_repository_files(ignored_sub)], ["secret.txt"])
        with patch("subprocess.run", side_effect=FileNotFoundError("no git")):
            hits_nogit = scan_repository_files(ignored_sub)
        self.assertEqual([h["source"] for h in hits_nogit], ["secret.txt"])
        (ignored_sub / "secret.txt").unlink()

        # Raw integer `alive_lock_fd` (`os.fstat -> EBADF`) AND `f_egress` closed when `open(request.md)` or lock fails
        cfg = self._cfg({"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(self.passer, "gpt-6.3-astra", 5)}})
        op = self._open(cfg)
        bid = op["board_id"]
        rdir = Path(op["board_dir"]) / "round-01"
        rdata = self._round(op)

        captured_fds: list[int] = []
        captured_egress: list[object] = []
        real_fdopen = os.fdopen
        real_open = builtins.open

        def track_fdopen(fd: int, *a, **kw):  # type: ignore[no-untyped-def]
            fh = real_fdopen(fd, *a, **kw)
            captured_egress.append(fh)
            return fh

        def track_lock(path: Path) -> int:
            fd = real_open_lock(path)
            captured_fds.append(fd)
            return fd

        def fail_request_open(file, *a, **kw):  # type: ignore[no-untyped-def]
            if str(file).endswith("input/request.md") and a and "rb" in a[0]:
                raise OSError(errno.EACCES, "simulated request.md open failure")
            return real_open(file, *a, **kw)

        with patch("rb_lib.runners.os.fdopen", side_effect=track_fdopen), patch(
            "rb_lib.runners.open_high_alive_lock_fd", side_effect=track_lock
        ), patch("builtins.open", side_effect=fail_request_open):
            with self.assertRaises(OSError):
                spawn_seat(
                    seat_meta=dict(rdata["seats"][0]),
                    seat_cfg={"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(self.passer)]},
                    skill_root=SCRIPTS_DIR.parent,
                    state_root=self.state_home,
                    board_id=bid,
                    round_num=1,
                    round_dir=rdir,
                    snapshot_wt=Path(op["snapshot_worktree"]),
                )

        self.assertEqual(len(captured_fds), 1)
        with self.assertRaises(OSError) as cm:
            os.fstat(captured_fds[0])
        self.assertEqual(cm.exception.errno, errno.EBADF)
        self.assertTrue(captured_egress[-1].closed)  # type: ignore[attr-defined]

        captured_egress.clear()
        with patch("rb_lib.runners.os.fdopen", side_effect=track_fdopen), patch(
            "rb_lib.runners.open_high_alive_lock_fd", side_effect=OSError(errno.ENOLCK, "lock failure")
        ):
            with self.assertRaises(OSError) as cm2:
                spawn_seat(
                    seat_meta=dict(rdata["seats"][0]),
                    seat_cfg={"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(self.passer)]},
                    skill_root=SCRIPTS_DIR.parent,
                    state_root=self.state_home,
                    board_id=bid,
                    round_num=1,
                    round_dir=rdir,
                    snapshot_wt=Path(op["snapshot_worktree"]),
                )
        self.assertEqual(cm2.exception.errno, errno.ENOLCK)
        self.assertTrue(captured_egress[-1].closed)  # type: ignore[attr-defined]


if __name__ == "__main__":
    unittest.main()
