"""TDD regression suite for cross-round full-diff base locking, pinned_seats guard, prompt anchoring, and 400KB inline limit."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT))

from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script  # noqa: E402


class FullDiffReviewHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_fulldiff_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

        self.passer = write_fake_reviewer_script(
            self.base / "pass_reviewer.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\n"
            "print(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        self.cfg = self.base / "reviewers.json"
        self.cfg.write_text(
            json.dumps(
                {
                    "candidate_seats": ["codex", "claude", "agy"],
                    "default_seat_count": 2,
                    "fallback_seats": ["dsh"],
                    "seats": {
                        "codex": {
                            "kind": "command",
                            "model": "gpt-6.3-astra",
                            "egress": "none",
                            "argv": [sys.executable, str(self.passer)],
                        },
                        "claude": {
                            "kind": "command",
                            "model": "claude-opus-5-5",
                            "egress": "none",
                            "argv": [sys.executable, str(self.passer)],
                        },
                        "agy": {
                            "kind": "command",
                            "model": "gemini-4-carbon-high",
                            "egress": "none",
                            "argv": [sys.executable, str(self.passer)],
                        },
                        "agy-opus": {
                            "kind": "command",
                            "model": "claude-opus-5-5-high",
                            "egress": "none",
                            "argv": [sys.executable, str(self.passer)],
                        },
                        "dsh": {
                            "kind": "command",
                            "model": "deepseek-flash",
                            "egress": "none",
                            "argv": [sys.executable, str(self.passer)],
                        },
                    },
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _git(self, *args: str) -> str:
        res = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        return res.stdout.strip()

    def _dispatch_and_close(self, board_id: str) -> dict:
        dp = run_board(
            ["dispatch", board_id, "--poll-interval", "0.05", "--wakeup", "wait"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(dp.returncode, 0, dp.stderr)
        cl = run_board(["close", board_id], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(cl.returncode, 0, cl.stderr)
        return json.loads(cl.stdout)

    def test_01_plan_targets_isolated_and_pinned_seats_inherited_expanded_and_drop_blocked(self) -> None:
        """Task 1.1: `plan` targets remain list[str]; `pinned_seats` inherits on omitted --seats, allows temporary expansion, blocks drops without --allow-seat-drop."""
        plan_a = self.repo / "docs/sessions/plans/input-validation.md"
        plan_b = self.repo / "docs/sessions/plans/other.md"
        plan_b.write_text("# Other Plan\n", encoding="utf-8")

        r1 = run_board(
            [
                "open",
                str(plan_a),
                "--id",
                "plan-pin",
                "--seats",
                "claude,codex,claude",
                "--require-clean",
                "4",
                "--author-cli",
                "agy",
                "--author-model",
                "gemini-4-carbon-high",
                "--reviewers-config",
                str(self.cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        o1 = json.loads(r1.stdout)
        self.assertEqual(o1["pinned_seats"], ["claude", "codex"])
        self.assertEqual(o1["seats"], ["seat-01:claude", "seat-02:codex"])
        bdir = Path(o1["board_dir"])
        bmeta1 = json.loads((bdir / "board.json").read_text(encoding="utf-8"))
        self.assertIsInstance(bmeta1["targets"], list)
        self.assertEqual(bmeta1["pinned_seats"], ["claude", "codex"])
        self._dispatch_and_close(o1["board_id"])

        # Mismatched plan target with explicit --id still rejected
        r_mismatch = run_board(
            ["open", str(plan_b), "--id", "plan-pin", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_mismatch.returncode, 2)

        # Attempting to drop `claude,codex` (e.g. due to quota) MUST fail closed with exit 2 and create no round-02!
        r_drop = run_board(
            [
                "open",
                str(plan_a),
                "--id",
                "plan-pin",
                "--seats",
                "agy-opus",
                "--reviewers-config",
                str(self.cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_drop.returncode, 2)
        self.assertIn("claude", r_drop.stderr)
        self.assertIn("--allow-seat-drop", r_drop.stderr)
        self.assertFalse((bdir / "round-02").exists())

        # Round 2: temporary additive expansion (`--seats claude,codex,agy-opus`) runs all 3 seats without welding `agy-opus` permanently!
        r2 = run_board(
            [
                "open",
                str(plan_a),
                "--id",
                "plan-pin",
                "--seats",
                "claude,codex,agy-opus",
                "--reviewers-config",
                str(self.cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        o2 = json.loads(r2.stdout)
        self.assertEqual(o2["round"], 2)
        self.assertEqual(o2["seats"], ["seat-01:claude", "seat-02:codex", "seat-03:agy-opus"])
        self.assertEqual(o2["pinned_seats"], ["claude", "codex"])
        self._dispatch_and_close(o1["board_id"])

        # Round 3: omitting `--seats` automatically inherits original `["claude", "codex"]`!
        r3 = run_board(
            ["open", str(plan_a), "--id", "plan-pin", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        o3 = json.loads(r3.stdout)
        self.assertEqual(o3["round"], 3)
        self.assertEqual(o3["seats"], ["seat-01:claude", "seat-02:codex"])
        self._dispatch_and_close(o1["board_id"])

        # Round 4: explicit `--allow-seat-drop --seats dsh` updates pinned_seats when human requests change
        r4 = run_board(
            [
                "open",
                str(plan_a),
                "--id",
                "plan-pin",
                "--seats",
                "dsh",
                "--allow-seat-drop",
                "--reviewers-config",
                str(self.cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r4.returncode, 0, r4.stderr)
        o4 = json.loads(r4.stdout)
        self.assertEqual(o4["round"], 4)
        self.assertEqual(o4["pinned_seats"], ["dsh"])
        self.assertEqual(o4["seats"], ["seat-01:dsh"])

    def test_02_omitted_base_default_and_custom_base_cross_round_full_diff_inheritance(self) -> None:
        """Task 1.2: Round 1 omitted --base uses origin/main; custom --base is inherited on Round 2 omitted --base with matching base_ref in 3 places."""
        # Create fake remote tracking ref `refs/remotes/origin/main`
        base_init = self._git("rev-parse", "HEAD")
        self._git("update-ref", "refs/remotes/origin/main", base_init)
        self._git("branch", "custom-base", base_init)
        self._git("checkout", "-b", "feat/calc")

        (self.repo / "src/app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 1\n", encoding="utf-8")
        self._git("commit", "-am", "round1 change")

        # 1) Round 1 omitting `--base` defaults to `origin/main`
        r_def = run_board(
            [
                "open",
                "--code",
                "--id",
                "def-origin",
                "--author-cli",
                "agy",
                "--author-model",
                "gemini-4-carbon-high",
                "--reviewers-config",
                str(self.cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_def.returncode, 0, r_def.stderr)
        o_def = json.loads(r_def.stdout)
        self.assertEqual(o_def["base_ref"], "origin/main")
        self.assertEqual(o_def["base_sha"], base_init)

        # 2) Round 1 with `--base custom-base`, then Round 2 omitting `--base` inherits `custom-base` and produces FULL diff!
        r1 = run_board(
            [
                "open",
                "--code",
                "--base",
                "custom-base",
                "--id",
                "custom-inh",
                "--author-cli",
                "agy",
                "--author-model",
                "gemini-4-carbon-high",
                "--reviewers-config",
                str(self.cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        o1 = json.loads(r1.stdout)
        self._dispatch_and_close(o1["board_id"])

        # Move origin/main somewhere unrelated (or delete it!) so any fallback to origin/main would fail/drift
        self._git("update-ref", "-d", "refs/remotes/origin/main")
        (self.repo / "src/extra.py").write_text("VALUE = 42\n", encoding="utf-8")
        self._git("add", "src/extra.py")
        self._git("commit", "-m", "round2 extra file")

        r2 = run_board(
            [
                "open",
                "--code",
                "--id",
                "custom-inh",
                "--author-cli",
                "agy",
                "--author-model",
                "gemini-4-carbon-high",
                "--reviewers-config",
                str(self.cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        o2 = json.loads(r2.stdout)
        bdir = Path(o2["board_dir"])
        bjson = json.loads((bdir / "board.json").read_text(encoding="utf-8"))
        rjson = json.loads((bdir / "round-02/round.json").read_text(encoding="utf-8"))
        self.assertEqual(bjson["targets"]["base"], "custom-base")
        self.assertEqual(rjson["base_ref"], "custom-base")
        self.assertEqual(o2["base_ref"], "custom-base")
        diff_txt = (bdir / "round-02/input/target.diff").read_text(encoding="utf-8")
        # Both Round 1 (`app.py`) and Round 2 (`extra.py`) changes must be present in the full diff!
        self.assertIn("a + b + 1", diff_txt)
        self.assertIn("VALUE = 42", diff_txt)

    def test_03_commits_and_worktree_fetch_rebase_sibling_orphan_and_privacy_freeze(self) -> None:
        """Task 1.3: Symmetric fetch pass, rebase block/reset, privacy freeze, worktree sibling-from-F and sibling-from-T1 rejection, and orphan worktree."""
        fork_f = self._git("rev-parse", "HEAD")

        # Advance `main` ahead of fork_f to `t1` BEFORE opening feature branch!
        (self.repo / "src/upstream1.py").write_text("UP1 = 1\n", encoding="utf-8")
        self._git("add", "src/upstream1.py")
        self._git("commit", "-m", "main advances to T1")
        t1_sha = self._git("rev-parse", "HEAD")

        # Feature branch cut from older fork point `F`
        self._git("checkout", "-b", "feat/commits-flow", fork_f)
        (self.repo / "src/feat1.py").write_text("F1 = 10\n", encoding="utf-8")
        self._git("add", "src/feat1.py")
        self._git("commit", "-m", "feat commit 1")

        # --- Part A: `commits` mode ---
        r_c1 = run_board(
            [
                "open",
                "--code",
                "--base",
                "main",
                "--id",
                "c-flow",
                "--require-clean",
                "3",
                "--seats",
                "codex,claude",
                "--author-cli",
                "agy",
                "--author-model",
                "gemini-4-carbon-high",
                "--reviewers-config",
                str(self.cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_c1.returncode, 0, r_c1.stderr)
        oc1 = json.loads(r_c1.stdout)
        self.assertEqual(oc1["effective_base_sha"], fork_f)
        self._dispatch_and_close(oc1["board_id"])

        # `main` advances again to `T2` (simulating `git fetch` moving main without rebasing feat branch)
        self._git("checkout", "main")
        (self.repo / "src/upstream2.py").write_text("UP2 = 2\n", encoding="utf-8")
        self._git("add", "src/upstream2.py")
        self._git("commit", "-m", "main advances to T2")
        t2_sha = self._git("rev-parse", "HEAD")
        self._git("checkout", "feat/commits-flow")

        # Round 2 in `commits` mode repeating `--base main` (not rebased -> merge-base still `fork_f`) -> passes & keeps clean_streak=1!
        r_c2 = run_board(
            [
                "open",
                "--code",
                "--base",
                "main",
                "--id",
                "c-flow",
                "--author-cli",
                "agy",
                "--author-model",
                "gemini-4-carbon-high",
                "--reviewers-config",
                str(self.cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_c2.returncode, 0, r_c2.stderr)
        oc2 = json.loads(r_c2.stdout)
        bdir_c = Path(oc2["board_dir"])
        rj_c2 = json.loads((bdir_c / "round-02/round.json").read_text(encoding="utf-8"))
        self.assertEqual(rj_c2["prior_clean_streak"], 1)
        self._dispatch_and_close(oc1["board_id"])  # clean_streak becomes 2!

        # Now rebase `feat/commits-flow` onto `main` (`T2`), changing merge-base from `fork_f` to `t2_sha`!
        self._git("rebase", "main")
        # Both omitting `--base` AND passing `--base main` without `--allow-base-change` MUST fail closed!
        r_c3_omit = run_board(["open", "--code", "--id", "c-flow", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_c3_omit.returncode, 2)
        self.assertIn("--allow-base-change", r_c3_omit.stderr)
        r_c3_noflag = run_board(["open", "--code", "--base", "main", "--id", "c-flow", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_c3_noflag.returncode, 2)

        # Test Round 3 privacy abort with `--allow-base-change` + `--allow-seat-drop`:
        # `current_round` MUST advance to 3 and status must see round 3, while locked `targets`, `clean_streak` (2), and `pinned_seats` stay FROZEN!
        leaky = "DEPLOY_" + "HOST=" + "198.18" + ".0.77\n"
        (self.repo / "src/feat1.py").write_text("F1 = 10\n" + leaky, encoding="utf-8")
        self._git("commit", "-am", "accidental leak")
        r_priv = run_board(
            [
                "open",
                "--code",
                "--base",
                "main",
                "--allow-base-change",
                "--seats",
                "codex",
                "--allow-seat-drop",
                "--id",
                "c-flow",
                "--reviewers-config",
                str(self.cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_priv.returncode, 2)
        bmeta_after_priv = json.loads((bdir_c / "board.json").read_text(encoding="utf-8"))
        self.assertEqual(bmeta_after_priv["current_round"], 3)
        self.assertEqual(bmeta_after_priv["clean_streak"], 2)
        self.assertEqual(bmeta_after_priv["targets"]["effective_base_sha"], fork_f)
        self.assertEqual(bmeta_after_priv["pinned_seats"], ["codex", "claude"])
        st_priv = json.loads(run_board(["status", oc1["board_id"]], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual(st_priv["current_round_detail"]["round"], 3)
        self.assertEqual(st_priv["current_round_detail"]["status"], "aborted:privacy")

        # Fix privacy leak and re-open Round 3 with `--base main --allow-base-change`: reuses round 3 and resets clean_streak to 0!
        (self.repo / "src/feat1.py").write_text("F1 = 11\n", encoding="utf-8")
        self._git("commit", "-am", "remove leak")
        r_c3_ok = run_board(
            [
                "open",
                "--code",
                "--base",
                "main",
                "--allow-base-change",
                "--id",
                "c-flow",
                "--reviewers-config",
                str(self.cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_c3_ok.returncode, 0, r_c3_ok.stderr)
        oc3 = json.loads(r_c3_ok.stdout)
        self.assertEqual(oc3["round"], 3)
        self.assertEqual(oc3["effective_base_sha"], t2_sha)
        rj_c3 = json.loads((bdir_c / "round-03/round.json").read_text(encoding="utf-8"))
        self.assertEqual(rj_c3["prior_clean_streak"], 0)
        self.assertEqual(rj_c3["base_changed_from"]["effective_base_sha"], fork_f)
        cl_c3 = self._dispatch_and_close(oc1["board_id"])
        self.assertFalse(cl_c3["converged"])  # 1/3 clean streak after rebase reset!

        # --- Part B: `worktree` mode from older fork point `F` (`_anc(T1) == F != T1`) + sibling branches from F and T1 ---
        # Create sibling branches `release_f` (from F) and `release_t1` (from T1), and reset `main` back to `T1` first
        self._git("branch", "-f", "main", t1_sha)
        self._git("checkout", "-b", "release_f", fork_f)
        (self.repo / "src/rel_f.py").write_text("RF = 1\n", encoding="utf-8")
        self._git("add", "src/rel_f.py")
        self._git("commit", "-m", "release from F")

        self._git("checkout", "-b", "release_t1", t1_sha)
        (self.repo / "src/rel_t1.py").write_text("RT1 = 1\n", encoding="utf-8")
        self._git("add", "src/rel_t1.py")
        self._git("commit", "-m", "release from T1")

        self._git("checkout", "-b", "feat/wt-flow", fork_f)
        (self.repo / "src/wt_local.py").write_text("WT = 1\n", encoding="utf-8")

        # Round 1: `--snapshot worktree --base main` (where `main == T1`, while branch `HEAD == F`, so `_anc(T1) == F != T1`!)
        r_w1 = run_board(
            [
                "open",
                "--code",
                "--snapshot",
                "worktree",
                "--base",
                "main",
                "--id",
                "w-flow",
                "--author-cli",
                "agy",
                "--author-model",
                "gemini-4-carbon-high",
                "--reviewers-config",
                str(self.cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_w1.returncode, 0, r_w1.stderr)
        ow1 = json.loads(r_w1.stdout)
        self._dispatch_and_close(ow1["board_id"])

        # Sibling branches `release_f` and `release_t1` MUST BOTH fail closed on Round 2 without `--allow-base-change`!
        for sib in ("release_f", "release_t1"):
            r_sib = run_board(
                ["open", "--code", "--snapshot", "worktree", "--base", sib, "--id", "w-flow", "--reviewers-config", str(self.cfg)],
                state_home=self.state_home,
                cwd=self.repo,
            )
            self.assertEqual(r_sib.returncode, 2, f"sibling {sib} must not be silently anchored to T1")

        # Now `main` advances from `T1` to `T2` (`t2_sha`) while `feat/wt-flow` is NOT rebased:
        self._git("branch", "-f", "main", t2_sha)
        # Round 2 omitting `--base` passes & anchors to `T1` (no `UP2` reverse diff!)
        r_w2 = run_board(
            ["open", "--code", "--snapshot", "worktree", "--id", "w-flow", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_w2.returncode, 0, r_w2.stderr)
        ow2 = json.loads(r_w2.stdout)
        self.assertEqual(ow2["base_ref"], "main")
        self.assertEqual(ow2["effective_base_sha"], t1_sha)
        w2_diff = (Path(ow2["board_dir"]) / "round-02/input/target.diff").read_text(encoding="utf-8")
        self.assertNotIn("UP2", w2_diff)
        self._dispatch_and_close(ow1["board_id"])

        # Round 3 explicitly passing `--base <t2_sha>` (where `main` currently points to `t2_sha`) ALSO anchors to `T1` without `UP2`!
        r_w3 = run_board(
            ["open", "--code", "--snapshot", "worktree", "--base", t2_sha, "--id", "w-flow", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_w3.returncode, 0, r_w3.stderr)
        ow3 = json.loads(r_w3.stdout)
        self.assertEqual(ow3["base_ref"], "main")
        self.assertEqual(ow3["effective_base_sha"], t1_sha)
        self._dispatch_and_close(ow1["board_id"])

        # Now fast-forward/rebase `feat/wt-flow` from `F` onto `T1` (`cand_base_sha == T1`, `_try_anc(T1) == T1 != F`):
        (self.repo / "src/wt_local.py").unlink()
        self._git("reset", "--hard", t1_sha)
        (self.repo / "src/wt_local.py").write_text("WT = 2\n", encoding="utf-8")
        self._git("branch", "-f", "main", t1_sha)
        r_w4_block = run_board(
            ["open", "--code", "--snapshot", "worktree", "--base", "main", "--max-rounds", "6", "--id", "w-flow", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_w4_block.returncode, 2)
        r_w4_allow = run_board(
            ["open", "--code", "--snapshot", "worktree", "--base", "main", "--allow-base-change", "--max-rounds", "6", "--id", "w-flow", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_w4_allow.returncode, 0, r_w4_allow.stderr)

        # --- Part C: Orphan branch `worktree` multi-round support ---
        (self.repo / "src/wt_local.py").unlink()
        self._git("checkout", "--orphan", "orphan-wt")
        self._git("rm", "-rf", ".")
        (self.repo / "orphan.py").write_text("ORPH = 1\n", encoding="utf-8")
        self._git("add", "orphan.py")
        self._git("commit", "-m", "orphan root")
        (self.repo / "orphan.py").write_text("ORPH = 2\n", encoding="utf-8")
        r_orp1 = run_board(
            ["open", "--code", "--snapshot", "worktree", "--base", t1_sha, "--id", "orp-wt", "--author-cli", "agy", "--author-model", "gemini-4-carbon-high", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_orp1.returncode, 0, r_orp1.stderr)
        o_orp1 = json.loads(r_orp1.stdout)
        self._dispatch_and_close(o_orp1["board_id"])
        r_orp2 = run_board(
            ["open", "--code", "--snapshot", "worktree", "--id", "orp-wt", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_orp2.returncode, 0, r_orp2.stderr)

    def test_04_default_code_alias_stability_anti_incremental_and_legacy_cross_branch_isolation(self) -> None:
        """Task 1.4: Without --id, commits/worktree stay isolated, --base HEAD~1 drift is blocked, and legacy feat vs feat-x never cross-matches while backfilling default_alias_key."""
        main_sha = self._git("rev-parse", "HEAD")
        self._git("branch", "alt-base", main_sha)
        self._git("checkout", "-b", "feat")
        (self.repo / "src/a.py").write_text("A = 1\n", encoding="utf-8")
        self._git("add", "src/a.py")
        self._git("commit", "-m", "c1")
        c1_sha = self._git("rev-parse", "HEAD")

        # 1) Without `--id`: `worktree` and `commits` get distinct default aliases and never overwrite each other
        r_wt = run_board(
            ["open", "--code", "--snapshot", "worktree", "--base", "main", "--author-cli", "agy", "--author-model", "gemini-4-carbon-high", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_wt.returncode, 0, r_wt.stderr)
        o_wt = json.loads(r_wt.stdout)
        self._dispatch_and_close(o_wt["board_id"])

        r_cm1 = run_board(
            ["open", "--code", "--base", "HEAD~1", "--author-cli", "agy", "--author-model", "gemini-4-carbon-high", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_cm1.returncode, 0, r_cm1.stderr)
        o_cm1 = json.loads(r_cm1.stdout)
        self.assertNotEqual(o_cm1["board_id"], o_wt["board_id"])
        self.assertEqual(o_cm1["round"], 1)
        self._dispatch_and_close(o_cm1["board_id"])

        # Commit c2 on `feat`, then try `--base HEAD~1` and `--base <c1_sha>` WITHOUT `--id` -> MUST hit same board & fail closed!
        (self.repo / "src/b.py").write_text("B = 2\n", encoding="utf-8")
        self._git("add", "src/b.py")
        self._git("commit", "-m", "c2")

        for drifted_base in ("HEAD~1", c1_sha):
            r_drift = run_board(
                ["open", "--code", "--base", drifted_base, "--reviewers-config", str(self.cfg)],
                state_home=self.state_home,
                cwd=self.repo,
            )
            self.assertEqual(r_drift.returncode, 2)
            self.assertIn("全量 diff", r_drift.stderr)

        # Omitting `--base` without `--id` hits the same board (`round == 2`) and produces full diff containing BOTH `a.py` and `b.py`!
        r_cm2 = run_board(
            ["open", "--code", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_cm2.returncode, 0, r_cm2.stderr)
        o_cm2 = json.loads(r_cm2.stdout)
        self.assertEqual(o_cm2["board_id"], o_cm1["board_id"])
        self.assertEqual(o_cm2["round"], 2)
        cm2_diff = (Path(o_cm2["board_dir"]) / "round-02/input/target.diff").read_text(encoding="utf-8")
        self.assertIn("A = 1", cm2_diff)
        self.assertIn("B = 2", cm2_diff)
        self._dispatch_and_close(o_cm1["board_id"])

        # Explicit `--id` mixing `commits` and `worktree` across rounds -> rejected
        r_mix = run_board(
            ["open", "--code", "--snapshot", "worktree", "--id", o_cm1["alias"], "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_mix.returncode, 2)

        # 2) Legacy cross-branch isolation (`feat-leg` vs `feat-leg-x`) + `default_alias_key` backfill across base change!
        self._git("checkout", "-b", "feat-leg", c1_sha)
        reviews_root = self.repo / "sessions/reviews"
        # Fake legacy board belonging to sibling branch `feat-leg-x` with base `y` (`feat-leg-x-y-HEAD`)
        other_leg = reviews_root / "feat-leg-x-y-HEAD"
        (other_leg / "round-01").mkdir(parents=True, exist_ok=True)
        (other_leg / "round-01/.closed").write_text("ok\n", encoding="utf-8")
        (other_leg / "round-01/round.json").write_text(
            json.dumps({"board_id": "aaaa1111", "round": 1, "snapshot_type": "commits", "base_sha": main_sha, "head_sha": c1_sha}),
            encoding="utf-8",
        )
        (other_leg / "board.json").write_text(
            json.dumps(
                {
                    "board_id": "aaaa1111",
                    "alias": "feat-leg-x-y-HEAD",
                    "kind": "code",
                    "repo_root": str(self.repo),
                    "targets": {"base": "y", "head": "HEAD"},
                    "current_round": 1,
                    "clean_streak": 0,
                    "require_clean": 1,
                    "max_rounds": 4,
                }
            ),
            encoding="utf-8",
        )

        # On `feat-leg`, opening without `--id` MUST NOT match `feat-leg-x-y-HEAD`!
        r_isolated = run_board(
            ["open", "--code", "--base", "main", "--author-cli", "agy", "--author-model", "gemini-4-carbon-high", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_isolated.returncode, 0, r_isolated.stderr)
        o_iso = json.loads(r_isolated.stdout)
        self.assertNotEqual(o_iso["board_id"], "aaaa1111")
        shutil_target = Path(o_iso["board_dir"])
        self._dispatch_and_close(o_iso["board_id"])
        # Remove the newly created board and replace with a true pre-upgrade legacy board for `feat-leg` (`feat-leg-main-HEAD`)
        import shutil
        shutil.rmtree(shutil_target)

        own_leg = reviews_root / "feat-leg-main-HEAD"
        (own_leg / "round-01").mkdir(parents=True, exist_ok=True)
        (own_leg / "round-01/.closed").write_text("ok\n", encoding="utf-8")
        (own_leg / "round-01/round.json").write_text(
            json.dumps({"board_id": "bbbb2222", "round": 1, "snapshot_type": "commits", "base_sha": main_sha, "head_sha": c1_sha}),
            encoding="utf-8",
        )
        (own_leg / "board.json").write_text(
            json.dumps(
                {
                    "board_id": "bbbb2222",
                    "alias": "feat-leg-main-HEAD",
                    "kind": "code",
                    "repo_root": str(self.repo),
                    "targets": {"base": "main", "head": "HEAD"},
                    "current_round": 1,
                    "clean_streak": 0,
                    "require_clean": 1,
                    "max_rounds": 4,
                }
            ),
            encoding="utf-8",
        )

        # Create a new base branch `new-base` at `c1_sha` and add a commit on `feat-leg`
        self._git("branch", "new-base", c1_sha)
        (self.repo / "src/c.py").write_text("C = 3\n", encoding="utf-8")
        self._git("add", "src/c.py")
        self._git("commit", "-m", "c3")

        # Round 2 without `--id`, switching base with `--base new-base --allow-base-change`: matches `feat-leg-main-HEAD` AND backfills `default_alias_key`!
        r_leg2 = run_board(
            ["open", "--code", "--base", "new-base", "--allow-base-change", "--author-cli", "agy", "--author-model", "gemini-4-carbon-high", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_leg2.returncode, 0, r_leg2.stderr)
        o_leg2 = json.loads(r_leg2.stdout)
        self.assertEqual(o_leg2["board_id"], "bbbb2222")
        self.assertEqual(o_leg2["round"], 2)
        self._dispatch_and_close("bbbb2222")

        # Round 3 without `--id` and omitting `--base` STILL finds `bbbb2222` (`round == 3`) without breaking chain!
        r_leg3 = run_board(
            ["open", "--code", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_leg3.returncode, 0, r_leg3.stderr)
        self.assertEqual(json.loads(r_leg3.stdout)["board_id"], "bbbb2222")
        self.assertEqual(json.loads(r_leg3.stdout)["round"], 3)

    def test_05_equals_flag_injection_and_invalid_first_round_flags_zero_residue(self) -> None:
        """Task 1.5: `--base=-n`, `--head=--all`, `--base=` reach cmd_open/resolve_commit_sha and fail closed with zero directory residue."""
        from rb_lib.snapshots import SnapshotError, resolve_commit_sha

        blob_sha = self._git("rev-parse", "HEAD:src/app.py")
        tree_sha = self._git("rev-parse", "HEAD^{tree}")
        for bad_ref in ("", "   ", "-n", "--all", blob_sha, tree_sha):
            with self.assertRaises(SnapshotError):
                resolve_commit_sha(self.repo, bad_ref, "base")

        cli_cases = [
            (["open", "--code", "--base=-n", "--id", "bad1"], "不得为空或以 '-' 开头"),
            (["open", "--code", "--head=--all", "--base=main", "--id", "bad2"], "不得为空或以 '-' 开头"),
            (["open", "--code", "--base=", "--id", "bad3"], "不得为空或以 '-' 开头"),
            (["open", "docs/sessions/plans/input-validation.md", "--allow-base-change", "--id", "bad4"], "仅适用于 --code"),
            (["open", "--code", "--allow-base-change", "--id", "bad5"], "必须配合显式 --base"),
            (["open", "--code", "--base=main", "--allow-base-change", "--id", "bad6", "--reviewers-config", str(self.cfg)], "首次开启"),
            (["open", "--code", "--base=main", "--allow-seat-drop", "--id", "bad7", "--reviewers-config", str(self.cfg)], "首次开启"),
        ]
        for argv, expected_err in cli_cases:
            with self.subTest(argv=argv):
                res = run_board(argv, state_home=self.state_home, cwd=self.repo)
                self.assertEqual(res.returncode, 2, res.stdout)
                self.assertIn(expected_err, res.stderr)
        self.assertFalse((self.repo / "sessions").exists())

    def test_06_round2_full_diff_prompt_anchoring_cr_summary_base_sha_and_privacy_exemption(self) -> None:
        """Task 2.1: Round 2+ injects full-diff review rule & updated history heading; cr-summary.md outputs backticked base_sha exempted by privacy regex."""
        from rb_lib.privacy import EXEMPT_LINE_PATTERNS, scan_text

        plan_p = self.repo / "docs/sessions/plans/input-validation.md"
        rp1 = run_board(
            ["open", str(plan_p), "--id", "p-anchor", "--author-cli", "agy", "--author-model", "gemini-4-carbon-high", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(rp1.returncode, 0, rp1.stderr)
        op1 = json.loads(rp1.stdout)
        self.assertNotIn("全量复审铁律（第 2 轮及以后）", Path(op1["request_md"]).read_text(encoding="utf-8"))
        self._dispatch_and_close(op1["board_id"])

        rp2 = run_board(
            ["open", str(plan_p), "--id", "p-anchor", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(rp2.returncode, 0, rp2.stderr)
        req_p2 = Path(json.loads(rp2.stdout)["request_md"]).read_text(encoding="utf-8")
        self.assertIn("- **全量复审铁律（第 2 轮及以后）**：", req_p2)
        self.assertIn("## 历轮裁决摘要（仅用于核对已采纳项与避免无新证据重复已驳回观点；本轮仍须通盘审查下方完整快照）", req_p2)

        fork_sha = self._git("rev-parse", "HEAD")
        self._git("checkout", "-b", "feat/cr-base")
        (self.repo / "src/app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 2\n", encoding="utf-8")
        self._git("commit", "-am", "feat cr")

        rc1 = run_board(
            ["open", "--code", "--base", "main", "--id", "c-anchor", "--require-clean", "2", "--author-cli", "agy", "--author-model", "gemini-4-carbon-high", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(rc1.returncode, 0, rc1.stderr)
        oc1 = json.loads(rc1.stdout)
        self.assertNotIn("全量复审铁律（第 2 轮及以后）", Path(oc1["request_md"]).read_text(encoding="utf-8"))
        self._dispatch_and_close(oc1["board_id"])

        rc2 = run_board(["open", "--code", "--id", "c-anchor", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(rc2.returncode, 0, rc2.stderr)
        oc2 = json.loads(rc2.stdout)
        req_c2 = Path(oc2["request_md"]).read_text(encoding="utf-8")
        self.assertIn("- **全量复审铁律（第 2 轮及以后）**：", req_c2)
        self.assertIn("## 历轮裁决摘要（仅用于核对已采纳项与避免无新证据重复已驳回观点；本轮仍须通盘审查下方完整快照）", req_c2)
        cl2 = self._dispatch_and_close(oc1["board_id"])
        cr_text = Path(cl2["cr_summary_md"]).read_text(encoding="utf-8")
        self.assertIn(f"- base_sha: `{fork_sha}`", cr_text)
        self.assertIsNotNone(EXEMPT_LINE_PATTERNS[0].match(f"- base_sha: `{fork_sha}`"))
        self.assertEqual(scan_text(cr_text, source_label="cr-summary.md"), [])

    def test_07_default_400kb_inline_limit_and_code_truncation_fail_closed_vs_allow_truncated(self) -> None:
        """Task 2.2: Default inline limit is 400KB; code truncation fails closed cleanly (including worktree cleanup) unless --allow-truncated."""
        from rb_lib.snapshots import DEFAULT_MAX_INLINE_BYTES, InlineLimitExceededError, canonical_snapshot_worktree, create_round_snapshot

        self.assertEqual(DEFAULT_MAX_INLINE_BYTES, 400_000)
        for bad_max in ("0", "-10"):
            r_bad = run_board(["open", "--code", "--base", "main", "--max-inline-bytes", bad_max, "--id", "bad-max"], state_home=self.state_home, cwd=self.repo)
            self.assertEqual(r_bad.returncode, 2)
        self.assertFalse((self.repo / "sessions").exists())

        self._git("checkout", "-b", "feat/big-diff")
        (self.repo / "src/payload.txt").write_text(("line-0123456789abcdef\n" * 14_000), encoding="utf-8")  # ~308 KB (>250KB, <400KB)
        self._git("add", "src/payload.txt")
        self._git("commit", "-m", "308kb diff")

        # Default 400KB limit delivers full diff without truncation!
        r_full = run_board(
            ["open", "--code", "--base", "main", "--id", "fit-400k", "--author-cli", "agy", "--author-model", "gemini-4-carbon-high", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_full.returncode, 0, r_full.stderr)
        o_full = json.loads(r_full.stdout)
        self.assertEqual(o_full["delivered_default"], "full")
        self.assertEqual(o_full["max_inline_bytes"], 400_000)
        self._dispatch_and_close(o_full["board_id"])

        # Direct unit check: `create_round_snapshot` in `worktree` mode cleans up detached worktree when raising InlineLimitExceededError!
        (self.repo / "src/untracked_big.txt").write_text("X" * 2048, encoding="utf-8")
        wt_expected = canonical_snapshot_worktree(self.state_home, "deadbeef", 1)
        with self.assertRaises(InlineLimitExceededError):
            create_round_snapshot(
                kind="code",
                snapshot_type="worktree",
                live_top=self.repo,
                main_root=self.repo,
                state_root=self.state_home,
                board_id="deadbeef",
                round_num=1,
                round_input_dir=self.base / "tmp_r1_in",
                base_ref="main",
                max_inline_bytes=512,
                allow_truncated=False,
            )
        self.assertFalse(wt_expected.exists())
        (self.repo / "src/untracked_big.txt").unlink()

        # CLI `code` truncation without `--allow-truncated` fails closed (`rc=2`) and creates no board.json
        r_blk = run_board(
            ["open", "--code", "--base", "main", "--max-inline-bytes", "1024", "--id", "trunc-blk", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_blk.returncode, 2)
        self.assertIn("--max-inline-bytes", r_blk.stderr)
        self.assertIn("--allow-truncated", r_blk.stderr)
        self.assertFalse((self.repo / "sessions/reviews/trunc-blk").exists())

        # CLI `code` truncation WITH `--allow-truncated` succeeds (`rc=0`) and emits `truncation_warning`
        r_allow = run_board(
            ["open", "--code", "--base", "main", "--max-inline-bytes", "1024", "--allow-truncated", "--id", "trunc-ok", "--author-cli", "agy", "--author-model", "gemini-4-carbon-high", "--reviewers-config", str(self.cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(r_allow.returncode, 0, r_allow.stderr)
        o_allow = json.loads(r_allow.stdout)
        self.assertEqual(o_allow["delivered_default"], "truncated:1024")
        self.assertIn("truncation_warning", o_allow)
        self.assertIn("警告:", r_allow.stderr)

    def test_08_docs_have_no_incremental_review_misleading_wording_and_files_under_1000_lines(self) -> None:
        """Task 3: Docs eliminate misleading '增量复审' wording, document base/seat/truncation guards, and keep all .py files < 1000 lines."""
        for doc_name in ("AGENTS.md", "SKILL.md", "README.md", "DESIGN.md"):
            content = (REPO_ROOT / doc_name).read_text(encoding="utf-8")
            self.assertNotIn("增量复审", content, f"{doc_name} must not contain misleading '增量复审'")

        skill_txt = (REPO_ROOT / "SKILL.md").read_text(encoding="utf-8")
        design_txt = (REPO_ROOT / "DESIGN.md").read_text(encoding="utf-8")
        for required_flag in ("--allow-base-change", "--allow-seat-drop", "--allow-truncated"):
            self.assertIn(required_flag, skill_txt)
            self.assertIn(required_flag, design_txt)

        for folder in ("scripts", "tests"):
            for py_path in sorted((REPO_ROOT / folder).rglob("*.py")):
                line_count = len(py_path.read_text(encoding="utf-8").splitlines())
                self.assertLess(line_count, 1000, f"{py_path.relative_to(REPO_ROOT)} has {line_count} lines (>= 1000)")

    def test_09_cr_regressions_preserve_locked_ref_on_equiv_alias_block_fixed_or_sibling_rebase_and_r1_privacy_flag(self) -> None:
        """CR Round 1 R1 & R2: equivalent --base HEAD~1 must not overwrite locked ref; fixed-SHA & sibling-branch rebases fail closed; aborted R1 rejects --allow-base-change."""
        fork_f = self._git("rev-parse", "HEAD")
        self._git("branch", "sib", fork_f)
        self._git("checkout", "sib")
        (self.repo / "src/sib.py").write_text("SIB = 1\n", encoding="utf-8")
        self._git("add", "src/sib.py")
        self._git("commit", "-m", "sib commit")

        # 1) R2: Round 01 aborted:privacy must still reject --allow-base-change on Round 01 retry
        self._git("checkout", "-b", "feat/r1-priv", fork_f)
        leaky = "DEPLOY_" + "HOST=" + "198.18" + ".0.88\n"
        (self.repo / "src/p.py").write_text(leaky, encoding="utf-8")
        self._git("add", "src/p.py")
        self._git("commit", "-m", "leak r1")
        r_p1 = run_board(["open", "--code", "--base", "main", "--id", "r1-priv", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_p1.returncode, 2)
        (self.repo / "src/p.py").write_text("CLEAN = 1\n", encoding="utf-8")
        self._git("commit", "-am", "fix leak r1")
        r_p1_bad = run_board(["open", "--code", "--base", "main", "--allow-base-change", "--id", "r1-priv", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r_p1_bad.returncode, 2)
        self.assertIn("--allow-base-change", r_p1_bad.stderr)

        # 2) R1a + R1c: Equivalent `--base HEAD~1` must NOT overwrite `targets.base == "main"`, AND rebasing onto sibling `sib` (same merge-base F) must fail closed!
        r1 = run_board(["open", "--code", "--base", "main", "--id", "eq-sib", "--require-clean", "3", "--author-cli", "agy", "--author-model", "gemini-4-carbon-high", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        o1 = json.loads(r1.stdout)
        self._dispatch_and_close(o1["board_id"])

        # Round 2 passes equivalent `--base HEAD~2` (2 commits on branch -> resolves to fork_f): succeeds but keeps `targets.base == "main"`!
        r2 = run_board(["open", "--code", "--base", "HEAD~2", "--id", "eq-sib", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        bmeta2 = json.loads((Path(o1["board_dir"]) / "board.json").read_text(encoding="utf-8"))
        self.assertEqual(bmeta2["targets"]["base"], "main")
        self._dispatch_and_close(o1["board_id"])

        # Rebase onto sibling `sib` (where `merge_base(main, HEAD)` is STILL `fork_f`, but `prev_settled_head_sha` was rewritten!)
        self._git("rebase", "sib")
        self.assertEqual(run_board(["open", "--code", "--id", "eq-sib", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo).returncode, 2)
        self.assertEqual(run_board(["open", "--code", "--base", "main", "--id", "eq-sib", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo).returncode, 2)
        r3_ok = run_board(["open", "--code", "--base", "main", "--allow-base-change", "--id", "eq-sib", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(r3_ok.returncode, 0, r3_ok.stderr)
        rj3 = json.loads((Path(o1["board_dir"]) / "round-03/round.json").read_text(encoding="utf-8"))
        self.assertEqual(rj3["prior_clean_streak"], 0)

        # 3) R1b: Fixed-SHA `--base <fork_f>` followed by rebase onto descendant `sib` must also fail closed without `--allow-base-change`!
        self._git("checkout", "-b", "feat/fixed-sha", fork_f)
        (self.repo / "src/fx.py").write_text("FX = 1\n", encoding="utf-8")
        self._git("add", "src/fx.py")
        self._git("commit", "-m", "fx1")
        rf1 = run_board(["open", "--code", "--base", fork_f, "--id", "fx-sha", "--author-cli", "agy", "--author-model", "gemini-4-carbon-high", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo)
        self.assertEqual(rf1.returncode, 0, rf1.stderr)
        self._dispatch_and_close(json.loads(rf1.stdout)["board_id"])
        self._git("rebase", "sib")
        self.assertEqual(run_board(["open", "--code", "--id", "fx-sha", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo).returncode, 2)
        self.assertEqual(run_board(["open", "--code", "--base", fork_f, "--id", "fx-sha", "--reviewers-config", str(self.cfg)], state_home=self.state_home, cwd=self.repo).returncode, 2)


if __name__ == "__main__":
    unittest.main()
