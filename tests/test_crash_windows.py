"""Crash-window hardening tests (#11): tightened-timeout state machine, publish-before-seal recovery,
window generations, mid-batch `--retry-failed` resume, legacy rounds, and dual-deadline/retry gates."""

from __future__ import annotations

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
from rb_lib.recovery import WindowBinding, recover_running_seat  # noqa: E402
from rb_lib.runners import kill_running_seat as real_kill_seat, spawn_seat  # noqa: E402
from rb_lib.scheduling import WINDOW_RETRY, epoch_to_iso  # noqa: E402
from rb_lib.staging import (  # noqa: E402
    complete_pending_cap_archives as real_complete_cap,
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


class CrashWindowHardeningTests(unittest.TestCase):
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

    def test_01_tightened_timeout_boundaries_bad_ticket_guard_and_submit_replace_dedup(self) -> None:
        slow = write_fake_reviewer_script(self.base / "slow_10.py", "time.sleep(10)\n" + PASS_BODY)
        fast_ok = write_fake_reviewer_script(self.base / "fast_14.py", "time.sleep(1.3)\n" + PASS_BODY)
        cfg = self._cfg({"default_seats": ["fast", "slow"], "fallback_seats": [], "seats": {
            "fast": self._cmd(fast_ok, "gpt-6.3-astra", 30),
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

        sub1 = run_board(
            ["submit", "--ticket", jn["ticket"]],
            state_home=self.state_home,
            cwd=self.repo,
            input_text=f"## 结论: 请求修改\n## 快照: {op['snapshot_id']}\n\n### [R1] 旧版交互意见\n- 严重度: blocker\n- 依据: a\n- 影响: b\n- 建议: c\n",
        )
        self.assertEqual(sub1.returncode, 0, sub1.stderr)

        # Boundary A: crash BEFORE Step 1 `round.json` persist -> zero `late/` written!
        from rb_lib import locks as locks_mod
        real_awj = locks_mod.atomic_write_json

        def crash_before_cap_persist(path: Path, data: dict, mode: int = 0o600) -> None:
            if path.name == "round.json" and any(s.get("pending_cap_archive") for s in data.get("seats", [])):
                raise KeyboardInterrupt("boundary A")
            real_awj(path, data, mode=mode)

        with patch("rb_lib.cmd_round.atomic_write_json", side_effect=crash_before_cap_persist):
            with self.assertRaises(KeyboardInterrupt):
                self._dispatch_inproc([bid, "--timeout", "1", "--poll-interval", "0.05"])
        self.assertFalse((Path(op["board_dir"]) / f"round-01/late/{jn['seat_id']}.md").exists())
        self.assertEqual(self._round(op)["seats"][2]["status"], "done")

        # Boundary B: Step 1 persists `pending_cap_archive=True`, then crash BEFORE `complete_pending_cap_archives`!
        def crash_at_boundary_b(rdata: dict, round_dir: Path, state_root: Path) -> bool:
            if any(s.get("pending_cap_archive") for s in rdata.get("seats", [])):
                raise KeyboardInterrupt("boundary B")
            return real_complete_cap(rdata, round_dir, state_root)

        with patch("rb_lib.cmd_round.complete_pending_cap_archives", side_effect=crash_at_boundary_b):
            with self.assertRaises(KeyboardInterrupt):
                self._dispatch_inproc([bid, "--timeout", "1", "--poll-interval", "0.05"])

        # `r01-seat01-R6`: invalid ticket secret MUST NOT flush `pending_cap_archive` or mutate `round.json` / `late/`!
        rjson_before_bad = (Path(op["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8")
        bad_ticket = jn["ticket"][:-4] + ("0000" if jn["ticket"][-4:] != "0000" else "1111")
        sub_bad = run_board(
            ["submit", "--ticket", bad_ticket, "--replace"],
            state_home=self.state_home,
            cwd=self.repo,
            input_text=f"## 结论: 通过\n## 快照: {op['snapshot_id']}\n",
        )
        self.assertEqual(sub_bad.returncode, 2)
        self.assertEqual((Path(op["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8"), rjson_before_bad)
        self.assertFalse((Path(op["board_dir"]) / f"round-01/late/{jn['seat_id']}.md").exists())

        # `r02-seat01-R3` & `r01-seat01-R7`: valid `submit --replace` flushes old, writes new, and keeps EXACTLY 1 `late_submissions` entry!
        time.sleep(0.02)
        sub_new = run_board(
            ["submit", "--ticket", jn["ticket"], "--replace"],
            state_home=self.state_home,
            cwd=self.repo,
            input_text=f"## 结论: 通过\n## 快照: {op['snapshot_id']}\n\n新版替换迟到意见正文_NEW_LATE\n",
        )
        self.assertEqual(sub_new.returncode, 0, sub_new.stderr)
        self.assertEqual(len(self._round(op)["late_submissions"]), 1)

        # `r03-seat01-R1`: immediately run `dispatch --retry-failed` -> preserves old headless `timed_out.md` and publishes new `reviews/seat-01.md`!
        cfg_fast = self._cfg({"default_seats": ["fast", "slow"], "fallback_seats": [], "seats": {
            "fast": self._cmd(self.passer, "gpt-6.3-astra", 10),
            "slow": self._cmd(self.passer, "gemini-4-carbon-high", 10),
        }}, name="cfg_fast.json")
        res_rf = run_board(
            ["dispatch", bid, "--retry-failed", "--reviewers-config", str(cfg_fast), "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(res_rf.returncode, 0, res_rf.stderr)
        self.assertTrue((Path(op["board_dir"]) / "round-01/logs/seat-01.timed_out.md").is_file())
        self.assertTrue((Path(op["board_dir"]) / "round-01/reviews/seat-01.md").is_file())
        self.assertEqual(len(self._round(op)["late_submissions"]), 1)
        late_file = Path(op["board_dir"]) / f"round-01/late/{jn['seat_id']}.md"
        self.assertIn("新版替换迟到意见正文_NEW_LATE", late_file.read_text(encoding="utf-8"))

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

    def test_02_publish_before_seal_crash_keeps_ontime_done_and_redacts_tightened_env_literals(self) -> None:
        # `Repo Guard #1` + `r01-seat01-R1` + `r01-seat02-R1` + `r01-seat01-R2` + `r01-seat01-R5`:
        # Seat 1 (headless, echoes broad env literal `BACKEND_LABEL`) and Seat 2 (interactive) finish ON TIME before deadline,
        # `publish_persisted_staged_seats(..., remove_stage=False)` writes `reviews/<sid>.md` AFTER `deadline_epoch` (NO utime rollback!),
        # and process crashes BEFORE `sealed=True`!
        env_lit = "sample-private-route-val"
        echo_passer = write_fake_reviewer_script(
            self.base / "echo_env.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}\\nroute=' + os.environ['BACKEND_LABEL'])\n",
        )
        cfg = self._cfg({
            "default_seats": ["h1"],
            "fallback_seats": [],
            "seats": {"h1": self._cmd(echo_passer, "gpt-6.3-astra", 20, env={"BACKEND_LABEL": env_lit})},
        })
        op = self._open(cfg, "--expect", "2")
        bid = op["board_id"]
        rdir = Path(op["board_dir"]) / "round-01"
        rfile = rdir / "round.json"
        jn = json.loads(run_board(["join", bid, "--as", "ext-ontime", "--model", "deepseek-flash"], state_home=self.state_home, cwd=self.repo).stdout)
        sub = run_board(
            ["submit", "--ticket", jn["ticket"]],
            state_home=self.state_home,
            cwd=self.repo,
            input_text=f"## 结论: 通过\n## 快照: {op['snapshot_id']}\n\nontime_interactive_body\n",
        )
        self.assertEqual(sub.returncode, 0, sub.stderr)

        # Crash inside `try_seal_round` right AFTER `publish_persisted_staged_seats(..., remove_stage=False)` at forced deadline!
        from rb_lib import staging as staging_mod
        real_pub = staging_mod.publish_persisted_staged_seats
        crashed = {"once": False}

        def pub_then_crash(round_dir_arg: Path, seats_arg: list, state_root_arg: Path, *, remove_stage: bool = True) -> None:
            real_pub(round_dir_arg, seats_arg, state_root_arg, remove_stage=remove_stage)
            if not remove_stage and not crashed["once"]:
                crashed["once"] = True
                # Persist updated `completed_epoch` on seats while keeping `sealed=False`, simulating crash before `sealed=True`!
                raise KeyboardInterrupt("crash after publish_persisted_staged_seats(remove_stage=False) after deadline")

        with patch("rb_lib.staging.publish_persisted_staged_seats", side_effect=pub_then_crash):
            with self.assertRaises(KeyboardInterrupt):
                self._dispatch_inproc([bid, "--timeout", "2", "--poll-interval", "0.05"])

        # Verify `reviews/seat-01.md` and `reviews/seat-02.md` now exist on disk with REAL post-deadline mtime (`> deadline_epoch`)!
        dl_ep = self._round(op)["deadline_epoch"]
        self.assertGreater((rdir / "reviews/seat-01.md").stat().st_mtime, dl_ep)
        self.assertGreater((rdir / f"reviews/{jn['seat_id']}.md").stat().st_mtime, dl_ep)

        # 1. Widened `--timeout 5` (`Repo Guard Missing Coverage #2`) + plain `dispatch` (no `--timeout`, `Repo Guard #1` / `r01-seat01-R1`):
        #    on-time seats MUST stay `status == "done"` and keep their files in `reviews/`!
        with patch("rb_lib.staging.publish_persisted_staged_seats", side_effect=pub_then_crash):
            self.assertEqual(self._dispatch_inproc([bid, "--poll-interval", "0.05"]), 0)
        rd_ok = self._round(op)
        self.assertEqual(rd_ok["seats"][0]["status"], "done")
        self.assertEqual(rd_ok["seats"][1]["status"], "done")
        self.assertTrue((rdir / "reviews/seat-01.md").is_file())
        self.assertTrue((rdir / f"reviews/{jn['seat_id']}.md").is_file())
        self.assertFalse((rdir / f"late/{jn['seat_id']}.md").exists())

        # 2. Now unseal and run tightened `--timeout 1` where seats finished AFTER 1s (simulate `completed_epoch = start + 1.5`):
        #    also test `r01-seat01-R5` (`PermissionError` on first unlink keeps `pending_cap_archive=True`) AND
        #    `r01-seat01-R2` (`BACKEND_LABEL` broad env literal is masked in BOTH `timed_out.md` files)!
        op_r2 = json.loads(run_board(
            ["open", PLAN, "--id", "pub-redact", "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--expect", "2", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid2 = op_r2["board_id"]
        rdir2 = Path(op_r2["board_dir"]) / "round-01"
        crashed["once"] = False
        slow_echo = write_fake_reviewer_script(
            self.base / "slow_echo.py",
            "time.sleep(1.3)\nsnap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}\\nroute=' + os.environ['BACKEND_LABEL'])\n",
        )
        cfg2 = self._cfg({"default_seats": ["h1"], "fallback_seats": [], "seats": {"h1": self._cmd(slow_echo, "gpt-6.3-astra", 20, env={"BACKEND_LABEL": env_lit})}}, name="cfg2.json")
        with patch("rb_lib.staging.publish_persisted_staged_seats", side_effect=pub_then_crash):
            with self.assertRaises(KeyboardInterrupt):
                self._dispatch_inproc([bid2, "--reviewers-config", str(cfg2), "--timeout", "3", "--poll-interval", "0.05"])

        # Inject `PermissionError` on first unlink of `reviews/seat-01.md` (`r01-seat01-R5`) -> `pending_cap_archive` stays True!
        real_unlink = Path.unlink
        fail_unlink_once = {"done": False}

        def flaky_unlink(self_path: Path, *a, **kw) -> None:  # type: ignore[no-untyped-def]
            if not fail_unlink_once["done"] and self_path.name == "seat-01.md" and self_path.parent.name == "reviews":
                fail_unlink_once["done"] = True
                raise PermissionError("simulated transient unlink permission error")
            real_unlink(self_path, *a, **kw)

        with patch.object(Path, "unlink", flaky_unlink):
            with self.assertRaises(PermissionError):
                self._dispatch_inproc([bid2, "--timeout", "1", "--poll-interval", "0.05"])
        self.assertTrue(self._round(op_r2)["seats"][0]["pending_cap_archive"])

        # Retry recovery without `PermissionError`: completes archive, clears `pending_cap_archive`, and masks `env_lit`!
        self.assertEqual(self._dispatch_inproc([bid2, "--poll-interval", "0.05"]), 0)
        rd2_fin = self._round(op_r2)
        self.assertNotIn("pending_cap_archive", rd2_fin["seats"][0])
        self.assertFalse((rdir2 / "reviews/seat-01.md").exists())
        for log_f in (rdir2 / "logs").glob("*.timed_out.md"):
            txt = log_f.read_text(encoding="utf-8")
            self.assertNotIn(env_lit, txt)
            self.assertIn("<REDACTED>", txt)

    def test_03_window_generation_pre_kill_crash_mid_batch_and_live_adoption(self) -> None:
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
                "s1": self._cmd(p1, "gpt-6.3-astra", 10),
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

        # Spawn a real live sleeper on s1 whose W1 deadline already expired (`r01-seat01-R3`)!
        h_s1 = spawn_seat(
            seat_meta=rdata["seats"][0],
            seat_cfg={"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(self.sleeper)]},
            skill_root=SCRIPTS_DIR.parent,
            state_root=self.state_home,
            board_id=bid,
            round_num=1,
            round_dir=rdir,
            snapshot_wt=Path(op["snapshot_worktree"]),
        )
        t0 = time.time() - 20.0
        w1_dl = t0 + 10.0
        rdata.pop("window_generation", None)
        rdata.update({"dispatch_started_epoch": t0, "deadline_epoch": w1_dl, "timeout_sec": 10, "sealed": True, "seal_reason": "deadline"})
        rdata["seats"][0].update({
            "status": "running",
            "started_epoch": t0 + 1.0,
            "seat_deadline_epoch": t0 + 60.0,
            "attempt_round_deadline_epoch": w1_dl,
        })
        rdata["seats"][1].update({"status": "failed", "parse_state": "incomplete", "failure_reason": "exit_code=1"})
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

        # `r01-seat01-R3`: crash IMMEDIATELY after killing s1's expired orphan, BEFORE launching s1's new attempt!
        def kill_then_crash(running):  # type: ignore[no-untyped-def]
            real_kill_seat(running)
            raise KeyboardInterrupt("crash right after killing expired orphan, before registering new attempt")

        with patch("rb_lib.recovery.kill_running_seat", side_effect=kill_then_crash):
            with self.assertRaises(KeyboardInterrupt):
                self._dispatch_inproc([bid, "--retry-failed", "--poll-interval", "0.05"])
        if h_s1.proc is not None:
            h_s1.proc.wait(timeout=5)

        # New window & `retry_window_inflight` MUST already be on disk so plain `dispatch` continues W2!
        mid = self._round(op)
        self.assertEqual(mid["window_generation"], 2)
        self.assertTrue(mid["retry_window_inflight"])

        self.assertEqual(self._dispatch_inproc([bid, "--poll-interval", "0.05"]), 0)
        final_r = self._round(op)
        self.assertNotIn("retry_window_inflight", final_r)
        self.assertEqual([s["status"] for s in final_r["seats"]], ["done", "done", "done", "done"])
        self.assertEqual((counter_dir / "s1").read_text(), "1")
        self.assertEqual((counter_dir / "s2").read_text(), "1")
        self.assertEqual((counter_dir / "s3").read_text(), "1")
        self.assertFalse((counter_dir / "s4").exists())
        self.assertEqual(final_r["seats"][2]["attempts"][0]["failure_reason"], "deadline_timeout")
        self.assertEqual(final_r["seats"][2]["auto_retries_used"], 0)

    def test_04_live_auto_retry_adoption_and_per_seat_clock_sampling(self) -> None:
        live_fail = write_fake_reviewer_script(self.base / "live_fail.py", "time.sleep(1.0)\nsys.stderr.write('adopt_err\\n'); sys.exit(1)\n")
        cfg_adopt = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["s1"],
            "fallback_seats": [],
            "seats": {"s1": self._cmd(live_fail, "gpt-6.3-astra", 20)},
        }, name="adopt.json")
        op = self._open(cfg_adopt)
        bid = op["board_id"]
        rdir = Path(op["board_dir"]) / "round-01"
        rfile = rdir / "round.json"
        rdata = json.loads(rfile.read_text(encoding="utf-8"))
        now = time.time()
        h = spawn_seat(
            seat_meta=rdata["seats"][0],
            seat_cfg={"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(live_fail)]},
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
            "auto_retries_used": 1,
            "attempts": [{"attempt_id": "seat-01-prev0000", "status": "failed", "failure_reason": "exit_code=1", "auto_retry": False}],
        })
        rdata["seats"][0].pop("attempt_auto_retry", None)
        rfile.write_text(json.dumps(rdata), encoding="utf-8")

        cfg_pass = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["s1"],
            "fallback_seats": [],
            "seats": {"s1": self._cmd(self.passer, "gpt-6.3-astra", 20)},
        }, name="adopt_pass.json")
        res = run_board(
            ["dispatch", bid, "--retry-failed", "--reviewers-config", str(cfg_pass), "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        s1_final = self._round(op)["seats"][0]
        self.assertEqual(s1_final["status"], "done")
        self.assertEqual(len(s1_final["attempts"]), 3)
        self.assertTrue(s1_final["attempts"][1]["auto_retry"])
        self.assertTrue(s1_final["attempts"][2]["auto_retry"])
        if h.proc is not None:
            h.proc.wait(timeout=5)

        # Per-seat real-time clock sampling (`r04-seat01-R6`)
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
        binding = WindowBinding(mode=WINDOW_RETRY, window_generation=2, start_epoch=1000.0, deadline_epoch=2000.0, launch_allowed=True)
        alive_state = {"seat-01": True, "seat-02": True}

        def fake_poll(running):  # type: ignore[no-untyped-def]
            return None if alive_state[running.seat_id] else -15

        def slow_kill(running):  # type: ignore[no-untyped-def]
            alive_state[running.seat_id] = False
            clock_val[0] = 1005.0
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

    def test_05_legacy_round_plain_adopt_vs_retry_failed_mid_batch_resume(self) -> None:
        slow_pass = write_fake_reviewer_script(self.base / "leg_live.py", "time.sleep(1.0)\n" + PASS_BODY)
        cfg = self._cfg({"default_seats": ["s1"], "fallback_seats": [], "seats": {"s1": self._cmd(slow_pass, "gpt-6.3-astra", 10)}})
        op = self._open(cfg)
        bid = op["board_id"]
        rdir = Path(op["board_dir"]) / "round-01"
        rfile = rdir / "round.json"
        rdata = json.loads(rfile.read_text(encoding="utf-8"))
        h = spawn_seat(
            seat_meta=rdata["seats"][0],
            seat_cfg={"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(slow_pass)]},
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
        rdata["deadline"] = epoch_to_iso(time.time() - 5.0, millis=False)
        rdata["seats"][0]["status"] = "running"
        rdata["seats"][0]["started_at"] = epoch_to_iso(time.time() - 6.0, millis=False)
        for fk in ("started_epoch", "seat_deadline_epoch", "attempt_round_deadline_epoch", "attempt_window_generation"):
            rdata["seats"][0].pop(fk, None)
        rfile.write_text(json.dumps(rdata), encoding="utf-8")

        self.assertEqual(self._dispatch_inproc([bid, "--poll-interval", "0.05"]), 0)
        adopted_seat = self._round(op)["seats"][0]
        self.assertEqual(adopted_seat["status"], "done")
        self.assertEqual(adopted_seat["attempt_id"], orig_att_id)
        if h.proc is not None:
            h.proc.wait(timeout=5)

        cfg3 = self._cfg({
            "default_seats": ["a", "b", "c"],
            "fallback_seats": [],
            "seats": {k: self._cmd(self.passer, "gpt-6.3-astra", 10) for k in ("a", "b", "c")},
        }, name="leg3.json")
        op3 = self._open(cfg3, "--id", "leg-3")
        bid3 = op3["board_id"]
        rfile3 = Path(op3["board_dir"]) / "round-01/round.json"
        rd3 = json.loads(rfile3.read_text(encoding="utf-8"))
        for k in ("scheduling_version", "dispatch_started_epoch", "deadline_epoch", "window_generation", "round_budget_sec"):
            rd3.pop(k, None)
        old_dl = time.time() - 20.0
        rd3["deadline"] = epoch_to_iso(old_dl, millis=False)
        rd3["seats"][0].update({"status": "failed", "parse_state": "incomplete", "failure_reason": "exit_code=1"})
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
        self.assertEqual(final3["window_generation"], 2)
        self.assertEqual(final3["seats"][1]["attempts"][0]["failure_reason"], "deadline_timeout")
        self.assertEqual([s["status"] for s in final3["seats"]], ["done", "done", "done"])

    def test_06_dual_deadlines_joined_seal_offline_retrying_and_due_retry_per_seat_recheck(self) -> None:
        # 1. `joined` interactive seat forced seal
        cfg = self._cfg({"default_seats": ["fast"], "fallback_seats": [], "seats": {"fast": self._cmd(self.passer, "gpt-6.3-astra", 10)}})
        op = self._open(cfg, "--expect", "1", "--timeout", "1")
        bid = op["board_id"]
        run_board(["join", bid, "--as", "ghost-ext", "--model", "deepseek-flash"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(self._dispatch_inproc([bid, "--poll-interval", "0.05"]), 0)
        rd_j = self._round(op)
        self.assertEqual(rd_j["seal_reason"], "deadline")
        self.assertEqual(rd_j["seats"][1]["status"], "timeout")
        self.assertNotIn("attempts", rd_j["seats"][1])
        self.assertEqual(run_board(["collect", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)
        self.assertEqual(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)

        # 2. Offline-expired `retrying` single seat seals as `deadline` and rolls back retry
        op_ret = self._open(cfg, "--id", "ret-exp")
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
        self.assertEqual(fin_ret["seats"][0]["failure_reason"], "exit_code=1: boom")
        self.assertEqual(fin_ret["seats"][0]["auto_retries_used"], 0)
        self.assertEqual(fin_ret["seats"][0]["retry_skipped"], "insufficient_budget")

        # 3. `r01-seat01-R4`: two due `retrying` seats where launching seat 1 consumes time so seat 2 lacks budget (and crosses deadline)!
        cfg_due = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["s1", "s2"],
            "fallback_seats": [],
            "seats": {
                "s1": self._cmd(self.passer, "gpt-6.3-astra", 2),
                "s2": self._cmd(self.passer, "claude-opus-5-5", 10),
            },
        }, name="due_pair.json")
        op_due = self._open(cfg_due, "--id", "due-pair")
        rfile_due = Path(op_due["board_dir"]) / "round-01/round.json"
        rd_due = json.loads(rfile_due.read_text(encoding="utf-8"))
        now_d = time.time()
        # Window has 10.6s remaining: initially enough for BOTH `s1` (2s) and `s2` (10s),
        # but `spawn_seat` of `s1` sleeps 0.8s, leaving < 10s so `s2` must roll back via `release_retry_plan`!
        rd_due.update({"dispatch_started_epoch": now_d, "deadline_epoch": now_d + 10.6, "timeout_sec": 11, "window_generation": 1})
        for idx, sid in ((0, "seat-01"), (1, "seat-02")):
            rd_due["seats"][idx].update({
                "status": "retrying",
                "attempt_id": f"{sid}-prev000011112222",
                "attempt_window_generation": 1,
                "auto_retries_used": 1,
                "retry_not_before_epoch": now_d - 0.1,
                "retry_not_before": epoch_to_iso(now_d - 0.1),
                "last_failure": {"attempt_id": f"{sid}-prev000011112222", "status": "failed", "failure_reason": "exit_code=1: orig_err"},
                "attempts": [{"attempt_id": f"{sid}-prev000011112222", "status": "failed", "failure_reason": "exit_code=1: orig_err", "auto_retry": False}],
            })
        rfile_due.write_text(json.dumps(rd_due), encoding="utf-8")

        from rb_lib.runners import spawn_seat as real_spawn

        def slow_first_spawn(**kwargs):  # type: ignore[no-untyped-def]
            h_sp = real_spawn(**kwargs)
            if kwargs["seat_meta"]["seat_id"] == "seat-01":
                time.sleep(1.25)
            return h_sp

        with patch("rb_lib.cmd_round.spawn_seat", side_effect=slow_first_spawn):
            self.assertEqual(self._dispatch_inproc([op_due["board_id"], "--reviewers-config", str(cfg_due), "--poll-interval", "0.05"]), 0)
        fin_due = self._round(op_due)
        self.assertEqual(fin_due["seats"][0]["status"], "done")
        s2_due = fin_due["seats"][1]
        self.assertEqual(s2_due["status"], "failed")
        self.assertEqual(s2_due["failure_reason"], "exit_code=1: orig_err")
        self.assertEqual(s2_due["auto_retries_used"], 0)
        self.assertEqual(s2_due["retry_skipped"], "insufficient_budget")
        self.assertEqual(len(s2_due["attempts"]), 1)

        # 4. Online dual-deadline jump (`r02-seat01-R6`): window earlier vs seat earlier
        cfg_dual = self._cfg({"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(self.sleeper, "gpt-6.3-astra", 2)}}, name="dual.json")
        op_d = self._open(cfg_dual, "--id", "dual-dl", "--timeout", "1")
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
        self.assertEqual(self._round(op_d)["seats"][0]["failure_reason"], "deadline_timeout")
        self.assertEqual(self._round(op_d)["seal_reason"], "deadline")

        cfg_sf = self._cfg({"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(self.sleeper, "gpt-6.3-astra", 1)}}, name="dual_sf.json")
        op_sf = self._open(cfg_sf, "--id", "dual-sf", "--timeout", "2")
        overshot["done"] = False
        with patch("rb_lib.cmd_round.time.sleep", side_effect=overshoot_once):
            self.assertEqual(self._dispatch_inproc([op_sf["board_id"], "--poll-interval", "0.2"]), 0)
        self.assertEqual(self._round(op_sf)["seats"][0]["failure_reason"], "seat_timeout")
        self.assertEqual(self._round(op_sf)["seal_reason"], "all_seats_terminal")


if __name__ == "__main__":
    unittest.main()
