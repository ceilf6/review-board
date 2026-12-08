"""Unit and sandbox regression tests for native mcode (MiniMax Code) direct-connect reviewer seat."""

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
from rb_lib.scheduling import derive_vendor


class TestMcodeSeat(unittest.TestCase):
    def test_default_reviewers_includes_direct_mcode_seat(self) -> None:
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

    def test_derive_vendor_minimax_prefixes(self) -> None:
        for model in ("minimax/MiniMax-M4", "MiniMax-M4", "minimax-text-01", "abab6.5s"):
            self.assertEqual(derive_vendor(model), "minimax", model)

    def test_mcode_sanitized_env_strips_proxy_vars_and_does_not_leak_path_to_other_seats(self) -> None:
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

        mcode_env = build_sanitized_seat_env(
            {"kind": "mcode", "egress": "none", "model": "minimax/MiniMax-M4"},
            base_env=base_env,
        )
        for key in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            self.assertNotIn(key, mcode_env)
        self.assertIn(minimax_bin, mcode_env["PATH"].split(":"))

        # Sibling seats must not gain ~/.minimax-code/bin in PATH or binary discovery.
        codex_env = build_sanitized_seat_env(
            {"kind": "codex", "egress": "run_with_proxy", "model": "gpt-6.2-astra"},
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

    def test_build_true_cli_command_and_seatbelt_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "mcode"
            fake_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            fake_bin.chmod(stat.S_IRWXU)
            wt = root / "wt"
            wt.mkdir()
            inp = root / "input"
            inp.mkdir()
            out_part = root / "seat-01.codex-last.part"

            seat_cfg = {
                "kind": "mcode",
                "cli": str(fake_bin),
                "model": "minimax/MiniMax-M4",
                "egress": "none",
            }
            if os.uname().sysname != "Darwin":
                with self.assertRaises(RuntimeError):
                    build_true_cli_command(
                        seat_cfg=seat_cfg,
                        skill_root=SKILL_ROOT,
                        round_input_dir=inp,
                        snapshot_wt=wt,
                        codex_out_part=out_part,
                        seat_id="seat-01",
                    )
                seat_cfg = {**seat_cfg, "allow_unsandboxed": True}

            argv, uses_stdin = build_true_cli_command(
                seat_cfg=seat_cfg,
                skill_root=SKILL_ROOT,
                round_input_dir=inp,
                snapshot_wt=wt,
                codex_out_part=out_part,
                seat_id="seat-01",
            )
            self.assertTrue(uses_stdin)
            self.assertIn(str(fake_bin), argv)
            self.assertIn("exec", argv)
            self.assertIn("--cwd", argv)
            self.assertIn(str(wt), argv)
            self.assertIn("minimax/MiniMax-M4", argv)
            self.assertIn("-o", argv)
            self.assertIn(str(out_part), argv)

            # Fail-closed on non-Darwin platforms without explicit opt-in
            fake_uname = mock.Mock(sysname="Linux")
            with mock.patch("rb_lib.cli_specs.os.uname", return_value=fake_uname):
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
                    )

            profile = build_mcode_seatbelt_profile(
                snapshot_wt=wt,
                round_input_dir=inp,
                codex_out_part=out_part,
            )
            self.assertIn("(deny file-write*)", profile)
            self.assertIn(str(wt.resolve()), profile)
            self.assertIn(str(inp.resolve()), profile)
            self.assertIn(str(out_part.resolve()), profile)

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
    def test_macos_seatbelt_blocks_writes_to_snapshot_and_input_but_allows_output_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            wt = root / "snap"
            inp = root / "input"
            stage = root / "stage"
            wt.mkdir()
            inp.mkdir()
            stage.mkdir()
            (wt / "source.py").write_text("print('ok')\n", encoding="utf-8")
            out_part = stage / "seat-01.codex-last.part"

            profile = build_mcode_seatbelt_profile(
                snapshot_wt=wt,
                round_input_dir=inp,
                codex_out_part=out_part,
            )
            probe = (
                "import os, pathlib, sys\n"
                "wt, inp, out = map(pathlib.Path, sys.argv[1:4])\n"
                "assert wt.joinpath('source.py').read_text() == \"print('ok')\\n\"\n"
                "try:\n"
                "    os.chmod(wt / 'source.py', 0o644)\n"
                "    raise SystemExit('chmod on snapshot unexpectedly succeeded')\n"
                "except PermissionError:\n"
                "    pass\n"
                "for forbidden in (wt / 'hacked.txt', inp / 'tamper.md', pathlib.Path.home() / '.rb-sandbox-probe-forbidden'):\n"
                "    try:\n"
                "        forbidden.write_text('bad')\n"
                "        raise SystemExit(f'write unexpectedly succeeded: {forbidden}')\n"
                "    except PermissionError:\n"
                "        pass\n"
                "out.write_text('## 结论: 通过\\n## 快照: snap-1\\n', encoding='utf-8')\n"
            )
            res = subprocess.run(
                ["/usr/bin/sandbox-exec", "-p", profile, sys.executable, "-c", probe, str(wt), str(inp), str(out_part)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse((wt / "hacked.txt").exists())
            self.assertFalse((inp / "tamper.md").exists())
            self.assertIn("## 结论: 通过", out_part.read_text(encoding="utf-8"))

    def test_spawn_and_finalize_mcode_seat_strips_proxy_and_parses_output_file(self) -> None:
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
                "for k in ('http_proxy', 'https_proxy', 'all_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY'):\n"
                "    if k in os.environ:\n"
                "        sys.stderr.write(f'unexpected proxy env {k}\\n')\n"
                "        raise SystemExit(2)\n"
                "out_idx = sys.argv.index('-o') + 1\n"
                "out_path = sys.argv[out_idx]\n"
                "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
                "with open(out_path, 'w', encoding='utf-8') as f:\n"
                "    f.write(f'## 结论: 通过\\n## 快照: {snap}\\n')\n",
                encoding="utf-8",
            )
            fake_mcode.chmod(stat.S_IRWXU)

            seat_cfg = {
                "kind": "mcode",
                "cli": str(fake_mcode),
                "model": "minimax/MiniMax-M4",
                "egress": "none",
                "format": "markdown",
                **(
                    {"allow_unsandboxed": True}
                    if os.uname().sysname != "Darwin"
                    else {}
                ),
            }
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
            with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:7897", "https_proxy": "http://127.0.0.1:7897"}):
                running = spawn_seat(
                    seat_meta=seat_meta,
                    seat_cfg=seat_cfg,
                    skill_root=SKILL_ROOT,
                    state_root=state_root,
                    board_id="board-mcode-test",
                    round_num=1,
                    round_dir=round_dir,
                    snapshot_wt=wt,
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


if __name__ == "__main__":
    unittest.main()
