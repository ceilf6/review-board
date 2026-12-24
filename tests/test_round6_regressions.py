"""Regression tests covering Round 6 Repo Guard findings (high-fd alive lock, finalize idempotency, 0600/0700 perms, stage ownership, chmod rollback, linked worktrees, submodules, and RFC1918 172.16/12)."""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from board import build_parser  # noqa: E402
from rb_lib.cmd_open import cmd_open  # noqa: E402
from rb_lib.privacy import scan_text  # noqa: E402
from rb_lib.runners import (  # noqa: E402
    ALIVE_LOCK_MIN_FD,
    build_running_seat_handle,
    build_sanitized_seat_env,
    finalize_finished_seat,
    is_seat_stage_locked,
    kill_running_seat,
    open_high_alive_lock_fd,
    publish_persisted_staged_seats,
    spawn_seat,
)
from rb_lib.snapshots import find_repo_roots, list_git_worktrees  # noqa: E402

try:
    from tests.test_board_core import BOARD_PY, init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import BOARD_PY, init_temp_git_repo, run_board, write_fake_reviewer_script


def write_exec_rwp_script(path: Path) -> Path:
    script = (
        "run_with_proxy() {\n"
        '  echo "✓ 住宅代理出口校验通过"\n'
        '  exec "$@"\n'
        "}\n"
    )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


class Round6RegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_reg6_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_high_fd_alive_lock_survives_fd3_fd4_redirect(self) -> None:
        """`open_high_alive_lock_fd` uses fd >= 199 so wrapper `exec 3>... 4>...` never releases flock while seat runs."""
        lock_probe = self.base / "probe.alive.lock"
        high_fd = open_high_alive_lock_fd(lock_probe)
        try:
            self.assertGreaterEqual(high_fd, ALIVE_LOCK_MIN_FD)
        finally:
            os.close(high_fd)

        rwp = write_exec_rwp_script(self.base / "rwp_high_fd.sh")
        ready_marker = self.base / "child_redirected.ready"
        sleeper = write_fake_reviewer_script(
            self.base / "sleeper_seat.py",
            f"open({str(ready_marker)!r}, 'w').write('ok')\n"
            "time.sleep(10)\n",
        )
        cfg = self.base / "cfg_fd.json"
        seat_cfg = {
            "kind": "command",
            "model": "gpt-6.3-astra",
            "egress": "run_with_proxy",
            "argv": [sys.executable, str(sleeper)],
        }
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "rwp_script": str(rwp),
            "seats": {"codex": seat_cfg},
        }), encoding="utf-8")

        op = json.loads(run_board(
            ["open", "docs/sessions/plans/input-validation.md", "--id", "fd-lock", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bdir = Path(op["board_dir"])
        rdir = bdir / "round-01"
        rdata = json.loads((rdir / "round.json").read_text(encoding="utf-8"))
        srec = rdata["seats"][0]

        handle = spawn_seat(
            seat_meta=srec,
            seat_cfg=seat_cfg,
            skill_root=BOARD_PY.parents[1],
            state_root=self.state_home,
            board_id=op["board_id"],
            round_num=1,
            round_dir=rdir,
            snapshot_wt=Path(op["snapshot_worktree"]),
            global_rwp_script=str(rwp),
        )
        try:
            deadline = time.monotonic() + 3.0
            while not ready_marker.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(ready_marker.exists(), "Child reviewer process did not start after fd 3/4 redirect")
            # Crucial assertion: AFTER `exec 3>... 4>...` and `exec "$@"`, the seat stage lock MUST still be held!
            self.assertTrue(is_seat_stage_locked(handle.stage_dir))
        finally:
            kill_running_seat(handle)

        self.assertFalse(is_seat_stage_locked(handle.stage_dir))

    def test_02_finalize_crash_before_round_json_is_idempotent(self) -> None:
        """Crash AFTER `finalize_finished_seat` moved/cleaned `.part` files (before `round.json` saved) recovers valid report without re-running CLI."""
        rwp = write_exec_rwp_script(self.base / "rwp_idem.sh")
        invocations = self.base / "idem_calls.log"
        fast_seat = write_fake_reviewer_script(
            self.base / "fast_idem_seat.py",
            f"open({str(invocations)!r}, 'a').write('1\\n')\n"
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        bad_seat = write_fake_reviewer_script(
            self.base / "bad_idem_seat.py",
            f"open({str(invocations)!r}, 'a').write('B\\n')\n"
            "print('unstructured broken output without headers')",
        )
        seat_cfg_ok = {
            "kind": "command",
            "model": "gpt-6.3-astra",
            "egress": "run_with_proxy",
            "argv": [sys.executable, str(fast_seat)],
        }
        seat_cfg_bad = {
            "kind": "command",
            "model": "deepseek-reasoner",
            "egress": "run_with_proxy",
            "argv": [sys.executable, str(bad_seat)],
        }
        cfg = self.base / "cfg_idem.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex", "dsh"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "rwp_script": str(rwp),
            "seats": {"codex": seat_cfg_ok, "dsh": seat_cfg_bad},
        }), encoding="utf-8")

        op = json.loads(run_board(
            ["open", "docs/sessions/plans/input-validation.md", "--id", "idem-crash", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        rdir = bdir / "round-01"
        rfile = rdir / "round.json"
        rdata = json.loads(rfile.read_text(encoding="utf-8"))

        handles = []
        for idx, key in enumerate(("codex", "dsh")):
            srec = rdata["seats"][idx]
            srec["status"] = "running"
            scfg = seat_cfg_ok if key == "codex" else seat_cfg_bad
            h = spawn_seat(
                seat_meta=srec,
                seat_cfg=scfg,
                skill_root=BOARD_PY.parents[1],
                state_root=self.state_home,
                board_id=bid,
                round_num=1,
                round_dir=rdir,
                snapshot_wt=Path(op["snapshot_worktree"]),
                global_rwp_script=str(rwp),
            )
            handles.append(h)

        # Persist `status=running` + `staged_dir` (as dispatch does at launch)
        rfile.write_text(json.dumps(rdata, ensure_ascii=False, indent=2), encoding="utf-8")

        for h in handles:
            assert h.proc is not None
            rc = h.proc.wait(timeout=5.0)
            # Run finalize_finished_seat (moves .part -> staged_review / .invalid.md and cleans .part)
            # and intentionally DO NOT write returned dict to round.json — simulating SIGKILL right before round.json save!
            finalize_finished_seat(
                h,
                rc=rc,
                expected_snapshot_id=op["snapshot_id"],
                round_num=1,
                timed_out=False,
            )
            self.assertFalse(h.fd3_part.exists())

        calls_before = invocations.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(calls_before), 2)

        # Now run `dispatch` to recover: must adopt staged_review + invalid.md idempotently without re-running CLIs!
        disp = run_board(["dispatch", bid, "--reviewers-config", str(cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(disp.returncode, 0, disp.stderr)
        dout = json.loads(disp.stdout)
        by_id = {s["seat_id"]: s for s in dout["seats"]}
        self.assertEqual(by_id["seat-01"]["status"], "done")
        self.assertEqual(by_id["seat-01"]["parse_state"], "valid-pass")
        self.assertEqual(by_id["seat-02"]["status"], "invalid_contract")
        self.assertTrue((rdir / "reviews/seat-01.md").is_file())
        self.assertTrue((rdir / "logs/seat-02.invalid.md").is_file())
        self.assertEqual(len(invocations.read_text(encoding="utf-8").splitlines()), 2)

    def test_03_private_0700_0600_permissions_and_author_session_env_stripped(self) -> None:
        """Under permissive umask 022, board/round dirs are 0700, JSON files (ticket_secret) are 0600, and author session env vars are stripped."""
        prev_umask = os.umask(0o022)
        try:
            op = json.loads(run_board(
                ["open", "docs/sessions/plans/input-validation.md", "--id", "perm-check", "--author-cli", "codex", "--author-model", "gpt-6.3-astra", "--author-session", "secret-author-sess"],
                state_home=self.state_home,
                cwd=self.repo,
            ).stdout)
            jn = json.loads(run_board(
                ["join", op["board_id"], "--as", "ext-b", "--model", "claude-opus-5-5-high"],
                state_home=self.state_home,
                cwd=self.repo,
            ).stdout)
            self.assertIn("ticket", jn)
        finally:
            os.umask(prev_umask)

        bdir = Path(op["board_dir"])
        rdir = bdir / "round-01"
        self.assertEqual(stat.S_IMODE(bdir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(rdir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((bdir / "board.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((rdir / "round.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((rdir / "input/request.md").stat().st_mode), 0o600)

        dirty_parent_env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(self.base),
            "CODEX_THREAD_ID": "author-codex-thread-123",
            "CLAUDE_CODE_SESSION_ID": "author-claude-sess-456",
            "CLAUDE_SESSION_ID": "author-claude-sess-456",
            "ANTIGRAVITY_CONVERSATION_ID": "author-agy-conv-789",
            "REVIEW_BOARD_AUTHOR_SESSION": "author-rb-sess-000",
            "CLAUDECODE": "1",
            "RUN_WITH_PROXY_BACKEND": "google",
        }
        sanitized = build_sanitized_seat_env(
            {
                "kind": "codex",
                "env": {
                    "CODEX_THREAD_ID": "attempt-reinject",
                    "SAFE_CUSTOM_FLAG": "yes",
                },
            },
            base_env=dirty_parent_env,
        )
        for forbidden in (
            "CODEX_THREAD_ID",
            "CLAUDE_CODE_SESSION_ID",
            "CLAUDE_SESSION_ID",
            "ANTIGRAVITY_CONVERSATION_ID",
            "REVIEW_BOARD_AUTHOR_SESSION",
            "CLAUDECODE",
            "RUN_WITH_PROXY_BACKEND",
        ):
            self.assertNotIn(forbidden, sanitized)
        self.assertEqual(sanitized["SAFE_CUSTOM_FLAG"], "yes")

    def test_04_staged_dir_ownership_blocks_inflight_root_and_cross_seat(self) -> None:
        """`publish`, `submit`, and `dispatch` adopt reject `staged_dir == inflight_base` and cross-seat `seat-02-<nonce>` without rmtree."""
        op = json.loads(run_board(
            ["open", "docs/sessions/plans/input-validation.md", "--id", "stage-own", "--author-model", "claude-opus-5-5-high"],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = op["board_id"]
        bdir = Path(op["board_dir"])
        rdir = bdir / "round-01"
        rfile = rdir / "round.json"

        jn = json.loads(run_board(
            ["join", bid, "--as", "ext-peer", "--model", "gpt-6.3-astra"],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        ticket = jn["ticket"]
        joined_sid = jn["seat_id"]  # seat-03

        inflight_round_root = self.state_home / "inflight" / bid / "round-01"
        sibling_stage = inflight_round_root / "seat-02-deadbeef12345678"
        sibling_stage.mkdir(parents=True, exist_ok=True)
        sibling_sentinel = sibling_stage / "seat-02.md"
        sibling_sentinel.write_text("SIBLING_UNTOUCHED", encoding="utf-8")

        # 1. Tamper joined seat's staged_dir to point to sibling `seat-02-...` -> submit MUST reject (rc=2)
        rdata = json.loads(rfile.read_text(encoding="utf-8"))
        for s in rdata["seats"]:
            if s["seat_id"] == joined_sid:
                s["staged_dir"] = str(sibling_stage)
        rfile.write_text(json.dumps(rdata, ensure_ascii=False, indent=2), encoding="utf-8")

        bad_sub = run_board(
            ["submit", "--ticket", ticket],
            state_home=self.state_home,
            cwd=self.repo,
            input_text=f"## 结论: 通过\n## 快照: {op['snapshot_id']}\n",
        )
        self.assertEqual(bad_sub.returncode, 2)
        self.assertEqual(sibling_sentinel.read_text(encoding="utf-8"), "SIBLING_UNTOUCHED")

        # 2. Tamper seat-01 -> inflight_round_root and seat-03 -> sibling_stage, then call publish_persisted_staged_seats
        rdata["seats"][0]["status"] = "done"
        rdata["seats"][0]["staged_dir"] = str(inflight_round_root)
        rfile.write_text(json.dumps(rdata, ensure_ascii=False, indent=2), encoding="utf-8")

        publish_persisted_staged_seats(rdir, rdata["seats"], self.state_home)
        # Neither inflight_round_root nor sibling_stage may be deleted or published as seat-01 / seat-03!
        self.assertTrue(inflight_round_root.is_dir())
        self.assertTrue(sibling_sentinel.is_file())
        self.assertFalse((rdir / "reviews/seat-01.md").exists())
        self.assertFalse((rdir / f"reviews/{joined_sid}.md").exists())

        # 3. `dispatch` orphan adoption on running seat-01 with `staged_dir == sibling_stage` marks invalid_staged_dir without touching sibling
        rdata["seats"][0]["status"] = "running"
        rdata["seats"][0]["staged_dir"] = str(sibling_stage)
        rdata["seats"] = [rdata["seats"][0]]
        rdata["fallback_seats"] = []
        rfile.write_text(json.dumps(rdata, ensure_ascii=False, indent=2), encoding="utf-8")

        disp = run_board(["dispatch", bid], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(disp.returncode, 0, disp.stderr)
        dout = json.loads(disp.stdout)
        self.assertEqual(dout["seats"][0]["status"], "failed")
        self.assertTrue(sibling_sentinel.is_file())

    def test_05_commits_chmod_failure_rolls_back_worktree_and_board(self) -> None:
        """If `chmod_readonly_recursive` raises OSError in `--code --snapshot commits`, `open` returns 2 and leaves no worktree or board dir."""
        args = build_parser().parse_args([
            "open",
            "--code",
            "--snapshot",
            "commits",
            "--base",
            "HEAD",
            "--head",
            "HEAD",
            "--id",
            "chmod-fail",
            "--author-model",
            "claude-opus-5-5-high",
            "--seats",
            "codex",
            "--no-fallback",
        ])
        prev_cwd = Path.cwd()
        err_buf = io.StringIO()
        try:
            os.chdir(self.repo)
            with patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(self.state_home), "REVIEW_BOARD_RWP_SCRIPT": ""}), patch(
                "rb_lib.snapshots.chmod_readonly_recursive",
                side_effect=OSError("simulated readonly chmod error"),
            ), patch("sys.stderr", err_buf):
                rc = cmd_open(args)
        finally:
            os.chdir(prev_cwd)

        self.assertEqual(rc, 2)
        self.assertIn("simulated readonly chmod error", err_buf.getvalue())
        wts = list_git_worktrees(self.repo)
        self.assertIsNotNone(wts)
        assert wts is not None
        self.assertEqual(len(wts), 1, f"Leaked git worktrees: {wts}")
        self.assertFalse((self.repo / "sessions/reviews/chmod-fail").exists())

    def test_06_linked_worktree_repo_disambiguation_submodule_roots_and_rfc1918_172_16(self) -> None:
        """`join --repo <linked-worktree>` disambiguates duplicate aliases; submodule `find_repo_roots` resolves submodule root; `172.16/12` passes privacy scan; `check` is read-only."""
        # 1. RFC1918 172.16.0.0/12 + link-local 169.254.0.0/16 pass privacy scan while public IPv4 is caught
        self.assertEqual(scan_text("docker bridge 172.17.0.2 and 172.31.255.1 and link-local 169.254.10.20", "doc"), [])
        pub_ip = ".".join(["8", "8", "8", "8"])
        self.assertTrue(any(h["rule"] == "ipv4_literal" for h in scan_text(f"dns={pub_ip}", "doc")))

        # 2. Linked worktree `--repo` disambiguation
        repo_b = self.base / "repo_b"
        init_temp_git_repo(repo_b)
        linked_wt_a = self.base / "repo_a_linked_wt"
        subprocess.run(
            ["git", "-C", str(self.repo), "worktree", "add", "--detach", str(linked_wt_a), "HEAD"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        oa = json.loads(run_board(
            ["open", "docs/sessions/plans/input-validation.md", "--id", "dup-alias", "--author-model", "claude-opus-5-5-high"],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        ob = json.loads(run_board(
            ["open", "docs/sessions/plans/input-validation.md", "--id", "dup-alias", "--author-model", "claude-opus-5-5-high"],
            state_home=self.state_home,
            cwd=repo_b,
        ).stdout)
        self.assertNotEqual(oa["board_id"], ob["board_id"])

        outside_dir = self.base / "neutral_cwd"
        outside_dir.mkdir(parents=True, exist_ok=True)
        jn_wt = run_board(
            ["join", "dup-alias", "--repo", str(linked_wt_a), "--as", "wt-reviewer", "--model", "gpt-6.3-astra"],
            state_home=self.state_home,
            cwd=outside_dir,
        )
        self.assertEqual(jn_wt.returncode, 0, jn_wt.stderr)
        self.assertEqual(json.loads(jn_wt.stdout)["board_id"], oa["board_id"])

        # 3. Git submodule `find_repo_roots` resolves submodule root instead of `.git/modules/<name>`
        super_repo = self.base / "super_repo"
        init_temp_git_repo(super_repo)
        subprocess.run(
            ["git", "-C", str(super_repo), "-c", "protocol.file.allow=always", "submodule", "add", str(repo_b), "submod"],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        sub_path = (super_repo / "submod").resolve()
        live_top, main_root = find_repo_roots(sub_path)
        self.assertEqual(live_top, sub_path)
        self.assertEqual(main_root, sub_path)

        # 4. `check` is strictly read-only even when round is sealed with unpublished staged reviews
        ob_dir = Path(ob["board_dir"])
        ob_rdir = ob_dir / "round-01"
        ob_rfile = ob_rdir / "round.json"
        jn_b = json.loads(run_board(
            ["join", ob["board_id"], "--as", "ext-only", "--model", "gpt-6.3-astra"],
            state_home=self.state_home,
            cwd=repo_b,
        ).stdout)
        run_board(
            ["submit", "--ticket", jn_b["ticket"]],
            state_home=self.state_home,
            cwd=repo_b,
            input_text=f"## 结论: 通过\n## 快照: {ob['snapshot_id']}\n",
        )
        rdata_b = json.loads(ob_rfile.read_text(encoding="utf-8"))
        # Keep only the submitted interactive seat (with staged_dir still in inflight/) and mark round sealed
        submitted_seat = [s for s in rdata_b["seats"] if s["seat_id"] == jn_b["seat_id"]][0]
        staged_p = Path(submitted_seat["staged_dir"])
        self.assertTrue(staged_p.is_dir())
        rdata_b["seats"] = [submitted_seat]
        rdata_b["sealed"] = True
        rdata_b["sealed_at"] = "2026-11-29T00:00:00Z"
        ob_rfile.write_text(json.dumps(rdata_b, ensure_ascii=False, indent=2), encoding="utf-8")

        chk_ro = run_board(["check", ob["board_id"]], state_home=self.state_home, cwd=repo_b)
        self.assertEqual(chk_ro.returncode, 0, chk_ro.stderr)
        self.assertTrue(json.loads(chk_ro.stdout)["converged"])
        # Verify `check` did NOT publish `reviews/` or delete `staged_p`!
        self.assertTrue(staged_p.is_dir())
        self.assertFalse((ob_rdir / f"reviews/{jn_b['seat_id']}.md").exists())

        # Now `collect` DOES publish `reviews/` and clean `staged_p`
        col = run_board(["collect", ob["board_id"]], state_home=self.state_home, cwd=repo_b)
        self.assertEqual(col.returncode, 0, col.stderr)
        self.assertTrue((ob_rdir / f"reviews/{jn_b['seat_id']}.md").is_file())
        self.assertFalse(staged_p.exists())


if __name__ == "__main__":
    unittest.main()
