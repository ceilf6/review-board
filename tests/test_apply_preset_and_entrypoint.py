"""Tests for `apply_preset.py`, directory-only `.gitignore` state roots, lock symlink hardening, and self-bootstrapping CLI entrypoint."""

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

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import apply_preset  # noqa: E402
from rb_lib import runners  # noqa: E402
from rb_lib.locks import get_state_root, resolve_state_root_path  # noqa: E402
from rb_lib.runners import dispatch_config_snapshot_path, read_dispatch_config_snapshot  # noqa: E402

try:
    from tests.test_board_core import init_temp_git_repo
    from tests.test_shared_config_and_presets import (
        HERMETIC_STRIP_ENV,
        PLAN,
        SKILL_ROOT,
        _build_fake_cli_suite,
        _write_exec,
    )
except ModuleNotFoundError:
    from test_board_core import init_temp_git_repo
    from test_shared_config_and_presets import (
        HERMETIC_STRIP_ENV,
        PLAN,
        SKILL_ROOT,
        _build_fake_cli_suite,
        _write_exec,
    )


class ApplyPresetAndEntrypointTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_preset_entry_")
        self.base = Path(self._tmp.name).resolve()
        self.fake_home = self.base / "home"
        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.state_home = self.fake_home / ".review-board"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)
        self.fake_bin = self.base / "fake_bin"
        self.hit_log = self.base / "cli_hits.jsonl"
        _build_fake_cli_suite(self.fake_bin, self.hit_log)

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
        env["HOME"] = str(self.fake_home)
        env["REVIEW_BOARD_HOME"] = str(self.state_home)
        env["PATH"] = f"{self.fake_bin}:/usr/bin:/bin"
        if extra:
            env.update(extra)
        return env

    def test_01_self_bootstrapping_commands_from_directory_with_spaces_and_decoy_path(self) -> None:
        """§4 & §6: Self-command resolution handles dir with spaces, same-origin symlink, decoy PATH binary, and off-PATH ~/.local/bin."""
        spaced_skill = self.base / "skill dir with spaces" / "review-board"
        spaced_skill.mkdir(parents=True, exist_ok=True)
        for item in ("SKILL.md", "assets", "presets", "scripts"):
            src = SKILL_ROOT / item
            dst = spaced_skill / item
            if src.is_dir():
                shutil.copytree(src, dst)
            else:
                shutil.copy2(src, dst)
        spaced_board = (spaced_skill / "scripts/board.py").resolve()

        decoy_dir = self.base / "decoy_bin"
        decoy_dir.mkdir()
        decoy_marker = self.base / "DECOY_CALLED"
        _write_exec(
            decoy_dir / "review-board",
            f"import pathlib, sys\npathlib.Path({str(decoy_marker)!r}).write_text('called', encoding='utf-8')\nsys.exit(99)\n",
        )
        local_bin = self.fake_home / ".local/bin"
        local_bin.mkdir(parents=True, exist_ok=True)
        _write_exec(
            local_bin / "review-board",
            f"import pathlib, sys\npathlib.Path({str(decoy_marker)!r}).write_text('off_path', encoding='utf-8')\nsys.exit(98)\n",
        )

        # Case A: PATH has decoy `review-board` -> must emit quoted `sys.executable ".../skill dir with spaces/.../board.py" ...`
        env_decoy = self._hermetic_env({"PATH": f"{decoy_dir}:{self.fake_bin}:/usr/bin:/bin", "CODEX_THREAD_ID": "cx-1"})
        op_sp = subprocess.run(
            [
                sys.executable,
                str(spaced_board),
                "open",
                PLAN,
                "--id",
                "space-test",
                "--author-cli",
                "codex",
                "--author-model",
                "gpt-6.3-astra",
                "--seats",
                "claude",
                "--no-fallback",
                "--wakeup",
                "wait",
            ],
            cwd=str(self.repo),
            env=env_decoy,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(op_sp.returncode, 0, op_sp.stderr)
        op_sp_json = json.loads(op_sp.stdout)
        resume_cmd = op_sp_json["resume_command"]
        self.assertIn("skill dir with spaces", resume_cmd)
        self.assertFalse(resume_cmd.startswith("review-board "))

        exec_res = subprocess.run(
            ["/bin/sh", "-c", resume_cmd],
            cwd=str(self.repo),
            env=env_decoy,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(exec_res.returncode, 0, exec_res.stderr)
        self.assertFalse(decoy_marker.exists(), "Decoy global review-board must NEVER be invoked!")

        # Case B: No `review-board` in PATH, even though `~/.local/bin/review-board` exists off-PATH -> still uses spaced_board!
        env_no_global = self._hermetic_env({"PATH": f"{self.fake_bin}:/usr/bin:/bin", "CODEX_THREAD_ID": "cx-2"})
        op_off = subprocess.run(
            [
                sys.executable,
                str(spaced_board),
                "open",
                PLAN,
                "--id",
                "off-path-test",
                "--author-cli",
                "codex",
                "--author-model",
                "gpt-6.3-astra",
                "--seats",
                "claude",
                "--no-fallback",
                "--wakeup",
                "wait",
            ],
            cwd=str(self.repo),
            env=env_no_global,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(op_off.returncode, 0, op_off.stderr)
        self.assertIn("skill dir with spaces", json.loads(op_off.stdout)["resume_command"])
        self.assertFalse(decoy_marker.exists())

        # Case C: PATH has a same-origin symlink pointing to `spaced_board` -> emits bare `review-board ...`!
        same_bin = self.base / "same_origin_bin"
        same_bin.mkdir()
        (same_bin / "review-board").symlink_to(spaced_board)
        env_same = self._hermetic_env({"PATH": f"{same_bin}:{self.fake_bin}:/usr/bin:/bin", "CODEX_THREAD_ID": "cx-3"})
        op_same = subprocess.run(
            [
                sys.executable,
                str(spaced_board),
                "open",
                PLAN,
                "--id",
                "same-origin-test",
                "--author-cli",
                "codex",
                "--author-model",
                "gpt-6.3-astra",
                "--seats",
                "claude",
                "--no-fallback",
                "--wakeup",
                "wait",
            ],
            cwd=str(self.repo),
            env=env_same,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(op_same.returncode, 0, op_same.stderr)
        self.assertTrue(json.loads(op_same.stdout)["resume_command"].startswith("review-board dispatch "))

    def test_02_apply_preset_idempotency_conflicts_symlink_lock_and_directory_gitignore(self) -> None:
        """§3.3: Preset tool handles idempotency, 0600 backup, conflicts, `.config.lock` symlink guard, and `.review-board/` directory rule."""
        preset_state = self.base / "preset_state"
        preset_state.mkdir(parents=True, exist_ok=True)
        private_rwp = "/private/custom/path/rwp-probe.sh"
        orig_bytes = json.dumps({"rwp_script": private_rwp, "seats": {"dsh": {"egress": "none"}}}, indent=2).encode("utf-8")
        (preset_state / "reviewers.json").write_bytes(orig_bytes)

        # First apply: creates 0600 backup, preserves rwp_script & dsh=none, never prints private path
        r1 = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts/apply_preset.py"), "residential-egress"],
            env=self._hermetic_env({"REVIEW_BOARD_HOME": str(preset_state)}),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertNotIn(private_rwp, r1.stdout + r1.stderr)
        s1 = json.loads(r1.stdout)
        self.assertEqual(s1["status"], "applied")
        self.assertTrue(s1["backup_created"])
        bak = Path(s1["backup_path"])
        self.assertTrue(bak.is_file())
        self.assertEqual(bak.read_bytes(), orig_bytes)
        self.assertEqual(stat.S_IMODE(bak.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((preset_state / "reviewers.json").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((preset_state / ".config.lock").stat().st_mode), 0o600)

        # Second apply: idempotent, does NOT overwrite backup even if user subsequently added a field
        written_once = json.loads((preset_state / "reviewers.json").read_text(encoding="utf-8"))
        written_once["default_seat_timeout_sec"] = 750
        (preset_state / "reviewers.json").write_text(json.dumps(written_once), encoding="utf-8")
        r2 = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts/apply_preset.py"), "residential-egress"],
            env=self._hermetic_env({"REVIEW_BOARD_HOME": str(preset_state)}),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["status"], "already_active")
        self.assertFalse(json.loads(r2.stdout)["backup_created"])
        self.assertEqual(bak.read_bytes(), orig_bytes)

        # Opposite explicit `default_egress: "none"` -> conflict error (rc=2), file untouched!
        conflict_state = self.base / "conflict_state"
        conflict_state.mkdir()
        (conflict_state / "reviewers.json").write_text(json.dumps({"default_egress": "none"}), encoding="utf-8")
        rc_conf = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts/apply_preset.py"), "residential-egress"],
            env=self._hermetic_env({"REVIEW_BOARD_HOME": str(conflict_state)}),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(rc_conf.returncode, 2)
        self.assertEqual(json.loads((conflict_state / "reviewers.json").read_text())["default_egress"], "none")

        # Symlink `reviewers.json` target, symlink `.config.lock` target, and unknown preset / traversal -> all rejected!
        sym_state = self.base / "sym_state"
        sym_state.mkdir()
        (sym_state / "reviewers.json").symlink_to(conflict_state / "reviewers.json")
        self.assertEqual(
            subprocess.run(
                [sys.executable, str(SKILL_ROOT / "scripts/apply_preset.py"), "residential-egress"],
                env=self._hermetic_env({"REVIEW_BOARD_HOME": str(sym_state)}),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            ).returncode,
            2,
        )

        # Pre-existing symlink `.config.lock` pointing outside state dir must be rejected WITHOUT altering target mode!
        outside_victim = self.base / "outside_victim.txt"
        outside_victim.write_text("do not chmod me\n", encoding="utf-8")
        os.chmod(outside_victim, 0o644)
        lock_sym_state = self.base / "lock_sym_state"
        lock_sym_state.mkdir()
        (lock_sym_state / ".config.lock").symlink_to(outside_victim)
        r_lock_sym = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts/apply_preset.py"), "residential-egress"],
            env=self._hermetic_env({"REVIEW_BOARD_HOME": str(lock_sym_state)}),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(r_lock_sym.returncode, 2)
        self.assertIn("锁文件", r_lock_sym.stderr)
        self.assertEqual(stat.S_IMODE(outside_victim.stat().st_mode), 0o644)
        self.assertFalse((lock_sym_state / "reviewers.json").exists())

        for bad_name in ("../residential-egress", "unknown-preset", ""):
            self.assertEqual(
                subprocess.run(
                    [sys.executable, str(SKILL_ROOT / "scripts/apply_preset.py"), bad_name],
                    env=self._hermetic_env(),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                ).returncode,
                2,
            )

        # Git-managed home directory with directory-only `.review-board/` rule:
        # (a) directory not yet created -> allowed; (b) directory already exists -> allowed; (c) unignored dir -> rejected!
        git_home = self.base / "git_managed_home"
        init_temp_git_repo(git_home)
        (git_home / ".gitignore").write_text(".review-board/\n", encoding="utf-8")

        ignored_dir_state = git_home / ".review-board"
        self.assertFalse(ignored_dir_state.exists())
        r_dir_new = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts/apply_preset.py"), "residential-egress"],
            env=self._hermetic_env({"HOME": str(git_home), "REVIEW_BOARD_HOME": str(ignored_dir_state)}),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(r_dir_new.returncode, 0, r_dir_new.stderr)
        self.assertEqual(json.loads(r_dir_new.stdout)["status"], "applied")
        self.assertTrue((ignored_dir_state / "reviewers.json").is_file())

        r_dir_existing = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts/apply_preset.py"), "residential-egress"],
            env=self._hermetic_env({"HOME": str(git_home), "REVIEW_BOARD_HOME": str(ignored_dir_state)}),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(r_dir_existing.returncode, 0, r_dir_existing.stderr)
        self.assertEqual(json.loads(r_dir_existing.stdout)["status"], "already_active")

        unignored_in_repo = git_home / "unignored_rb_state"
        r_git_guard = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts/apply_preset.py"), "residential-egress"],
            env=self._hermetic_env({"HOME": str(git_home), "REVIEW_BOARD_HOME": str(unignored_in_repo)}),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(r_git_guard.returncode, 2)
        self.assertFalse(unignored_in_repo.exists())

    @unittest.skipUnless((SKILL_ROOT / "install.sh").is_file(), "upstream root installer not bundled in team copy")
    def test_03_upstream_installer_with_and_without_preset(self) -> None:
        """§3.3 & §5: `./install.sh` without `--preset` leaves reviewers.json untouched; `--preset residential-egress` applies preset."""
        inst_home = self.base / "inst_home"
        inst_state = inst_home / ".review-board"
        inst_home.mkdir(parents=True, exist_ok=True)
        env = self._hermetic_env({"HOME": str(inst_home), "REVIEW_BOARD_HOME": str(inst_state)})

        r_plain = subprocess.run(
            ["/bin/bash", str(SKILL_ROOT / "install.sh")],
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(r_plain.returncode, 0, r_plain.stderr)
        self.assertTrue((inst_home / ".claude/skills/review-board").is_symlink())
        self.assertFalse((inst_state / "reviewers.json").exists())

        r_preset = subprocess.run(
            ["/bin/bash", str(SKILL_ROOT / "install.sh"), "--preset", "residential-egress"],
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(r_preset.returncode, 0, r_preset.stderr)
        self.assertEqual(
            json.loads((inst_state / "reviewers.json").read_text(encoding="utf-8"))["default_egress"],
            "run_with_proxy",
        )


    def test_04_round2_regressions_fallback_and_mcode_downgrade_path_consistency_hardlink_and_inprocess_rwp(self) -> None:
        """Cover Round 2 CR items: fallback/mcode implicit downgrade, symlink+.. state path parity, hardlinked lock, and in-process rwp spy."""
        rwp_log = self.base / "rwp_r2.log"
        rwp_script = self.base / "rwp_r2.sh"
        rwp_script.write_text(
            "run_with_proxy() {\n"
            f"  printf '%s\\n' \"$*\" >> {str(rwp_log)!r}\n"
            "  echo '✓ 住宅代理出口校验通过 (198.51.100.25 US Residential)'\n"
            "  export FAKE_RWP_ACTIVE=1\n"
            "  exec \"$@\"\n"
            "}\n",
            encoding="utf-8",
        )

        # 1. `r02-seat02-R1` / `r02-seat01-R1`: Primary explicitly `none`, unspawned fallback `dsh` inherits `run_with_proxy`.
        # Overriding with timeout-only file must reject implicit downgrade of fallback `dsh` and keep original frozen snapshot intact!
        fb_open_cfg = self.base / "fb_open_cfg.json"
        fb_open_cfg.write_text(
            json.dumps(
                {
                    "default_egress": "run_with_proxy",
                    "rwp_script": str(rwp_script),
                    "fallback_seats": ["dsh"],
                    "seats": {"codex": {"egress": "none"}},
                }
            ),
            encoding="utf-8",
        )
        op_fb = subprocess.run(
            [
                sys.executable,
                str(SKILL_ROOT / "scripts/board.py"),
                "open",
                PLAN,
                "--id",
                "fb-downgrade-guard",
                "--author-cli",
                "claude",
                "--author-model",
                "claude-opus-5-5",
                "--seats",
                "codex",
                "--reviewers-config",
                str(fb_open_cfg),
                "--wakeup",
                "wait",
            ],
            cwd=str(self.repo),
            env=self._hermetic_env(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(op_fb.returncode, 0, op_fb.stderr)
        bid_fb = json.loads(op_fb.stdout)["board_id"]
        timeout_only = self.base / "timeout_only.json"
        timeout_only.write_text(json.dumps({"default_seat_timeout_sec": 600}), encoding="utf-8")

        dp_fb_bad = subprocess.run(
            [
                sys.executable,
                str(SKILL_ROOT / "scripts/board.py"),
                "dispatch",
                bid_fb,
                "--reviewers-config",
                str(timeout_only),
                "--wakeup",
                "wait",
            ],
            cwd=str(self.repo),
            env=self._hermetic_env(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(dp_fb_bad.returncode, 2, dp_fb_bad.stdout)
        self.assertIn("dsh", dp_fb_bad.stderr)
        self.assertIn("拒绝静默降级为直连", dp_fb_bad.stderr)
        preserved_snap = read_dispatch_config_snapshot(self.state_home, bid_fb, 1)
        self.assertIsNotNone(preserved_snap)
        self.assertEqual(preserved_snap["seats"]["dsh"]["egress"], "run_with_proxy")  # type: ignore[index]

        # Even if the frozen snapshot file was deleted, `round.json`'s `fallback_egress` still blocks implicit downgrade!
        dispatch_config_snapshot_path(self.state_home, bid_fb, 1).unlink()
        dp_fb_deleted = subprocess.run(
            [
                sys.executable,
                str(SKILL_ROOT / "scripts/board.py"),
                "dispatch",
                bid_fb,
                "--reviewers-config",
                str(timeout_only),
                "--wakeup",
                "wait",
            ],
            cwd=str(self.repo),
            env=self._hermetic_env(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(dp_fb_deleted.returncode, 2)
        self.assertIn("dsh", dp_fb_deleted.stderr)

        # 2. `r02-seat02-R2`: Built-in `mcode` explicitly opened with `run_with_proxy` must NOT be silently downgraded by `timeout_only.json`!
        mcode_proxy_cfg = self.base / "mcode_proxy_open.json"
        mcode_proxy_cfg.write_text(
            json.dumps(
                {
                    "rwp_script": str(rwp_script),
                    "seats": {"mcode": {"egress": "run_with_proxy", "allow_unsandboxed": True}},
                }
            ),
            encoding="utf-8",
        )
        op_mc = subprocess.run(
            [
                sys.executable,
                str(SKILL_ROOT / "scripts/board.py"),
                "open",
                PLAN,
                "--id",
                "mcode-proxy-guard",
                "--author-cli",
                "claude",
                "--author-model",
                "claude-opus-5-5",
                "--seats",
                "mcode",
                "--no-fallback",
                "--reviewers-config",
                str(mcode_proxy_cfg),
                "--wakeup",
                "wait",
            ],
            cwd=str(self.repo),
            env=self._hermetic_env(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if op_mc.returncode == 0:
            bid_mc = json.loads(op_mc.stdout)["board_id"]
            dp_mc_bad = subprocess.run(
                [
                    sys.executable,
                    str(SKILL_ROOT / "scripts/board.py"),
                    "dispatch",
                    bid_mc,
                    "--reviewers-config",
                    str(timeout_only),
                    "--wakeup",
                    "wait",
                ],
                cwd=str(self.repo),
                env=self._hermetic_env(),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            self.assertEqual(dp_mc_bad.returncode, 2, dp_mc_bad.stdout)
            self.assertIn("mcode", dp_mc_bad.stderr)
            self.assertIn("拒绝静默降级为直连", dp_mc_bad.stderr)
        else:
            from rb_lib.egress_config import (
                load_explicit_override_reviewers_config,
                validate_dispatch_override_no_implicit_downgrade,
            )

            cfg_ov, _, explicit_none = load_explicit_override_reviewers_config(SKILL_ROOT, timeout_only)
            fake_rmeta = {"seats": [{"origin": "headless", "seat_key": "mcode", "egress": "run_with_proxy"}], "fallback_seats": []}
            with self.assertRaises(ValueError) as ctx:
                validate_dispatch_override_no_implicit_downgrade(cfg_ov, explicit_none, fake_rmeta)
            self.assertIn("mcode", str(ctx.exception))

        # 3. `r02-seat02-R3`: `REVIEW_BOARD_HOME` containing intermediate symlink + `..` resolves identically in `apply_preset` and `get_state_root`
        real_nested = self.base / "real_tree" / "nested"
        real_nested.mkdir(parents=True, exist_ok=True)
        sym_mid = self.base / "sym_mid"
        sym_mid.symlink_to(real_nested)
        tricky_env_home = f"{sym_mid}/../shared_rb_state"
        with mock.patch.dict(os.environ, {"REVIEW_BOARD_HOME": tricky_env_home}, clear=False):
            preset_res = apply_preset.apply_preset("residential-egress", skill_root=SKILL_ROOT)
            self.assertEqual(preset_res["status"], "applied")
            runtime_root = get_state_root()
            self.assertEqual(runtime_root, (self.base / "real_tree" / "shared_rb_state").resolve())
            self.assertTrue((runtime_root / "reviewers.json").is_file())
            self.assertFalse((self.base / "shared_rb_state").exists())

        leaf_sym = self.base / "real_tree" / "leaf_sym_state"
        leaf_sym.symlink_to(self.base / "preset_target_unused")
        with mock.patch.dict(os.environ, {"REVIEW_BOARD_HOME": f"{sym_mid}/../leaf_sym_state"}, clear=False):
            with self.assertRaises(ValueError):
                apply_preset.apply_preset("residential-egress", skill_root=SKILL_ROOT)
            with self.assertRaises(ValueError):
                resolve_state_root_path(reject_leaf_symlink=True)

        # 4. `r02-seat02-R4`: Hardlinked `.config.lock` (`st_nlink > 1`) is rejected WITHOUT altering external file permissions!
        hardlink_victim = self.base / "hardlink_victim.sh"
        hardlink_victim.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        os.chmod(hardlink_victim, 0o755)
        hl_state = self.base / "hardlink_lock_state"
        hl_state.mkdir()
        os.link(hardlink_victim, hl_state / ".config.lock")
        r_hl = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "scripts/apply_preset.py"), "residential-egress"],
            env=self._hermetic_env({"REVIEW_BOARD_HOME": str(hl_state)}),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(r_hl.returncode, 2)
        self.assertIn("硬链接", r_hl.stderr)
        self.assertEqual(stat.S_IMODE(hardlink_victim.stat().st_mode), 0o755)
        self.assertFalse((hl_state / "reviewers.json").exists())

        # 5. `r02-seat02-R5`: In-process `runners.spawn_seat` with `egress="none"` never calls `resolve_rwp_script`!
        inproc_round = self.base / "inproc_round"
        (inproc_round / "input").mkdir(parents=True, exist_ok=True)
        (inproc_round / "input/request.md").write_text("snapshot_id: snap-inproc-1\n", encoding="utf-8")
        seat_meta = {"seat_id": "seat-01", "seat_key": "cmd", "display_name": "cmd", "model": "gpt-6.3-astra", "egress": "none"}
        seat_cfg = {
            "kind": "command",
            "model": "gpt-6.3-astra",
            "egress": "none",
            "argv": [sys.executable, "-c", "import sys; sys.stdin.read(); print('## 结论: 通过\\n## 快照: snap-inproc-1')"],
        }
        with mock.patch("rb_lib.runners.resolve_rwp_script", side_effect=AssertionError("resolve_rwp_script called!")) as spy_rwp:
            running = runners.spawn_seat(
                seat_meta=seat_meta,
                seat_cfg=seat_cfg,
                skill_root=SKILL_ROOT,
                state_root=self.base / "inproc_state",
                board_id="11223344",
                round_num=1,
                round_dir=inproc_round,
                snapshot_wt=self.repo,
            )
            assert running.proc is not None
            running.proc.wait(timeout=5)
            spy_rwp.assert_not_called()

    def test_05_round3_regressions_sequential_overrides_legacy_missing_snapshot_whitespace_keys_and_o_excl(self) -> None:
        """Cover Round 3 CR items: sequential fallback override, missing legacy snapshot, padded seat keys, O_EXCL preserve, harvest egress."""
        from rb_lib.egress_config import (
            load_explicit_override_reviewers_config,
            validate_dispatch_override_no_implicit_downgrade,
            validate_raw_reviewers_dict,
        )
        from rb_lib.locks import atomic_write_bytes

        rwp_script = self.base / "rwp_r3.sh"
        rwp_script.write_text(
            "run_with_proxy() {\n"
            "  echo '✓ 住宅代理出口校验通过 (198.51.100.25 US Residential)'\n"
            "  exec \"$@\"\n"
            "}\n",
            encoding="utf-8",
        )
        timeout_only = self.base / "r3_timeout_only.json"
        timeout_only.write_text(json.dumps({"default_seat_timeout_sec": 600}), encoding="utf-8")
        cfg_timeout, _, explicit_none = load_explicit_override_reviewers_config(SKILL_ROOT, timeout_only)

        # 1. `r03-seat02-R1`: Open had fallback `dsh = none`, 1st override upgraded `dsh = run_with_proxy`, 2nd override timeout-only -> rejected!
        rmeta_seq = {
            "seats": [{"origin": "headless", "seat_key": "codex", "egress": "none"}],
            "fallback_seats": ["dsh"],
            "fallback_egress": {"dsh": "none"},
        }
        prior_upgraded_frozen = {
            "default_egress": "run_with_proxy",
            "seats": {
                "codex": {"kind": "codex", "egress": "none"},
                "dsh": {"kind": "dsh", "egress": "run_with_proxy"},
            },
        }
        with self.assertRaises(ValueError) as ctx_seq:
            validate_dispatch_override_no_implicit_downgrade(
                cfg_timeout,
                explicit_none,
                rmeta_seq,
                prior_frozen_cfg=prior_upgraded_frozen,
            )
        self.assertIn("dsh", str(ctx_seq.exception))

        # 2. `r03-seat02-R2`: Legacy round missing frozen snapshot (`prior_frozen_cfg=None`), no `fallback_egress`,
        # primary seat missing `egress`/`launch_spec.egress`, and `mcode` fallback -> both rejected without explicit policy!
        rmeta_legacy_missing = {
            "seats": [{"origin": "headless", "seat_key": "codex", "launch_spec": {"kind": "codex"}}],
            "fallback_seats": ["mcode"],
        }
        with self.assertRaises(ValueError) as ctx_leg:
            validate_dispatch_override_no_implicit_downgrade(
                cfg_timeout,
                explicit_none,
                rmeta_legacy_missing,
                prior_frozen_cfg=None,
            )
        self.assertIn("codex", str(ctx_leg.exception))
        self.assertIn("mcode", str(ctx_leg.exception))

        # 3. `r03-seat02-R3`: Reject seat keys with leading/trailing whitespace at config validation entry!
        for padded_key in ("custom ", " custom", "\tcustom"):
            with self.assertRaises(ValueError):
                validate_raw_reviewers_dict({"seats": {padded_key: {"kind": "codex"}}}, "padded-test")

        # 4. `r03-seat02-R4`: `atomic_write_bytes` does NOT unlink an existing colliding file when `O_EXCL` open fails!
        target_f = self.base / "atomic_target.txt"
        colliding_part = self.base / f"atomic_target.txt.{os.getpid()}.deadbe.part"
        colliding_part.write_text("other-writer-data", encoding="utf-8")
        with mock.patch("rb_lib.locks.secrets.token_hex", return_value="deadbe"):
            with self.assertRaises(FileExistsError):
                atomic_write_bytes(target_f, b"my-data", mode=0o600)
        self.assertTrue(colliding_part.is_file())
        self.assertEqual(colliding_part.read_text(encoding="utf-8"), "other-writer-data")

        # 5. `r03-seat01-R1`: Harvest (`finalize_finished_seat`) honors persisted `launch_spec.egress = run_with_proxy`
        # even if `running.seat_cfg` omitted `egress`, blocking bannerless output!
        harv_stage = self.base / "harv_stage"
        harv_stage.mkdir()
        (harv_stage / "seat-01.launch.json").write_text(
            json.dumps({"kind": "command", "egress": "run_with_proxy", "format": "markdown", "model": "gpt-6.3-astra"}),
            encoding="utf-8",
        )
        (harv_stage / "seat-01.md.part").write_text("## 结论: 通过\n## 快照: snap-h1\n", encoding="utf-8")
        (harv_stage / "seat-01.exit.rc").write_text("0\n", encoding="utf-8")
        harv_seat: dict[str, object] = {"seat_id": "seat-01", "seat_key": "cmd", "model": "gpt-6.3-astra"}
        harv_handle = runners.build_running_seat_handle(
            seat_meta=harv_seat,
            seat_cfg={"kind": "command", "format": "markdown"},
            state_root=self.base / "harv_state",
            board_id="aabbccdd",
            round_num=1,
            stage_dir=harv_stage,
            proc=None,
            pid=0,
        )
        runners._finalize_finished_seat_with_literals(
            seat=harv_seat,
            running=harv_handle,
            rc=0,
            elapsed=0.1,
            expected_snapshot_id="snap-h1",
            reason=None,
            literals=[],
            round_num=1,
        )
        self.assertEqual(harv_seat["status"], "blocked:egress")

        # 6. `r03-seat02-R5`: Explicit `--reviewers-config` ambiguity error names the explicit config file directly
        explicit_ambig = self.base / "explicit_ambig.json"
        explicit_ambig.write_text(json.dumps({"rwp_script": str(rwp_script)}), encoding="utf-8")
        r_exp = subprocess.run(
            [
                sys.executable,
                str(SKILL_ROOT / "scripts/board.py"),
                "open",
                PLAN,
                "--id",
                "exp-hint",
                "--author-cli",
                "claude",
                "--author-model",
                "claude-opus-5-5",
                "--seats",
                "codex",
                "--no-fallback",
                "--reviewers-config",
                str(explicit_ambig),
            ],
            cwd=str(self.repo),
            env=self._hermetic_env(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        self.assertEqual(r_exp.returncode, 2)
        self.assertIn(str(explicit_ambig.resolve()), r_exp.stderr)

    def test_06_round4_regressions_rostered_fallback_git_dir_env_rwp_env_isolation_and_installer_dash(self) -> None:
        """Cover Round 4 CR items: already-rostered skipped fallback, inherited GIT_DIR=.git, run_board RWP env strip, installer --preset=-h."""
        from rb_lib.egress_config import (
            load_explicit_override_reviewers_config,
            validate_dispatch_override_no_implicit_downgrade,
        )
        from rb_lib.snapshots import state_root_tracked_worktree
        from tests.test_board_core import run_board

        timeout_only = self.base / "r4_timeout_only.json"
        timeout_only.write_text(json.dumps({"default_seat_timeout_sec": 600}), encoding="utf-8")
        cfg_timeout, _, explicit_none = load_explicit_override_reviewers_config(SKILL_ROOT, timeout_only)

        # 1. `r04-seat02-R1`: Fallback `dsh` already entered `round_meta["seats"]` (e.g. `skipped` as `"none"`),
        # subsequent override updated `fallback_egress.dsh` to `"run_with_proxy"`, frozen snapshot missing -> rejected!
        rmeta_rostered_fb = {
            "seats": [
                {"origin": "headless", "seat_key": "codex", "status": "failed", "egress": "none"},
                {"origin": "headless", "seat_key": "dsh", "status": "skipped", "egress": "none"},
            ],
            "fallback_seats": ["dsh"],
            "fallback_egress": {"dsh": "run_with_proxy"},
        }
        with self.assertRaises(ValueError) as ctx_rfb:
            validate_dispatch_override_no_implicit_downgrade(
                cfg_timeout,
                explicit_none,
                rmeta_rostered_fb,
                prior_frozen_cfg=None,
            )
        self.assertIn("dsh", str(ctx_rfb.exception))

        # 2. `r04-seat02-R2`: Inherited `GIT_DIR=.git` must NOT fool `apply_preset` or `state_root_tracked_worktree`
        # into treating an unignored subdirectory inside a Git worktree as outside the repository!
        unignored_sub = self.repo / "subdir" / "unignored_rb_home"
        (self.repo / "subdir").mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {"GIT_DIR": ".git", "GIT_WORK_TREE": "."}, clear=False):
            with self.assertRaises(ValueError):
                apply_preset._verify_not_git_trackable(unignored_sub)
            unignored_sub.mkdir(parents=True, exist_ok=True)
            self.assertIsNotNone(state_root_tracked_worktree(unignored_sub))
            shutil.rmtree(unignored_sub)

        # 3. `r04-seat02-R3`: `run_board` strips inherited `REVIEW_BOARD_RWP_SCRIPT` unless `extra_env` sets it!
        with mock.patch.dict(os.environ, {"REVIEW_BOARD_RWP_SCRIPT": str(self.base / "host_shell_rwp.sh")}, clear=False):
            r_iso = run_board(
                ["open", PLAN, "--id", "host-rwp-iso", "--author-cli", "claude", "--author-model", "claude-opus-5-5"],
                state_home=self.base / "iso_rb_home",
                cwd=self.repo,
            )
            self.assertEqual(r_iso.returncode, 0, r_iso.stderr)

        # 4. `r04-seat02-R4`: `./install.sh --preset --help` and `--preset=-h` fail with non-zero and leave symlinks untouched!
        if (SKILL_ROOT / "install.sh").is_file():
            bad_inst_home = self.base / "bad_inst_home"
            bad_inst_home.mkdir()
            for flag_pair in (["--preset", "--help"], ["--preset=-h"]):
                r_bad_inst = subprocess.run(
                    ["/bin/bash", str(SKILL_ROOT / "install.sh"), *flag_pair],
                    env=self._hermetic_env({"HOME": str(bad_inst_home), "REVIEW_BOARD_HOME": str(bad_inst_home / ".review-board")}),
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                )
                self.assertEqual(r_bad_inst.returncode, 2)
                self.assertFalse((bad_inst_home / ".claude/skills/review-board").exists())


if __name__ == "__main__":
    unittest.main()
