"""S3 observability (`dispatch` summary, read-only `status` live progress) and retry rollback/adoption tests."""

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
from rb_lib.observability import UNVERIFIED_LEGACY_DIAGNOSTIC, enrich_round_status_readonly  # noqa: E402
from rb_lib.scheduling import epoch_to_iso  # noqa: E402

try:
    from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script

PLAN = "site/sessions/plans/2026-11-28-theme-switching.md"
PASS_BODY = (
    "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
    "print(f'## 结论: 通过\\n## 快照: {snap}')\n"
)


class ObservabilityAndRetryStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_obs_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)
        self.passer = write_fake_reviewer_script(self.base / "pass.py", PASS_BODY)
        self.failer = write_fake_reviewer_script(
            self.base / "fail.py",
            "sys.stdin.read(); sys.stderr.write('transient boom\\n'); sys.exit(1)\n",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cfg(self, payload: dict, name: str = "cfg.json") -> Path:
        payload = {"retry_backoff_sec": 0.2, "default_max_retries": 0, **payload}
        path = self.base / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _cmd(self, script: Path, model: str = "gpt-6.3-astra", timeout: float = 10.0, **extra) -> dict:  # type: ignore[no-untyped-def]
        seat = {
            "kind": "command",
            "model": model,
            "egress": "none",
            "argv": [sys.executable, str(script)],
            "timeout_sec": timeout,
        }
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

    def _round_path(self, op: dict, rnum: int = 1) -> Path:
        return Path(op["board_dir"]) / f"round-{rnum:02d}/round.json"

    def _round(self, op: dict, rnum: int = 1) -> dict:
        return json.loads(self._round_path(op, rnum).read_text(encoding="utf-8"))

    def test_01_dispatch_summary_observability_and_legacy_unverified_redaction_guard(self) -> None:
        counter = self.base / "flaky.count"
        flaky = write_fake_reviewer_script(
            self.base / "flaky.py",
            "from pathlib import Path\n"
            f"p = Path({str(counter)!r})\n"
            "n = int(p.read_text() if p.exists() else '0') + 1\n"
            "p.write_text(str(n))\n"
            "if n == 1:\n"
            "    time.sleep(5)\n"
            + PASS_BODY,
        )
        cfg = self._cfg({
            "default_max_retries": 1,
            "retry_backoff_sec": 0.15,
            "default_seats": ["flaky", "always_fail"],
            "fallback_seats": ["fb"],
            "seats": {
                "flaky": self._cmd(flaky, "gpt-6.3-astra", 0.5),
                "always_fail": self._cmd(self.failer, "gemini-4-carbon-high", 4.0, max_retries=0),
                "fb": self._cmd(self.passer, "deepseek-reasoner", 10.0),
            },
        })
        op = self._open(cfg, "--timeout", "6")
        disp = run_board(
            ["dispatch", op["board_id"], "--reviewers-config", str(cfg), "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(disp.returncode, 0, disp.stderr)
        summary = json.loads(disp.stdout)
        self.assertEqual(summary["timeout_mode"], "explicit")
        self.assertEqual(summary["round_budget_sec"], 6)
        self.assertEqual(summary["fallback_skipped"]["seat_key"], "fb")
        self.assertEqual(summary["fallback_skipped"]["reason"], "insufficient_budget")
        by_name = {s["display_name"]: s for s in summary["seats"]}
        self.assertEqual(by_name["flaky"]["status"], "done")
        self.assertEqual(by_name["flaky"]["auto_retries_used"], 1)
        self.assertEqual(by_name["flaky"]["timeout_sec"], 0.5)
        self.assertIsNotNone(by_name["flaky"]["duration_sec"])
        self.assertEqual([a["status"] for a in by_name["flaky"]["attempts"]], ["timeout", "done"])
        self.assertEqual([a["auto_retry"] for a in by_name["flaky"]["attempts"]], [False, True])
        self.assertEqual(by_name["always_fail"]["status"], "failed")
        self.assertEqual(by_name["always_fail"]["auto_retries_used"], 0)
        self.assertIn("exit_code=1", by_name["always_fail"]["failure_reason"])

        # Pre-upgrade sealed record without `redaction_verified`: free-text headless reasons masked, structural & interactive kept.
        rpath = self._round_path(op)
        rdata = json.loads(rpath.read_text(encoding="utf-8"))
        rdata["seats"][0].pop("redaction_verified", None)
        rdata["seats"][0]["status"] = "failed"
        rdata["seats"][0]["failure_reason"] = "raw legacy error PlainPwd77"
        rdata["seats"][0]["attempts"] = [
            {"attempt_id": "legacy-1", "status": "failed", "failure_reason": "legacy trace PlainPwd77"},
            {"attempt_id": "legacy-2", "status": "timeout", "failure_reason": "seat_timeout"},
            {"attempt_id": "post-3", "status": "failed", "failure_reason": "verified err", "redaction_verified": True},
        ]
        rdata["seats"].append({
            "seat_id": "seat-99",
            "display_name": "guest",
            "origin": "interactive_join",
            "status": "invalid_contract",
            "parse_state": "incomplete",
            "verdict": None,
            "exit_code": None,
            "failure_reason": "missing header",
        })
        rpath.write_text(json.dumps(rdata, indent=2), encoding="utf-8")

        disp_legacy = run_board(["dispatch", op["board_id"]], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(disp_legacy.returncode, 0, disp_legacy.stderr)
        self.assertNotIn("PlainPwd77", disp_legacy.stdout)
        legacy_sum = json.loads(disp_legacy.stdout)
        s0 = legacy_sum["seats"][0]
        self.assertEqual(s0["failure_reason"], UNVERIFIED_LEGACY_DIAGNOSTIC)
        self.assertEqual(
            [a["failure_reason"] for a in s0["attempts"]],
            [UNVERIFIED_LEGACY_DIAGNOSTIC, "seat_timeout", "verified err"],
        )
        s_guest = next(s for s in legacy_sum["seats"] if s["seat_id"] == "seat-99")
        self.assertEqual(s_guest["failure_reason"], "missing header")

    def test_02_status_readonly_live_progress_and_zero_disk_mutation(self) -> None:
        cfg = self._cfg({"default_seats": ["a"], "fallback_seats": [], "seats": {"a": self._cmd(self.passer)}})
        op = self._open(cfg, "--expect", "1")
        joined = run_board(
            ["join", op["board_id"], "--as", "ext-b", "--model", "gemini-4-carbon-high"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(joined.returncode, 0, joined.stderr)

        rpath = self._round_path(op)
        before_bytes = rpath.read_bytes()
        before_stat = rpath.stat()
        st_pre = run_board(["status", op["board_id"]], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(st_pre.returncode, 0, st_pre.stderr)
        self.assertEqual(rpath.read_bytes(), before_bytes)
        self.assertEqual(rpath.stat().st_mtime_ns, before_stat.st_mtime_ns)

        pre_detail = json.loads(st_pre.stdout)["current_round_detail"]
        self.assertNotIn("elapsed_sec", pre_detail)
        self.assertNotIn("remaining_sec", pre_detail)
        j_seat = next(s for s in pre_detail["seats"] if s["origin"] == "interactive_join")
        self.assertIsNotNone(j_seat["elapsed_sec"])
        self.assertIsNone(j_seat["remaining_sec"])
        self.assertIn("awaiting dispatch", j_seat["progress"])

        # Deterministic unit matrix across running (normal / capped / round-fallback), joined (in-dispatch), retrying, and sealed.
        sample = {
            "round": 1,
            "sealed": False,
            "dispatch_started_epoch": 1000.0,
            "deadline_epoch": 1100.0,
            "seats": [
                {
                    "seat_id": "seat-01",
                    "origin": "headless",
                    "status": "running",
                    "started_epoch": 1002.0,
                    "timeout_sec": 30.0,
                    "seat_deadline_epoch": 1032.0,
                    "attempt_round_deadline_epoch": 1100.0,
                },
                {
                    "seat_id": "seat-02",
                    "origin": "headless",
                    "status": "running",
                    "started_epoch": 1002.0,
                    "timeout_sec": 200.0,
                    "seat_deadline_epoch": 1202.0,
                    "attempt_round_deadline_epoch": 1050.0,
                },
                {
                    "seat_id": "seat-03",
                    "origin": "headless",
                    "status": "running",
                    "started_at": epoch_to_iso(1005.0),
                },
                {
                    "seat_id": "seat-04",
                    "origin": "interactive_join",
                    "status": "joined",
                    "joined_at": epoch_to_iso(1004.0),
                },
                {
                    "seat_id": "seat-05",
                    "origin": "headless",
                    "status": "retrying",
                    "auto_retries_used": 1,
                    "completed_epoch": 1006.0,
                    "retry_not_before_epoch": 1021.0,
                },
            ],
        }
        snapshot_copy = json.dumps(sample, sort_keys=True)
        enriched = enrich_round_status_readonly(sample, now_epoch=1010.0)
        self.assertEqual(json.dumps(sample, sort_keys=True), snapshot_copy)
        self.assertEqual(enriched["elapsed_sec"], 10.0)
        self.assertEqual(enriched["remaining_sec"], 90.0)
        by_id = {s["seat_id"]: s for s in enriched["seats"]}
        self.assertEqual((by_id["seat-01"]["elapsed_sec"], by_id["seat-01"]["remaining_sec"]), (8.0, 22.0))
        self.assertEqual((by_id["seat-02"]["elapsed_sec"], by_id["seat-02"]["remaining_sec"]), (8.0, 40.0))
        self.assertIn("capped by round deadline", by_id["seat-02"]["progress"])
        self.assertEqual((by_id["seat-03"]["elapsed_sec"], by_id["seat-03"]["remaining_sec"]), (5.0, 90.0))
        self.assertEqual((by_id["seat-04"]["elapsed_sec"], by_id["seat-04"]["remaining_sec"]), (6.0, 90.0))
        self.assertEqual((by_id["seat-05"]["elapsed_sec"], by_id["seat-05"]["remaining_sec"]), (4.0, 11.0))
        self.assertIn("retrying #1 in 11.0s", by_id["seat-05"]["progress"])

        sealed_sample = {**sample, "sealed": True}
        enriched_sealed = enrich_round_status_readonly(sealed_sample, now_epoch=1010.0)
        self.assertNotIn("elapsed_sec", enriched_sealed)
        self.assertNotIn("progress", enriched_sealed["seats"][0])

    def test_03_early_retry_rollback_before_backoff_expiry_on_tightened_timeout_and_missing_seat_cfg(self) -> None:
        # Subcase A: Tightened `--timeout` rolls back a parked 30s-backoff `retrying` seat immediately and spawns fallback.
        cfg_a = self._cfg({
            "default_max_retries": 1,
            "retry_backoff_sec": 30.0,
            "default_seats": ["pri"],
            "fallback_seats": ["fb"],
            "seats": {
                "pri": self._cmd(self.failer, "gpt-6.3-astra", 20.0),
                "fb": self._cmd(self.passer, "deepseek-reasoner", 2.0),
            },
        }, name="cfg_a.json")
        def _stop_once_retrying(op_ref: dict):  # type: ignore[no-untyped-def]
            def _sleep_hook(poll_iv: float, now_m: float, dls: list) -> float:
                if self._round(op_ref)["seats"][0]["status"] == "retrying":
                    raise RuntimeError("stop_in_backoff")
                return min(poll_iv, 0.05)
            return _sleep_hook

        op_a = self._open(cfg_a)
        with patch("rb_lib.cmd_round.compute_next_poll_sleep", side_effect=_stop_once_retrying(op_a)):
            with self.assertRaisesRegex(RuntimeError, "stop_in_backoff"):
                self._dispatch_inproc([op_a["board_id"], "--reviewers-config", str(cfg_a), "--poll-interval", "0.05"])
        self.assertEqual(self._round(op_a)["seats"][0]["status"], "retrying")

        t_start = time.monotonic()
        res_a = run_board(
            ["dispatch", op_a["board_id"], "--timeout", "5", "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        elapsed_a = time.monotonic() - t_start
        self.assertEqual(res_a.returncode, 0, res_a.stderr)
        self.assertLess(elapsed_a, 10.0, "Should release retry immediately without waiting 30s backoff")
        sum_a = json.loads(res_a.stdout)
        self.assertEqual(sum_a["seats"][0]["status"], "failed")
        self.assertEqual(sum_a["seats"][0]["auto_retries_used"], 0)
        self.assertEqual(sum_a["seats"][0]["retry_skipped"], "insufficient_budget")
        self.assertEqual(sum_a["seats"][1]["status"], "done")

        # Subcase B: Missing seat config rolls back parked `retrying` seat with `seat_config_missing` and spawns fallback.
        op_b = self._open(cfg_a, "--id", "missing-cfg-rollback")
        with patch("rb_lib.cmd_round.compute_next_poll_sleep", side_effect=_stop_once_retrying(op_b)):
            with self.assertRaisesRegex(RuntimeError, "stop_in_backoff"):
                self._dispatch_inproc([op_b["board_id"], "--reviewers-config", str(cfg_a), "--poll-interval", "0.05"])
        cfg_missing_pri = self._cfg({
            "default_max_retries": 1,
            "retry_backoff_sec": 30.0,
            "default_seats": ["pri"],
            "fallback_seats": ["fb"],
            "seats": {
                "fb": self._cmd(self.passer, "deepseek-reasoner", 2.0),
            },
        }, name="cfg_missing_pri.json")
        t_start_b = time.monotonic()
        res_b = run_board(
            ["dispatch", op_b["board_id"], "--reviewers-config", str(cfg_missing_pri), "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(res_b.returncode, 0, res_b.stderr)
        self.assertLess(time.monotonic() - t_start_b, 10.0)
        sum_b = json.loads(res_b.stdout)
        self.assertEqual(sum_b["seats"][0]["status"], "failed")
        self.assertEqual(sum_b["seats"][0]["auto_retries_used"], 0)
        self.assertEqual(sum_b["seats"][0]["retry_skipped"], "seat_config_missing")
        self.assertEqual(sum_b["seats"][1]["status"], "done")

    def test_04_crash_adoption_of_expired_orphan_enters_retrying_and_converges_on_relaunch(self) -> None:
        counter = self.base / "orphan_retry.count"
        flaky_orphan = write_fake_reviewer_script(
            self.base / "flaky_orphan.py",
            "from pathlib import Path\n"
            f"p = Path({str(counter)!r})\n"
            "n = int(p.read_text() if p.exists() else '0') + 1\n"
            "p.write_text(str(n))\n"
            "if n == 1:\n"
            "    time.sleep(15)\n"
            + PASS_BODY,
        )
        cfg = self._cfg({
            "default_max_retries": 1,
            "retry_backoff_sec": 0.2,
            "default_seats": ["s"],
            "fallback_seats": [],
            "seats": {"s": self._cmd(flaky_orphan, "gpt-6.3-astra", 0.5)},
        })
        op = self._open(cfg)

        with patch("rb_lib.cmd_round.compute_next_poll_sleep", side_effect=RuntimeError("crash_after_spawn")):
            with self.assertRaisesRegex(RuntimeError, "crash_after_spawn"):
                self._dispatch_inproc([op["board_id"], "--reviewers-config", str(cfg), "--poll-interval", "0.05"])

        # Let the live orphan exceed its 0.5s `seat_deadline_epoch` while `dispatch` is offline.
        time.sleep(0.7)
        res = run_board(
            ["dispatch", op["board_id"], "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        summary = json.loads(res.stdout)
        seat = summary["seats"][0]
        self.assertEqual(seat["status"], "done")
        self.assertEqual(seat["auto_retries_used"], 1)
        self.assertEqual([a["status"] for a in seat["attempts"]], ["timeout", "done"])
        self.assertEqual([a["failure_reason"] for a in seat["attempts"]], ["seat_timeout", None])


if __name__ == "__main__":
    unittest.main()
