"""Automatic retry (S2): retry-then-fallback ordering, backoff persistence, admission budget gate,
transient egress classification, deterministic launch errors, and `--retry-failed` recovery."""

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
from rb_lib.retry import decide_retry, is_transient_egress_failure  # noqa: E402
from rb_lib.runners import open_high_alive_lock_fd as real_open_lock  # noqa: E402

try:
    from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script

PLAN = "site/sessions/plans/2026-11-28-theme-switching.md"
PASS_BODY = (
    "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
    "print(f'## 结论: 通过\\n## 快照: {snap}')\n"
)


class RetryPolicyTests(unittest.TestCase):
    def test_transient_egress_formats_and_deterministic_priority(self) -> None:
        self.assertTrue(is_transient_egress_failure("probe ipinfo curl=28 retrying"))
        self.assertTrue(is_transient_egress_failure("curl: (35) OpenSSL SSL_connect: SSL_ERROR_SYSCALL"))
        self.assertFalse(is_transient_egress_failure("curl=28 then [纯净度不达标] 42/100"))
        self.assertFalse(is_transient_egress_failure("curl=6 could not resolve"))
        self.assertFalse(is_transient_egress_failure(""))

    def test_decide_retry(self) -> None:
        cfg = {"retry_backoff_sec": 5.0, "default_max_retries": 1, "seats": {"codex": {}}}

        def dec(srec: dict, *, deadline: float = 5000.0, v2: bool = True):  # type: ignore[no-untyped-def]
            seat = {"origin": "headless", "seat_key": "codex", **srec}
            return decide_retry(seat, cfg, scheduling_v2=v2, now_epoch=100.0, deadline_epoch=deadline)

        decision = dec({"status": "timeout", "failure_reason": "seat_timeout"})
        self.assertTrue(decision.retry)
        self.assertEqual(decision.backoff_sec, 5.0)
        self.assertFalse(dec({"status": "timeout", "failure_reason": "deadline_timeout"}).retry)
        self.assertFalse(dec({"status": "failed", "non_retryable": True}).retry)
        self.assertFalse(dec({"status": "blocked:egress"}).retry)
        self.assertTrue(dec({"status": "blocked:egress", "egress_transient": True}).retry)
        self.assertFalse(dec({"status": "failed", "auto_retries_used": 1}).retry)
        self.assertFalse(dec({"status": "failed", "is_fallback": True}).retry)
        self.assertFalse(dec({"status": "failed"}, deadline=104.0).retry)
        self.assertEqual(dec({"status": "failed"}, deadline=104.0).reason, "insufficient_budget")
        self.assertFalse(dec({"status": "failed"}, v2=False).retry)


class AutoRetryDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_retry_")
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
        payload = {"retry_backoff_sec": 0.3, **payload}
        path = self.base / name
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def _cmd(self, script: Path, model: str, timeout: float, **extra) -> dict:  # type: ignore[no-untyped-def]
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

    def _dispatch(self, bid: str, *extra: str):  # type: ignore[no-untyped-def]
        res = run_board(["dispatch", bid, "--poll-interval", "0.05", *extra], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        return res

    def _round(self, op: dict) -> dict:
        return json.loads((Path(op["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8"))

    def test_seat_timeout_retries_then_succeeds_without_premature_seal(self) -> None:
        marker = self.base / "first_done"
        once_slow = write_fake_reviewer_script(
            self.base / "once_slow.py",
            f"m = {str(marker)!r}\nif not os.path.exists(m):\n    open(m, 'w').write('1'); time.sleep(30)\n" + PASS_BODY,
        )
        cfg = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["slow", "fast"],
            "fallback_seats": ["fb"],
            "seats": {
                "slow": self._cmd(once_slow, "gpt-6.3-astra", 1),
                "fast": self._cmd(self.passer, "gemini-4-carbon-high", 5),
                "fb": self._cmd(self.passer, "deepseek-flash", 5),
            },
        })
        op = self._open(cfg)
        self._dispatch(op["board_id"])
        rdata = self._round(op)
        slow = rdata["seats"][0]
        self.assertEqual(slow["status"], "done")
        self.assertEqual(slow["auto_retries_used"], 1)
        self.assertEqual([a["failure_reason"] for a in slow["attempts"]], ["seat_timeout", None])
        self.assertNotIn("failure_reason", slow)
        self.assertEqual(len(rdata["seats"]), 2)
        self.assertFalse(rdata["fallback_triggered"])
        self.assertEqual(rdata["seal_reason"], "all_seats_terminal")

    def test_retries_exhausted_then_fallback_converges_and_all_failed_is_incomplete(self) -> None:
        cfg = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["bad"],
            "fallback_seats": ["fb"],
            "seats": {"bad": self._cmd(self.failer, "gpt-6.3-astra", 5), "fb": self._cmd(self.passer, "deepseek-flash", 5)},
        })
        op = self._open(cfg)
        self._dispatch(op["board_id"])
        rdata = self._round(op)
        self.assertEqual(len(rdata["seats"][0]["attempts"]), 2)
        self.assertEqual(rdata["seats"][1]["status"], "done")
        run_board(["collect", op["board_id"]], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(run_board(["check", op["board_id"]], state_home=self.state_home, cwd=self.repo).returncode, 0)

        cfg_nofb = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["bad"],
            "fallback_seats": [],
            "seats": {"bad": self._cmd(self.failer, "gpt-6.3-astra", 5)},
        }, name="nofb.json")
        op2 = json.loads(run_board(
            ["open", PLAN, "--id", "all-failed", "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--reviewers-config", str(cfg_nofb)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        self._dispatch(op2["board_id"])
        run_board(["collect", op2["board_id"]], state_home=self.state_home, cwd=self.repo)
        chk = run_board(["check", op2["board_id"]], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(chk.returncode, 2)
        self.assertEqual(json.loads(chk.stdout)["status"], "incomplete")

    def test_insufficient_budget_skips_retry_and_fallback(self) -> None:
        cfg = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["slow"],
            "fallback_seats": ["fb"],
            "seats": {"slow": self._cmd(self.sleeper, "gpt-6.3-astra", 2), "fb": self._cmd(self.passer, "deepseek-flash", 5)},
        })
        op = self._open(cfg, "--timeout", "3")
        self._dispatch(op["board_id"])
        rdata = self._round(op)
        seat = rdata["seats"][0]
        self.assertEqual(seat["failure_reason"], "seat_timeout")
        self.assertEqual(seat["retry_skipped"], "insufficient_budget")
        self.assertEqual(len(seat["attempts"]), 1)
        self.assertEqual(int(seat.get("auto_retries_used") or 0), 0)
        self.assertNotIn("retry_not_before", seat)
        self.assertEqual(rdata["fallback_skipped"]["reason"], "insufficient_budget")
        skipped_fb = rdata["seats"][1]
        self.assertTrue(skipped_fb["is_fallback"])
        self.assertEqual(skipped_fb["status"], "skipped")
        self.assertEqual(skipped_fb["failure_reason"], "insufficient_budget")

    def test_skipped_fallback_is_recovered_by_retry_failed(self) -> None:
        cfg = self._cfg({
            "default_max_retries": 0,
            "default_seats": ["bad"],
            "fallback_seats": ["fb"],
            "seats": {"bad": self._cmd(self.failer, "gpt-6.3-astra", 1), "fb": self._cmd(self.passer, "deepseek-flash", 5)},
        })
        op = self._open(cfg, "--timeout", "3")
        self._dispatch(op["board_id"])
        rdata = self._round(op)
        self.assertEqual(rdata["seats"][1]["status"], "skipped")
        # A wider window revives the skipped fallback instead of leaving the round without a second opinion.
        self._dispatch(op["board_id"], "--retry-failed", "--timeout", "30")
        rdata = self._round(op)
        self.assertEqual(rdata["seats"][1]["status"], "done")
        self.assertEqual([s["seat_key"] for s in rdata["seats"]], ["bad", "fb"])

    def _rwp(self, name: str, body: str) -> Path:
        path = self.base / name
        path.write_text(body, encoding="utf-8")
        return path

    def test_transient_egress_jitter_retries_then_succeeds(self) -> None:
        marker = self.base / "egress_once"
        rwp = self._rwp(
            "rwp_jitter.sh",
            "run_with_proxy() {\n"
            f"  if [ ! -f {marker} ]; then\n"
            f"    : > {marker}\n"
            "    printf 'curl: (28) Operation timed out after 30000ms\\n' >&2\n"
            "    return 1\n"
            "  fi\n"
            "  printf '✓ 住宅代理出口校验通过\\n' >&2\n"
            "  \"$@\"\n"
            "}\n",
        )
        cfg = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["jittery"],
            "fallback_seats": ["fb"],
            "seats": {
                "jittery": {**self._cmd(self.passer, "gpt-6.3-astra", 5), "egress": "run_with_proxy"},
                "fb": self._cmd(self.passer, "deepseek-flash", 5),
            },
        })
        op = self._open(cfg)
        res = run_board(
            ["dispatch", op["board_id"], "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
            extra_env={"REVIEW_BOARD_RWP_SCRIPT": str(rwp)},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = self._round(op)
        self.assertEqual(len(rdata["seats"]), 1)
        seat = rdata["seats"][0]
        self.assertEqual(seat["status"], "done")
        self.assertEqual(seat["auto_retries_used"], 1)
        self.assertEqual([a["status"] for a in seat["attempts"]], ["blocked:egress", "done"])
        self.assertFalse(rdata["fallback_triggered"])

    def test_deterministic_egress_rejection_falls_back_without_retry(self) -> None:
        rwp = self._rwp(
            "rwp_reject.sh",
            "run_with_proxy() {\n"
            "  printf 'curl: (35) SSL_connect error\\n' >&2\n"
            "  printf '✗ 出口纯净度 42/100 [纯净度不达标]\\n' >&2\n"
            "  return 1\n"
            "}\n",
        )
        cfg = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["rejected"],
            "fallback_seats": ["fb"],
            "seats": {
                "rejected": {**self._cmd(self.passer, "gpt-6.3-astra", 5), "egress": "run_with_proxy"},
                "fb": self._cmd(self.passer, "deepseek-flash", 5),
            },
        })
        op = self._open(cfg)
        res = run_board(
            ["dispatch", op["board_id"], "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
            extra_env={"REVIEW_BOARD_RWP_SCRIPT": str(rwp)},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = self._round(op)
        primary = rdata["seats"][0]
        self.assertEqual(primary["status"], "blocked:egress")
        self.assertFalse(primary.get("egress_transient"))
        self.assertEqual(len(primary["attempts"]), 1)
        self.assertEqual(rdata["seats"][1]["status"], "done")

    def test_skipped_fallback_keeps_single_slot_across_reentry_and_recovery(self) -> None:
        cfg = self._cfg({
            "default_max_retries": 0,
            "default_seats": ["bad"],
            "fallback_seats": ["fb_slow", "fb_quick"],
            "seats": {
                "bad": self._cmd(self.failer, "gpt-6.3-astra", 1),
                "fb_slow": self._cmd(self.passer, "deepseek-flash", 60),
                "fb_quick": self._cmd(self.passer, "gemini-4-carbon-high", 1),
            },
        })
        op = self._open(cfg, "--timeout", "5")
        self._dispatch(op["board_id"])
        rdata = self._round(op)
        fallbacks = [s for s in rdata["seats"] if s.get("is_fallback")]
        self.assertEqual([s["seat_key"] for s in fallbacks], ["fb_slow"])
        self.assertEqual(fallbacks[0]["status"], "skipped")

        # Crash re-entry: the placeholder still owns the single fallback slot, so fb_quick is never promoted.
        rfile = Path(op["board_dir"]) / "round-01/round.json"
        rdata = json.loads(rfile.read_text(encoding="utf-8"))
        rdata.update({"sealed": False, "sealed_at": None, "consumed_by": None})
        rfile.write_text(json.dumps(rdata), encoding="utf-8")
        self._dispatch(op["board_id"])
        rdata = self._round(op)
        self.assertEqual([s["seat_key"] for s in rdata["seats"]], ["bad", "fb_slow"])
        self.assertFalse(rdata["fallback_triggered"])

        # A wider window revives exactly the same slot and marks the round's single fallback as consumed.
        self._dispatch(op["board_id"], "--retry-failed", "--timeout", "120")
        rdata = self._round(op)
        self.assertEqual([s["seat_key"] for s in rdata["seats"]], ["bad", "fb_slow"])
        self.assertEqual(rdata["seats"][1]["status"], "done")
        self.assertTrue(rdata["fallback_triggered"])

    def test_deadline_kill_still_archives_the_attempt(self) -> None:
        cfg = self._cfg({
            "default_max_retries": 0,
            "default_seats": ["slow"],
            "fallback_seats": [],
            "seats": {"slow": self._cmd(self.sleeper, "gpt-6.3-astra", 30)},
        })
        op = self._open(cfg, "--timeout", "1")
        self._dispatch(op["board_id"])
        seat = self._round(op)["seats"][0]
        self.assertEqual(seat["status"], "timeout")
        self.assertEqual(seat["failure_reason"], "deadline_timeout")
        self.assertEqual([a["failure_reason"] for a in seat["attempts"]], ["deadline_timeout"])

    def test_command_binary_from_seat_env_path_resolves(self) -> None:
        bindir = self.base / "bin"
        bindir.mkdir()
        shim = bindir / "rb-fake-reviewer"
        shim.write_text(f"#!/bin/sh\nexec {sys.executable} {self.passer}\n", encoding="utf-8")
        shim.chmod(0o755)
        cfg = self._cfg({
            "default_max_retries": 0,
            "default_seats": ["s"],
            "fallback_seats": [],
            "seats": {
                "s": {
                    "kind": "command",
                    "model": "gpt-6.3-astra",
                    "egress": "none",
                    "argv": ["rb-fake-reviewer"],
                    "env": {"PATH": f"{bindir}:{os.environ.get('PATH', '')}"},
                    "timeout_sec": 5,
                }
            },
        })
        op = self._open(cfg)
        self._dispatch(op["board_id"])
        seat = self._round(op)["seats"][0]
        self.assertEqual(seat["status"], "done")
        self.assertNotIn("non_retryable", seat)

    def test_retry_failed_clears_stale_non_retryable(self) -> None:
        ghost = {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [str(self.base / "no-such-binary")], "timeout_sec": 5}
        cfg = self._cfg({"default_max_retries": 1, "default_seats": ["s"], "fallback_seats": [], "seats": {"s": ghost}})
        op = self._open(cfg)
        self._dispatch(op["board_id"])
        self.assertTrue(self._round(op)["seats"][0]["non_retryable"])

        marker = self.base / "recovered_once"
        once_slow = write_fake_reviewer_script(
            self.base / "recovered_once.py",
            f"m = {str(marker)!r}\nif not os.path.exists(m):\n    open(m, 'w').write('1'); time.sleep(30)\n" + PASS_BODY,
        )
        cfg_b = self._cfg({
            "default_max_retries": 1,
            "default_seats": ["s"],
            "fallback_seats": [],
            "seats": {"s": self._cmd(once_slow, "gpt-6.3-astra", 1)},
        }, name="recovered.json")
        self._dispatch(op["board_id"], "--retry-failed", "--reviewers-config", str(cfg_b))
        seat = self._round(op)["seats"][0]
        self.assertEqual(seat["status"], "done")
        self.assertEqual(seat["auto_retries_used"], 1)

    def test_deterministic_launch_errors_go_straight_to_fallback(self) -> None:
        cfg = self._cfg({
            "default_max_retries": 2,
            "default_seats": ["ghost"],
            "fallback_seats": ["fb"],
            "seats": {
                "ghost": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [str(self.base / "no-such-binary")], "timeout_sec": 5},
                "fb": self._cmd(self.passer, "deepseek-flash", 5),
            },
        })
        op = self._open(cfg)
        self._dispatch(op["board_id"])
        rdata = self._round(op)
        ghost = rdata["seats"][0]
        self.assertTrue(ghost["non_retryable"])
        self.assertIn("可执行文件不存在", ghost["failure_reason"])
        self.assertEqual(len(ghost["attempts"]), 1)
        self.assertEqual(rdata["seats"][1]["status"], "done")

    def test_missing_seat_config_records_cfgerr_attempt_and_falls_back_once(self) -> None:
        seats = {"gone": self._cmd(self.passer, "gpt-6.3-astra", 5), "fb": self._cmd(self.passer, "deepseek-flash", 5)}
        cfg = self._cfg({"default_max_retries": 1, "default_seats": ["gone"], "fallback_seats": ["fb"], "seats": seats})
        cfg_b = self._cfg({"default_max_retries": 1, "default_seats": ["fb"], "fallback_seats": ["fb"], "seats": {"fb": seats["fb"]}}, name="b.json")
        op = self._open(cfg)
        self._dispatch(op["board_id"], "--reviewers-config", str(cfg_b))
        rdata = self._round(op)
        gone = rdata["seats"][0]
        self.assertEqual(gone["attempt_id"], "cfgerr-1")
        self.assertEqual([a["attempt_id"] for a in gone["attempts"]], ["cfgerr-1"])
        self.assertEqual([s["seat_key"] for s in rdata["seats"]], ["gone", "fb"])
        self.assertEqual(rdata["seats"][1]["status"], "done")

    def test_persisted_backoff_is_honoured_after_crash(self) -> None:
        cfg = self._cfg({"default_max_retries": 1, "default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(self.passer, "gpt-6.3-astra", 5)}})
        op = self._open(cfg)
        rfile = Path(op["board_dir"]) / "round-01/round.json"
        rdata = json.loads(rfile.read_text(encoding="utf-8"))
        now = time.time()
        rdata.update({"dispatch_started_epoch": now, "deadline_epoch": now + 60})
        rdata["seats"][0].update({
            "status": "retrying",
            "attempt_id": "seat-01-feedfacefeedface",
            "auto_retries_used": 1,
            "retry_not_before_epoch": now + 1.0,
            "last_failure": {"attempt_id": "seat-01-feedfacefeedface", "status": "failed", "failure_reason": "exit_code=1"},
            "attempts": [{"attempt_id": "seat-01-feedfacefeedface", "status": "failed", "failure_reason": "exit_code=1"}],
        })
        rfile.write_text(json.dumps(rdata), encoding="utf-8")
        t0 = time.monotonic()
        self._dispatch(op["board_id"])
        self.assertGreaterEqual(time.monotonic() - t0, 0.9)
        seat = self._round(op)["seats"][0]
        self.assertEqual(seat["status"], "done")
        self.assertEqual(len(seat["attempts"]), 2)
        self.assertEqual(seat["auto_retries_used"], 1)

    def test_retry_failed_resets_auto_retry_budget(self) -> None:
        cfg = self._cfg({"default_max_retries": 1, "default_seats": ["bad"], "fallback_seats": [], "seats": {"bad": self._cmd(self.failer, "gpt-6.3-astra", 5)}})
        op = self._open(cfg)
        self._dispatch(op["board_id"])
        self.assertEqual(len(self._round(op)["seats"][0]["attempts"]), 2)
        self._dispatch(op["board_id"], "--retry-failed")
        seat = self._round(op)["seats"][0]
        self.assertEqual(len(seat["attempts"]), 4)
        self.assertEqual(seat["auto_retries_used"], 1)

    def test_interrupt_before_fork_with_empty_alive_lock_is_relaunched_not_counted(self) -> None:
        cfg = self._cfg({"default_max_retries": 0, "default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(self.passer, "gpt-6.3-astra", 5)}})
        op = self._open(cfg)

        def lock_then_crash(path):  # type: ignore[no-untyped-def]
            fd = real_open_lock(path)
            os.close(fd)
            raise KeyboardInterrupt("simulated crash after alive.lock, before Popen")

        disp_args = build_parser().parse_args(["dispatch", op["board_id"], "--poll-interval", "0.05"])
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.repo)
            with patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(self.state_home)}), patch(
                "rb_lib.runners.open_high_alive_lock_fd", side_effect=lock_then_crash
            ):
                with self.assertRaises(KeyboardInterrupt):
                    cmd_dispatch(disp_args)
        finally:
            os.chdir(prev_cwd)
        self._dispatch(op["board_id"])
        seat = self._round(op)["seats"][0]
        self.assertEqual(seat["status"], "done")
        self.assertEqual(len(seat["attempts"]), 1)


if __name__ == "__main__":
    unittest.main()
