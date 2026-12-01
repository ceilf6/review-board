"""Crash-window hardening (#11), retry state-machine rollback, Git-ignore gates, and fail-closed redaction tests."""

from __future__ import annotations

import builtins
import errno
import json
import os
from pathlib import Path
import shutil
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
from rb_lib.recovery import WindowBinding, recover_running_seat  # noqa: E402
from rb_lib.runners import (  # noqa: E402
    finalize_finished_seat,
    kill_running_seat as real_kill_running_seat,
    open_high_alive_lock_fd as real_open_lock,
    spawn_seat,
)
from rb_lib.scheduling import WINDOW_RETRY, epoch_to_iso  # noqa: E402
from rb_lib.snapshots import state_root_tracked_worktree  # noqa: E402
from rb_lib.staging import (  # noqa: E402
    complete_pending_cap_archives as real_complete_cap,
    load_redaction_manifest_strict,
    publish_persisted_staged_seats,
    try_seal_round as real_try_seal_round,
)

try:
    from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script

PLAN = "site/sessions/plans/2026-11-28-theme-switching.md"
PASS_BODY = (
    "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
    "print(f'## 结论: 通过\\n## 快照: {snap}')\n"
)


class CrashWindowsAndHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_cw_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)
        self.passer = write_fake_reviewer_script(self.base / "pass.py", PASS_BODY)
        self.failer = write_fake_reviewer_script(self.base / "fail.py", "sys.stdin.read(); sys.stderr.write('boom\\n'); sys.exit(1)\n")
        self.sleeper = write_fake_reviewer_script(self.base / "sleep.py", "time.sleep(30)\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cfg(self, payload: dict, name: str = "cfg.json") -> Path:
        payload = {"retry_backoff_sec": 0.25, "default_max_retries": 0, **payload}
        path = self.base / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _cmd(self, script: Path, model: str = "gpt-6.2-astra", timeout: float = 10.0, **extra) -> dict:  # type: ignore[no-untyped-def]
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

    def test_01_tightened_timeout_boundaries_no_duplicate_late_and_submit_replace_wins(self) -> None:
        slow = write_fake_reviewer_script(self.base / "slow_10.py", "time.sleep(10)\n" + PASS_BODY)
        fast_ok = write_fake_reviewer_script(self.base / "fast_14.py", "time.sleep(1.3)\n" + PASS_BODY)
        cfg = self._cfg({"default_seats": ["fast", "slow"], "fallback_seats": [], "seats": {
            "fast": self._cmd(fast_ok, "gpt-6.2-astra", 30),
            "slow": self._cmd(slow, "gemini-4-carbon-high", 30),
        }})
        op = self._open(cfg)
        bid = op["board_id"]
        jn = json.loads(run_board(["join", bid, "--as", "ext-b", "--model", "deepseek-flash"], state_home=self.state_home, cwd=self.repo).stdout)

        def crash_once_fast_done(**kwargs):  # type: ignore[no-untyped-def]
            rd = json.loads(Path(kwargs["round_file"]).read_text(encoding="utf-8"))
            if rd["seats"][0]["status"] == "done":
                raise KeyboardInterrupt("stop once fast is done")
            return real_try_seal_round(**kwargs)

        with patch("rb_lib.cmd_round.try_seal_round", side_effect=crash_once_fast_done):
            with self.assertRaises(KeyboardInterrupt):
                self._dispatch_inproc([bid, "--poll-interval", "0.05"])

        # Interactive seat submits at t > 1s while dispatch is offline (still within 2775s window)
        sub1 = run_board(
            ["submit", "--ticket", jn["ticket"]],
            state_home=self.state_home,
            cwd=self.repo,
            input_text=f"## 结论: 请求修改\n## 快照: {op['snapshot_id']}\n\n### [R1] 旧版交互意见\n- 严重度: blocker\n- 依据: a\n- 影响: b\n- 建议: c\n",
        )
        self.assertEqual(sub1.returncode, 0, sub1.stderr)

        # Boundary A: crash BEFORE Step 1 atomic_write_json persists `pending_cap_archive` -> zero `late/` written!
        from rb_lib import locks as locks_mod
        real_awj = locks_mod.atomic_write_json

        def crash_before_cap_persist(path: Path, data: dict, mode: int = 0o600) -> None:
            if path.name == "round.json" and any(s.get("pending_cap_archive") for s in data.get("seats", [])):
                raise KeyboardInterrupt("boundary A: before round.json persist")
            real_awj(path, data, mode=mode)

        with patch("rb_lib.cmd_round.atomic_write_json", side_effect=crash_before_cap_persist):
            with self.assertRaises(KeyboardInterrupt):
                self._dispatch_inproc([bid, "--timeout", "1", "--poll-interval", "0.05"])
        self.assertFalse((Path(op["board_dir"]) / f"round-01/late/{jn['seat_id']}.md").exists())
        self.assertEqual(self._round(op)["seats"][2]["status"], "done")

        # Boundary B: let Step 1 persist `pending_cap_archive=True`, then crash BEFORE `complete_pending_cap_archives`!
        calls = {"n": 0}

        def crash_at_boundary_b(rdata: dict, round_dir: Path, state_root: Path) -> bool:
            calls["n"] += 1
            # First call is the entry pre-flush (nothing pending yet); second call is right after Step 1 persist!
            if any(s.get("pending_cap_archive") for s in rdata.get("seats", [])):
                raise KeyboardInterrupt("boundary B: after pending_cap_archive persist")
            return real_complete_cap(rdata, round_dir, state_root)

        with patch("rb_lib.cmd_round.complete_pending_cap_archives", side_effect=crash_at_boundary_b):
            with self.assertRaises(KeyboardInterrupt):
                self._dispatch_inproc([bid, "--timeout", "1", "--poll-interval", "0.05"])

        rdata_b = self._round(op)
        self.assertTrue(rdata_b["seats"][0]["pending_cap_archive"])
        self.assertTrue(rdata_b["seats"][2]["pending_cap_archive"])

        # Subcase B1 (`r02-seat01-R3`): interactive reviewer runs `submit --replace` with NEW late text before dispatch resumes!
        sub_new = run_board(
            ["submit", "--ticket", jn["ticket"], "--replace"],
            state_home=self.state_home,
            cwd=self.repo,
            input_text=f"## 结论: 通过\n## 快照: {op['snapshot_id']}\n\n新版替换迟到意见正文_NEW_LATE\n",
        )
        self.assertEqual(sub_new.returncode, 0, sub_new.stderr)

        # Subcase B2 (`r03-seat01-R1`): immediately run `dispatch --retry-failed` with fast passer for both headless seats!
        cfg_fast = self._cfg({"default_seats": ["fast", "slow"], "fallback_seats": [], "seats": {
            "fast": self._cmd(self.passer, "gpt-6.2-astra", 10),
            "slow": self._cmd(self.passer, "gemini-4-carbon-high", 10),
        }}, name="cfg_fast.json")
        res_rf = run_board(
            ["dispatch", bid, "--retry-failed", "--reviewers-config", str(cfg_fast), "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(res_rf.returncode, 0, res_rf.stderr)
        # Old headless review archived to `logs/seat-01.timed_out.md`, new headless review published to `reviews/seat-01.md`
        self.assertTrue((Path(op["board_dir"]) / "round-01/logs/seat-01.timed_out.md").is_file())
        self.assertTrue((Path(op["board_dir"]) / "round-01/reviews/seat-01.md").is_file())
        self.assertFalse((Path(op["board_dir"]) / f"round-01/reviews/{jn['seat_id']}.md").exists())
        late_file = Path(op["board_dir"]) / f"round-01/late/{jn['seat_id']}.md"
        self.assertIn("新版替换迟到意见正文_NEW_LATE", late_file.read_text(encoding="utf-8"))
        self.assertNotIn("旧版交互意见", late_file.read_text(encoding="utf-8"))

        # Verify Round 2 `open` ingests the NEW late review once!
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)
        run_board(["close", bid], state_home=self.state_home, cwd=self.repo)
        op2 = json.loads(run_board(
            ["open", PLAN, "--id", op["alias"], "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--reviewers-config", str(cfg_fast)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        req_r2 = Path(op2["request_md"]).read_text(encoding="utf-8")
        self.assertIn("新版替换迟到意见正文_NEW_LATE", req_r2)
        self.assertNotIn("旧版交互意见", req_r2)

    def test_01b_published_before_seal_crash_and_late_submissions_idempotent_backfill(self) -> None:
        cfg = self._cfg({"default_seats": ["h1"], "fallback_seats": [], "seats": {"h1": self._cmd(self.passer, "gpt-6.2-astra", 10)}})
        op = self._open(cfg)
        bid = op["board_id"]
        rdir = Path(op["board_dir"]) / "round-01"
        rfile = rdir / "round.json"
        jn = json.loads(run_board(["join", bid, "--as", "ext-c", "--model", "deepseek-flash"], state_home=self.state_home, cwd=self.repo).stdout)
        sub = run_board(
            ["submit", "--ticket", jn["ticket"]],
            state_home=self.state_home,
            cwd=self.repo,
            input_text=f"## 结论: 通过\n## 快照: {op['snapshot_id']}\n\npublished_interactive_body\n",
        )
        self.assertEqual(sub.returncode, 0, sub.stderr)

        # Simulate: headless + interactive seats finished at t0+5s, `publish_persisted_staged_seats` ran and removed stage_dir,
        # then process crashed BEFORE writing `sealed=True`!
        rdata = json.loads(rfile.read_text(encoding="utf-8"))
        t0 = time.time() - 10.0
        rdata["dispatch_started_epoch"] = t0
        rdata["dispatch_started_at"] = epoch_to_iso(t0)
        rdata["deadline_epoch"] = t0 + 100.0
        rdata["window_generation"] = 1
        rdata["seats"][0].update({
            "status": "done",
            "parse_state": "valid-pass",
            "verdict": "通过",
            "started_epoch": t0 + 1.0,
            "duration_sec": 4.0,
            "attempt_id": "seat-01-aabbccddeeff0011",
            "attempt_window_generation": 1,
        })
        (rdir / "reviews").mkdir(parents=True, exist_ok=True)
        (rdir / "reviews/seat-01.md").write_text(f"## 结论: 通过\n## 快照: {op['snapshot_id']}\n\nheadless_published_body\n", encoding="utf-8")
        publish_persisted_staged_seats(rdir, rdata["seats"], self.state_home)
        for p in (rdir / "reviews/seat-01.md", rdir / f"reviews/{jn['seat_id']}.md"):
            os.utime(p, (t0 + 5.0, t0 + 5.0))
        rdata["late_submissions"] = []
        rfile.write_text(json.dumps(rdata), encoding="utf-8")

        # Tighten `--timeout 1` and inject crash right after `late/<sid>.md` is written (before `round.json` save of `late_submissions`)
        from rb_lib import locks as locks_mod
        real_awj = locks_mod.atomic_write_json
        crashed_once = {"done": False}

        def crash_after_late_written(path: Path, data: dict, mode: int = 0o600) -> None:
            if (
                not crashed_once["done"]
                and path.name == "round.json"
                and (rdir / f"late/{jn['seat_id']}.md").is_file()
            ):
                crashed_once["done"] = True
                raise KeyboardInterrupt("crash after late file written, before late_submissions persisted")
            real_awj(path, data, mode=mode)

        with patch("rb_lib.cmd_round.atomic_write_json", side_effect=crash_after_late_written):
            with self.assertRaises(KeyboardInterrupt):
                self._dispatch_inproc([bid, "--timeout", "1", "--poll-interval", "0.05"])

        # Recover TWICE (`r04-seat01-R5`): `late_submissions` must have EXACTLY 1 entry, `reviews/` emptied, `timed_out.md` created!
        self.assertEqual(self._dispatch_inproc([bid, "--poll-interval", "0.05"]), 0)
        self.assertEqual(self._dispatch_inproc([bid, "--poll-interval", "0.05"]), 0)
        final_r = self._round(op)
        self.assertEqual(len(final_r["late_submissions"]), 1)
        self.assertFalse((rdir / "reviews/seat-01.md").exists())
        self.assertFalse((rdir / f"reviews/{jn['seat_id']}.md").exists())
        self.assertIn("headless_published_body", (rdir / "logs/seat-01.timed_out.md").read_text(encoding="utf-8"))
        self.assertIn("published_interactive_body", (rdir / f"late/{jn['seat_id']}.md").read_text(encoding="utf-8"))

    def test_02_window_generation_mid_batch_crash_exited_and_live_orphans(self) -> None:
        counter_dir = self.base / "counts"
        counter_dir.mkdir()

        def make_counted_passer(tag: str) -> Path:
            return write_fake_reviewer_script(
                self.base / f"cnt_{tag}.py",
                "from pathlib import Path\n"
                f"p = Path({str(counter_dir / tag)!r})\n"
                "n = int(p.read_text()) + 1 if p.exists() else 1\n"
                "p.write_text(str(n))\n" + PASS_BODY,
            )

        p1, p2, p3, p4 = (make_counted_passer(k) for k in ("s1", "s2", "s3", "s4"))
        cfg = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["s1", "s2", "s3", "s4"],
            "fallback_seats": [],
            "seats": {
                "s1": self._cmd(p1, "gpt-6.2-astra", 10),
                "s2": self._cmd(p2, "claude-opus-5-5", 10),
                "s3": self._cmd(p3, "deepseek-flash", 10),
                "s4": self._cmd(p4, "gemini-4-carbon-high", 10),
            },
        })
        op = self._open(cfg)
        bid = op["board_id"]
        rdir = Path(op["board_dir"]) / "round-01"
        rfile = rdir / "round.json"
        rdata = json.loads(rfile.read_text(encoding="utf-8"))

        # Construct baseline pre-upgrade round WITHOUT `window_generation` (`r04-seat01-R1`):
        # s1 = failed, s2 = failed (`r03-seat01-R2`),
        # s3 = running orphan that exited LATE after W1 deadline (`t0+15 > t0+10`) (`r04-seat01-R2`),
        # s4 = running orphan that exited ON TIME before W1 deadline (`t0+5 <= t0+10`) (`r02-seat01-R4`).
        t0 = time.time() - 20.0
        w1_dl = t0 + 10.0
        rdata.pop("window_generation", None)
        rdata.update({"dispatch_started_epoch": t0, "deadline_epoch": w1_dl, "sealed": True, "seal_reason": "deadline"})

        for idx in (0, 1):
            rdata["seats"][idx].update({"status": "failed", "parse_state": "incomplete", "failure_reason": "exit_code=1"})

        for idx, exit_ep in ((2, t0 + 15.0), (3, t0 + 5.0)):
            sid = rdata["seats"][idx]["seat_id"]
            sdir = self.state_home / "inflight" / bid / "round-01" / f"{sid}-0011223344556677"
            sdir.mkdir(parents=True, exist_ok=True)
            (sdir / f"{sid}.redact.json").write_text(json.dumps({"literals": [], "secret_literals": []}), encoding="utf-8")
            (sdir / f"{sid}.pgid").write_text("999999\n", encoding="utf-8")
            rc_f = sdir / f"{sid}.exit.rc"
            rc_f.write_text("0\n", encoding="utf-8")
            md_f = sdir / f"{sid}.md"
            md_f.write_text(f"## 结论: 通过\n## 快照: {op['snapshot_id']}\n", encoding="utf-8")
            os.utime(rc_f, (exit_ep, exit_ep))
            os.utime(md_f, (exit_ep, exit_ep))
            rdata["seats"][idx].update({
                "status": "running",
                "attempt_id": sdir.name,
                "staged_dir": str(sdir),
                "started_epoch": t0 + 1.0,
                "seat_deadline_epoch": t0 + 60.0,
                "attempt_round_deadline_epoch": w1_dl,
            })
        rfile.write_text(json.dumps(rdata), encoding="utf-8")

        # Crash `dispatch --retry-failed` right after s1 (`seat-01`) is spawned & persisted!
        from rb_lib.runners import spawn_seat as real_spawn

        def spawn_s1_then_crash(**kwargs):  # type: ignore[no-untyped-def]
            h = real_spawn(**kwargs)
            if kwargs["seat_meta"]["seat_id"] == "seat-01":
                raise KeyboardInterrupt("crash right after seat-01 relaunched in W2")
            return h

        with patch("rb_lib.cmd_round.spawn_seat", side_effect=spawn_s1_then_crash):
            with self.assertRaises(KeyboardInterrupt):
                self._dispatch_inproc([bid, "--retry-failed", "--poll-interval", "0.05"])

        mid = self._round(op)
        self.assertEqual(mid["window_generation"], 2)
        self.assertTrue(mid["retry_window_inflight"])

        # Resume with PLAIN `dispatch` (no `--retry-failed`!):
        self.assertEqual(self._dispatch_inproc([bid, "--poll-interval", "0.05"]), 0)
        final_r = self._round(op)
        self.assertNotIn("retry_window_inflight", final_r)
        self.assertEqual([s["status"] for s in final_r["seats"]], ["done", "done", "done", "done"])
        # s1, s2, s3 each launched ONCE in W2; s4 (on-time valid orphan) launched ZERO times in W2!
        self.assertEqual((counter_dir / "s1").read_text(), "1")
        self.assertEqual((counter_dir / "s2").read_text(), "1")
        self.assertEqual((counter_dir / "s3").read_text(), "1")
        self.assertFalse((counter_dir / "s4").exists())
        # s3's first attempt was classified as `deadline_timeout` against W1 and did NOT consume W2 `auto_retries_used`!
        self.assertEqual(final_r["seats"][2]["attempts"][0]["failure_reason"], "deadline_timeout")
        self.assertEqual(final_r["seats"][2]["auto_retries_used"], 0)
        self.assertEqual(final_r["seats"][2]["attempt_window_generation"], 2)

    def test_02b_live_auto_retry_adoption_backfills_history_and_per_seat_clock_catches_expiry(self) -> None:
        # 1. Pre-upgrade live orphan with `auto_retries_used=1` (no `attempt_auto_retry`) adopted into W2, then fails once in W2 ->
        #    must archive W1 attempt with `auto_retry=True` AND still get 1 fresh auto-retry in W2 (`r02-seat01-R8`, `r03-seat01-R6`)!
        fail_first = self.base / "adopted_fail_once.py"
        marker = self.base / "adopted_ran"
        write_fake_reviewer_script(
            fail_first,
            f"m = Path({str(marker)!r})\n"
            "if not m.exists():\n"
            "    m.write_text('1'); sys.exit(1)\n" + PASS_BODY,
        )
        live_fail = write_fake_reviewer_script(self.base / "live_fail.py", "time.sleep(1.2)\nsys.stderr.write('adopt_err\\n'); sys.exit(1)\n")
        cfg_adopt = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["s1"],
            "fallback_seats": [],
            "seats": {"s1": self._cmd(live_fail, "gpt-6.2-astra", 20)},
        }, name="adopt.json")
        op = self._open(cfg_adopt)
        bid = op["board_id"]
        rdir = Path(op["board_dir"]) / "round-01"
        rfile = rdir / "round.json"
        rdata = json.loads(rfile.read_text(encoding="utf-8"))
        now = time.time()
        h = spawn_seat(
            seat_meta=rdata["seats"][0],
            seat_cfg={"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(live_fail)]},
            skill_root=SCRIPTS_DIR.parent,
            state_root=self.state_home,
            board_id=bid,
            round_num=1,
            round_dir=rdir,
            snapshot_wt=Path(op["snapshot_worktree"]),
        )
        rdata.update({"dispatch_started_epoch": now - 2.0, "deadline_epoch": now + 60.0})
        rdata["seats"][0].update({
            "status": "running",
            "started_epoch": now - 0.2,
            "seat_deadline_epoch": now + 20.0,
            "attempt_round_deadline_epoch": now + 60.0,
            "auto_retries_used": 1,  # pre-upgrade: no `attempt_auto_retry` field!
            "attempts": [{"attempt_id": "seat-01-prev0000", "status": "failed", "failure_reason": "exit_code=1", "auto_retry": False}],
        })
        rdata["seats"][0].pop("attempt_auto_retry", None)
        rfile.write_text(json.dumps(rdata), encoding="utf-8")

        # Swap config so the fresh auto-retry in W2 passes!
        cfg_pass = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["s1"],
            "fallback_seats": [],
            "seats": {"s1": self._cmd(self.passer, "gpt-6.2-astra", 20)},
        }, name="adopt_pass.json")
        res = run_board(
            ["dispatch", bid, "--retry-failed", "--reviewers-config", str(cfg_pass), "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        s1_final = self._round(op)["seats"][0]
        self.assertEqual(s1_final["status"], "done")
        # Attempt 1 (pre), Attempt 2 (adopted live retry -> `auto_retry=True` preserved!), Attempt 3 (W2 auto-retry -> `done`!)
        self.assertEqual(len(s1_final["attempts"]), 3)
        self.assertTrue(s1_final["attempts"][1]["auto_retry"])
        self.assertTrue(s1_final["attempts"][2]["auto_retry"])
        self.assertEqual(s1_final["auto_retries_used"], 1)
        if h.proc is not None:
            h.proc.wait(timeout=5)

        # 2. Per-seat real-time clock sampling (`r04-seat01-R6`): killing seat 1 advances clock past seat 2's old deadline!
        clock_val = [1000.0, 500.0]
        launched_ids: list[str] = []
        sdir1 = self.state_home / "inflight" / bid / "round-01" / "seat-01-aaaaaaaa11111111"
        sdir2 = self.state_home / "inflight" / bid / "round-01" / "seat-02-bbbbbbbb22222222"
        for sd, sid in ((sdir1, "seat-01"), (sdir2, "seat-02")):
            sd.mkdir(parents=True, exist_ok=True)
            (sd / f"{sid}.redact.json").write_text(json.dumps({"literals": [], "secret_literals": []}), encoding="utf-8")
            (sd / f"{sid}.pgid").write_text("888888\n", encoding="utf-8")
        seats_sim = [
            {"seat_id": "seat-01", "origin": "headless", "status": "running", "staged_dir": str(sdir1), "started_epoch": 990.0, "seat_deadline_epoch": 999.0, "attempt_round_deadline_epoch": 1002.0, "attempt_window_generation": 1},
            {"seat_id": "seat-02", "origin": "headless", "status": "running", "staged_dir": str(sdir2), "started_epoch": 990.0, "seat_deadline_epoch": 1050.0, "attempt_round_deadline_epoch": 1002.0, "attempt_window_generation": 1},
        ]
        binding = WindowBinding(mode=WINDOW_RETRY, window_generation=2, deadline_epoch=2000.0, launch_allowed=True)
        alive_Toggle = {"seat-01": True, "seat-02": True}

        def fake_poll(running):  # type: ignore[no-untyped-def]
            return None if alive_Toggle[running.seat_id] else -15

        def slow_kill(running):  # type: ignore[no-untyped-def]
            alive_Toggle[running.seat_id] = False
            clock_val[0] = 1005.0  # advances past seat-02's old window deadline (1002.0)!
            clock_val[1] += 5.0

        with patch("rb_lib.recovery.poll_running_seat", side_effect=fake_poll), patch(
            "rb_lib.recovery.kill_running_seat", side_effect=slow_kill
        ):
            for idx in (0, 1):
                recover_running_seat(
                    srec=seats_sim[idx],
                    seats_list=seats_sim,
                    idx=idx,
                    state_root=self.state_home,
                    board_id=bid,
                    round_num=1,
                    expected_snapshot_id=op["snapshot_id"],
                    dispatch_start=490.0,
                    binding=binding,
                    active_procs={},
                    launch_fn=lambda sr: launched_ids.append(sr["seat_id"]),
                    clock_fn=lambda: (clock_val[0], clock_val[1]),
                )
        self.assertEqual(seats_sim[1]["failure_reason"], "deadline_timeout")
        self.assertEqual(launched_ids, ["seat-01", "seat-02"])

    def test_03_legacy_round_plain_adopt_vs_retry_failed_mid_batch_resume(self) -> None:
        # Subcase A (`r03-seat01-R7`): plain `dispatch` on legacy round past old ISO deadline adopts live orphan without killing!
        slow_pass = write_fake_reviewer_script(self.base / "leg_live.py", "time.sleep(1.0)\n" + PASS_BODY)
        cfg = self._cfg({"default_seats": ["s1"], "fallback_seats": [], "seats": {"s1": self._cmd(slow_pass, "gpt-6.2-astra", 10)}})
        op = self._open(cfg)
        bid = op["board_id"]
        rdir = Path(op["board_dir"]) / "round-01"
        rfile = rdir / "round.json"
        rdata = json.loads(rfile.read_text(encoding="utf-8"))
        h = spawn_seat(
            seat_meta=rdata["seats"][0],
            seat_cfg={"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(slow_pass)]},
            skill_root=SCRIPTS_DIR.parent,
            state_root=self.state_home,
            board_id=bid,
            round_num=1,
            round_dir=rdir,
            snapshot_wt=Path(op["snapshot_worktree"]),
        )
        orig_att_id = rdata["seats"][0]["attempt_id"]
        for k in ("scheduling_version", "dispatch_started_epoch", "deadline_epoch", "window_generation", "round_budget_sec"):
            rdata.pop(k, None)
        past_iso = epoch_to_iso(time.time() - 5.0, millis=False)
        rdata["deadline"] = past_iso
        rdata["seats"][0]["status"] = "running"
        rdata["seats"][0]["started_at"] = epoch_to_iso(time.time() - 6.0, millis=False)
        for fk in ("started_epoch", "seat_deadline_epoch", "attempt_round_deadline_epoch", "attempt_window_generation"):
            rdata["seats"][0].pop(fk, None)
        rfile.write_text(json.dumps(rdata), encoding="utf-8")

        self.assertEqual(self._dispatch_inproc([bid, "--poll-interval", "0.05"]), 0)
        adopted_seat = self._round(op)["seats"][0]
        self.assertEqual(adopted_seat["status"], "done")
        self.assertEqual(adopted_seat["attempt_id"], orig_att_id)  # never killed or relaunched!
        if h.proc is not None:
            h.proc.wait(timeout=5)

        # Subcase B (`r01-seat01-R3` + `D4`): 3-seat legacy round, `--retry-failed` crashes after seat 1 -> plain `dispatch`
        # continues Window 2 (does NOT open Window 3) and judges seat 2's late exit against frozen legacy ISO deadline!
        cfg3 = self._cfg({
            "default_seats": ["a", "b", "c"],
            "fallback_seats": [],
            "seats": {k: self._cmd(self.passer, "gpt-6.2-astra", 10) for k in ("a", "b", "c")},
        }, name="leg3.json")
        op3 = json.loads(run_board(
            ["open", PLAN, "--id", "leg-3", "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--reviewers-config", str(cfg3)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid3 = op3["board_id"]
        rfile3 = Path(op3["board_dir"]) / "round-01/round.json"
        rd3 = json.loads(rfile3.read_text(encoding="utf-8"))
        for k in ("scheduling_version", "dispatch_started_epoch", "deadline_epoch", "window_generation", "round_budget_sec"):
            rd3.pop(k, None)
        old_dl = time.time() - 20.0
        rd3["deadline"] = epoch_to_iso(old_dl, millis=False)
        rd3["seats"][0].update({"status": "failed", "parse_state": "incomplete", "failure_reason": "exit_code=1"})
        # Seat 2: legacy running orphan that exited at `old_dl + 5.0` (late relative to W1, before W2!)
        sdir_b = self.state_home / "inflight" / bid3 / "round-01" / "seat-02-1234567890abcdef"
        sdir_b.mkdir(parents=True, exist_ok=True)
        (sdir_b / "seat-02.redact.json").write_text(json.dumps({"literals": [], "secret_literals": []}), encoding="utf-8")
        (sdir_b / "seat-02.pgid").write_text("777777\n", encoding="utf-8")
        rc_b = sdir_b / "seat-02.exit.rc"
        rc_b.write_text("0\n", encoding="utf-8")
        md_b = sdir_b / "seat-02.md"
        md_b.write_text(f"## 结论: 通过\n## 快照: {op3['snapshot_id']}\n", encoding="utf-8")
        os.utime(rc_b, (old_dl + 5.0, old_dl + 5.0))
        os.utime(md_b, (old_dl + 5.0, old_dl + 5.0))
        rd3["seats"][1].update({
            "status": "running",
            "attempt_id": sdir_b.name,
            "staged_dir": str(sdir_b),
            "started_at": epoch_to_iso(old_dl - 5.0, millis=False),
        })
        for fk in ("started_epoch", "seat_deadline_epoch", "attempt_round_deadline_epoch"):
            rd3["seats"][1].pop(fk, None)
        rd3["seats"][2].update({"status": "failed", "parse_state": "incomplete", "failure_reason": "exit_code=1"})
        rfile3.write_text(json.dumps(rd3), encoding="utf-8")

        from rb_lib.runners import spawn_seat as real_spawn

        def crash_after_first(**kwargs):  # type: ignore[no-untyped-def]
            h_sp = real_spawn(**kwargs)
            if kwargs["seat_meta"]["seat_id"] == "seat-01":
                raise KeyboardInterrupt("crash after seat-01 on legacy retry-failed")
            return h_sp

        with patch("rb_lib.cmd_round.spawn_seat", side_effect=crash_after_first):
            with self.assertRaises(KeyboardInterrupt):
                self._dispatch_inproc([bid3, "--retry-failed", "--poll-interval", "0.05"])

        self.assertEqual(self._dispatch_inproc([bid3, "--poll-interval", "0.05"]), 0)
        final3 = self._round(op3)
        self.assertEqual(final3["window_generation"], 2)  # did NOT open Window 3!
        self.assertEqual(final3["seats"][1]["attempts"][0]["failure_reason"], "deadline_timeout")
        self.assertEqual([s["status"] for s in final3["seats"]], ["done", "done", "done"])

    def test_04_online_dual_deadline_earliest_wins_joined_force_seal_and_offline_retrying(self) -> None:
        # 1. Real `join` (`status=="joined"`) + forced deadline seal -> `timeout/deadline_timeout`, no `attempts`, closeable!
        cfg = self._cfg({"default_seats": ["fast"], "fallback_seats": [], "seats": {"fast": self._cmd(self.passer, "gpt-6.2-astra", 10)}})
        op = self._open(cfg, "--expect", "1", "--timeout", "1")
        bid = op["board_id"]
        run_board(["join", bid, "--as", "ghost-ext", "--model", "deepseek-flash"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(self._dispatch_inproc([bid, "--poll-interval", "0.05"]), 0)
        rd_j = self._round(op)
        self.assertEqual(rd_j["seal_reason"], "deadline")
        joined_s = rd_j["seats"][1]
        self.assertEqual(joined_s["status"], "timeout")
        self.assertEqual(joined_s["failure_reason"], "deadline_timeout")
        self.assertNotIn("attempts", joined_s)
        self.assertEqual(run_board(["collect", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)
        self.assertEqual(run_board(["check", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)
        self.assertEqual(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)

        # 2. Offline-expired `retrying` single seat (`r01-seat01-R7`): plain `dispatch` seals as `deadline` and rolls back retry!
        op_ret = json.loads(run_board(
            ["open", PLAN, "--id", "ret-exp", "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        rfile_ret = Path(op_ret["board_dir"]) / "round-01/round.json"
        rd_ret = json.loads(rfile_ret.read_text(encoding="utf-8"))
        t_past = time.time() - 30.0
        rd_ret.update({"dispatch_started_epoch": t_past, "deadline_epoch": t_past + 10.0, "timeout_sec": 10, "window_generation": 1})
        rd_ret["seats"][0].update({
            "status": "retrying",
            "attempt_id": "seat-01-deadbeef00001111",
            "attempt_window_generation": 1,
            "auto_retries_used": 1,
            "retry_not_before_epoch": t_past + 20.0,
            "retry_not_before": epoch_to_iso(t_past + 20.0),
            "last_failure": {"attempt_id": "seat-01-deadbeef00001111", "status": "failed", "failure_reason": "exit_code=1: boom"},
            "attempts": [{"attempt_id": "seat-01-deadbeef00001111", "status": "failed", "failure_reason": "exit_code=1: boom", "auto_retry": False}],
        })
        rfile_ret.write_text(json.dumps(rd_ret), encoding="utf-8")
        self.assertEqual(self._dispatch_inproc([op_ret["board_id"], "--poll-interval", "0.05"]), 0)
        fin_ret = self._round(op_ret)
        self.assertEqual(fin_ret["seal_reason"], "deadline")
        s_ret = fin_ret["seats"][0]
        self.assertEqual(s_ret["status"], "failed")
        self.assertEqual(s_ret["failure_reason"], "exit_code=1: boom")
        self.assertEqual(s_ret["auto_retries_used"], 0)
        self.assertEqual(s_ret["retry_skipped"], "insufficient_budget")
        self.assertNotIn("retry_not_before", s_ret)
        self.assertNotIn("last_failure", s_ret)
        self.assertEqual([a["failure_reason"] for a in s_ret["attempts"]], ["exit_code=1: boom"])

        # 3. Online dual-deadline jump (`r02-seat01-R6`): window deadline (1s) < seat deadline (2s), sleep overshoots to +2.5s!
        cfg_dual = self._cfg({"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(self.sleeper, "gpt-6.2-astra", 2)}}, name="dual.json")
        op_d = json.loads(run_board(
            ["open", PLAN, "--id", "dual-dl", "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--timeout", "1", "--reviewers-config", str(cfg_dual)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        real_sleep = time.sleep
        overshot = {"done": False}

        def overshoot_once(sec: float) -> None:
            if not overshot["done"]:
                overshot["done"] = True
                real_sleep(2.3)
            else:
                real_sleep(sec)

        with patch("rb_lib.cmd_round.time.sleep", side_effect=overshoot_once):
            self.assertEqual(self._dispatch_inproc([op_d["board_id"], "--poll-interval", "0.2"]), 0)
        fin_d = self._round(op_d)
        self.assertEqual(fin_d["seats"][0]["failure_reason"], "deadline_timeout")
        self.assertEqual(fin_d["seal_reason"], "deadline")

        # Converse dual-deadline jump: seat deadline (1s) < window deadline (2s), sleep overshoots to +2.3s -> `seat_timeout`!
        cfg_seat_first = self._cfg({"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(self.sleeper, "gpt-6.2-astra", 1)}}, name="dual_sf.json")
        op_sf = json.loads(run_board(
            ["open", PLAN, "--id", "dual-sf", "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--timeout", "2", "--reviewers-config", str(cfg_seat_first)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        overshot_sf = {"done": False}

        def overshoot_sf_once(sec: float) -> None:
            if not overshot_sf["done"]:
                overshot_sf["done"] = True
                real_sleep(2.3)
            else:
                real_sleep(sec)

        with patch("rb_lib.cmd_round.time.sleep", side_effect=overshoot_sf_once):
            self.assertEqual(self._dispatch_inproc([op_sf["board_id"], "--poll-interval", "0.2"]), 0)
        fin_sf = self._round(op_sf)
        self.assertEqual(fin_sf["seats"][0]["failure_reason"], "seat_timeout")
        self.assertEqual(fin_sf["seal_reason"], "all_seats_terminal")

    def test_05_state_root_ignore_requires_directory_and_rejects_whitelist_negation(self) -> None:
        nested = self.repo / "rbstate"
        nested.mkdir()
        # 1. Subtrees ignored, but `rbstate` directory itself NOT ignored (`r02-seat01-R5`) -> refused!
        (self.repo / ".gitignore").write_text(
            "rbstate/configs/\nrbstate/inflight/\nrbstate/egress/\nrbstate/boards.json\nrbstate/.registry.lock\nrbstate/*probe*\nrbstate/.*probe*\n",
            encoding="utf-8",
        )
        self.assertIsNotNone(state_root_tracked_worktree(nested))

        # 2. Whitelist negation `*` + `!*/` + `!*.md` exposing deep `seat-01.md` (`r02-seat02-R3`) -> refused!
        (self.repo / ".gitignore").write_text("rbstate/*\n!rbstate/**/\n!*.md\n", encoding="utf-8")
        self.assertIsNotNone(state_root_tracked_worktree(nested))

        # 3. Clean directory-level ignore `rbstate/` -> allowed!
        (self.repo / ".gitignore").write_text("rbstate/\n", encoding="utf-8")
        self.assertIsNone(state_root_tracked_worktree(nested))

    def test_06_redaction_manifest_two_key_fail_closed_quarantine_and_part_preservation(self) -> None:
        # 1. Two-key manifest validation (`r02-seat01-R1`)
        sd = self.base / "manifest_unit"
        sd.mkdir()
        (sd / "seat-01.redact.json").write_text(json.dumps({"literals": ["abc"]}), encoding="utf-8")
        self.assertIsNone(load_redaction_manifest_strict(sd, "seat-01", required=True))
        (sd / "seat-01.redact.json").write_text(json.dumps({"literals": [123], "secret_literals": []}), encoding="utf-8")
        self.assertIsNone(load_redaction_manifest_strict(sd, "seat-01", required=True))

        # 2. Startup exception containing custom env credential literal (`r03-seat01-R3`)
        secret_val = " PlainPwd77 ".strip()
        cfg_exc = self._cfg({
            "default_seats": ["badbin"],
            "fallback_seats": [],
            "seats": {
                "badbin": {
                    "kind": "command",
                    "model": "gpt-6.2-astra",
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

        # 3. Deadline kill when `.redact.json` corrupted preserves `deadline_timeout` & `seal_reason == "deadline"` (`r02-seat02-R1`)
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
            "seats": {"s": self._cmd(corrupt_hang, "gpt-6.2-astra", 30, env={"APP_PASSWORD": secret_val, "STAGE_ROOT": str(self.state_home)})},
        }, name="dl_corrupt.json")
        op_dl = json.loads(run_board(
            ["open", PLAN, "--id", "dl-corrupt", "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--timeout", "1", "--reviewers-config", str(cfg_dl)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        run_board(["dispatch", op_dl["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        rd_dl = self._round(op_dl)
        self.assertEqual(rd_dl["seal_reason"], "deadline")
        self.assertEqual(rd_dl["seats"][0]["status"], "timeout")
        self.assertEqual(rd_dl["seats"][0]["failure_reason"], "deadline_timeout")
        self.assertTrue(rd_dl["seats"][0]["redaction_quarantined"])
        self.assertNotIn(secret_val, json.dumps(rd_dl))

        # 4. Only `.part` non-empty + corrupt `.redact.json` -> auto-retry succeeds -> Attempt 1 `.part` preserved byte-for-byte (`r02-seat01-R7`),
        #    AND `.quarantined` while `round.json` still `running` + restored `.redact.json` never re-consumes `.part` (`r04-seat01-R4`, `r03-seat01-R5`)!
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
            "seats": {"s": self._cmd(part_corrupt, "gpt-6.2-astra", 10, env={"APP_PASSWORD": secret_val, "STAGE_ROOT": str(self.state_home)})},
        }, name="part_corrupt.json")
        op_p = json.loads(run_board(
            ["open", PLAN, "--id", "part-keep", "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--reviewers-config", str(cfg_part)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        run_board(["dispatch", op_p["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        rd_p = self._round(op_p)
        self.assertEqual(rd_p["seats"][0]["status"], "done")
        att1_dir = self.state_home / "inflight" / op_p["board_id"] / "round-01" / rd_p["seats"][0]["attempt_history"][0]
        self.assertTrue((att1_dir / "seat-01.quarantined").is_file())
        self.assertIn(f"RAW_PART_WITH_{secret_val}", (att1_dir / "seat-01.md.part").read_text(encoding="utf-8"))
        self.assertNotIn(secret_val, (Path(op_p["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8"))

        # Test `r04-seat01-R4` & `r03-seat01-R5`: quarantined dir with restored valid `.redact.json` while `round.json` is still `running`!
        cfg_q = self._cfg({"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(self.passer, "gpt-6.2-astra", 10)}}, name="q.json")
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
        # Restore a valid `.redact.json` AFTER `.quarantined` was already written!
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
        self.assertEqual(self._round(op_q)["seats"][0]["status"], "failed")
        self.assertEqual(self._round(op_q)["seats"][0]["failure_reason"], "redaction_list_unreadable")

        # 5. Sealed headless seat with staged `.md` and deleted `.redact.json` -> `check` refuses readonly read (`r03-seat01-R4`)!
        rdir_ro = Path(op_q["board_dir"]) / "round-01"
        (qdir / "seat-01.quarantined").unlink()
        (qdir / "seat-01.redact.json").unlink()
        (qdir / "seat-01.md").write_text(f"## 结论: 通过\n## 快照: {op_q['snapshot_id']}\n", encoding="utf-8")
        rd_ro = self._round(op_q)
        rd_ro["seats"][0].update({"status": "done", "parse_state": "valid-pass", "verdict": "通过", "staged_dir": str(qdir)})
        rd_ro["seats"][0].pop("redaction_quarantined", None)
        raw_before = json.dumps(rd_ro, indent=2)
        (rdir_ro / "round.json").write_text(raw_before, encoding="utf-8")
        chk_ro = run_board(["check", bid_q], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(chk_ro.returncode, 2)
        self.assertEqual(json.loads(chk_ro.stdout)["status"], "incomplete")
        self.assertEqual((rdir_ro / "round.json").read_text(encoding="utf-8"), raw_before)

        # Also verify `r03-seat01-R5`: tightened `--timeout 1` on already-quarantined seat never writes `timed_out.md` or deletes `seat-01.md`!
        (qdir / "seat-01.quarantined").write_text("quarantined\n", encoding="utf-8")
        (qdir / "seat-01.redact.json").write_text(json.dumps({"literals": [], "secret_literals": []}), encoding="utf-8")
        md_orig = (qdir / "seat-01.md").read_bytes()
        rd_ro["sealed"] = False
        rd_ro["seats"][0]["redaction_quarantined"] = True
        rd_ro["seats"][0]["started_epoch"] = now_q - 4.0
        rd_ro["seats"][0]["duration_sec"] = 3.0
        os.utime(qdir / "seat-01.exit.rc", (now_q + 5.0, now_q + 5.0))
        (rdir_ro / "round.json").write_text(json.dumps(rd_ro), encoding="utf-8")
        self.assertEqual(self._dispatch_inproc([bid_q, "--timeout", "1", "--poll-interval", "0.05"]), 0)
        self.assertFalse((rdir_ro / "logs/seat-01.timed_out.md").exists())
        self.assertEqual((qdir / "seat-01.md").read_bytes(), md_orig)

    def test_07_self_scan_git_ignore_and_spawn_seat_raw_fd_no_leak(self) -> None:
        # 1. `self-scan` respects `.git/info/exclude` while catching unignored untracked files (`O8`)
        mail = "alice" + "@" + "personal-domain.org"
        (self.repo / ".git/info/exclude").write_text("exported-session.jsonl\n", encoding="utf-8")
        (self.repo / "exported-session.jsonl").write_text(f"Author <{mail}>\n", encoding="utf-8")
        self.assertEqual(scan_repository_files(self.repo), [])
        (self.repo / "unignored-leak.txt").write_text(f"Author <{mail}>\n", encoding="utf-8")
        hits = scan_repository_files(self.repo)
        self.assertEqual([h["source"] for h in hits], ["unignored-leak.txt"])
        (self.repo / "unignored-leak.txt").unlink()

        # 2. `spawn_seat` closes raw integer `alive_lock_fd` (`os.fstat -> EBADF`) AND `f_egress` when `open(request.md)` fails (`r03-seat01-R8`)
        cfg = self._cfg({"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(self.passer, "gpt-6.2-astra", 5)}})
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
                    seat_cfg={"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(self.passer)]},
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

        # Also verify `f_egress` closes when `open_high_alive_lock_fd` itself raises!
        captured_egress.clear()
        with patch("rb_lib.runners.os.fdopen", side_effect=track_fdopen), patch(
            "rb_lib.runners.open_high_alive_lock_fd", side_effect=OSError(errno.ENOLCK, "lock failure")
        ):
            with self.assertRaises(OSError) as cm2:
                spawn_seat(
                    seat_meta=dict(rdata["seats"][0]),
                    seat_cfg={"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(self.passer)]},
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
