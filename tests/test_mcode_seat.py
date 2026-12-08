"""Unit tests for native mcode (MiniMax Code) direct-connect reviewer seat."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

SKILL_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL_ROOT / "scripts"))

from rb_lib.cli_specs import build_sanitized_seat_env, build_true_cli_command
from rb_lib.runners import compute_independence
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

    def test_mcode_sanitized_env_strips_proxy_vars_for_direct_connect(self) -> None:
        base_env = {
            "PATH": "/usr/bin:/bin",
            "http_proxy": "http://127.0.0.1:7897",
            "https_proxy": "http://127.0.0.1:7897",
            "all_proxy": "http://127.0.0.1:7897",
            "HTTP_PROXY": "http://127.0.0.1:7897",
            "HTTPS_PROXY": "http://127.0.0.1:7897",
            "ALL_PROXY": "http://127.0.0.1:7897",
        }
        seat_cfg = {"kind": "mcode", "egress": "none", "model": "minimax/MiniMax-M4"}
        env = build_sanitized_seat_env(seat_cfg, base_env=base_env)
        for key in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            self.assertNotIn(key, env)
        self.assertIn(str(Path.home() / ".minimax-code/bin"), env["PATH"].split(":"))

    def test_build_true_cli_command_for_mcode(self) -> None:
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

            argv, uses_stdin = build_true_cli_command(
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
            self.assertTrue(uses_stdin)
            self.assertEqual(argv[0], str(fake_bin))
            self.assertEqual(argv[1:4], ["exec", "--input", "-"])
            self.assertIn("--cwd", argv)
            self.assertIn(str(wt), argv)
            self.assertIn("--model", argv)
            self.assertIn("minimax/MiniMax-M4", argv)
            self.assertIn("-o", argv)
            self.assertIn(str(out_part), argv)
            self.assertIn("--append-system-prompt", argv)

            # Missing model raises ValueError
            with self.assertRaises(ValueError):
                build_true_cli_command(
                    seat_cfg={"kind": "mcode", "cli": str(fake_bin), "model": ""},
                    skill_root=SKILL_ROOT,
                    round_input_dir=inp,
                    snapshot_wt=wt,
                    codex_out_part=out_part,
                    seat_id="seat-01",
                )

            # Missing binary raises FileNotFoundError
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


if __name__ == "__main__":
    unittest.main()
