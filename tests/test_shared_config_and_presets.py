"""Tests for public `default_egress: none`, `residential-egress` preset, equivalence matrix, and self-command resolution."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SKILL_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = SKILL_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import apply_preset  # noqa: E402
from rb_lib import cli_specs, runners  # noqa: E402
from rb_lib.egress_config import (  # noqa: E402
    merge_and_materialize_reviewers_cfg,
    normalize_frozen_dispatch_config,
    validate_roster_egress_ambiguity,
)
from rb_lib.entrypoint import format_self_board_command  # noqa: E402
from rb_lib.runners import (  # noqa: E402
    EgressScriptMissingError,
    dispatch_config_snapshot_path,
    load_persisted_launch_spec,
    load_reviewers_config,
    load_reviewers_config_with_meta,
    read_dispatch_config_snapshot,
)
from rb_lib.scheduling import compute_round_budget, select_round_seats  # noqa: E402

try:
    from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script

PLAN = "docs/sessions/plans/input-validation.md"
HERMETIC_STRIP_ENV = (
    "REVIEW_BOARD_HOME",
    "REVIEW_BOARD_RWP_SCRIPT",
    "REVIEW_BOARD_CODEX_BIN",
    "REVIEW_BOARD_DSH_KEY_FILE",
    "REVIEW_BOARD_AUTHOR_CLI",
    "REVIEW_BOARD_AUTHOR_MODEL",
    "REVIEW_BOARD_AUTHOR_SESSION",
    "REVIEW_BOARD_WEB_PORT",
    "CODEX_THREAD_ID",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_SESSION_ID",
    "CLAUDECODE",
    "ANTIGRAVITY_CONVERSATION_ID",
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "GEMINI_API_KEY",
    "RUN_WITH_PROXY_BACKEND",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
)


def _write_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _build_fake_cli_suite(bin_dir: Path, hit_log: Path) -> dict[str, Path]:
    """Create hermetic fake executables for all 5 built-in CLIs, custom `cc-mt`, and `codex queue`."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    common_header = (
        "import json, os, pathlib, re, sys\n"
        f"HIT_LOG = pathlib.Path({str(hit_log)!r})\n"
        "def log_hit(name, extra=None):\n"
        "    rec = {'cli': name, 'argv': sys.argv[1:], 'rwp': os.environ.get('FAKE_RWP_ACTIVE'), "
        "'http_proxy': os.environ.get('http_proxy')}\n"
        "    if extra:\n"
        "        rec.update(extra)\n"
        "    with HIT_LOG.open('a', encoding='utf-8') as fh:\n"
        "        fh.write(json.dumps(rec, ensure_ascii=False) + '\\n')\n"
        "def extract_snap(text):\n"
        "    m = re.search(r'snapshot_id:\\s*([A-Za-z0-9._-]+)', text)\n"
        "    return m.group(1) if m else 'unknown-snap'\n"
    )

    codex_bin = _write_exec(
        bin_dir / "codex",
        common_header
        + "if len(sys.argv) > 1 and sys.argv[1] == 'queue':\n"
        + "    log_hit('codex-queue')\n"
        + "    sys.exit(0)\n"
        + "req = sys.stdin.read()\n"
        + "snap = extract_snap(req)\n"
        + "log_hit('codex')\n"
        + "out_idx = sys.argv.index('-o') + 1\n"
        + "payload = json.dumps({'verdict': '通过', 'snapshot': snap, 'summary': 'ok', 'findings': []}, ensure_ascii=False)\n"
        + "pathlib.Path(sys.argv[out_idx]).write_text(payload, encoding='utf-8')\n",
    )

    claude_body = (
        common_header
        + "CLI_TAG = pathlib.Path(sys.argv[0]).name\n"
        + "req = sys.stdin.read()\n"
        + "snap = extract_snap(req)\n"
        + "log_hit(CLI_TAG)\n"
        + "if '--json-schema' in sys.argv:\n"
        + "    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, "
        "'structured_output': {'verdict': '通过', 'snapshot': snap, 'summary': 'ok', 'findings': []}}, ensure_ascii=False))\n"
        + "else:\n"
        + "    print(f'## 结论: 通过\\n## 快照: {snap}')\n"
    )
    claude_bin = _write_exec(bin_dir / "claude", claude_body)
    cc_mt_bin = _write_exec(bin_dir / "cc-mt", claude_body)

    agy_bin = _write_exec(
        bin_dir / "agy",
        common_header
        + "add_dirs = [sys.argv[i + 1] for i, t in enumerate(sys.argv[:-1]) if t == '--add-dir']\n"
        + "req = ''\n"
        + "for d in add_dirs:\n"
        + "    cand = pathlib.Path(d) / 'request.md'\n"
        + "    if cand.is_file():\n"
        + "        req = cand.read_text(encoding='utf-8')\n"
        + "        break\n"
        + "snap = extract_snap(req)\n"
        + "log_hit('agy')\n"
        + "print(json.dumps({'response': json.dumps({'verdict': '通过', 'snapshot': snap, 'summary': 'ok', 'findings': []}, ensure_ascii=False)}))\n",
    )

    mcode_bin = _write_exec(
        bin_dir / "mcode",
        common_header
        + "req = sys.stdin.read()\n"
        + "snap = extract_snap(req)\n"
        + "log_hit('mcode')\n"
        + "print(f'## 结论: 通过\\n## 快照: {snap}')\n",
    )

    dsh_bin = _write_exec(
        bin_dir / "dsh",
        common_header
        + "if '--dump-config' in sys.argv:\n"
        + "    model = 'deepseek-flash'\n"
        + "    if '--patch' in sys.argv:\n"
        + "        ptxt = pathlib.Path(sys.argv[sys.argv.index('--patch') + 1]).read_text(encoding='utf-8')\n"
        + "        m = re.search(r'model:\\s*(\\S+)', ptxt)\n"
        + "        if m:\n"
        + "            model = m.group(1).strip('\"\\'')\n"
        + "    print(f'- id: agent-default-model\\n  config:\\n    model: {model}')\n"
        + "    sys.exit(0)\n"
        + "req = sys.stdin.read()\n"
        + "snap = extract_snap(req)\n"
        + "log_hit('dsh')\n"
        + "print(f'## 结论: 通过\\n## 快照: {snap}')\n",
    )

    return {
        "codex": codex_bin,
        "claude": claude_bin,
        "cc-mt": cc_mt_bin,
        "agy": agy_bin,
        "mcode": mcode_bin,
        "dsh": dsh_bin,
    }


def _write_fake_rwp(path: Path, rwp_log: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "run_with_proxy() {\n"
        f"  printf '%s\\n' \"$*\" >> {str(rwp_log)!r}\n"
        "  echo '✓ 住宅代理出口校验通过 (198.51.100.25 US Residential)'\n"
        "  export FAKE_RWP_ACTIVE=1\n"
        "  exec \"$@\"\n"
        "}\n",
        encoding="utf-8",
    )
    return path


class SharedConfigAndPresetsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_shared_cfg_")
        self.base = Path(self._tmp.name).resolve()
        self.fake_home = self.base / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.state_home = self.fake_home / ".review-board"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)
        self.fake_bin = self.base / "fake_bin"
        self.hit_log = self.base / "cli_hits.jsonl"
        self.rwp_log = self.base / "rwp_invocations.log"
        self.clis = _build_fake_cli_suite(self.fake_bin, self.hit_log)
        self.rwp_script = _write_fake_rwp(self.base / "fake_rwp.sh", self.rwp_log)

    def tearDown(self) -> None:
        if self.state_home.is_dir():
            subprocess.run(
                [sys.executable, str(SKILL_ROOT / "scripts/board.py"), "serve", "--stop"],
                env={**os.environ, "REVIEW_BOARD_HOME": str(self.state_home)},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        self._tmp.cleanup()

    def _hermetic_env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if k not in HERMETIC_STRIP_ENV}
        sys_dirs = "/usr/bin:/bin"
        env["HOME"] = str(self.fake_home)
        env["REVIEW_BOARD_HOME"] = str(self.state_home)
        env["PATH"] = f"{self.fake_bin}:{sys_dirs}"
        if extra:
            env.update(extra)
        return env

    def _run_hermetic(
        self,
        args: list[str],
        *,
        cwd: Path | None = None,
        extra_env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts/board.py"), *args],
            cwd=str(cwd or self.repo),
            env=self._hermetic_env(extra_env),
            input=input_text,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )

    def _read_hits(self) -> list[dict[str, object]]:
        if not self.hit_log.is_file():
            return []
        return [json.loads(line) for line in self.hit_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_01_five_author_equivalence_matrix_and_personal_combined_dispatch(self) -> None:
        """§3.1: Verify 5-author seat selection, fallbacks, budget seconds, and combined 3-proxied / 2-direct execution."""
        is_macos_sb = sys.platform == "darwin" and os.access("/usr/bin/sandbox-exec", os.X_OK)
        expected_matrix = {
            ("codex", "openai"): (["claude", "agy"], ["dsh"], 4575),
            ("claude", "anthropic"): (["codex", "agy"], ["dsh"], 4575),
            ("agy", "google"): (["codex", "claude"], ["dsh"], 2775),
            ("mcode", "minimax"): (["codex", "claude"], ["dsh"], 2775),
            ("dsh", "deepseek"): (
                ["codex", "claude"],
                ["agy", "mcode"] if is_macos_sb else ["agy"],
                3675,
            ),
        }

        # 1. Public default (no user reviewers.json)
        pub_cfg = load_reviewers_config(SKILL_ROOT, self.state_home)
        self.assertEqual(pub_cfg["default_egress"], "none")
        for sname in ("codex", "claude", "agy", "mcode", "dsh"):
            self.assertEqual(pub_cfg["seats"][sname]["egress"], "none")

        # 2. Pure residential preset (`default_egress = run_with_proxy`: dsh also requires verification, mcode stays none)
        res_state = self.base / "res_only_state"
        apply_preset.apply_preset("residential-egress", state_root=res_state, skill_root=SKILL_ROOT)
        res_cfg = load_reviewers_config(SKILL_ROOT, res_state)
        self.assertEqual(res_cfg["default_egress"], "run_with_proxy")
        for proxied in ("codex", "claude", "agy", "dsh"):
            self.assertEqual(res_cfg["seats"][proxied]["egress"], "run_with_proxy")
        self.assertEqual(res_cfg["seats"]["mcode"]["egress"], "none")

        # 3. Personal combined config (`rwp_script` + `dsh.egress = none` + `apply_preset`)
        self.state_home.mkdir(parents=True, exist_ok=True)
        (self.state_home / "reviewers.json").write_text(
            json.dumps({"rwp_script": str(self.rwp_script), "seats": {"dsh": {"egress": "none"}}}),
            encoding="utf-8",
        )
        summary = apply_preset.apply_preset("residential-egress", state_root=self.state_home, skill_root=SKILL_ROOT)
        self.assertEqual(summary["status"], "applied")
        self.assertTrue(summary["backup_created"])
        self.assertNotIn(str(self.rwp_script), json.dumps(summary))

        personal_cfg = load_reviewers_config(SKILL_ROOT, self.state_home)
        for proxied in ("codex", "claude", "agy"):
            self.assertEqual(personal_cfg["seats"][proxied]["egress"], "run_with_proxy")
        for direct in ("mcode", "dsh"):
            self.assertEqual(personal_cfg["seats"][direct]["egress"], "none")

        for cfg_variant in (pub_cfg, res_cfg, personal_cfg):
            for (acli, avendor), (want_prim, want_fb, want_budget) in expected_matrix.items():
                prim, fb, warns = select_round_seats(
                    cfg_variant,
                    explicit_seats=None,
                    no_fallback=False,
                    author_cli=acli,
                    author_vendor=avendor,
                )
                budget = compute_round_budget(cfg_variant, prim, fb)
                self.assertEqual((prim, fb, warns, budget), (want_prim, want_fb, [], want_budget), acli)

        # 4. Dispatch personal combined config + custom `cc-mt` (`agy,cc-mt --no-fallback`) using fake CLIs only
        (self.state_home / "reviewers.json").write_text(
            json.dumps(
                {
                    "default_egress": "run_with_proxy",
                    "rwp_script": str(self.rwp_script),
                    "seats": {
                        "dsh": {"egress": "none"},
                        "cc-mt": {
                            "kind": "claude",
                            "cli": "cc-mt",
                            "model": "claude-opus-5-5",
                            "egress": "none",
                            "format": "claude-json",
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        op_cc = self._run_hermetic(
            [
                "open",
                "--code",
                "--base",
                "main",
                "--head",
                "HEAD",
                "--id",
                "personal-cc-mt",
                "--author-cli",
                "codex",
                "--author-model",
                "gpt-6.3-astra",
                "--seats",
                "agy,cc-mt",
                "--no-fallback",
                "--wakeup",
                "wait",
            ],
            extra_env={"http_proxy": "http://127.0.0.1:7897"},
        )
        self.assertEqual(op_cc.returncode, 0, op_cc.stderr)
        bid_cc = json.loads(op_cc.stdout)["board_id"]
        disp_cc = self._run_hermetic(
            ["dispatch", bid_cc, "--poll-interval", "0.05", "--wakeup", "wait"],
            extra_env={"http_proxy": "http://127.0.0.1:7897"},
        )
        self.assertEqual(disp_cc.returncode, 0, disp_cc.stderr)
        rdata_cc = json.loads((Path(json.loads(op_cc.stdout)["board_dir"]) / "round-01/round.json").read_text())
        by_name = {s["display_name"]: s for s in rdata_cc["seats"]}
        self.assertEqual(by_name["agy"]["status"], "done")
        self.assertTrue(by_name["agy"]["egress_verified"])
        self.assertEqual(by_name["agy"]["independence"], "independent")
        self.assertEqual(by_name["cc-mt"]["status"], "done")
        self.assertIsNone(by_name["cc-mt"]["egress_verified"])
        self.assertEqual(by_name["cc-mt"]["independence"], "independent")

        hits = {h["cli"]: h for h in self._read_hits()}
        self.assertEqual(hits["agy"]["rwp"], "1")
        self.assertIsNone(hits["cc-mt"]["rwp"])
        self.assertEqual(hits["cc-mt"]["http_proxy"], "http://127.0.0.1:7897")

    def test_02_two_cli_candidate_example_and_public_direct_e2e(self) -> None:
        """§4 & §6: 2-CLI setup gives 1875s budget (2775s without fallback override); public mode runs E2E with zero user files."""
        # 1. Public direct mode with zero user files and zero wrapper script: full plan + attended + queue/wait E2E
        op = self._run_hermetic(
            [
                "open",
                PLAN,
                "--id",
                "pub-e2e",
                "--attended",
                "--no-browser",
                "--author-cli",
                "agy",
                "--author-model",
                "gemini-4-carbon-high",
                "--wakeup",
                "wait",
            ],
            extra_env={"ANTIGRAVITY_CONVERSATION_ID": "agy-sess-1"},
        )
        self.assertEqual(op.returncode, 0, op.stderr)
        op_data = json.loads(op.stdout)
        self.assertEqual(op_data["seats"], ["seat-01:codex", "seat-02:claude"])
        self.assertEqual(op_data["round_budget_sec"], 2775)
        disp = self._run_hermetic(
            ["dispatch", op_data["board_id"], "--poll-interval", "0.05", "--wakeup", "wait"],
            extra_env={"ANTIGRAVITY_CONVERSATION_ID": "agy-sess-1"},
        )
        self.assertEqual(disp.returncode, 0, disp.stderr)
        self.assertFalse(self.rwp_log.exists())
        col = self._run_hermetic(
            ["collect", op_data["board_id"]],
            extra_env={"ANTIGRAVITY_CONVERSATION_ID": "agy-sess-1"},
        )
        self.assertEqual(col.returncode, 0, col.stderr)
        self.assertFalse(json.loads(col.stdout)["awaiting_release"])
        self.assertEqual(self._run_hermetic(["check", op_data["board_id"]]).returncode, 0)
        self.assertEqual(self._run_hermetic(["close", op_data["board_id"]]).returncode, 0)

        # Single external CLI lacking independent vote in code mode or all failing still refuses pass
        op_peer = self._run_hermetic(
            [
                "open",
                "--code",
                "--base",
                "main",
                "--head",
                "HEAD",
                "--id",
                "pub-peer-only",
                "--author-cli",
                "claude",
                "--author-model",
                "claude-opus-5-5",
                "--seats",
                "claude",
                "--no-fallback",
                "--wakeup",
                "wait",
            ]
        )
        bid_peer = json.loads(op_peer.stdout)["board_id"]
        self._run_hermetic(["dispatch", bid_peer, "--poll-interval", "0.05", "--wakeup", "wait"])
        self._run_hermetic(["collect", bid_peer])
        chk_peer = self._run_hermetic(["check", bid_peer])
        self.assertNotEqual(chk_peer.returncode, 0)
        self.assertFalse(json.loads(chk_peer.stdout)["quorum_met"])

        # 2. Two-CLI config example (`candidate_seats: ["codex", "claude"]`)
        two_cli_no_fb = self.base / "two_cli_no_fb.json"
        two_cli_no_fb.write_text(
            json.dumps({"candidate_seats": ["codex", "claude"], "fallback_seats": []}),
            encoding="utf-8",
        )
        cfg_2 = load_reviewers_config(SKILL_ROOT, self.state_home, two_cli_no_fb)
        p_claude, fb_claude, _ = select_round_seats(
            cfg_2, explicit_seats=None, no_fallback=False, author_cli="claude", author_vendor="anthropic"
        )
        p_codex, fb_codex, _ = select_round_seats(
            cfg_2, explicit_seats=None, no_fallback=False, author_cli="codex", author_vendor="openai"
        )
        self.assertEqual((p_claude, fb_claude, compute_round_budget(cfg_2, p_claude, fb_claude)), (["codex"], [], 1875))
        self.assertEqual((p_codex, fb_codex, compute_round_budget(cfg_2, p_codex, fb_codex)), (["claude"], [], 1875))

        two_cli_with_default_fb = self.base / "two_cli_default_fb.json"
        two_cli_with_default_fb.write_text(json.dumps({"candidate_seats": ["codex", "claude"]}), encoding="utf-8")
        cfg_2_fb = load_reviewers_config(SKILL_ROOT, self.state_home, two_cli_with_default_fb)
        p_c2, fb_c2, _ = select_round_seats(
            cfg_2_fb, explicit_seats=None, no_fallback=False, author_cli="claude", author_vendor="anthropic"
        )
        self.assertEqual((p_c2, fb_c2, compute_round_budget(cfg_2_fb, p_c2, fb_c2)), (["codex"], ["dsh"], 2775))

    def test_03_table_driven_egress_resolution_ambiguity_and_validation(self) -> None:
        """§3.2 & §6: Table-driven checks for default none, stray XDG script, rwp_script ambiguity, dangling symlinks, and invalid types."""
        # Place a fake script at the default XDG path inside fake_home: without config/env, must still resolve to "none" and NEVER invoke it!
        default_xdg = self.fake_home / ".local/share/run-with-proxy/run-with-proxy.sh"
        poison_log = self.base / "poison_xdg.log"
        _write_fake_rwp(default_xdg, poison_log)

        benign_cases = [
            ("no_file", None),
            ("empty_obj", {}),
            ("timeout_only", {"default_seat_timeout_sec": 600}),
            ("two_cli", {"candidate_seats": ["codex", "claude"], "fallback_seats": []}),
            ("explicit_none_with_rwp", {"default_egress": "none", "rwp_script": str(default_xdg)}),
        ]
        for label, payload in benign_cases:
            with self.subTest(case=label):
                self.hit_log.unlink(missing_ok=True)
                st_dir = self.base / f"st_{label}"
                if payload is not None:
                    st_dir.mkdir(parents=True, exist_ok=True)
                    (st_dir / "reviewers.json").write_text(json.dumps(payload), encoding="utf-8")
                op = self._run_hermetic(
                    [
                        "open",
                        PLAN,
                        "--id",
                        f"tbl-{label}",
                        "--author-cli",
                        "claude",
                        "--author-model",
                        "claude-opus-5-5",
                        "--seats",
                        "codex",
                        "--no-fallback",
                        "--wakeup",
                        "wait",
                    ],
                    extra_env={"REVIEW_BOARD_HOME": str(st_dir)},
                )
                self.assertEqual(op.returncode, 0, op.stderr)
                if label == "explicit_none_with_rwp":
                    self.assertNotIn("apply_preset.py residential-egress", op.stderr)
                else:
                    self.assertIn("apply_preset.py residential-egress", op.stderr)
                    self.assertIn('"default_egress": "none"', op.stderr)
                op_info = json.loads(op.stdout)
                bid = op_info["board_id"]
                dp = self._run_hermetic(
                    ["dispatch", bid, "--poll-interval", "0.05", "--wakeup", "wait"],
                    extra_env={"REVIEW_BOARD_HOME": str(st_dir)},
                )
                self.assertEqual(dp.returncode, 0, dp.stderr)
                self.assertFalse(poison_log.exists())
                rdata = json.loads((Path(op_info["board_dir"]) / "round-01/round.json").read_text(encoding="utf-8"))
                self.assertEqual(rdata["seats"][0]["status"], "done")
                self.assertIsNone(rdata["seats"][0]["egress_verified"])
                self.assertEqual([h["cli"] for h in self._read_hits()], ["codex"])

        # Ambiguity cases: REVIEW_BOARD_RWP_SCRIPT (missing or existing), top-level rwp_script, selected seat rwp_script
        ambig_cases = [
            ("env_missing_script", {}, {"REVIEW_BOARD_RWP_SCRIPT": str(self.base / "nonexistent_rwp.sh")}, ["codex"]),
            ("env_existing_script", {}, {"REVIEW_BOARD_RWP_SCRIPT": str(default_xdg)}, ["codex"]),
            ("top_rwp_only", {"rwp_script": str(default_xdg)}, {}, ["codex"]),
            ("seat_rwp_selected", {"seats": {"codex": {"rwp_script": str(default_xdg)}}}, {}, ["codex"]),
        ]
        for label, payload, env_extra, seats_arg in ambig_cases:
            with self.subTest(ambig=label):
                cfg_f = self.base / f"ambig_{label}.json"
                cfg_f.write_text(json.dumps(payload), encoding="utf-8")
                res = self._run_hermetic(
                    [
                        "open",
                        PLAN,
                        "--id",
                        f"amb-{label}",
                        "--author-cli",
                        "claude",
                        "--author-model",
                        "claude-opus-5-5",
                        "--seats",
                        ",".join(seats_arg),
                        "--no-fallback",
                        "--reviewers-config",
                        str(cfg_f),
                    ],
                    extra_env=env_extra,
                )
                self.assertEqual(res.returncode, 2, res.stdout)
                self.assertIn("未显式声明出口策略", res.stderr)

        # Unselected seat having `rwp_script` without `egress` does NOT block other seats!
        seat_only_cfg = self.base / "seat_rwp_unselected.json"
        seat_only_cfg.write_text(json.dumps({"seats": {"codex": {"rwp_script": str(default_xdg)}}}), encoding="utf-8")
        ok_unsel = self._run_hermetic(
            [
                "open",
                PLAN,
                "--id",
                "unsel-ok",
                "--author-cli",
                "codex",
                "--author-model",
                "gpt-6.3-astra",
                "--seats",
                "claude",
                "--no-fallback",
                "--reviewers-config",
                str(seat_only_cfg),
            ]
        )
        self.assertEqual(ok_unsel.returncode, 0, ok_unsel.stderr)

        # Explicit dispatch `--reviewers-config` with ambiguous top-level `rwp_script` is ALSO rejected!
        bid_unsel = json.loads(ok_unsel.stdout)["board_id"]
        bad_top_cfg = self.base / "bad_top_disp.json"
        bad_top_cfg.write_text(json.dumps({"rwp_script": str(default_xdg)}), encoding="utf-8")
        bad_disp = self._run_hermetic(
            ["dispatch", bid_unsel, "--reviewers-config", str(bad_top_cfg), "--wakeup", "wait"]
        )
        self.assertEqual(bad_disp.returncode, 2)
        self.assertIn("未显式声明出口策略", bad_disp.stderr)

        # Explicit dispatch `--reviewers-config` cannot silently downgrade a round opened with `run_with_proxy`
        proxied_open_cfg = self.base / "proxied_open.json"
        proxied_open_cfg.write_text(
            json.dumps({"default_egress": "run_with_proxy", "rwp_script": str(self.rwp_script)}),
            encoding="utf-8",
        )
        op_proxied = self._run_hermetic(
            [
                "open",
                PLAN,
                "--id",
                "no-implicit-downgrade",
                "--author-cli",
                "claude",
                "--author-model",
                "claude-opus-5-5",
                "--seats",
                "codex",
                "--no-fallback",
                "--reviewers-config",
                str(proxied_open_cfg),
                "--wakeup",
                "wait",
            ]
        )
        self.assertEqual(op_proxied.returncode, 0, op_proxied.stderr)
        bid_proxied = json.loads(op_proxied.stdout)["board_id"]
        dispatch_config_snapshot_path(self.state_home, bid_proxied, 1).unlink()

        implicit_downgrade_cfg = self.base / "implicit_downgrade.json"
        implicit_downgrade_cfg.write_text(json.dumps({"default_seat_timeout_sec": 600}), encoding="utf-8")
        res_downgrade = self._run_hermetic(
            ["dispatch", bid_proxied, "--reviewers-config", str(implicit_downgrade_cfg), "--wakeup", "wait"]
        )
        self.assertEqual(res_downgrade.returncode, 2, res_downgrade.stdout)
        self.assertIn("拒绝静默降级为直连", res_downgrade.stderr)

        explicit_downgrade_cfg = self.base / "explicit_downgrade.json"
        explicit_downgrade_cfg.write_text(json.dumps({"default_egress": "none"}), encoding="utf-8")
        res_explicit_none = self._run_hermetic(
            ["dispatch", bid_proxied, "--reviewers-config", str(explicit_downgrade_cfg), "--poll-interval", "0.05", "--wakeup", "wait"]
        )
        self.assertEqual(res_explicit_none.returncode, 0, res_explicit_none.stderr)

        # Dangling symlink, directory, corrupted JSON, invalid types/nulls -> fail closed without leaking raw secret literals
        dangling_state = self.base / "dangling_state"
        dangling_state.mkdir(parents=True, exist_ok=True)
        (dangling_state / "reviewers.json").symlink_to(self.base / "missing_target.json")
        r_dangling = self._run_hermetic(
            ["open", PLAN, "--id", "dangling-fail", "--author-model", "claude-opus-5-5"],
            extra_env={"REVIEW_BOARD_HOME": str(dangling_state)},
        )
        self.assertEqual(r_dangling.returncode, 2)
        self.assertIn("悬空符号链接", r_dangling.stderr)

        valid_target = self.base / "real_reviewers.json"
        valid_target.write_text(json.dumps({"default_egress": "none"}), encoding="utf-8")
        valid_link_state = self.base / "valid_link_state"
        valid_link_state.mkdir(parents=True, exist_ok=True)
        (valid_link_state / "reviewers.json").symlink_to(valid_target)
        self.assertEqual(load_reviewers_config(SKILL_ROOT, valid_link_state)["default_egress"], "none")

        probe_marker = "raw-cfg-probe-" + "9911"
        bad_payloads = [
            {"default_egress": None, "note": probe_marker},
            {"default_egress": "", "note": probe_marker},
            {"default_egress": "direct", "note": probe_marker},
            {"seats": None, "note": probe_marker},
            {"seats": {"codex": None}, "note": probe_marker},
            {"seats": {"codex": {"egress": None, "env": {"K": probe_marker}}}},
            {"seats": {"codex": {"egress": "", "env": {"K": probe_marker}}}},
            {"rwp_script": "   ", "note": probe_marker},
        ]
        for idx, bad_obj in enumerate(bad_payloads):
            bad_f = self.base / f"bad_schema_{idx}.json"
            bad_f.write_text(json.dumps(bad_obj), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                load_reviewers_config(SKILL_ROOT, self.state_home, bad_f)
            self.assertNotIn(probe_marker, str(ctx.exception))

    def test_04_dynamic_home_resolution_frozen_snapshot_isolation_and_legacy_recovery(self) -> None:
        """§3.1, §3.2 & §6: Dynamic HOME before/after import, frozen round config survives local changes, legacy formats recover."""
        # 1. Dynamic HOME resolution AFTER import + monkeypatch compatibility on both cli_specs and runners
        alt_home = self.base / "alt_home_after_import"
        alt_xdg = alt_home / ".local/share/run-with-proxy/run-with-proxy.sh"
        _write_fake_rwp(alt_xdg, self.base / "alt_rwp.log")
        with mock.patch.dict(os.environ, {"HOME": str(alt_home)}, clear=False):
            os.environ.pop("REVIEW_BOARD_RWP_SCRIPT", None)
            self.assertEqual(cli_specs.resolve_rwp_script({}), alt_xdg.resolve())
            self.assertEqual(runners.resolve_rwp_script({}), alt_xdg.resolve())

        patched_xdg = self.base / "patched_xdg.sh"
        _write_fake_rwp(patched_xdg, self.base / "patched_rwp.log")
        with mock.patch.object(runners, "DEFAULT_XDG_RWP_PATH", patched_xdg):
            with mock.patch.dict(os.environ, {"HOME": str(self.base / "empty_home")}, clear=False):
                os.environ.pop("REVIEW_BOARD_RWP_SCRIPT", None)
                self.assertEqual(runners.resolve_rwp_script({}), patched_xdg.resolve())

        # Subprocess (BEFORE module import) with missing script in env -> blocked:egress on dispatch
        res_cfg_f = self.base / "req_rwp.json"
        res_cfg_f.write_text(json.dumps({"default_egress": "run_with_proxy"}), encoding="utf-8")
        op_miss = self._run_hermetic(
            [
                "open",
                PLAN,
                "--id",
                "miss-rwp",
                "--author-cli",
                "claude",
                "--author-model",
                "claude-opus-5-5",
                "--seats",
                "codex",
                "--no-fallback",
                "--reviewers-config",
                str(res_cfg_f),
                "--wakeup",
                "wait",
            ],
            extra_env={"REVIEW_BOARD_RWP_SCRIPT": str(self.base / "does_not_exist.sh")},
        )
        self.assertEqual(op_miss.returncode, 0, op_miss.stderr)
        bid_miss = json.loads(op_miss.stdout)["board_id"]
        dp_miss = self._run_hermetic(
            ["dispatch", bid_miss, "--poll-interval", "0.05", "--wakeup", "wait"],
            extra_env={"REVIEW_BOARD_RWP_SCRIPT": str(self.base / "does_not_exist.sh")},
        )
        self.assertEqual(dp_miss.returncode, 0)
        self.assertEqual(json.loads(dp_miss.stdout)["seats"][0]["status"], "blocked:egress")

        # 2. Local reviewers.json mutated AFTER `open`: current round keeps frozen "none", next round picks up "run_with_proxy"
        iso_state = self.base / "freeze_iso_state"
        op_r1 = self._run_hermetic(
            [
                "open",
                PLAN,
                "--id",
                "freeze-check",
                "--author-cli",
                "claude",
                "--author-model",
                "claude-opus-5-5",
                "--seats",
                "codex",
                "--no-fallback",
                "--wakeup",
                "wait",
            ],
            extra_env={"REVIEW_BOARD_HOME": str(iso_state)},
        )
        r1_info = json.loads(op_r1.stdout)
        # Mutate local reviewers.json to require a MISSING rwp_script before dispatching Round 1
        (iso_state / "reviewers.json").write_text(
            json.dumps({"default_egress": "run_with_proxy", "rwp_script": str(self.base / "missing_after_open.sh")}),
            encoding="utf-8",
        )
        dp_r1 = self._run_hermetic(
            ["dispatch", r1_info["board_id"], "--poll-interval", "0.05", "--wakeup", "wait"],
            extra_env={"REVIEW_BOARD_HOME": str(iso_state)},
        )
        self.assertEqual(dp_r1.returncode, 0, dp_r1.stderr)
        self.assertEqual(json.loads(dp_r1.stdout)["seats"][0]["status"], "done")
        self._run_hermetic(["collect", r1_info["board_id"]], extra_env={"REVIEW_BOARD_HOME": str(iso_state)})
        self._run_hermetic(["close", r1_info["board_id"]], extra_env={"REVIEW_BOARD_HOME": str(iso_state)})

        # Round 2 `open` reads the updated local config ("run_with_proxy" with missing script) -> blocked:egress!
        op_r2 = self._run_hermetic(
            [
                "open",
                PLAN,
                "--id",
                "freeze-check",
                "--author-cli",
                "claude",
                "--author-model",
                "claude-opus-5-5",
                "--seats",
                "codex",
                "--no-fallback",
                "--wakeup",
                "wait",
            ],
            extra_env={"REVIEW_BOARD_HOME": str(iso_state)},
        )
        dp_r2 = self._run_hermetic(
            ["dispatch", r1_info["board_id"], "--poll-interval", "0.05", "--wakeup", "wait"],
            extra_env={"REVIEW_BOARD_HOME": str(iso_state)},
        )
        self.assertEqual(json.loads(dp_r2.stdout)["seats"][0]["status"], "blocked:egress")

        # 3. Historical frozen snapshot (no `default_egress`, missing seat `egress`) & corrupted frozen snapshot (null egress)
        legacy_raw = {
            "candidate_seats": ["codex", "mcode", "mac_alt"],
            "seats": {
                "codex": {"kind": "codex", "cli": "codex", "model": "gpt-6.3-astra"},
                "mcode": {"kind": "mcode", "cli": "mcode", "model": "minimax/MiniMax-M4", "egress": "none"},
                "mac_alt": {
                    "kind": "mcode",
                    "cli": "mcode",
                    "model": "minimax/MiniMax-M4",
                    "allow_unsandboxed": True,
                },
            },
        }
        upgraded = normalize_frozen_dispatch_config(legacy_raw, "legacy-test")
        self.assertEqual(upgraded["default_egress"], "run_with_proxy")
        self.assertEqual(upgraded["seats"]["codex"]["egress"], "run_with_proxy")
        self.assertEqual(upgraded["seats"]["mcode"]["egress"], "none")
        self.assertEqual(upgraded["seats"]["mac_alt"]["egress"], "run_with_proxy")

        snap_p = dispatch_config_snapshot_path(iso_state, "deadbeef", 1)
        snap_p.parent.mkdir(parents=True, exist_ok=True)
        snap_p.write_text(
            json.dumps({"default_egress": "none", "seats": {"codex": {"kind": "codex", "egress": None}}}),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            read_dispatch_config_snapshot(iso_state, "deadbeef", 1)

        # Historical launch_spec missing `egress` adopts as `run_with_proxy` (including custom `kind="mcode"`),
        # while preserving explicit `"egress": "none"` on built-in `mcode`.
        legacy_stage = self.base / "legacy_stage"
        legacy_stage.mkdir()
        legacy_meta = {"seat_id": "seat-01", "seat_key": "codex", "model": "gpt-6.3-astra"}
        spec = load_persisted_launch_spec(legacy_stage, legacy_meta)
        self.assertEqual(spec["egress"], "run_with_proxy")

        custom_mcode_stage = self.base / "legacy_custom_mcode_stage"
        custom_mcode_stage.mkdir()
        (custom_mcode_stage / "seat-01.launch.json").write_text(
            json.dumps({"kind": "mcode", "format": "markdown", "model": "minimax/MiniMax-M4"}),
            encoding="utf-8",
        )
        custom_mcode_spec = load_persisted_launch_spec(
            custom_mcode_stage,
            {"seat_id": "seat-01", "seat_key": "mac_alt", "model": "minimax/MiniMax-M4"},
        )
        self.assertEqual(custom_mcode_spec["egress"], "run_with_proxy")

        builtin_mcode_stage = self.base / "legacy_builtin_mcode_stage"
        builtin_mcode_stage.mkdir()
        (builtin_mcode_stage / "seat-01.launch.json").write_text(
            json.dumps({"kind": "mcode", "egress": "none", "format": "markdown", "model": "minimax/MiniMax-M4"}),
            encoding="utf-8",
        )
        builtin_mcode_spec = load_persisted_launch_spec(
            builtin_mcode_stage,
            {"seat_id": "seat-01", "seat_key": "mcode", "model": "minimax/MiniMax-M4"},
        )
        self.assertEqual(builtin_mcode_spec["egress"], "none")

        # End-to-end recovery of a pre-upgrade frozen snapshot with custom `mac_alt` (`kind: "mcode"` omitting `egress`)
        legacy_mcode_cfg = self.base / "legacy_custom_mcode.json"
        legacy_mcode_cfg.write_text(
            json.dumps(
                {
                    "default_egress": "run_with_proxy",
                    "rwp_script": str(self.base / "missing_legacy_rwp.sh"),
                    "seats": {
                        "mac_alt": {
                            "kind": "mcode",
                            "cli": "mcode",
                            "model": "minimax/MiniMax-M4",
                            "format": "markdown",
                            "allow_unsandboxed": True,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        op_leg_mc = self._run_hermetic(
            [
                "open",
                PLAN,
                "--id",
                "legacy-custom-mcode",
                "--author-cli",
                "claude",
                "--author-model",
                "claude-opus-5-5",
                "--seats",
                "mac_alt",
                "--no-fallback",
                "--reviewers-config",
                str(legacy_mcode_cfg),
                "--wakeup",
                "wait",
            ]
        )
        self.assertEqual(op_leg_mc.returncode, 0, op_leg_mc.stderr)
        leg_mc_info = json.loads(op_leg_mc.stdout)
        leg_mc_bid = leg_mc_info["board_id"]
        # Rewrite frozen snapshot & round.json into pre-upgrade format (omitting `default_egress` and seat `egress`)
        leg_snap = dispatch_config_snapshot_path(self.state_home, leg_mc_bid, 1)
        leg_snap.write_text(
            json.dumps(
                {
                    "rwp_script": str(self.base / "missing_legacy_rwp.sh"),
                    "seats": {
                        "mac_alt": {
                            "kind": "mcode",
                            "cli": "mcode",
                            "model": "minimax/MiniMax-M4",
                            "format": "markdown",
                            "allow_unsandboxed": True,
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        leg_rfile = Path(leg_mc_info["board_dir"]) / "round-01/round.json"
        leg_rdata = json.loads(leg_rfile.read_text(encoding="utf-8"))
        leg_rdata["seats"][0].pop("egress", None)
        if isinstance(leg_rdata["seats"][0].get("launch_spec"), dict):
            leg_rdata["seats"][0]["launch_spec"].pop("egress", None)
        leg_rfile.write_text(json.dumps(leg_rdata), encoding="utf-8")

        dp_leg_mc = self._run_hermetic(["dispatch", leg_mc_bid, "--poll-interval", "0.05", "--wakeup", "wait"])
        self.assertEqual(dp_leg_mc.returncode, 0, dp_leg_mc.stderr)
        self.assertEqual(json.loads(dp_leg_mc.stdout)["seats"][0]["status"], "blocked:egress")

    def test_05_wrapper_preflight_reject_prevents_cli_launch_while_missing_banner_rejects_at_harvest(self) -> None:
        """Verify wrapper preflight non-zero exit never starts true CLI, whereas rc=0 without banner fails closed at harvest."""
        reject_rwp = self.base / "reject_rwp.sh"
        reject_rwp.write_text(
            "run_with_proxy() {\n"
            "  echo 'residential preflight rejected' >&2\n"
            "  return 1\n"
            "}\n",
            encoding="utf-8",
        )
        reject_cfg = self.base / "reject_cfg.json"
        reject_cfg.write_text(
            json.dumps({"default_egress": "run_with_proxy", "rwp_script": str(reject_rwp), "default_max_retries": 0}),
            encoding="utf-8",
        )
        self.hit_log.unlink(missing_ok=True)
        op_rej = self._run_hermetic(
            [
                "open",
                PLAN,
                "--id",
                "preflight-reject",
                "--author-cli",
                "claude",
                "--author-model",
                "claude-opus-5-5",
                "--seats",
                "codex",
                "--no-fallback",
                "--reviewers-config",
                str(reject_cfg),
                "--wakeup",
                "wait",
            ]
        )
        bid_rej = json.loads(op_rej.stdout)["board_id"]
        dp_rej = self._run_hermetic(["dispatch", bid_rej, "--poll-interval", "0.05", "--wakeup", "wait"])
        self.assertEqual(dp_rej.returncode, 0, dp_rej.stderr)
        self.assertEqual(json.loads(dp_rej.stdout)["seats"][0]["status"], "blocked:egress")
        self.assertEqual(self._read_hits(), [], "True CLI must never start when wrapper preflight rejects")

        bannerless_rwp = self.base / "bannerless_rwp.sh"
        bannerless_rwp.write_text(
            "run_with_proxy() {\n"
            "  exec \"$@\"\n"
            "}\n",
            encoding="utf-8",
        )
        bannerless_cfg = self.base / "bannerless_cfg.json"
        bannerless_cfg.write_text(
            json.dumps({"default_egress": "run_with_proxy", "rwp_script": str(bannerless_rwp), "default_max_retries": 0}),
            encoding="utf-8",
        )
        self.hit_log.unlink(missing_ok=True)
        op_ban = self._run_hermetic(
            [
                "open",
                PLAN,
                "--id",
                "bannerless-harvest",
                "--author-cli",
                "claude",
                "--author-model",
                "claude-opus-5-5",
                "--seats",
                "codex",
                "--no-fallback",
                "--reviewers-config",
                str(bannerless_cfg),
                "--wakeup",
                "wait",
            ]
        )
        bid_ban = json.loads(op_ban.stdout)["board_id"]
        dp_ban = self._run_hermetic(["dispatch", bid_ban, "--poll-interval", "0.05", "--wakeup", "wait"])
        self.assertEqual(dp_ban.returncode, 0, dp_ban.stderr)
        self.assertEqual([h["cli"] for h in self._read_hits()], ["codex"])
        self.assertEqual(json.loads(dp_ban.stdout)["seats"][0]["status"], "blocked:egress")


if __name__ == "__main__":
    unittest.main()
