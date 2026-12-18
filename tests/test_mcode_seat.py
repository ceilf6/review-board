"""Unit and sandbox regression tests for direct-connect mcode and dsh reviewer seats."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SKILL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from rb_lib.cli_specs import (
    build_mcode_seatbelt_profile,
    build_sanitized_seat_env,
    build_true_cli_command,
    resolve_cli_binary,
)
from rb_lib.runners import build_seat_record, compute_independence, finalize_finished_seat, spawn_seat
from rb_lib.scheduling import derive_vendor, is_seat_supported_on_platform, select_round_seats
from rb_lib.snapshots import INFLIGHT_SEAT_ARTIFACT_NAMES, state_root_tracked_worktree


class TestMcodeSeat(unittest.TestCase):
    def test_default_reviewers_direct_seats_and_proxy_seats(self) -> None:
        cfg = json.loads((SKILL_ROOT / "assets/reviewers.default.json").read_text(encoding="utf-8"))
        self.assertIn("mcode", cfg["candidate_seats"])
        mcode = cfg["seats"]["mcode"]
        self.assertEqual(mcode["kind"], "mcode")
        self.assertEqual(mcode["cli"], "mcode")
        self.assertEqual(mcode["egress"], "none")
        self.assertEqual(mcode["format"], "markdown")
        self.assertEqual(derive_vendor(mcode["model"]), "minimax")
        self.assertEqual(compute_independence("google", derive_vendor(mcode["model"])), "independent")
        self.assertEqual(compute_independence("anthropic", derive_vendor(mcode["model"])), "independent")
        self.assertEqual(compute_independence("openai", derive_vendor(mcode["model"])), "independent")

        # Raw default omits seat-level egress on the 4 general seats so presets can switch default_egress, while mcode stays explicit "none".
        self.assertEqual(cfg["default_egress"], "none")
        for sname in ("codex", "claude", "agy", "dsh"):
            self.assertNotIn("egress", cfg["seats"][sname], sname)
        from rb_lib.runners import load_reviewers_config
        effective = load_reviewers_config(SKILL_ROOT, Path(tempfile.gettempdir()) / "rb-nonexistent-mcode-state")
        for sname in ("codex", "claude", "agy", "mcode", "dsh"):
            self.assertEqual(effective["seats"][sname]["egress"], "none", sname)

        # On non-macOS hosts, candidate selection skips mcode and explicit --seats mcode fails fast.
        with mock.patch("rb_lib.scheduling.sys.platform", "linux"):
            prim, fb, _ = select_round_seats(
                cfg, explicit_seats=None, no_fallback=False, author_cli="dsh", author_vendor="deepseek"
            )
            self.assertEqual((prim, fb), (["codex", "claude"], ["agy"]))
            with self.assertRaises(ValueError):
                select_round_seats(
                    cfg, explicit_seats=["mcode"], no_fallback=True, author_cli="agy", author_vendor="google"
                )

    def test_derive_vendor_minimax_prefixes(self) -> None:
        for model in ("minimax/MiniMax-M4", "MiniMax-M4", "minimax-text-01", "abab", "abab6.5s", "abab7"):
            self.assertEqual(derive_vendor(model), "minimax", model)

    def test_state_root_probe_covers_mcode_tmp_artifacts_and_rejects_negation(self) -> None:
        self.assertIn(".mcode-tmp", INFLIGHT_SEAT_ARTIFACT_NAMES)
        self.assertIn(".mcode-tmp/probe.tmp", INFLIGHT_SEAT_ARTIFACT_NAMES)
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            state_root = repo / ".rb-state"
            state_root.mkdir()
            (repo / ".gitignore").write_text(
                ".rb-state/*\n!.rb-state/**/\n!*.tmp\n",
                encoding="utf-8",
            )
            self.assertEqual(state_root_tracked_worktree(state_root), repo)

            (repo / ".gitignore").write_text(".rb-state/\n", encoding="utf-8")
            probed: list[str] = []
            from rb_lib import snapshots as snap_mod

            real_run_git = snap_mod._run_git

            def spy_run_git(cwd: Path, args: list[str], input_bytes: bytes | None = None):
                if args[:3] == ["check-ignore", "-q", "--no-index"]:
                    probed.append(args[3])
                return real_run_git(cwd, args, input_bytes=input_bytes)

            with mock.patch("rb_lib.snapshots._run_git", side_effect=spy_run_git):
                self.assertIsNone(state_root_tracked_worktree(state_root))
            self.assertTrue(any(p.endswith("/.mcode-tmp") for p in probed), probed)
            self.assertTrue(any(p.endswith("/.mcode-tmp/probe.tmp") for p in probed), probed)

    def test_direct_seats_strip_proxy_only_when_egress_none_and_do_not_leak_path(self) -> None:
        base_env = {
            "PATH": "/usr/bin:/bin",
            "http_proxy": "http://127.0.0.1:7897",
            "https_proxy": "http://127.0.0.1:7897",
            "all_proxy": "http://127.0.0.1:7897",
            "HTTP_PROXY": "http://127.0.0.1:7897",
            "HTTPS_PROXY": "http://127.0.0.1:7897",
            "ALL_PROXY": "http://127.0.0.1:7897",
        }
        minimax_bin = str(Path.home() / ".minimax-code/bin")

        # Explicit egress="none" strips proxy vars for both mcode and dsh.
        for kind, model in (("mcode", "minimax/MiniMax-M4"), ("dsh", "deepseek-flash")):
            env = build_sanitized_seat_env(
                {"kind": kind, "egress": "none", "model": model},
                base_env=base_env,
            )
            for key in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
                self.assertNotIn(key, env, f"{kind} should strip {key}")

        # Omitted egress defaults to public "none" (strips proxy vars for mcode), while explicit run_with_proxy keeps them.
        mcode_default_egress = build_sanitized_seat_env(
            {"kind": "mcode", "model": "minimax/MiniMax-M4"},
            base_env=base_env,
        )
        self.assertNotIn("HTTP_PROXY", mcode_default_egress)
        self.assertIn(minimax_bin, mcode_default_egress["PATH"].split(":"))

        mcode_proxied_egress = build_sanitized_seat_env(
            {"kind": "mcode", "egress": "run_with_proxy", "model": "minimax/MiniMax-M4"},
            base_env=base_env,
        )
        self.assertEqual(mcode_proxied_egress.get("HTTP_PROXY"), "http://127.0.0.1:7897")

        # Sibling seats must not gain ~/.minimax-code/bin in PATH or binary discovery.
        codex_env = build_sanitized_seat_env(
            {"kind": "codex", "egress": "run_with_proxy", "model": "gpt-6.3-astra"},
            base_env=base_env,
        )
        self.assertNotIn(minimax_bin, codex_env["PATH"].split(":"))
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            fake_mm_bin = fake_home / ".minimax-code/bin"
            fake_mm_bin.mkdir(parents=True)
            fake_other = fake_mm_bin / "sibling-only-tool"
            fake_other.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_other.chmod(stat.S_IRWXU)
            with mock.patch("rb_lib.cli_specs.Path.home", return_value=fake_home), mock.patch(
                "rb_lib.cli_specs.shutil.which", return_value=None
            ):
                self.assertIsNone(resolve_cli_binary("sibling-only-tool"))
                self.assertEqual(
                    resolve_cli_binary("sibling-only-tool", extra_dirs=(fake_mm_bin,)),
                    str(fake_other),
                )

    def test_build_true_cli_command_and_tightened_seatbelt_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "mcode"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(stat.S_IRWXU)
            wt = root / "wt"
            wt.mkdir()
            inp = root / "input"
            inp.mkdir()
            seat_tmp = root / "stage" / ".mcode-tmp"
            seat_tmp.mkdir(parents=True)
            out_part = root / "stage" / "seat-01.codex-last.part"

            seat_cfg = {
                "kind": "mcode",
                "cli": str(fake_bin),
                "model": "minimax/MiniMax-M4",
                "egress": "none",
            }
            if not is_seat_supported_on_platform(seat_cfg):
                with self.assertRaises(RuntimeError):
                    build_true_cli_command(
                        seat_cfg=seat_cfg,
                        skill_root=SKILL_ROOT,
                        round_input_dir=inp,
                        snapshot_wt=wt,
                        codex_out_part=out_part,
                        seat_id="seat-01",
                        mcode_tmp_dir=seat_tmp,
                    )
                seat_cfg = {**seat_cfg, "allow_unsandboxed": True}

            argv, uses_stdin = build_true_cli_command(
                seat_cfg=seat_cfg,
                skill_root=SKILL_ROOT,
                round_input_dir=inp,
                snapshot_wt=wt,
                codex_out_part=out_part,
                seat_id="seat-01",
                mcode_tmp_dir=seat_tmp,
            )
            self.assertTrue(uses_stdin)
            self.assertIn(str(fake_bin), argv)
            self.assertIn("exec", argv)
            self.assertIn("--cwd", argv)
            self.assertIn(str(wt), argv)
            self.assertIn("minimax/MiniMax-M4", argv)
            self.assertNotIn("-o", argv)

            # Fail-closed on non-Darwin platforms without explicit opt-in
            with mock.patch("rb_lib.cli_specs.sys.platform", "linux"):
                with self.assertRaises(RuntimeError):
                    build_true_cli_command(
                        seat_cfg={
                            "kind": "mcode",
                            "cli": str(fake_bin),
                            "model": "minimax/MiniMax-M4",
                            "egress": "none",
                        },
                        skill_root=SKILL_ROOT,
                        round_input_dir=inp,
                        snapshot_wt=wt,
                        codex_out_part=out_part,
                        seat_id="seat-01",
                        mcode_tmp_dir=seat_tmp,
                    )

            profile = build_mcode_seatbelt_profile(
                snapshot_wt=wt,
                round_input_dir=inp,
                seat_tmp_dir=seat_tmp,
            )
            self.assertIn("(deny file-write*)", profile)
            self.assertNotIn('"/private/var/folders"', profile)
            self.assertNotIn('"/private/tmp"', profile)
            self.assertIn(str(seat_tmp.resolve()), profile)
            self.assertIn(".minimax-code/bin", profile)

            with self.assertRaises(ValueError):
                build_true_cli_command(
                    seat_cfg={"kind": "mcode", "cli": str(fake_bin), "model": ""},
                    skill_root=SKILL_ROOT,
                    round_input_dir=inp,
                    snapshot_wt=wt,
                    codex_out_part=out_part,
                    seat_id="seat-01",
                )

            with mock.patch("rb_lib.cli_specs.resolve_cli_binary", return_value=None):
                with self.assertRaises(FileNotFoundError):
                    build_true_cli_command(
                        seat_cfg={"kind": "mcode", "cli": "mcode", "model": "minimax/MiniMax-M4"},
                        skill_root=SKILL_ROOT,
                        round_input_dir=inp,
                        snapshot_wt=wt,
                        codex_out_part=out_part,
                        seat_id="seat-01",
                    )

    @unittest.skipUnless(
        os.uname().sysname == "Darwin" and Path("/usr/bin/sandbox-exec").is_file(),
        "macOS sandbox-exec only",
    )
    def test_macos_seatbelt_isolates_repo_sibling_stage_and_cli_bin_even_under_tmpdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = root / "snap"
            inp = root / "input"
            main_repo = root / "main-repo"
            other_stage = root / "other-seat-stage"
            own_stage = root / "own-stage"
            seat_tmp = own_stage / ".mcode-tmp"
            fake_home = root / "home"
            cli_bin_dir = fake_home / ".minimax-code/bin"
            for d in (wt, inp, main_repo, other_stage, seat_tmp, cli_bin_dir):
                d.mkdir(parents=True)
            (wt / "source.py").write_text("print('ok')\n", encoding="utf-8")
            (cli_bin_dir / "mcode").write_text("#!/bin/sh\n", encoding="utf-8")

            # Even if protected roots (main_repo, state_root) live INSIDE ~/.minimax,
            # Seatbelt must still deny writes to them while allowing only per-seat TMPDIR.
            overlap_root = fake_home / ".minimax" / "rb-overlap"
            overlap_repo = overlap_root / "repo"
            overlap_stage = overlap_root / "inflight" / "seat-02"
            overlap_own_tmp = overlap_root / "inflight" / "seat-01" / ".mcode-tmp"
            for d in (overlap_repo, overlap_stage, overlap_own_tmp):
                d.mkdir(parents=True)

            profile = build_mcode_seatbelt_profile(
                snapshot_wt=wt,
                round_input_dir=inp,
                seat_tmp_dir=overlap_own_tmp,
                protected_roots=(overlap_root, main_repo, other_stage, own_stage),
                home_dir=fake_home,
            )
            probe = (
                "import os, pathlib, sys\n"
                "wt, inp, main_repo, other_stage, own_stage, seat_tmp, cli_bin, ov_repo, ov_stage = map(pathlib.Path, sys.argv[1:10])\n"
                "assert wt.joinpath('source.py').read_text() == \"print('ok')\\n\"\n"
                "try:\n"
                "    os.chmod(wt / 'source.py', 0o644)\n"
                "    raise SystemExit('chmod on snapshot unexpectedly succeeded')\n"
                "except PermissionError:\n"
                "    pass\n"
                "for forbidden in (\n"
                "    wt / 'hacked.txt',\n"
                "    inp / 'tamper.md',\n"
                "    main_repo / 'dirty.txt',\n"
                "    other_stage / 'peer.md',\n"
                "    own_stage / '.redact.json',\n"
                "    cli_bin / 'mcode',\n"
                "    ov_repo / 'dirty.txt',\n"
                "    ov_stage / 'peer.md',\n"
                "):\n"
                "    try:\n"
                "        forbidden.write_text('bad')\n"
                "        raise SystemExit(f'write unexpectedly succeeded: {forbidden}')\n"
                "    except PermissionError:\n"
                "        pass\n"
                "(seat_tmp / 'ok.tmp').write_text('allowed', encoding='utf-8')\n"
                "print('## 结论: 通过\\n## 快照: snap-1')\n"
            )
            res = subprocess.run(
                [
                    "/usr/bin/sandbox-exec",
                    "-p",
                    profile,
                    sys.executable,
                    "-c",
                    probe,
                    str(wt),
                    str(inp),
                    str(main_repo),
                    str(other_stage),
                    str(own_stage),
                    str(overlap_own_tmp),
                    str(cli_bin_dir),
                    str(overlap_repo),
                    str(overlap_stage),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("## 结论: 通过", res.stdout)
            self.assertEqual((overlap_own_tmp / "ok.tmp").read_text(encoding="utf-8"), "allowed")

    def test_spawn_and_finalize_mcode_seat_strips_proxy_and_parses_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = root / "wt"
            wt.mkdir()
            round_dir = root / "round-01"
            inp = round_dir / "input"
            inp.mkdir(parents=True)
            (inp / "request.md").write_text("snapshot_id: docs-r01-abcdef123456\n", encoding="utf-8")
            state_root = root / "state-root"
            state_root.mkdir()

            fake_mcode = root / "fake-mcode"
            fake_mcode.write_text(
                f"#!{sys.executable}\n"
                "import os, re, sys\n"
                "for k in ('http_proxy', 'https_proxy', 'all_proxy', 'no_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY'):\n"
                "    if k in os.environ:\n"
                "        sys.stderr.write(f'unexpected proxy env {k}\\n')\n"
                "        raise SystemExit(2)\n"
                "if os.environ.get('GIT_OPTIONAL_LOCKS') != '0':\n"
                "    sys.stderr.write('missing GIT_OPTIONAL_LOCKS=0\\n')\n"
                "    raise SystemExit(4)\n"
                "if not os.environ.get('TMPDIR', '').endswith('.mcode-tmp'):\n"
                "    sys.stderr.write(f'unexpected TMPDIR={os.environ.get(\"TMPDIR\")}\\n')\n"
                "    raise SystemExit(3)\n"
                "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
                "print(f'## 结论: 通过\\n## 快照: {snap}')\n",
                encoding="utf-8",
            )
            fake_mcode.chmod(stat.S_IRWXU)

            seat_cfg = {
                "kind": "mcode",
                "cli": str(fake_mcode),
                "model": "minimax/MiniMax-M4",
                "egress": "none",
                "format": "markdown",
            }
            if not is_seat_supported_on_platform(seat_cfg):
                seat_cfg["allow_unsandboxed"] = True
            seat_meta = build_seat_record(
                seat_id="seat-01",
                seat_key="mcode",
                display_name="mcode",
                origin="headless",
                model="minimax/MiniMax-M4",
                author_vendor="google",
                egress="none",
                delivered="full",
            )
            with mock.patch.dict(
                os.environ,
                {
                    "HTTP_PROXY": "http://127.0.0.1:7897",
                    "https_proxy": "http://127.0.0.1:7897",
                    "NO_PROXY": "localhost",
                },
            ):
                running = spawn_seat(
                    seat_meta=seat_meta,
                    seat_cfg=seat_cfg,
                    skill_root=SKILL_ROOT,
                    state_root=state_root,
                    board_id="board-mcode-test",
                    round_num=1,
                    round_dir=round_dir,
                    snapshot_wt=wt,
                    protected_roots=(root,),
                )
            rc = running.proc.wait(timeout=15)
            final = finalize_finished_seat(
                running,
                rc=rc,
                expected_snapshot_id="docs-r01-abcdef123456",
                round_num=1,
            )
            self.assertEqual(final["status"], "done", final)
            self.assertEqual(final["parse_state"], "valid-pass")
            self.assertEqual(final["verdict"], "通过")
            self.assertIsNone(final["egress_verified"])

    def test_cmd_open_non_macos_explicit_mcode_returns_exit_2_without_traceback(self) -> None:
        import io
        from contextlib import redirect_stderr
        import board as board_cli

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            state_home = root / "rb-state"
            repo.mkdir()
            state_home.mkdir()
            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            plan = repo / "plan.md"
            plan.write_text("# Demo Plan\n\nBody.\n", encoding="utf-8")
            subprocess.run(["git", "add", "plan.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

            err_buf = io.StringIO()
            prev_cwd = Path.cwd()
            try:
                os.chdir(repo)
                with (
                    mock.patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(state_home)}),
                    mock.patch("rb_lib.scheduling.sys.platform", "linux"),
                    redirect_stderr(err_buf),
                ):
                    rc = board_cli.main(
                        [
                            "open",
                            str(plan),
                            "--id",
                            "mcode-linux-reject",
                            "--seats",
                            "mcode",
                            "--no-fallback",
                        ]
                    )
            finally:
                os.chdir(prev_cwd)

            err_text = err_buf.getvalue()
            self.assertEqual(rc, 2, err_text)
            self.assertIn("错误:", err_text)
            self.assertNotIn("Traceback", err_text)
            self.assertFalse((repo / "sessions/reviews").exists())

            # Legacy static default_seats=["mcode"] must also fail fast on non-macOS with exit 2.
            legacy_cfg = root / "legacy-mcode.json"
            legacy_cfg.write_text(json.dumps({"default_seats": ["mcode"]}), encoding="utf-8")
            err_buf_legacy = io.StringIO()
            try:
                os.chdir(repo)
                with (
                    mock.patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(state_home)}),
                    mock.patch("rb_lib.scheduling.sys.platform", "linux"),
                    redirect_stderr(err_buf_legacy),
                ):
                    rc_legacy = board_cli.main(
                        [
                            "open",
                            str(plan),
                            "--id",
                            "mcode-legacy-linux-reject",
                            "--reviewers-config",
                            str(legacy_cfg),
                            "--no-fallback",
                        ]
                    )
            finally:
                os.chdir(prev_cwd)
            legacy_err = err_buf_legacy.getvalue()
            self.assertEqual(rc_legacy, 2, legacy_err)
            self.assertIn("错误:", legacy_err)
            self.assertNotIn("Traceback", legacy_err)
            self.assertFalse((repo / "sessions/reviews").exists())


if __name__ == "__main__":
    unittest.main()
