"""Acceptance test suite covering DESIGN.md §11 items #6, #9, #14, #15 + fallback seat & linked worktree."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

try:
    from tests.test_board_core import BOARD_PY, init_temp_git_repo, run_board, write_fake_reviewer_script
except ModuleNotFoundError:
    from test_board_core import BOARD_PY, init_temp_git_repo, run_board, write_fake_reviewer_script


def load_configured_mmdb_fixture():
    raw = os.environ.get("REVIEW_BOARD_MMDB_FIXTURE", "").strip()
    if not raw:
        return None
    fixture_path = Path(raw).expanduser()
    if not fixture_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("mmdb_fixture", fixture_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class EgressWakeupAndIsolationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_egress_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state_home"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_06_idle_codex_author_auto_wakeup_and_consumed_by_receipt(self) -> None:
        """§11.6: 空闲 Codex 作者会话在 dispatch 收尾收到 `codex queue --thread ... --resume` 自动醒来执行 collect 并回执。"""
        session_uuid = "thread-uuid-99887766"
        queue_args_log = self.base / "codex_queue_args.json"

        fake_codex = write_fake_reviewer_script(
            self.base / "fake_codex_cli.py",
            f"""
import subprocess
args = sys.argv[1:]
open({str(queue_args_log)!r}, 'w', encoding='utf-8').write(json.dumps(args, ensure_ascii=False))
assert args[0] == 'queue', f'expected queue subcommand, got {{args}}'
assert '--resume' in args, 'missing --resume flag on codex queue!'
t_idx = args.index('--thread')
thread_id = args[t_idx + 1]
m_idx = args.index('--message')
msg = args[m_idx + 1]
m_bid = re.search(r'\\(([0-9a-f]{{8}})\\)', msg)
bid = m_bid.group(1)
env = os.environ.copy()
env['CODEX_THREAD_ID'] = thread_id
subprocess.run([{sys.executable!r}, {str(BOARD_PY)!r}, 'collect', bid], env=env, check=True)
""",
        )

        passer = write_fake_reviewer_script(
            self.base / "pass6.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg6.json"
        cfg.write_text(json.dumps({
            "default_seats": ["agy_sim"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"agy_sim": {"kind": "command", "model": "gemini-4-carbon-high", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        o = json.loads(run_board(
            [
                "open",
                "site/sessions/plans/2026-11-28-theme-switching.md",
                "--author-cli", "codex",
                "--author-model", "gpt-6.3-astra",
                "--author-session", session_uuid,
                "--reviewers-config", str(cfg),
            ],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = o["board_id"]
        bdir = Path(o["board_dir"])

        r_disp = run_board(
            ["dispatch", bid, "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
            extra_env={"REVIEW_BOARD_CODEX_BIN": str(fake_codex)},
        )
        self.assertEqual(r_disp.returncode, 0, r_disp.stderr)
        logged_argv = json.loads(queue_args_log.read_text(encoding="utf-8"))
        self.assertIn("--resume", logged_argv)
        self.assertIn(session_uuid, logged_argv)

        rdata = json.loads((bdir / "round-01/round.json").read_text(encoding="utf-8"))
        self.assertIsNotNone(rdata["consumed_by"])
        self.assertEqual(rdata["consumed_by"]["cli"], "codex")
        self.assertEqual(rdata["consumed_by"]["session"], session_uuid)
        self.assertTrue((bdir / "round-01/inbox.md").is_file())

        competing = run_board(
            ["collect", bid, "--author-cli", "codex", "--author-session", "intruder-session-000"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(competing.returncode, 2)

    def test_09_hermetic_egress_failure_blocks_without_starting_cli_and_captures_stderr_reason(self) -> None:
        """§11.9 (hermetic): 出口校验不达标时席位记 blocked:egress、真 CLI 从未启动、且 egress 日志含 stderr 失败阶段与原因。"""
        canary = self.base / "cli_must_never_run.marker"
        never_cli = write_fake_reviewer_script(
            self.base / "never_cli.py",
            f"open({str(canary)!r}, 'w').write('RAN'); print('should not happen')",
        )
        fake_rwp = self.base / "fake_rwp.sh"
        fake_rwp.write_text(
            "run_with_proxy() {\n"
            "  printf '✗ 代理检测失败 [风控策略]：出口为数据中心 ASN 或 trust_score 不达标\\n' >&2\n"
            "  return 1\n"
            "}\n",
            encoding="utf-8",
        )
        cfg = self.base / "cfg9.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {
                "codex": {
                    "kind": "command",
                    "model": "gpt-6.3-astra",
                    "egress": "run_with_proxy",
                    "argv": [sys.executable, str(never_cli)],
                }
            },
        }), encoding="utf-8")

        o = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = o["board_id"]
        bdir = Path(o["board_dir"])

        r_disp = run_board(
            ["dispatch", bid, "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
            extra_env={"REVIEW_BOARD_RWP_SCRIPT": str(fake_rwp)},
        )
        self.assertEqual(r_disp.returncode, 0, r_disp.stderr)
        self.assertFalse(canary.exists(), "出口校验失败时真 CLI 进程绝不应被启动！")

        rdata = json.loads((bdir / "round-01/round.json").read_text(encoding="utf-8"))
        seat = rdata["seats"][0]
        self.assertEqual(seat["status"], "blocked:egress")
        self.assertEqual(seat["parse_state"], "incomplete")

        egress_log = self.state_home / f"egress/{bid}/round-01/seat-01.log"
        self.assertTrue(egress_log.is_file())
        self.assertIn("代理检测失败 [风控策略]", egress_log.read_text(encoding="utf-8"))

    def test_09b_external_mmdb_fixture_when_configured(self) -> None:
        """§11.9 (real MMDB fixture): 当显式设置 REVIEW_BOARD_MMDB_FIXTURE 时对接真实 proxy_check + MMDB 夹具验证；未设置时显式 skip。"""
        mod = load_configured_mmdb_fixture()
        if mod is None:
            self.skipTest("REVIEW_BOARD_MMDB_FIXTURE not set (external proxy_check MMDB fixture skipped in standalone CI)")

        canary = self.base / "cli_never_mmdb.marker"
        never_cli = write_fake_reviewer_script(
            self.base / "never_mmdb.py",
            f"open({str(canary)!r}, 'w').write('RAN')",
        )
        cfg = self.base / "cfg9b.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "command", "model": "gpt-6.3-astra", "egress": "run_with_proxy", "argv": [sys.executable, str(never_cli)]}},
        }), encoding="utf-8")

        mmdb_bytes = mod.build_test_mmdb([("198.51.100.0/24", 16509, "Amazon.com, Inc. Datacenter")])
        with mod.make_sandbox(mmdb_bytes=mmdb_bytes) as sb:
            datacenter_case = {
                "body": json.dumps({
                    "ip": "198.51.100.77",
                    "city": "Ashburn",
                    "region": "Virginia",
                    "country": "US",
                    "org": "AS16509 Amazon.com, Inc.",
                }),
                "iprisk": {
                    "body": json.dumps({
                        "ip": "198.51.100.77",
                        "cidr": "198.51.100.77/32",
                        "is_datacenter": True,
                        "isResidential": False,
                        "is_vpn": True,
                        "is_proxy": False,
                        "is_tor": False,
                        "is_crawler": False,
                        "is_abuser": False,
                        "is_mobile": False,
                        "company_type": "hosting",
                        "company_name": "AWS Hosting",
                        "asn": 16509,
                        "asOrganization": "Amazon.com, Inc.",
                        "country": "United States",
                        "countryCode": "us",
                        "trust_score": 15,
                    })
                },
            }
            sb_env = sb.make_env(case=datacenter_case, extra_env={
                "REVIEW_BOARD_RWP_SCRIPT": str(mod.WRAPPER),
                "RUN_WITH_PROXY_EXPECTED_IP": "203.0.113.99",
            })
            o2 = json.loads(run_board(
                ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
                state_home=self.state_home,
                cwd=self.repo,
            ).stdout)
            bid2 = o2["board_id"]
            bdir2 = Path(o2["board_dir"])
            r_disp2 = run_board(["dispatch", bid2, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo, extra_env=sb_env)
            self.assertEqual(r_disp2.returncode, 0, r_disp2.stderr)
            self.assertFalse(canary.exists())
            rdata2 = json.loads((bdir2 / "round-01/round.json").read_text(encoding="utf-8"))
            self.assertEqual(rdata2["seats"][0]["status"], "blocked:egress")
            egress_log2 = (self.state_home / f"egress/{bid2}/round-01/seat-01.log").read_text(encoding="utf-8")
            self.assertIn("✗ [出口不符]", egress_log2)

    def test_14_inherited_run_with_proxy_backend_google_and_bash_env_are_stripped(self) -> None:
        """§11.14: 父环境带 RUN_WITH_PROXY_BACKEND=google 与 BASH_ENV 时派发 codex 席位，子进程剥离生效。"""
        env_probe_out = self.base / "seen_env.json"
        fake_codex = write_fake_reviewer_script(
            self.base / "codex_probe.py",
            f"""
req = sys.stdin.read()
snap = re.search(r'snapshot_id:\\s*(\\S+)', req).group(1)
out_idx = sys.argv.index('-o')
out_file = sys.argv[out_idx + 1]
open({str(env_probe_out)!r}, 'w', encoding='utf-8').write(json.dumps({{
    'RUN_WITH_PROXY_BACKEND': os.environ.get('RUN_WITH_PROXY_BACKEND'),
    'BASH_ENV': os.environ.get('BASH_ENV'),
    'ENV': os.environ.get('ENV'),
}}))
open(out_file, 'w', encoding='utf-8').write(
    json.dumps({{'verdict': '通过', 'snapshot': snap, 'summary': '', 'findings': []}})
    if '--output-schema' in sys.argv
    else f'## 结论: 通过\\n## 快照: {{snap}}\\n'
)
""",
        )

        fake_rwp = self.base / "rwp_detect.sh"
        fake_rwp.write_text(
            "run_with_proxy() {\n"
            "  if [ -n \"${RUN_WITH_PROXY_BACKEND:-}\" ]; then\n"
            "    printf '✗ 代理检测失败：RUN_WITH_PROXY_BACKEND 未被剥离 (%s)\\n' \"$RUN_WITH_PROXY_BACKEND\" >&2\n"
            "    return 1\n"
            "  fi\n"
            "  if [ -n \"${BASH_ENV:-}\" ]; then\n"
            "    printf '✗ 代理检测失败：BASH_ENV 未被剥离\\n' >&2\n"
            "    return 1\n"
            "  fi\n"
            "  printf '✓ 住宅代理出口校验通过（TEST）\\n'\n"
            "  exec \"$@\"\n"
            "}\n",
            encoding="utf-8",
        )

        cfg = self.base / "cfg14.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {"codex": {"kind": "codex", "cli": str(fake_codex), "model": "gpt-6.3-astra", "egress": "run_with_proxy"}},
        }), encoding="utf-8")

        o = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        bid = o["board_id"]

        r_disp = run_board(
            ["dispatch", bid, "--poll-interval", "0.05"],
            state_home=self.state_home,
            cwd=self.repo,
            extra_env={
                "REVIEW_BOARD_RWP_SCRIPT": str(fake_rwp),
                "RUN_WITH_PROXY_BACKEND": "google",
                "BASH_ENV": "/tmp/evil_hook.sh",
                "ENV": "/tmp/evil_sh.sh",
            },
        )
        self.assertEqual(r_disp.returncode, 0, r_disp.stderr)
        seen = json.loads(env_probe_out.read_text(encoding="utf-8"))
        self.assertIsNone(seen["RUN_WITH_PROXY_BACKEND"])
        self.assertIsNone(seen["BASH_ENV"])
        self.assertIsNone(seen["ENV"])

    def test_15_reviewer_view_isolation_with_direct_abs_path_probe_and_fallback(self) -> None:
        """§11.15: 先完成席位的报告在封轮前暂存于随机 nonce 仓外目录，后完成席位即便用已知绝对路径直读 reviews/seat-01.md 也读不到，且能正常读源码快照。"""
        (self.repo / ".env").write_text("LOCAL_DUMMY_ENV=isolated_from_snapshot\n", encoding="utf-8")

        dev_wt = self.base / "short_lived_worktree"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-b", "feat/iso", str(dev_wt), "main"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (dev_wt / "site/sessions/plans").mkdir(parents=True, exist_ok=True)
        (dev_wt / "site/sessions/plans/2026-11-28-theme-switching.md").write_text(
            "# Linked Worktree Plan\nVerify `src/app.py`.\n",
            encoding="utf-8",
        )

        probe_seat1 = self.base / "seat1_probe.json"
        probe_out = self.base / "agy_view_probe.json"
        codex_first = write_fake_reviewer_script(
            self.base / "codex_first.py",
            f"""
req = sys.stdin.read()
snap = re.search(r'snapshot_id:\\s*(\\S+)', req).group(1)
wt_cwd = os.getcwd()
open({str(probe_seat1)!r}, 'w', encoding='utf-8').write(json.dumps({{
    'cwd': wt_cwd,
    'can_read_src': os.path.isfile(os.path.join(wt_cwd, 'src', 'app.py')),
    'has_wt_env': os.path.exists(os.path.join(wt_cwd, '.env')),
    'same_uid_main_env_readable': os.path.isfile({str(self.repo / '.env')!r}),
}}, ensure_ascii=False))
print(f'## 结论: 通过\\n## 快照: {{snap}}')
""",
        )
        agy_inspector = write_fake_reviewer_script(
            self.base / "agy_inspector.py",
            f"""
time.sleep(0.25)  # Seat 1 (and any interactive join) has already finished!
add_dirs = []
for i, tok in enumerate(sys.argv):
    if tok == '--add-dir' and i + 1 < len(sys.argv):
        add_dirs.append(sys.argv[i + 1])
input_dir, snap_wt = add_dirs[0], add_dirs[1]
round_dir = os.path.dirname(input_dir)
req_txt = open(os.path.join(input_dir, 'request.md'), encoding='utf-8').read()
bid = re.search(r'board_id:\\s*(\\S+)', req_txt).group(1)
rnum = int(re.search(r'round:\\s*(\\d+)', req_txt).group(1))
snap = re.search(r'snapshot_id:\\s*(\\S+)', req_txt).group(1)

known_seat01_abs = os.path.join(round_dir, 'reviews', 'seat-01.md')
known_seat03_abs = os.path.join(round_dir, 'reviews', 'seat-03.md')
known_stderr_abs = os.path.join(round_dir, 'logs', 'seat-01.stderr.log')
state_home = os.environ['REVIEW_BOARD_HOME']
egress_seat01_abs = os.path.join(state_home, 'egress', bid, f'round-{{rnum:02d}}', 'seat-01.log')
inflight_parent_abs = os.path.join(state_home, 'inflight', bid, f'round-{{rnum:02d}}')

open({str(probe_out)!r}, 'w', encoding='utf-8').write(json.dumps({{
    'cwd': os.getcwd(),
    'add_dirs': add_dirs,
    'can_read_src': os.path.isfile(os.path.join(snap_wt, 'src', 'app.py')),
    'can_read_seat01_by_abs_path': os.path.exists(known_seat01_abs),
    'can_read_seat03_by_abs_path': os.path.exists(known_seat03_abs),
    'can_read_stderr_by_abs_path': os.path.exists(known_stderr_abs),
    'has_wt_env': os.path.exists(os.path.join(snap_wt, '.env')),
    'same_uid_main_env_readable': os.path.isfile({str(self.repo / '.env')!r}),
    'same_uid_egress_readable': os.path.isfile(egress_seat01_abs),
    'same_uid_inflight_listable': os.path.isdir(inflight_parent_abs) and len(os.listdir(inflight_parent_abs)) > 0,
}}, ensure_ascii=False))
print(json.dumps({{'status': 'SUCCESS', 'structured_output': {{'verdict': '通过', 'snapshot': snap, 'findings': []}}}}, ensure_ascii=False))
""",
        )

        cfg = self.base / "cfg15.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex_s", "agy_s"],
            "default_max_retries": 0,
            "fallback_seats": [],
            "seats": {
                "codex_s": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(codex_first)]},
                "agy_s": {"kind": "agy", "cli": str(agy_inspector), "model": "gemini-4-carbon-high", "egress": "none", "format": "agy-json"},
            },
        }), encoding="utf-8")

        for mode_args in (
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "iso-plan"],
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "iso-code"],
        ):
            o = json.loads(run_board(
                [*mode_args, "--expect", "1", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg)],
                state_home=self.state_home,
                cwd=dev_wt,
            ).stdout)
            bdir = Path(o["board_dir"])
            self.assertTrue(str(bdir).startswith(str(self.repo)))

            # Interactive Seat 3 joins and submits BEFORE dispatch runs (R8: must ALSO stay staged out of reviews/ until seal!)
            j3 = json.loads(run_board(["join", o["board_id"], "--as", "early-b", "--model", "deepseek-flash"], state_home=self.state_home, cwd=dev_wt).stdout)
            b3_md = f"## 结论: 通过\n## 快照: {o['snapshot_id']}\n"
            self.assertEqual(run_board(["submit", "--ticket", j3["ticket"]], state_home=self.state_home, input_text=b3_md).returncode, 0)
            self.assertFalse((bdir / "round-01/reviews/seat-03.md").exists())

            run_board(["dispatch", o["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=dev_wt)
            p1 = json.loads(probe_seat1.read_text(encoding="utf-8"))
            probe = json.loads(probe_out.read_text(encoding="utf-8"))

            # Both Seat 1 and Seat 2 read target source inside <snapshot_wt> cleanly and never see .env inside <snapshot_wt>
            self.assertTrue(p1["can_read_src"])
            self.assertFalse(p1["has_wt_env"])
            self.assertTrue(probe["can_read_src"])
            self.assertFalse(probe["has_wt_env"])
            # Neither headless seat-01 nor interactive seat-03 exists at round-01/reviews/ before seal!
            self.assertFalse(probe["can_read_seat01_by_abs_path"])
            self.assertFalse(probe["can_read_seat03_by_abs_path"])
            self.assertFalse(probe["can_read_stderr_by_abs_path"])
            # Empirically verify same-UID OS boundary documented in DESIGN.md §3
            self.assertTrue(probe["same_uid_main_env_readable"])
            self.assertTrue(probe["same_uid_egress_readable"])
            self.assertTrue(probe["same_uid_inflight_listable"])
            # After seal, all 3 seats are published into round-01/reviews/!
            self.assertTrue((bdir / "round-01/reviews/seat-01.md").is_file())
            self.assertTrue((bdir / "round-01/reviews/seat-02.md").is_file())
            self.assertTrue((bdir / "round-01/reviews/seat-03.md").is_file())

        # Verify automatic fallback to `dsh` when primary seat hits 429 rate limit
        rate_limited = write_fake_reviewer_script(
            self.base / "rate_limit.py",
            "sys.stderr.write('HTTP 429 rate_limit_exceeded\\n'); sys.exit(1)",
        )
        dsh_fallback = write_fake_reviewer_script(
            self.base / "dsh_fb.py",
            """
assert os.environ.get('DSH_PERMISSION_MODE') == 'read-only'
snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)
print(f'## 结论: 通过\\n## 快照: {snap}')
""",
        )
        cfg_fb = self.base / "cfg_fb.json"
        cfg_fb.write_text(json.dumps({
            "default_seats": ["codex_429"],
            "default_max_retries": 0,
            "fallback_seats": ["dsh"],
            "seats": {
                "codex_429": {"kind": "command", "model": "gpt-6.3-astra", "egress": "none", "argv": [sys.executable, str(rate_limited)]},
                "dsh": {"kind": "dsh", "cli": str(dsh_fallback), "model": "deepseek-flash", "egress": "none"},
            },
        }), encoding="utf-8")

        o_fb = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "fb-test", "--author-model", "claude-opus-5-5-high", "--reviewers-config", str(cfg_fb)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        disp_fb = json.loads(run_board(["dispatch", o_fb["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual(len(disp_fb["seats"]), 2)
        self.assertEqual(disp_fb["seats"][1]["display_name"], "dsh(fallback)")
        self.assertEqual(disp_fb["seats"][1]["parse_state"], "valid-pass")


if __name__ == "__main__":
    unittest.main()
