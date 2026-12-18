"""Per-seat timeouts, timeout-triggered fallback, auto round budget, heterogeneous seat selection,
per-attempt redaction, crash re-entry continuity, and legacy round.json compatibility."""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from board import build_parser  # noqa: E402
from rb_lib.cmd_open import SKILL_ROOT  # noqa: E402
from rb_lib.cmd_round import cmd_dispatch, try_seal_round as real_try_seal_round  # noqa: E402
from rb_lib.cli_specs import collect_secret_literals  # noqa: E402
from rb_lib.privacy import redact_text  # noqa: E402
from rb_lib.runners import (  # noqa: E402
    _merge_reviewer_cfg,
    sync_seat_config_fields,
    dispatch_config_snapshot_path,
    late_exit_reason,
    load_reviewers_config,
    spawn_seat as real_spawn_seat,
)
from rb_lib.scheduling import (  # noqa: E402
    resolve_dispatch_window,
    compute_next_poll_sleep,
    epoch_to_iso,
    compute_round_budget,
    is_same_origin_seat,
    parse_utc_iso,
    select_round_seats,
)

try:
    from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script

PLAN = "docs/sessions/plans/input-validation.md"
PASS_BODY = (
    "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
    "print(f'## 结论: 通过\\n## 快照: {snap}')\n"
)


class SchedulingPureFunctionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.default_cfg = load_reviewers_config(SKILL_ROOT, Path(tempfile.gettempdir()) / "rb-nonexistent-state")

    def test_dynamic_selection_avoids_author_origin(self) -> None:
        dsh_fb = ["agy", "mcode"] if (sys.platform == "darwin" and os.access("/usr/bin/sandbox-exec", os.X_OK)) else ["agy"]
        cases = {
            ("agy", "google"): (["codex", "claude"], ["dsh"]),
            ("claude", "anthropic"): (["codex", "agy"], ["dsh"]),
            ("codex", "openai"): (["claude", "agy"], ["dsh"]),
            ("dsh", "deepseek"): (["codex", "claude"], dsh_fb),
            ("mcode", "minimax"): (["codex", "claude"], ["dsh"]),
        }
        for (cli, vendor), (want_primary, want_fb) in cases.items():
            with self.subTest(author=cli):
                prim, fb, warns = select_round_seats(
                    self.default_cfg, explicit_seats=None, no_fallback=False, author_cli=cli, author_vendor=vendor
                )
                self.assertEqual(prim, want_primary)
                self.assertEqual(fb, want_fb)
                self.assertEqual(warns, [])

    def test_explicit_seats_keep_light_fallback_and_no_fallback_flag(self) -> None:
        prim, fb, _ = select_round_seats(
            self.default_cfg, explicit_seats=["codex"], no_fallback=False, author_cli="claude", author_vendor="anthropic"
        )
        self.assertEqual((prim, fb), (["codex"], ["dsh"]))
        _, fb_none, _ = select_round_seats(
            self.default_cfg, explicit_seats=["codex"], no_fallback=True, author_cli="claude", author_vendor="anthropic"
        )
        self.assertEqual(fb_none, [])

    def test_legacy_static_override_disables_candidates_and_preserves_fallback_choice(self) -> None:
        merged = _merge_reviewer_cfg(self.default_cfg, {"default_seats": ["codex"]})
        self.assertNotIn("candidate_seats", merged)
        self.assertEqual(merged["fallback_seats"], ["dsh"])
        prim, fb, _ = select_round_seats(merged, explicit_seats=None, no_fallback=False, author_cli="claude", author_vendor="anthropic")
        self.assertEqual((prim, fb), (["codex"], ["dsh"]))
        merged_empty = _merge_reviewer_cfg(self.default_cfg, {"default_seats": ["codex"], "fallback_seats": []})
        _, fb_empty, _ = select_round_seats(merged_empty, explicit_seats=None, no_fallback=False, author_cli="claude", author_vendor="anthropic")
        self.assertEqual(fb_empty, [])

    def test_same_origin_matches_cli_or_vendor(self) -> None:
        agy_cfg = {"kind": "command", "cli": "/opt/tools/agy", "model": "claude-opus-5-5"}
        self.assertTrue(is_same_origin_seat("x", agy_cfg, author_cli="agy", author_vendor="google"))
        self.assertTrue(is_same_origin_seat("x", {"model": "gemini-4-carbon-high"}, author_cli="", author_vendor="google"))
        self.assertFalse(is_same_origin_seat("x", {"kind": "command", "model": "gpt-6.3-astra"}, author_cli="command", author_vendor="unknown"))

    def test_auto_round_budget_default_config(self) -> None:
        prim, fb, _ = select_round_seats(self.default_cfg, explicit_seats=None, no_fallback=False, author_cli="claude", author_vendor="anthropic")
        # agy 1800s is the slowest primary (one automatic retry + 15s backoff), plus one dsh fallback and 60s slack.
        self.assertEqual(compute_round_budget(self.default_cfg, prim, fb), 1800 * 2 + 15 + 900 + 60)
        self.assertEqual(compute_round_budget(self.default_cfg, prim, [], join_grace_sec=4000.2), 4001 + 60)

    def test_parse_utc_iso_z_suffix_and_subsecond(self) -> None:
        self.assertAlmostEqual(parse_utc_iso("2026-11-29T10:00:00.250Z") % 1, 0.25, places=3)
        self.assertEqual(parse_utc_iso("2026-11-29T10:00:00Z"), parse_utc_iso("2026-11-29T10:00:00+00:00"))
        self.assertIsNone(parse_utc_iso("not-a-date"))
        self.assertIsNone(parse_utc_iso(None))

    def test_late_exit_reason_uses_earliest_exceeded_deadline(self) -> None:
        meta = {"seat_deadline_epoch": 100.0, "attempt_round_deadline_epoch": 200.0}
        self.assertIsNone(late_exit_reason(meta, 99.9))
        self.assertEqual(late_exit_reason(meta, 150.0), "seat_timeout")
        self.assertEqual(late_exit_reason({"seat_deadline_epoch": 300.0, "attempt_round_deadline_epoch": 200.0}, 250.0), "deadline_timeout")
        self.assertIsNone(late_exit_reason({}, 1e12))

    def test_same_cli_flag_is_recomputed_from_current_config(self) -> None:
        srec = {"seat_key": "rev", "same_cli": True}
        sync_seat_config_fields(srec, {"kind": "claude", "cli": "claude", "model": "claude-opus-5-5"}, "google", "agy")
        self.assertNotIn("same_cli", srec)
        self.assertEqual(srec["independence"], "independent")
        sync_seat_config_fields(srec, {"kind": "agy", "cli": "agy", "model": "claude-opus-5-5"}, "google", "agy")
        self.assertTrue(srec["same_cli"])
        self.assertEqual(srec["independence"], "peer")

    def test_secret_literals_use_whole_name_tokens_and_skip_paths(self) -> None:
        env = {
            "REVIEW_BOARD_AUTHOR_MODEL": "claude-opus-5-5",
            "GIT_AUTHOR_NAME": "Fixture Person",
            "SSH_AUTH_SOCK": "/tmp/fixture/agent.sock",
            "REVIEW_BOARD_DSH_KEY_FILE": "/tmp/fixture/keyfile",
            "KEYBOARD_LAYOUT": "us-international",
            "FIXTURE_API_KEY": "fx" + "k" * 12,
            "GH_TOKEN": "fx" + "t" * 12,
        }
        self.assertEqual(collect_secret_literals(env), sorted([env["FIXTURE_API_KEY"], env["GH_TOKEN"]]))

    def test_retry_window_budget_keeps_triggered_long_fallback(self) -> None:
        round_meta = {
            "scheduling_version": 2,
            "timeout_mode": "auto",
            "timeout_sec": 2760,
            "dispatch_started_epoch": 1000.0,
            "fallback_triggered": True,
            "fallback_seats": ["agy"],
            "seats": [
                {"seat_key": "codex", "origin": "headless"},
                {"seat_key": "claude", "origin": "headless"},
                {"seat_key": "agy", "origin": "headless", "is_fallback": True},
            ],
        }
        window = resolve_dispatch_window(round_meta, self.default_cfg, explicit_timeout=None, retry_failed=True, now_epoch=5000.0)
        self.assertTrue(window.renewed)
        # codex/claude 各 900s，S2 各留一次自动重试与 15s 退避；已触发的 agy 替补并行跑不额外叠加。
        self.assertEqual(window.timeout_sec, 900 * 2 + 15 + 60)
        self.assertEqual(window.deadline_epoch, 5000.0 + 900 * 2 + 15 + 60)
        round_meta["fallback_triggered"] = False
        round_meta["seats"] = round_meta["seats"][:2]
        round_meta["fallback_seats"] = ["gone", "agy", "dsh"]
        window2 = resolve_dispatch_window(round_meta, self.default_cfg, explicit_timeout=None, retry_failed=True, now_epoch=5000.0)
        self.assertEqual(window2.timeout_sec, 900 * 2 + 15 + 1800 + 60)

    def test_bounded_poll_sleep(self) -> None:
        self.assertEqual(compute_next_poll_sleep(30.0, 100.0, [None, 102.5, 160.0]), 2.5)
        self.assertEqual(compute_next_poll_sleep(1.0, 100.0, [90.0]), 0.0)

    def test_redact_text_literals_patterns_and_ips(self) -> None:
        lit = "fx" + secrets.token_hex(8)
        public_ip = ".".join(["8"] * 4)
        out = redact_text(f"echo {lit} from {public_ip}", [lit, "ab"])
        self.assertNotIn(lit, out)
        self.assertNotIn(public_ip, out)
        self.assertIn("ab", redact_text("ab", ["ab"]))  # too-short literals are not masked


class SeatTimeoutDispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_sched_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)
        self.passer = write_fake_reviewer_script(self.base / "pass.py", PASS_BODY)
        self.sleeper = write_fake_reviewer_script(self.base / "sleep.py", "time.sleep(30)\n")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cfg(self, name: str, payload: dict) -> Path:
        path = self.base / name
        # S1 fixtures describe single-failure semantics; S2 auto-retry is covered by tests/test_auto_retry.py.
        path.write_text(json.dumps({"default_max_retries": 0, **payload}), encoding="utf-8")
        return path

    def _cmd(self, script: Path, model: str, timeout: float, **extra) -> dict:
        seat = {"kind": "command", "model": model, "egress": "none", "argv": [sys.executable, str(script)], "timeout_sec": timeout}
        seat.update(extra)
        return seat

    def _open(self, cfg: Path, *extra: str, author_cli: str = "claude", author_model: str = "claude-opus-5-5") -> dict:
        res = run_board(
            ["open", PLAN, "--author-cli", author_cli, "--author-model", author_model, "--reviewers-config", str(cfg), *extra],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        out = json.loads(res.stdout)
        out["stderr"] = res.stderr
        return out

    def _round(self, op: dict) -> dict:
        return json.loads((Path(op["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8"))

    def _write_round(self, op: dict, rdata: dict) -> None:
        (Path(op["board_dir"]) / "round-01/round.json").write_text(json.dumps(rdata), encoding="utf-8")

    def _dispatch_crash_after_spawn(self, bid: str, cfg: Path) -> None:
        def crash(**kwargs):  # type: ignore[no-untyped-def]
            real_spawn_seat(**kwargs)
            raise KeyboardInterrupt("simulated dispatch crash right after spawn")

        disp_args = build_parser().parse_args(["dispatch", bid, "--reviewers-config", str(cfg), "--poll-interval", "0.05"])
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.repo)
            with patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(self.state_home)}), patch(
                "rb_lib.cmd_round.spawn_seat", side_effect=crash
            ):
                with self.assertRaises(KeyboardInterrupt):
                    cmd_dispatch(disp_args)
        finally:
            os.chdir(prev_cwd)

    def test_seat_timeout_kills_only_that_seat_and_triggers_fallback(self) -> None:
        cfg = self._cfg("cfg.json", {
            "default_seats": ["slow", "fast"],
            "fallback_seats": ["fb"],
            "seats": {
                "slow": self._cmd(self.sleeper, "gpt-6.3-astra", 1),
                "fast": self._cmd(self.passer, "gemini-4-carbon-high", 5),
                "fb": self._cmd(self.passer, "deepseek-flash", 5),
            },
        })
        op = self._open(cfg)
        self.assertEqual(op["timeout_mode"], "auto")
        self.assertEqual(op["round_budget_sec"], 5 + 5 + 60)
        t0 = time.monotonic()
        res = run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(time.monotonic() - t0, 20)
        rdata = self._round(op)
        by_key = {s["seat_key"]: s for s in rdata["seats"]}
        self.assertEqual(by_key["slow"]["status"], "timeout")
        self.assertEqual(by_key["slow"]["failure_reason"], "seat_timeout")
        self.assertEqual(by_key["fast"]["status"], "done")
        self.assertEqual(by_key["fb"]["status"], "done")
        self.assertTrue(rdata["fallback_triggered"])
        self.assertEqual(rdata["seal_reason"], "all_seats_terminal")
        self.assertEqual(rdata["scheduling_version"], 2)
        self.assertTrue(dispatch_config_snapshot_path(self.state_home, op["board_id"], 1).is_file())
        self.assertEqual(oct(dispatch_config_snapshot_path(self.state_home, op["board_id"], 1).stat().st_mode & 0o777), "0o600")

    def test_explicit_timeout_warns_and_skips_fallback_without_budget(self) -> None:
        cfg = self._cfg("cfg.json", {
            "default_seats": ["slow", "fast"],
            "fallback_seats": ["fb"],
            "seats": {
                "slow": self._cmd(self.sleeper, "gpt-6.3-astra", 1),
                "fast": self._cmd(self.passer, "gemini-4-carbon-high", 900),
                "fb": self._cmd(self.passer, "deepseek-flash", 30),
            },
        })
        op = self._open(cfg, "--timeout", "4")
        self.assertIn("小于席位 `fast` 的时限", op["stderr"])
        self.assertIn("小于替补席位 `fb` 的时限", op["stderr"])
        rdata0 = self._round(op)
        self.assertEqual(rdata0["timeout_mode"], "explicit")
        self.assertEqual(len(rdata0["timeout_warnings"]), 2)
        res = run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = self._round(op)
        self.assertEqual([s["seat_key"] for s in rdata["seats"]], ["slow", "fast", "fb"])
        self.assertEqual(rdata["seats"][-1]["status"], "skipped")
        self.assertEqual(rdata["seats"][-1]["failure_reason"], "insufficient_budget")
        self.assertFalse(rdata["fallback_triggered"])
        self.assertEqual(rdata["fallback_skipped"]["reason"], "insufficient_budget")
        self.assertEqual(rdata["fallback_skipped"]["seat_key"], "fb")
        self.assertEqual(rdata["seal_reason"], "all_seats_terminal")

    def test_missing_expected_external_seals_with_deadline_reason(self) -> None:
        cfg = self._cfg("cfg.json", {"default_seats": ["fast"], "fallback_seats": [], "seats": {"fast": self._cmd(self.passer, "gpt-6.3-astra", 5)}})
        op = self._open(cfg, "--expect", "1", "--timeout", "1")
        res = run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout)["seal_reason"], "deadline")

    def test_same_cli_explicit_seat_is_peer_and_blocks_code_quorum(self) -> None:
        cfg = self._cfg("cfg.json", {
            "default_seats": ["agy"],
            "fallback_seats": [],
            "seats": {"agy": self._cmd(self.passer, "claude-opus-5-5", 5)},
        })
        res = run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--author-cli", "agy", "--author-model", "gemini-4-carbon-high",
             "--seats", "agy", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("同一 CLI", res.stderr)
        op = json.loads(res.stdout)
        run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        seat = self._round(op)["seats"][0]
        self.assertEqual(seat["status"], "done")
        self.assertTrue(seat["same_cli"])
        self.assertEqual(seat["independence"], "peer")
        run_board(["collect", op["board_id"]], state_home=self.state_home, cwd=self.repo)
        chk = run_board(["check", op["board_id"]], state_home=self.state_home, cwd=self.repo)
        self.assertNotEqual(chk.returncode, 0)

    def test_redaction_survives_config_swap_reentry_and_dsh_key_file(self) -> None:
        cfg_secret = "cf" + secrets.token_hex(12)
        env_secret = "ih" + secrets.token_hex(12)
        dsh_secret = "ds" + secrets.token_hex(12)
        echo_env = write_fake_reviewer_script(
            self.base / "echo_env.py",
            "time.sleep(0.6)\n"
            "vals = [os.environ.get('SEAT_FIXTURE_VALUE', ''), os.environ.get('RB_FIXTURE_TOKEN', '')]\n"
            "sys.stderr.write('leak ' + ' '.join(vals) + '\\n'); sys.exit(1)\n",
        )
        dsh_echo = write_fake_reviewer_script(
            self.base / "dsh_echo.py",
            "if '--dump-config' in sys.argv:\n"
            "    print('- id: agent-default-model\\n  config:\\n    model: deepseek-flash'); sys.exit(0)\n"
            "k = os.environ.get('DEEPSEEK_API_KEY', '')\n"
            "print('stdout ' + k); sys.stderr.write('stderr ' + k + '\\n'); sys.exit(1)\n",
        )
        key_file = self.base / "dsh_key"
        key_file.write_text(dsh_secret + "\n", encoding="utf-8")
        seats_a = {
            "echo": self._cmd(echo_env, "gpt-6.3-astra", 30, env={"SEAT_FIXTURE_VALUE": cfg_secret}),
            "dsh": {"kind": "dsh", "cli": str(dsh_echo), "model": "deepseek-flash", "egress": "none", "timeout_sec": 30},
        }
        cfg_a = self._cfg("cfg_a.json", {"default_seats": ["echo", "dsh"], "fallback_seats": [], "seats": seats_a})
        seats_b = dict(seats_a)
        seats_b["echo"] = self._cmd(echo_env, "gpt-6.3-astra", 30)
        cfg_b = self._cfg("cfg_b.json", {"default_seats": ["echo", "dsh"], "fallback_seats": [], "seats": seats_b})
        op = self._open(cfg_a)
        env_patch = {"RB_FIXTURE_TOKEN": env_secret, "REVIEW_BOARD_DSH_KEY_FILE": str(key_file)}
        with patch.dict(os.environ, env_patch):
            self._dispatch_crash_after_spawn(op["board_id"], cfg_a)
        time.sleep(1.2)
        res = run_board(
            ["dispatch", op["board_id"], "--reviewers-config", str(cfg_b), "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
            extra_env=env_patch,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        status = run_board(["status", op["board_id"]], state_home=self.state_home, cwd=self.repo)
        corpus = [res.stdout, status.stdout, (Path(op["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8")]
        corpus += [p.read_text(encoding="utf-8", errors="replace") for p in (Path(op["board_dir"]) / "round-01/logs").glob("*") if p.is_file()]
        joined = "\n".join(corpus)
        for leaked in (cfg_secret, env_secret, dsh_secret):
            self.assertNotIn(leaked, joined)
        rdata = self._round(op)
        self.assertTrue(all(s["status"] == "failed" for s in rdata["seats"]))
        self.assertIn("<REDACTED>", rdata["seats"][0]["stderr_tail"])
        self.assertIn("<REDACTED>", rdata["seats"][1]["stderr_tail"])

    def test_live_orphan_reentry_past_seat_deadline_times_out_from_original_start(self) -> None:
        cfg = self._cfg("cfg.json", {"default_seats": ["slow"], "fallback_seats": [], "seats": {"slow": self._cmd(self.sleeper, "gpt-6.3-astra", 1)}})
        op = self._open(cfg)
        self._dispatch_crash_after_spawn(op["board_id"], cfg)
        time.sleep(2.0)
        t0 = time.monotonic()
        res = run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertLess(time.monotonic() - t0, 8)
        seat = self._round(op)["seats"][0]
        self.assertEqual(seat["failure_reason"], "seat_timeout")
        self.assertGreaterEqual(seat["duration_sec"], 1.4)

    def test_retry_failed_kills_expired_live_orphan_and_relaunches(self) -> None:
        marker = self.base / "first_attempt_done"
        once_slow = write_fake_reviewer_script(
            self.base / "once_slow.py",
            f"m = {str(marker)!r}\n"
            "if not os.path.exists(m):\n"
            "    open(m, 'w').write('1'); time.sleep(30)\n"
            + PASS_BODY,
        )
        cfg = self._cfg("cfg.json", {"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(once_slow, "gpt-6.3-astra", 30)}})
        op = self._open(cfg, "--timeout", "4")
        self._dispatch_crash_after_spawn(op["board_id"], cfg)
        time.sleep(4.3)
        res = run_board(["dispatch", op["board_id"], "--retry-failed", "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        seat = self._round(op)["seats"][0]
        self.assertEqual(seat["status"], "done")
        self.assertEqual(len(seat["attempt_history"]), 2)
        self.assertNotIn("failure_reason", seat)

    def test_retry_failed_rebinds_unexpired_live_orphan_to_new_window(self) -> None:
        slow_pass = write_fake_reviewer_script(self.base / "slow_pass.py", "time.sleep(1.5)\n" + PASS_BODY)
        cfg = self._cfg("cfg.json", {"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(slow_pass, "gpt-6.3-astra", 30)}})
        op = self._open(cfg)
        self._dispatch_crash_after_spawn(op["board_id"], cfg)
        before = self._round(op)["seats"][0]["attempt_round_deadline_epoch"]
        res = run_board(["dispatch", op["board_id"], "--retry-failed", "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = self._round(op)
        seat = rdata["seats"][0]
        self.assertEqual(seat["status"], "done")
        self.assertEqual(len(seat["attempt_history"]), 1)
        self.assertEqual(seat["attempt_round_deadline_epoch"], rdata["deadline_epoch"])
        self.assertGreater(seat["attempt_round_deadline_epoch"], before)

    def test_offline_expired_window_routes_join_and_submit_to_late(self) -> None:
        cfg = self._cfg("cfg.json", {"default_seats": ["fast"], "fallback_seats": [], "seats": {"fast": self._cmd(self.passer, "gpt-6.3-astra", 5)}})
        op = self._open(cfg, "--expect", "1")
        j1 = run_board(["join", op["board_id"], "--as", "early", "--model", "gpt-6.3-astra"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(json.loads(j1.stdout)["mode"], "active_round")
        rdata = self._round(op)
        now = time.time()
        rdata.update({"dispatch_started_epoch": now - 20, "deadline_epoch": now - 5})
        self._write_round(op, rdata)
        review = self.base / "review.md"
        review.write_text(f"## 结论: 通过\n## 快照: {op['snapshot_id']}\n", encoding="utf-8")
        sub = run_board(["submit", "--ticket", json.loads(j1.stdout)["ticket"], "--file", str(review)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(sub.returncode, 0, sub.stderr)
        self.assertEqual(json.loads(sub.stdout)["destination"], "late")
        j2 = run_board(["join", op["board_id"], "--as", "tardy"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(json.loads(j2.stdout)["mode"], "late")
        self.assertNotEqual(self._round(op)["seats"][1]["status"], "done")

    def test_legacy_round_json_reentry_keeps_old_fallback_threshold(self) -> None:
        failer = write_fake_reviewer_script(self.base / "fail.py", "sys.stderr.write('boom\\n'); sys.exit(1)\n")
        cfg = self._cfg("cfg.json", {
            "default_seats": ["bad"],
            "fallback_seats": ["fb"],
            "seats": {"bad": self._cmd(failer, "gpt-6.3-astra", 5), "fb": self._cmd(self.passer, "deepseek-flash", 900)},
        })
        op = self._open(cfg)
        rdata = self._round(op)
        for key in ("scheduling_version", "timeout_mode", "round_budget_sec", "timeout_warnings", "dispatch_started_at",
                    "dispatch_started_epoch", "deadline_epoch"):
            rdata.pop(key, None)
        rdata["timeout_sec"] = 600
        for seat in rdata["seats"]:
            seat.pop("timeout_sec", None)
        self._write_round(op, rdata)
        snap = dispatch_config_snapshot_path(self.state_home, op["board_id"], 1)
        snap.unlink()
        res = run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertTrue(snap.is_file())
        after = self._round(op)
        self.assertNotIn("scheduling_version", after)
        self.assertTrue(after["fallback_triggered"])
        self.assertEqual(after["seats"][1]["status"], "done")
        self.assertNotIn("seat_deadline_epoch", after["seats"][0])


    def test_reentry_with_larger_timeout_accepts_orphan_finishing_between_deadlines(self) -> None:
        slow_pass = write_fake_reviewer_script(self.base / "slow_pass.py", "time.sleep(3)\n" + PASS_BODY)
        cfg = self._cfg("cfg.json", {"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(slow_pass, "gpt-6.3-astra", 30)}})
        op = self._open(cfg, "--timeout", "2")
        self._dispatch_crash_after_spawn(op["board_id"], cfg)
        res = run_board(["dispatch", op["board_id"], "--timeout", "10", "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = self._round(op)
        self.assertEqual(rdata["round_budget_sec"], 10)
        self.assertEqual(rdata["seats"][0]["status"], "done")
        self.assertEqual(rdata["seats"][0]["attempt_round_deadline_epoch"], rdata["deadline_epoch"])
        self.assertEqual(rdata["seal_reason"], "all_seats_terminal")

    def test_reentry_after_offline_expiry_never_spawns_pending_seats(self) -> None:
        cfg = self._cfg("cfg.json", {
            "default_seats": ["a", "b"],
            "fallback_seats": ["fb"],
            "seats": {
                "a": self._cmd(self.sleeper, "gpt-6.3-astra", 30),
                "b": self._cmd(self.passer, "gemini-4-carbon-high", 30),
                "fb": self._cmd(self.passer, "deepseek-flash", 1),
            },
        })
        op = self._open(cfg, "--timeout", "2")
        self._dispatch_crash_after_spawn(op["board_id"], cfg)
        time.sleep(2.5)
        res = run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = self._round(op)
        self.assertEqual(rdata["seal_reason"], "deadline")
        self.assertEqual(rdata["seats"][0]["failure_reason"], "deadline_timeout")
        self.assertFalse(rdata["seats"][1].get("attempt_history"))
        self.assertEqual(len(rdata["seats"]), 2)
        self.assertNotIn("fallback_skipped", rdata)

    def test_retry_failed_relaunch_failure_still_triggers_fallback(self) -> None:
        seats = {"s": self._cmd(self.sleeper, "gpt-6.3-astra", 1), "fb": self._cmd(self.passer, "deepseek-flash", 5)}
        cfg = self._cfg("cfg.json", {"default_seats": ["s"], "fallback_seats": ["fb"], "seats": seats})
        cfg_without_primary = self._cfg("cfg_b.json", {"default_seats": ["fb"], "fallback_seats": ["fb"], "seats": {"fb": seats["fb"]}})
        op = self._open(cfg)
        self._dispatch_crash_after_spawn(op["board_id"], cfg)
        time.sleep(1.4)
        res = run_board(
            ["dispatch", op["board_id"], "--retry-failed", "--reviewers-config", str(cfg_without_primary), "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = self._round(op)
        self.assertIn("missing seat config", rdata["seats"][0]["failure_reason"])
        self.assertEqual(rdata["seats"][1]["seat_key"], "fb")
        self.assertEqual(rdata["seats"][1]["status"], "done")

    def test_stdout_only_failure_diagnostics_reach_stderr_tail(self) -> None:
        stdout_fail = write_fake_reviewer_script(self.base / "stdout_fail.py", "print('Error: max turns reached'); sys.exit(1)\n")
        cfg = self._cfg("cfg.json", {"default_seats": ["c"], "fallback_seats": [], "seats": {"c": self._cmd(stdout_fail, "gpt-6.3-astra", 5)}})
        op = self._open(cfg)
        run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        seat = self._round(op)["seats"][0]
        self.assertEqual(seat["status"], "failed")
        self.assertIn("max turns reached", seat["stderr_tail"])

    def test_echoed_secret_masked_in_contract_failure_and_published_review(self) -> None:
        secret = "sv" + secrets.token_hex(12)
        bad_snapshot = write_fake_reviewer_script(
            self.base / "bad_snap.py",
            "sys.stdin.read(); print('## 结论: 通过\\n## 快照: ' + os.environ['SEAT_FIXTURE_TOKEN'])\n",
        )
        good_echo = write_fake_reviewer_script(
            self.base / "good_echo.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}\\n\\nnote ' + os.environ['SEAT_FIXTURE_TOKEN'])\n",
        )
        env = {"SEAT_FIXTURE_TOKEN": secret}
        cfg = self._cfg("cfg.json", {
            "default_seats": ["bad", "good"],
            "fallback_seats": [],
            "seats": {"bad": self._cmd(bad_snapshot, "gpt-6.3-astra", 5, env=env), "good": self._cmd(good_echo, "gemini-4-carbon-high", 5, env=env)},
        })
        op = self._open(cfg)
        res = run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        rdir = Path(op["board_dir"]) / "round-01"
        rdata = self._round(op)
        self.assertEqual(rdata["seats"][0]["status"], "invalid_contract")
        self.assertEqual(rdata["seats"][1]["status"], "done")
        texts = [(rdir / "round.json").read_text(encoding="utf-8"), res.stdout]
        texts += [p.read_text(encoding="utf-8", errors="replace") for sub in ("reviews", "logs") for p in (rdir / sub).glob("*") if p.is_file()]
        self.assertNotIn(secret, "\n".join(texts))
        self.assertIn("<REDACTED>", (rdir / "reviews/seat-02.md").read_text(encoding="utf-8"))

    def test_state_root_inside_unignored_worktree_is_refused(self) -> None:
        cfg = self._cfg("cfg.json", {"default_seats": ["fast"], "fallback_seats": [], "seats": {"fast": self._cmd(self.passer, "gpt-6.3-astra", 5)}})
        res = run_board(
            ["open", PLAN, "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--reviewers-config", str(cfg)],
            state_home=self.repo / ".rb-state",
            cwd=self.repo,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("Git 工作树", res.stderr)
        self.assertFalse((self.repo / ".rb-state/configs").exists())

    def test_dispatch_on_closed_round_does_not_recreate_config_snapshot(self) -> None:
        cfg = self._cfg("cfg.json", {"default_seats": ["fast"], "fallback_seats": [], "seats": {"fast": self._cmd(self.passer, "gpt-6.3-astra", 5)}})
        op = self._open(cfg)
        bid = op["board_id"]
        run_board(["dispatch", bid, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        run_board(["collect", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(run_board(["close", bid], state_home=self.state_home, cwd=self.repo).returncode, 0)
        snap = dispatch_config_snapshot_path(self.state_home, bid, 1)
        self.assertFalse(snap.exists())
        again = run_board(["dispatch", bid, "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(again.returncode, 2)
        self.assertFalse(snap.exists())

    def test_legacy_exited_orphan_judged_against_previous_iso_deadline(self) -> None:
        quick_pass = write_fake_reviewer_script(self.base / "quick_pass.py", "time.sleep(0.5)\n" + PASS_BODY)
        cfg = self._cfg("cfg.json", {"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(quick_pass, "gpt-6.3-astra", 30)}})
        op = self._open(cfg)
        self._dispatch_crash_after_spawn(op["board_id"], cfg)
        rdata = self._round(op)
        for key in ("scheduling_version", "timeout_mode", "round_budget_sec", "timeout_warnings", "dispatch_started_at",
                    "dispatch_started_epoch", "deadline_epoch"):
            rdata.pop(key, None)
        seat = rdata["seats"][0]
        started = seat["started_epoch"]
        for key in ("started_epoch", "seat_deadline_epoch", "attempt_round_deadline_epoch", "timeout_sec"):
            seat.pop(key, None)
        rdata["deadline"] = epoch_to_iso(started - 3, millis=False)  # the old window ended before the receipt
        rdata["timeout_sec"] = 600
        self._write_round(op, rdata)
        time.sleep(1.0)
        res = run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        seat = self._round(op)["seats"][0]
        self.assertEqual(seat["failure_reason"], "deadline_timeout")
        self.assertLess(seat["duration_sec"], 3.0)


    def test_published_review_keeps_public_ips_and_plain_env_words(self) -> None:
        public_ip = ".".join(["8"] * 4)
        quoting = write_fake_reviewer_script(
            self.base / "quoting.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            f"print(f'## 结论: 通过\\n## 快照: {{snap}}\\n\\nresolver {public_ip} effort ' + os.environ['RB_EFFORT_LEVEL'])\n",
        )
        cfg = self._cfg("cfg.json", {
            "default_seats": ["q"],
            "fallback_seats": [],
            "seats": {"q": self._cmd(quoting, "gpt-6.3-astra", 5, env={"RB_EFFORT_LEVEL": "highest"})},
        })
        op = self._open(cfg)
        run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        review = (Path(op["board_dir"]) / "round-01/reviews/seat-01.md").read_text(encoding="utf-8")
        self.assertIn(public_ip, review)
        self.assertIn("effort highest", review)

    def test_retry_failed_with_larger_timeout_config_applies_new_seat_limit(self) -> None:
        two_sec = write_fake_reviewer_script(self.base / "two_sec.py", "time.sleep(2)\n" + PASS_BODY)
        cfg_short = self._cfg("short.json", {"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(two_sec, "gpt-6.3-astra", 1)}})
        cfg_long = self._cfg("long.json", {"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(two_sec, "gpt-6.3-astra", 6)}})
        op = self._open(cfg_short, "--timeout", "20")
        run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(self._round(op)["seats"][0]["failure_reason"], "seat_timeout")
        res = run_board(
            ["dispatch", op["board_id"], "--retry-failed", "--reviewers-config", str(cfg_long), "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        seat = self._round(op)["seats"][0]
        self.assertEqual(seat["status"], "done")
        self.assertEqual(seat["timeout_sec"], 6)
        self.assertAlmostEqual(seat["seat_deadline_epoch"] - seat["started_epoch"], 6, places=3)

    def test_first_fallback_too_long_is_skipped_without_trying_later_fallbacks(self) -> None:
        failer = write_fake_reviewer_script(self.base / "fail_fast.py", "sys.exit(1)\n")
        cfg = self._cfg("cfg.json", {
            "default_seats": ["bad"],
            "fallback_seats": ["fb_slow", "fb_quick"],
            "seats": {
                "bad": self._cmd(failer, "gpt-6.3-astra", 2),
                "fb_slow": self._cmd(self.passer, "deepseek-flash", 60),
                "fb_quick": self._cmd(self.passer, "gemini-4-carbon-high", 1),
            },
        })
        op = self._open(cfg, "--timeout", "5")
        run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        rdata = self._round(op)
        self.assertEqual([s["seat_key"] for s in rdata["seats"]], ["bad", "fb_slow"])
        self.assertEqual(rdata["seats"][-1]["status"], "skipped")
        self.assertEqual(rdata["fallback_skipped"]["seat_key"], "fb_slow")


    def test_retry_failed_recomputes_auto_budget_from_new_config(self) -> None:
        two_sec = write_fake_reviewer_script(self.base / "two_sec.py", "time.sleep(2)\n" + PASS_BODY)
        cfg_short = self._cfg("short.json", {"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(two_sec, "gpt-6.3-astra", 1)}})
        cfg_long = self._cfg("long.json", {"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(two_sec, "gpt-6.3-astra", 70)}})
        op = self._open(cfg_short)
        self.assertEqual(op["round_budget_sec"], 1 + 60)
        run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        res = run_board(
            ["dispatch", op["board_id"], "--retry-failed", "--reviewers-config", str(cfg_long), "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = self._round(op)
        self.assertEqual(rdata["timeout_sec"], 70 + 60)
        self.assertEqual(rdata["round_budget_sec"], 70 + 60)
        self.assertEqual(rdata["seats"][0]["status"], "done")

    def test_state_root_under_dotfile_only_ignore_rule_is_still_refused(self) -> None:
        (self.repo / ".gitignore").write_text(".*\n", encoding="utf-8")
        cfg = self._cfg("cfg.json", {"default_seats": ["fast"], "fallback_seats": [], "seats": {"fast": self._cmd(self.passer, "gpt-6.3-astra", 5)}})
        args = ["open", PLAN, "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--reviewers-config", str(cfg)]
        refused = run_board(args, state_home=self.repo / "rbstate", cwd=self.repo)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("Git 工作树", refused.stderr)
        (self.repo / ".gitignore").write_text(".*\nrbstate/\n", encoding="utf-8")
        allowed = run_board(args, state_home=self.repo / "rbstate", cwd=self.repo)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)

    def test_reentry_triggers_fallback_for_failure_persisted_before_crash(self) -> None:
        cfg = self._cfg("cfg.json", {
            "default_seats": ["broken", "ok"],
            "fallback_seats": ["fb"],
            "seats": {
                "broken": {"kind": "agy", "cli": str(self.base / "missing-agy"), "model": "gemini-4-carbon-high", "egress": "none", "timeout_sec": 30},
                "ok": self._cmd(self.passer, "gpt-6.3-astra", 30),
                "fb": self._cmd(self.passer, "deepseek-flash", 30),
            },
        })
        op = self._open(cfg)

        def crash_before_second_spawn(**kwargs):  # type: ignore[no-untyped-def]
            if kwargs["seat_meta"]["seat_id"] == "seat-02":
                raise KeyboardInterrupt("simulated crash before seat-02 forks")
            return real_spawn_seat(**kwargs)

        disp_args = build_parser().parse_args(["dispatch", op["board_id"], "--poll-interval", "0.05"])
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.repo)
            with patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(self.state_home)}), patch(
                "rb_lib.cmd_round.spawn_seat", side_effect=crash_before_second_spawn
            ):
                with self.assertRaises(KeyboardInterrupt):
                    cmd_dispatch(disp_args)
        finally:
            os.chdir(prev_cwd)
        self.assertEqual(self._round(op)["seats"][0]["status"], "failed")
        res = run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = self._round(op)
        self.assertTrue(rdata["fallback_triggered"])
        self.assertEqual([s["status"] for s in rdata["seats"]], ["failed", "done", "done"])


    def test_reentry_with_smaller_timeout_retroactively_caps_finished_orphan(self) -> None:
        quick = write_fake_reviewer_script(self.base / "quick.py", "time.sleep(1.5)\n" + PASS_BODY)
        cfg = self._cfg("cfg.json", {"default_seats": ["s"], "fallback_seats": [], "seats": {"s": self._cmd(quick, "gpt-6.3-astra", 30)}})
        op = self._open(cfg)
        self._dispatch_crash_after_spawn(op["board_id"], cfg)
        time.sleep(2.5)
        res = run_board(["dispatch", op["board_id"], "--timeout", "1", "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = self._round(op)
        self.assertEqual(rdata["seats"][0]["failure_reason"], "deadline_timeout")
        self.assertEqual(rdata["seal_reason"], "deadline")

    def test_launch_failure_reason_is_redacted(self) -> None:
        token_like = "ghp_" + "Q" * 24
        bad_egress_cfg = self._cfg("bad_egress.json", {
            "default_seats": ["odd"],
            "fallback_seats": [],
            "seats": {"odd": {"kind": "command", "model": "gpt-6.3-astra", "egress": token_like, "argv": [sys.executable, str(self.passer)], "timeout_sec": 5}},
        })
        bad_open = run_board(
            ["open", PLAN, "--author-cli", "claude", "--author-model", "claude-opus-5-5", "--reviewers-config", str(bad_egress_cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(bad_open.returncode, 2)
        self.assertNotIn(token_like, bad_open.stderr + bad_open.stdout)

        cfg = self._cfg("cfg.json", {
            "default_seats": ["odd"],
            "fallback_seats": [],
            "seats": {"odd": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [f"/nonexistent/{token_like}/bin"], "timeout_sec": 5}},
        })
        op = self._open(cfg)
        run_board(["dispatch", op["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        seat = self._round(op)["seats"][0]
        self.assertEqual(seat["status"], "failed")
        self.assertNotIn(token_like, seat["failure_reason"])
        self.assertIn("<REDACTED:github_token>", seat["failure_reason"])

    def test_default_seat_timeout_override_applies_to_builtin_seats_and_empty_seats_arg_fails(self) -> None:
        cfg = self._cfg("ovr.json", {"default_seat_timeout_sec": 420})
        op = self._open(cfg)
        rdata = self._round(op)
        by_key = {s["seat_key"]: s for s in rdata["seats"]}
        self.assertEqual(by_key["codex"]["timeout_sec"], 420)
        self.assertEqual(by_key["agy"]["timeout_sec"], 1800)
        bad = run_board(
            ["open", "docs/sessions/plans/input-validation.md", "--author-model", "claude-opus-5-5", "--seats", " , "],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(bad.returncode, 2)

    def test_reentry_with_smaller_timeout_retroactively_caps_already_reaped_done_seat(self) -> None:
        fast = write_fake_reviewer_script(self.base / "fast_done.py", "time.sleep(1.4)\n" + PASS_BODY)
        slow = write_fake_reviewer_script(self.base / "slow_hang.py", "time.sleep(10)\n" + PASS_BODY)
        cfg = self._cfg("cfg.json", {
            "default_seats": ["fast", "slow"],
            "fallback_seats": [],
            "seats": {
                "fast": self._cmd(fast, "gpt-6.3-astra", 30),
                "slow": self._cmd(slow, "gemini-4-carbon-high", 30),
            },
        })
        op = self._open(cfg)
        seen_done = False

        def crash_once_fast_reaped(**kwargs):  # type: ignore[no-untyped-def]
            nonlocal seen_done
            rdata_now = json.loads(Path(kwargs["round_file"]).read_text(encoding="utf-8"))
            if any(s.get("status") == "done" for s in rdata_now.get("seats", [])):
                seen_done = True
                raise KeyboardInterrupt("crash after fast seat reaped as done")
            return real_try_seal_round(**kwargs)

        disp_args = build_parser().parse_args(["dispatch", op["board_id"], "--poll-interval", "0.1"])
        prev_cwd = Path.cwd()
        try:
            os.chdir(self.repo)
            with patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(self.state_home)}), patch(
                "rb_lib.cmd_round.try_seal_round", side_effect=crash_once_fast_reaped
            ):
                with self.assertRaises(KeyboardInterrupt):
                    cmd_dispatch(disp_args)
        finally:
            os.chdir(prev_cwd)
        self.assertTrue(seen_done)
        self.assertEqual(self._round(op)["seats"][0]["status"], "done")

        res = run_board(["dispatch", op["board_id"], "--timeout", "1", "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = self._round(op)
        self.assertEqual([s["status"] for s in rdata["seats"]], ["timeout", "timeout"])
        self.assertEqual([s["failure_reason"] for s in rdata["seats"]], ["deadline_timeout", "deadline_timeout"])
        self.assertEqual(rdata["seal_reason"], "deadline")
        self.assertFalse((Path(op["board_dir"]) / "round-01/reviews/seat-01.md").exists())
        archived = Path(op["board_dir"]) / "round-01/logs/seat-01.timed_out.md"
        self.assertTrue(archived.is_file())
        self.assertIn("## 结论", archived.read_text(encoding="utf-8"))

    def test_round2_cr_regressions_command_argv_pem_block_ignore_probe_and_frozen_spec(self) -> None:
        # 1. R1: command seat argv[0] matching author_cli is filtered in auto selection and marked peer when explicit
        cfg_cmd = self._cfg("cmd_cli.json", {
            "candidate_seats": ["external_agy", "codex_alt"],
            "default_seat_count": 1,
            "fallback_seats": [],
            "seats": {
                "external_agy": {"kind": "command", "model": "claude-opus-5-5", "egress": "none", "argv": ["/usr/local/bin/agy", "-p=x"]},
                "codex_alt": self._cmd(self.passer, "gpt-6.3-astra", 5),
            },
        })
        prim, _, _ = select_round_seats(
            json.loads(cfg_cmd.read_text(encoding="utf-8")),
            explicit_seats=None,
            no_fallback=True,
            author_cli="agy",
            author_vendor="google",
        )
        self.assertEqual(prim, ["codex_alt"])
        op_exp = json.loads(run_board(
            ["open", "docs/sessions/plans/input-validation.md", "--id", "exp-same-argv", "--author-cli", "agy", "--author-model", "gemini-4-carbon-medium", "--seats", "external_agy", "--reviewers-config", str(cfg_cmd)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        self.assertEqual(self._round(op_exp)["seats"][0]["independence"], "peer")

        # 2. R3: multi-line PEM block body is completely scrubbed by redact_text
        pem_alg = "RSA"
        pem_kind = " ".join(("PRIVATE", "KEY"))
        hdr = f"-----BEGIN {pem_alg} {pem_kind}-----"
        ftr = f"-----END {pem_alg} {pem_kind}-----"
        fake_pem = f"{hdr}\nMIIEpAIBAAKCAQEA_FAKE_BODY_LINE_1\nFAKE_BODY_LINE_2==\n{ftr}"
        redacted_pem = redact_text(f"err:\n{fake_pem}\ntrailing")
        self.assertNotIn("FAKE_BODY_LINE", redacted_pem)
        self.assertIn("<REDACTED:private_key>", redacted_pem)

        # 3. R2: git worktree ignoring only `*.json` still refuses state_root because `.log`/`.yml` would be trackable
        from rb_lib.snapshots import state_root_tracked_worktree
        json_only_repo = self.base / "json_only_repo"
        init_temp_git_repo(json_only_repo)
        (json_only_repo / ".gitignore").write_text("*.json\n", encoding="utf-8")
        nested_state = json_only_repo / ".rb_state"
        nested_state.mkdir()
        self.assertIsNotNone(state_root_tracked_worktree(nested_state))

        # 4. R4 & R7: frozen same_cli survives config swap on recovery; corrupted/missing v2 snapshot errors cleanly
        cfg_claude = self._cfg("c1.json", {"default_seats": ["rev"], "fallback_seats": [], "seats": {"rev": self._cmd(self.passer, "claude-opus-5-5", 10)}})
        op_v2 = json.loads(run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "v2-freeze", "--author-cli", "agy", "--author-model", "gemini-4-carbon-medium", "--reviewers-config", str(cfg_claude)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        snap = dispatch_config_snapshot_path(self.state_home, op_v2["board_id"], 1)
        snap.write_text("{corrupt", encoding="utf-8")
        bad_disp = run_board(["dispatch", op_v2["board_id"]], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(bad_disp.returncode, 2)
        self.assertEqual(snap.read_text(encoding="utf-8"), "{corrupt")  # corrupted file preserved for inspection

        # Swap `rev` in override config to run `agy` executable on recovery after `c1` already spawned an independent attempt
        slow_ok = write_fake_reviewer_script(self.base / "slow_ok.py", "time.sleep(0.6)\n" + PASS_BODY)
        cfg_launch = self._cfg("c_launch.json", {"default_seats": ["rev"], "fallback_seats": [], "seats": {"rev": self._cmd(slow_ok, "claude-opus-5-5", 10)}})
        cfg_swap_agy = self._cfg("c_swap.json", {"default_seats": ["rev"], "fallback_seats": [], "seats": {"rev": {"kind": "command", "model": "claude-opus-5-5", "egress": "none", "argv": ["/usr/local/bin/agy", "-p=x"], "timeout_sec": 10}}})
        op_sw = json.loads(run_board(
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "swap-indep", "--author-cli", "agy", "--author-model", "gemini-4-carbon-medium", "--reviewers-config", str(cfg_launch)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        self._dispatch_crash_after_spawn(op_sw["board_id"], cfg_launch)
        rec = run_board(["dispatch", op_sw["board_id"], "--reviewers-config", str(cfg_swap_agy), "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(rec.returncode, 0, rec.stderr)
        self.assertEqual(self._round(op_sw)["seats"][0]["independence"], "independent")

    def test_tightened_timeout_preserves_interactive_submission_into_late_dir(self) -> None:
        slow = write_fake_reviewer_script(self.base / "slow_int.py", "time.sleep(10)\n" + PASS_BODY)
        cfg = self._cfg("cfg_int.json", {"default_seats": ["slow"], "fallback_seats": [], "seats": {"slow": self._cmd(slow, "gpt-6.3-astra", 30)}})
        op = self._open(cfg)
        bid = op["board_id"]
        jn = json.loads(run_board(["join", bid, "--as", "human", "--model", "claude-opus-5-5"], state_home=self.state_home, cwd=self.repo).stdout)
        self._dispatch_crash_after_spawn(bid, cfg)
        time.sleep(1.3)
        sub = run_board(["submit", "--ticket", jn["ticket"]], state_home=self.state_home, cwd=self.repo, input_text=f"## 结论: 通过\n## 快照: {op['snapshot_id']}\n")
        self.assertEqual(sub.returncode, 0, sub.stderr)
        res = run_board(["dispatch", bid, "--timeout", "1", "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(res.returncode, 0, res.stderr)
        rdata = self._round(op)
        self.assertTrue((Path(op["board_dir"]) / f"round-01/late/{jn['seat_id']}.md").is_file())
        self.assertEqual(len(rdata["late_submissions"]), 1)




class PublishFailClosedTests(unittest.TestCase):
    def test_unreadable_redaction_list_blocks_publish_and_keeps_stage(self):
        from rb_lib.staging import load_secret_literals_strict
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            self.assertEqual(load_secret_literals_strict(sd, "seat-01"), [])
            (sd / "seat-01.redact.json").write_text("{not json", encoding="utf-8")
            self.assertIsNone(load_secret_literals_strict(sd, "seat-01"))
            (sd / "seat-01.redact.json").write_text(json.dumps({"secret_literals": ["seven77"]}), encoding="utf-8")
            self.assertIsNone(load_secret_literals_strict(sd, "seat-01"))
            (sd / "seat-01.redact.json").write_text(json.dumps({"literals": ["seven77"], "secret_literals": ["seven77"]}), encoding="utf-8")
            self.assertEqual(load_secret_literals_strict(sd, "seat-01"), ["seven77"])

    def test_short_named_credential_is_masked_in_secret_literals(self):
        self.assertIn("seven77", collect_secret_literals({"DB_PASSWORD": "seven77"}))
        self.assertIn("pw12", collect_secret_literals({"API_TOKEN": "pw12"}))
        self.assertEqual(collect_secret_literals({"DB_PASSWORD": "x", "API_TOKEN": ""}), [])


if __name__ == "__main__":
    unittest.main()
