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


CLASH_FIXTURE_PATH = Path.home() / "Desktop/workspace/_private-clash-verge/shell/tests/mmdb_fixture.py"


def load_local_mmdb_fixture():
    if not CLASH_FIXTURE_PATH.is_file():
        return None
    spec = importlib.util.spec_from_file_location("mmdb_fixture", CLASH_FIXTURE_PATH)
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

        # Simulated Codex CLI that wakes the idle author thread upon `queue --thread <id> --message <m> --resume`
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
# Simulate awakened Codex session autonomously running `collect` with its own session ID
env = os.environ.copy()
env['CODEX_THREAD_ID'] = thread_id
res = subprocess.run([{sys.executable!r}, {str(BOARD_PY)!r}, 'collect', bid], env=env, check=True)
""",
        )

        passer = write_fake_reviewer_script(
            self.base / "pass6.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        cfg = self.base / "cfg6.json"
        cfg.write_text(json.dumps({
            "default_seats": ["agy_sim"],
            "fallback_seats": [],
            "seats": {"agy_sim": {"kind": "command", "model": "gemini-4-carbon-high", "egress": "none", "argv": [sys.executable, str(passer)]}},
        }), encoding="utf-8")

        o = json.loads(run_board(
            [
                "open",
                "site/sessions/plans/2026-11-28-theme-switching.md",
                "--author-cli", "codex",
                "--author-model", "gpt-6.2-astra",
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

        # Without any human command after dispatch, collect already ran and recorded consumed_by!
        rdata = json.loads((bdir / "round-01/round.json").read_text(encoding="utf-8"))
        self.assertIsNotNone(rdata["consumed_by"])
        self.assertEqual(rdata["consumed_by"]["cli"], "codex")
        self.assertEqual(rdata["consumed_by"]["session"], session_uuid)
        self.assertTrue((bdir / "round-01/inbox.md").is_file())

        # Competing second author session trying to consume the same round MUST fail
        competing = run_board(
            ["collect", bid, "--author-cli", "codex", "--author-session", "intruder-session-000"],
            state_home=self.state_home,
            cwd=self.repo,
        )
        self.assertEqual(competing.returncode, 2)

    def test_09_egress_failure_blocks_without_starting_cli_and_captures_stderr_reason(self) -> None:
        """§11.9: 出口校验不达标（机房出口/纯净度不合格）时席位记 blocked:egress、真 CLI 从未启动、且 egress 日志含 stderr 失败阶段与原因。"""
        canary = self.base / "cli_must_never_run.marker"
        never_cli = write_fake_reviewer_script(
            self.base / "never_cli.py",
            f"open({str(canary)!r}, 'w').write('RAN'); print('should not happen')",
        )

        # 1. Hermetic portable wrapper test (always runs in both CI and local)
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
            "fallback_seats": [],
            "seats": {
                "codex": {
                    "kind": "command",
                    "model": "gpt-6.2-astra",
                    "egress": "run_with_proxy",
                    "argv": [sys.executable, str(never_cli)],
                }
            },
        }), encoding="utf-8")

        o = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--author-model", "claude-opus-4-6", "--reviewers-config", str(cfg)],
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

        # 2. When local _private-clash-verge mmdb_fixture.py is present, run against the REAL proxy_check.py too!
        mod = load_local_mmdb_fixture()
        if mod is not None:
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
                plan2 = self.repo / "site/sessions/plans/real-mmdb.md"
                plan2.write_text("# Real MMDB Datacenter Block Test\n", encoding="utf-8")
                o2 = json.loads(run_board(
                    ["open", str(plan2), "--author-model", "claude-opus-4-6", "--reviewers-config", str(cfg)],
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
                self.assertIn("机房", egress_log2)

    def test_14_inherited_run_with_proxy_backend_google_and_bash_env_are_stripped(self) -> None:
        """§11.14: 父环境带 RUN_WITH_PROXY_BACKEND=google 与 BASH_ENV 时派发 codex 席位，子进程剥离生效并按 codex 识别。"""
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
open(out_file, 'w', encoding='utf-8').write(f'## 结论: 通过\\n## 快照: {{snap}}\\n')
""",
        )

        # Wrapper checking transparent shell unwrap & absence of RUN_WITH_PROXY_BACKEND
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
            "fallback_seats": [],
            "seats": {"codex": {"kind": "codex", "cli": str(fake_codex), "model": "gpt-6.2-astra", "egress": "run_with_proxy"}},
        }), encoding="utf-8")

        o = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--author-model", "claude-opus-4-6", "--reviewers-config", str(cfg)],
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

        # Also verify against real backend_detect.py via ProxySandbox when present locally!
        mod = load_local_mmdb_fixture()
        if mod is not None:
            mmdb_bytes = mod.build_test_mmdb([("198.51.100.0/24", 7018, "AT&T Enterprises, LLC")])
            with mod.make_sandbox(mmdb_bytes=mmdb_bytes) as sb:
                # Stub named literally `codex` so backend_detect.py recognizes exe_name == "codex"
                codex_stub = sb.add_cli_stub(
                    "codex",
                    """
import re, sys
req = sys.stdin.read()
snap = re.search(r'snapshot_id:\\s*(\\S+)', req).group(1)
out_file = sys.argv[sys.argv.index('-o') + 1]
open(out_file, 'w', encoding='utf-8').write(f'## 结论: 通过\\n## 快照: {snap}\\n')
""",
                )
                trace_case = dict(mod.IPINFO_BLOCKED)
                trace_case["routes"] = {
                    "api.openai.com/cdn-cgi/trace": {
                        "body": "ip=198.51.100.12\nloc=US\ncolo=LAX\nh=api.openai.com\n"
                    }
                }
                sb_env = sb.make_env(case=trace_case, extra_env={
                    "REVIEW_BOARD_RWP_SCRIPT": str(mod.WRAPPER),
                    "RUN_WITH_PROXY_EXPECTED_IP": "198.51.100.12",
                    "RUN_WITH_PROXY_BACKEND": "google",
                })
                cfg_real = self.base / "cfg14_real.json"
                cfg_real.write_text(json.dumps({
                    "default_seats": ["codex"],
                    "fallback_seats": [],
                    "seats": {"codex": {"kind": "codex", "cli": str(codex_stub), "model": "gpt-6.2-astra", "egress": "run_with_proxy"}},
                }), encoding="utf-8")
                plan_r = self.repo / "site/sessions/plans/rwp-codex-detect.md"
                plan_r.write_text("# Codex Detect\n", encoding="utf-8")
                o_r = json.loads(run_board(["open", str(plan_r), "--author-model", "claude-opus-4-6", "--reviewers-config", str(cfg_real)], state_home=self.state_home, cwd=self.repo).stdout)
                bid_r = o_r["board_id"]
                run_board(["dispatch", bid_r, "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo, extra_env=sb_env)
                calls = sb.read_calls()
                self.assertTrue(
                    any("api.openai.com/cdn-cgi/trace" in u for u in calls),
                    f"Expected codex trace URL (proving RUN_WITH_PROXY_BACKEND=google was stripped), got {calls}",
                )

    def test_15_reviewer_view_isolation_and_fallback_seat_and_linked_worktree(self) -> None:
        """§11.15 & §3 & §16.2: plan 与 code 模式下可读树均只暴露 input/ + snapshot_wt（不含 reviews/、logs/、.env），且 linked worktree 落主仓、失败自动切 dsh 替补。"""
        (self.repo / ".env").write_text("LOCAL_DUMMY_ENV=isolated_from_snapshot\n", encoding="utf-8")

        # Create a linked development worktree (just like Harness Loop short-lived worktree)
        dev_wt = self.base / "short_lived_worktree"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-b", "feat/iso", str(dev_wt), "main"], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        (dev_wt / "site/sessions/plans").mkdir(parents=True, exist_ok=True)
        (dev_wt / "site/sessions/plans/2026-11-28-theme-switching.md").write_text(
            "# Linked Worktree Plan\nVerify `src/app.py`.\n",
            encoding="utf-8",
        )

        probe_out = self.base / "agy_view_probe.json"
        codex_first = write_fake_reviewer_script(
            self.base / "codex_first.py",
            "snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)\nprint(f'## 结论: 通过\\n## 快照: {snap}')",
        )
        agy_inspector = write_fake_reviewer_script(
            self.base / "agy_inspector.py",
            f"""
time.sleep(0.25)  # Ensure seat-01 has already written reviews/seat-01.md!
add_dirs = []
for i, tok in enumerate(sys.argv):
    if tok == '--add-dir' and i + 1 < len(sys.argv):
        add_dirs.append(sys.argv[i + 1])
cwd = os.getcwd()
visible_files = []
for d in add_dirs:
    for root, _, files in os.walk(d):
        for fn in files:
            visible_files.append(os.path.relpath(os.path.join(root, fn), d))
open({str(probe_out)!r}, 'w', encoding='utf-8').write(json.dumps({{
    'cwd': cwd,
    'add_dirs': add_dirs,
    'visible_files': sorted(visible_files),
}}, ensure_ascii=False))
req_file = os.path.join(add_dirs[0], 'request.md')
snap = re.search(r'snapshot_id:\\s*(\\S+)', open(req_file, encoding='utf-8').read()).group(1)
print(json.dumps({{'status': 'SUCCESS', 'structured_output': {{'verdict': '通过', 'snapshot': snap, 'findings': []}}}}, ensure_ascii=False))
""",
        )

        cfg = self.base / "cfg15.json"
        cfg.write_text(json.dumps({
            "default_seats": ["codex_s", "agy_s"],
            "fallback_seats": [],
            "seats": {
                "codex_s": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(codex_first)]},
                "agy_s": {"kind": "agy", "cli": str(agy_inspector), "model": "gemini-4-carbon-high", "egress": "none", "format": "agy-json"},
            },
        }), encoding="utf-8")

        for mode_args in (
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "iso-plan"],
            ["open", "--code", "--base", "main", "--head", "HEAD", "--id", "iso-code"],
        ):
            o = json.loads(run_board(
                [*mode_args, "--author-model", "claude-opus-4-6", "--reviewers-config", str(cfg)],
                state_home=self.state_home,
                cwd=dev_wt,
            ).stdout)
            bdir = Path(o["board_dir"])
            # Board MUST live under main_root (self.repo), NOT short-lived dev_wt!
            self.assertTrue(str(bdir).startswith(str(self.repo)))

            run_board(["dispatch", o["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=dev_wt)
            probe = json.loads(probe_out.read_text(encoding="utf-8"))

            # 1. Can read source file src/app.py in <snapshot_wt>
            self.assertIn("src/app.py", probe["visible_files"])
            # 2. Cannot see reviews/seat-01.md, logs/, egress logs, or main repo's .env inside its exposed directories!
            self.assertFalse(any("seat-01" in f for f in probe["visible_files"]), probe["visible_files"])
            self.assertFalse(any(f.endswith(".env") for f in probe["visible_files"]), probe["visible_files"])
            self.assertNotEqual(Path(probe["cwd"]).resolve(), self.repo.resolve())
            self.assertFalse(any(Path(d).resolve() == self.repo.resolve() for d in probe["add_dirs"]))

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
            "fallback_seats": ["dsh"],
            "seats": {
                "codex_429": {"kind": "command", "model": "gpt-6.2-astra", "egress": "none", "argv": [sys.executable, str(rate_limited)]},
                "dsh": {"kind": "dsh", "cli": str(dsh_fallback), "model": "deepseek-flash", "egress": "none"},
            },
        }), encoding="utf-8")

        o_fb = json.loads(run_board(
            ["open", "site/sessions/plans/2026-11-28-theme-switching.md", "--id", "fb-test", "--author-model", "claude-opus-4-6", "--reviewers-config", str(cfg_fb)],
            state_home=self.state_home,
            cwd=self.repo,
        ).stdout)
        disp_fb = json.loads(run_board(["dispatch", o_fb["board_id"], "--poll-interval", "0.05"], state_home=self.state_home, cwd=self.repo).stdout)
        self.assertEqual(len(disp_fb["seats"]), 2)
        self.assertEqual(disp_fb["seats"][1]["display_name"], "dsh(fallback)")
        self.assertEqual(disp_fb["seats"][1]["parse_state"], "valid-pass")


if __name__ == "__main__":
    unittest.main()
