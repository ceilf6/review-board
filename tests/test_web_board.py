"""Unit tests for the local loopback HTTP review board server, security headers, keepalive, and round projection."""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script

DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict | None = None,
) -> tuple[int, dict[str, str], str]:
    data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with DIRECT_OPENER.open(req, timeout=3.0) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, body


class WebBoardServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_web_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state"
        self.repo = self.base / "repo"
        init_temp_git_repo(self.repo)
        self.reviewer_py = self.base / "reviewer.py"
        self._set_reviewer_items(
            "请求修改",
            "### [R1] 加法函数边界核对\n- 严重度: major\n- 依据: src/app.py:1\n- 影响: 异常\n- 建议: 校验\n\n"
            "### [R2] 变量命名微调\n- 严重度: minor\n- 依据: src/app.py:2\n- 影响: 轻微\n- 建议: 调整",
        )
        self.cfg_path = self.base / "reviewers.json"
        self.cfg_path.write_text(
            json.dumps({
                "default_seats": ["s1"],
                "fallback_seats": [],
                "default_max_retries": 0,
                "seats": {
                    "s1": {
                        "kind": "command",
                        "model": "claude-opus-5-5",
                        "egress": "none",
                        "argv": [sys.executable, str(self.reviewer_py)],
                    }
                },
            }),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        run_board(["serve", "--stop"], state_home=self.state_home, cwd=self.repo)
        self._tmp.cleanup()

    def _set_reviewer_items(self, verdict: str, items_md: str) -> None:
        write_fake_reviewer_script(
            self.reviewer_py,
            f"""
snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)
print(f'## 结论: {verdict}\\n## 快照: {{snap}}\\n')
print({items_md!r})
""",
        )

    def cli(
        self,
        *args: str,
        rc: int = 0,
        session: str | None = "owner-web",
        extra_env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> dict | None:
        env: dict[str, str] = {"REVIEW_BOARD_NO_BROWSER": "1"}
        if session is not None:
            env["CODEX_THREAD_ID"] = session
        if extra_env:
            env.update(extra_env)
        res = run_board(list(args), state_home=self.state_home, cwd=self.repo, extra_env=env, input_text=input_text)
        self.assertEqual(res.returncode, rc, f"args={args}\nstdout={res.stdout}\nstderr={res.stderr}")
        return json.loads(res.stdout) if (rc == 0 and res.stdout.strip().startswith("{")) else None

    @staticmethod
    def _origin_from_board_url(board_url: str) -> tuple[str, int]:
        parsed = urllib.parse.urlparse(board_url)
        assert parsed.hostname == "127.0.0.1" and parsed.port is not None
        return f"http://127.0.0.1:{parsed.port}", parsed.port

    def test_01_open_starts_and_reuses_loopback_server_in_both_modes_without_leaking_secrets(self) -> None:
        op1 = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "auto-web",
            "--author-cli",
            "codex",
            "--author-model",
            "gpt-6.3-astra",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
        )
        assert op1 is not None
        url1 = op1["board_url"]
        base1, port1 = self._origin_from_board_url(url1)
        bid1 = op1["board_id"]
        self.assertEqual(url1, f"{base1}/board/{bid1}")

        # Second board (sessionless attended with gate token) reuses exact same server port
        op2 = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "attended-web",
            "--author-cli",
            "claude",
            "--author-model",
            "claude-opus-5-5",
            "--attended",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session=None,
        )
        assert op2 is not None
        gate_tok = op2["author_gate_token"]
        _, port2 = self._origin_from_board_url(op2["board_url"])
        self.assertEqual(port1, port2)

        # Serve HTML page with strict CSP and two-tier round UI
        st_html, hdrs, html = http_request(url1)
        self.assertEqual(st_html, 200)
        self.assertIn("content-security-policy", hdrs)
        self.assertIn("Review Board", html)

        # Unattended workflow updates projected data without any extra author analysis step
        self.cli("dispatch", bid1, "--poll-interval", "0.05")
        self.cli("collect", bid1)
        vpath = Path(op1["board_dir"]) / "round-01/verdict.md"
        vpath.write_text(
            vpath.read_text(encoding="utf-8")
            .replace("- 裁决: 待填写", "- 裁决: 驳回")
            .replace("- 说明: 待填写", "- 说明: src/app.py:1 自动核实无需改动"),
            encoding="utf-8",
        )
        self.cli("close", bid1)

        st_api, _, body1 = http_request(f"{base1}/api/boards/{bid1}", headers={"X-Review-Board": "1"})
        self.assertEqual(st_api, 200)
        self.assertNotIn("owner-web", body1)
        proj1 = json.loads(body1)
        self.assertEqual(proj1["decision_mode"], "auto")
        self.assertTrue(proj1["closed"])
        self.assertFalse(proj1["editable"])
        self.assertEqual(proj1["cards"][0]["items"][0]["final_verdict"]["decision"], "驳回")

        # Verify sessionless attended board API never leaks `author_gate_token`
        st_api2, _, body2 = http_request(f"{base1}/api/boards/{op2['board_id']}", headers={"X-Review-Board": "1"})
        self.assertEqual(st_api2, 200)
        self.assertNotIn(gate_tok, body2)

    def test_02_security_boundaries_host_origin_custom_header_and_no_release_or_file_endpoints(self) -> None:
        op = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "sec-web",
            "--attended",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
        )
        assert op is not None
        bid = op["board_id"]
        origin, port = self._origin_from_board_url(op["board_url"])
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)

        # 1) Spoofed Host header rejected (DNS rebinding protection)
        code_host, _, _ = http_request(
            f"{origin}/api/boards/{bid}",
            headers={"Host": f"evil.example:{port}", "X-Review-Board": "1"},
        )
        self.assertEqual(code_host, 403)

        # 2) Missing custom header or cross-site Sec-Fetch-Site rejected on GET API
        self.assertEqual(http_request(f"{origin}/api/boards/{bid}")[0], 403)
        self.assertEqual(
            http_request(
                f"{origin}/api/boards/{bid}",
                headers={"X-Review-Board": "1", "Sec-Fetch-Site": "cross-site"},
            )[0],
            403,
        )

        _, _, raw_proj = http_request(f"{origin}/api/boards/{bid}", headers={"X-Review-Board": "1"})
        proj = json.loads(raw_proj)
        draft_url = f"{origin}/api/boards/{bid}/rounds/1/draft"
        valid_payload = {
            "scope": proj["scope"],
            "version": proj["draft"]["version"],
            "choice_updates": {"r01-seat01-R1": "驳回"},
        }

        # 3) POST missing Origin, wrong Origin, cross-site Sec-Fetch-Site, missing X-Review-Board, wrong Content-Type
        self.assertEqual(
            http_request(
                draft_url,
                method="POST",
                headers={"Content-Type": "application/json", "X-Review-Board": "1"},
                json_body=valid_payload,
            )[0],
            403,
        )
        self.assertEqual(
            http_request(
                draft_url,
                method="POST",
                headers={
                    "Origin": "http://evil.example",
                    "Content-Type": "application/json",
                    "X-Review-Board": "1",
                },
                json_body=valid_payload,
            )[0],
            403,
        )
        self.assertEqual(
            http_request(
                draft_url,
                method="POST",
                headers={
                    "Origin": origin,
                    "Sec-Fetch-Site": "cross-site",
                    "Content-Type": "application/json",
                    "X-Review-Board": "1",
                },
                json_body=valid_payload,
            )[0],
            403,
        )
        self.assertEqual(
            http_request(
                draft_url,
                method="POST",
                headers={"Origin": origin, "Content-Type": "application/json"},
                json_body=valid_payload,
            )[0],
            403,
        )
        self.assertEqual(
            http_request(
                draft_url,
                method="POST",
                headers={"Origin": origin, "Content-Type": "text/plain", "X-Review-Board": "1"},
                json_body=valid_payload,
            )[0],
            415,
        )

        # 4) No release, arbitrary file read, or exec endpoints exist
        for forbidden_path in (
            f"/api/boards/{bid}/rounds/1/release",
            f"/api/boards/{bid}/files/src/app.py",
            "/api/exec",
            "/board/../../etc/passwd",
        ):
            st_forb, _, _ = http_request(
                f"{origin}{forbidden_path}",
                method="POST" if "release" in forbidden_path or "exec" in forbidden_path else "GET",
                headers={"Origin": origin, "Content-Type": "application/json", "X-Review-Board": "1"},
                json_body={} if ("release" in forbidden_path or "exec" in forbidden_path) else None,
            )
            self.assertIn(st_forb, (404, 405))

    def test_03_draft_post_shares_state_with_cli_and_rejects_stale_or_frozen_writes(self) -> None:
        op = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "draft-sync",
            "--attended",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
        )
        assert op is not None
        bid = op["board_id"]
        origin, _ = self._origin_from_board_url(op["board_url"])
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)
        self.cli(
            "analyze",
            bid,
            "--round",
            "1",
            input_text=json.dumps({
                "groups": [
                    {
                        "item_ids": ["r01-seat01-R1"],
                        "title": "加法函数边界核对",
                        "verification": "已核对 src/app.py",
                        "recommended_decision": "驳回",
                        "recommendation_note": "上游保证类型",
                        "snippets": [{"path": "src/app.py", "start_line": 1, "end_line": 2}],
                    }
                ]
            }),
        )

        post_headers = {
            "Origin": origin,
            "Content-Type": "application/json",
            "X-Review-Board": "1",
        }
        proj = json.loads(http_request(f"{origin}/api/boards/{bid}", headers={"X-Review-Board": "1"})[2])
        draft_url = f"{origin}/api/boards/{bid}/rounds/1/draft"
        v0 = proj["draft"]["version"]
        scope0 = proj["scope"]

        # Valid web save increments version and is visible to CLI `draft`
        st1, _, resp1 = http_request(
            draft_url,
            method="POST",
            headers=post_headers,
            json_body={
                "scope": scope0,
                "version": v0,
                "choice_updates": {"r01-seat01-R1": "采纳"},
                "note_updates": {"r01-seat01-R2": "先留备注"},
            },
        )
        self.assertEqual(st1, 200, resp1)
        v1 = json.loads(resp1)["version"]
        self.assertEqual(v1, v0 + 1)

        cli_dr = self.cli("draft", bid, "--round", "1")
        assert cli_dr is not None
        self.assertEqual(cli_dr["draft"]["version"], v1)
        self.assertEqual(cli_dr["items"]["r01-seat01-R1"]["state"], "selected")
        self.assertEqual(cli_dr["items"]["r01-seat01-R1"]["choice"], "采纳")
        self.assertEqual(cli_dr["items"]["r01-seat01-R2"]["state"], "note_only")

        # Stale page write (using old v0) rejected with 409 Conflict
        st_stale, _, _ = http_request(
            draft_url,
            method="POST",
            headers=post_headers,
            json_body={"scope": scope0, "version": v0, "choice_updates": {"r01-seat01-R1": "驳回"}},
        )
        self.assertEqual(st_stale, 409)

        # Stale scope write (mismatched analysis_version) rejected with 409 Conflict
        st_bad_scope, _, _ = http_request(
            draft_url,
            method="POST",
            headers=post_headers,
            json_body={
                "scope": {**scope0, "analysis_version": 99},
                "version": v1,
                "choice_updates": {"r01-seat01-R1": "驳回"},
            },
        )
        self.assertEqual(st_bad_scope, 409)

        # Release via CLI freezes draft; subsequent web POST rejected with 409 Conflict
        self.cli("release", bid, "--round", "1", "--draft-version", str(v1), "--analysis-version", "1")
        st_frozen, _, _ = http_request(
            draft_url,
            method="POST",
            headers=post_headers,
            json_body={"scope": scope0, "version": v1, "choice_updates": {"r01-seat01-R1": "驳回"}},
        )
        self.assertEqual(st_frozen, 409)

    def test_04_historical_rounds_readonly_and_preserve_snippets_after_worktree_cleanup(self) -> None:
        op_r1 = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "hist-web",
            "--attended",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
        )
        assert op_r1 is not None
        bid = op_r1["board_id"]
        bdir = Path(op_r1["board_dir"])
        wt_r1 = Path(op_r1["snapshot_worktree"])
        origin, _ = self._origin_from_board_url(op_r1["board_url"])
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)
        self.cli(
            "analyze",
            bid,
            "--round",
            "1",
            input_text=json.dumps({
                "groups": [
                    {
                        "item_ids": ["r01-seat01-R1"],
                        "title": "第 1 轮问题",
                        "verification": "核对源码第一行",
                        "recommended_decision": "采纳",
                        "recommendation_note": "补充入参校验",
                        "snippets": [{"path": "src/app.py", "start_line": 1, "end_line": 2}],
                    }
                ]
            }),
        )
        dr1 = self.cli("draft", bid, "--round", "1", "--note", "r01-seat01-R1=第一轮用户备注")
        assert dr1 is not None
        self.cli("release", bid, "--round", "1", "--draft-version", str(dr1["draft"]["version"]), "--analysis-version", "1")
        vpath1 = bdir / "round-01/verdict.md"
        vpath1.write_text(
            vpath1.read_text(encoding="utf-8").replace("- 说明: 待填写", "- 说明: src/app.py:1 已修复"),
            encoding="utf-8",
        )
        self.cli("close", bid)
        self.assertFalse(wt_r1.exists())

        # Open Round 2 with passing reviewer
        write_fake_reviewer_script(
            self.reviewer_py,
            r"""
snap = re.search(r'snapshot_id:\s*(\S+)', sys.stdin.read()).group(1)
print(f'## 结论: 通过\n## 快照: {snap}')
""",
        )
        self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "hist-web",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
        )
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)

        # Default live endpoint shows Round 2 + summary of rounds [1, 2]
        live = json.loads(http_request(f"{origin}/api/boards/{bid}", headers={"X-Review-Board": "1"})[2])
        self.assertEqual(live["round"], 2)
        self.assertEqual([r["round"] for r in live["rounds"]], [1, 2])
        self.assertTrue(live["rounds"][0]["closed"])
        self.assertFalse(live["rounds"][1]["closed"])

        # Historical Round 1 endpoint preserves archived code snippet, target plan, note, and final verdict
        r1 = json.loads(http_request(f"{origin}/api/boards/{bid}/rounds/1", headers={"X-Review-Board": "1"})[2])
        self.assertEqual(r1["round"], 1)
        self.assertTrue(r1["closed"])
        self.assertFalse(r1["editable"])
        self.assertIn("Theme Plan", r1["target"]["content"])
        self.assertIn("def add(a: int, b: int)", r1["cards"][0]["snippets"][0]["content"])
        self.assertEqual(r1["cards"][0]["items"][0]["note"], "第一轮用户备注")
        self.assertEqual(r1["cards"][0]["items"][0]["final_verdict"]["decision"], "采纳")

        # Historical Round 1 draft write rejected with 409
        st_old_round, _, _ = http_request(
            f"{origin}/api/boards/{bid}/rounds/1/draft",
            method="POST",
            headers={"Origin": origin, "Content-Type": "application/json", "X-Review-Board": "1"},
            json_body={"scope": r1["scope"], "version": r1["draft"]["version"], "choice_updates": {"r01-seat01-R1": "驳回"}},
        )
        self.assertEqual(st_old_round, 409)

    def test_05_keepalive_during_active_round_idle_exit_and_preferred_port_reuse_or_fallback(self) -> None:
        idle_env = {"REVIEW_BOARD_WEB_IDLE_SEC": "1.2"}
        op = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "idle-web",
            "--attended",
            "--require-clean",
            "2",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            extra_env=idle_env,
        )
        assert op is not None
        bid = op["board_id"]
        origin1, port1 = self._origin_from_board_url(op["board_url"])

        # Active unclosed round keeps server alive past idle timeout without any HTTP requests!
        time.sleep(1.8)
        self.assertEqual(http_request(f"{origin1}/api/health")[0], 200)

        # Finish and close Round 1 -> server should idle-exit after ~1.2s of inactivity
        write_fake_reviewer_script(
            self.reviewer_py,
            r"""
snap = re.search(r'snapshot_id:\s*(\S+)', sys.stdin.read()).group(1)
print(f'## 结论: 通过\n## 快照: {snap}')
""",
        )
        self.cli("dispatch", bid, "--poll-interval", "0.05", extra_env=idle_env)
        self.cli("collect", bid, extra_env=idle_env)
        self.cli("close", bid, extra_env=idle_env)

        deadline = time.monotonic() + 5.0
        exited = False
        while time.monotonic() < deadline:
            time.sleep(0.3)
            try:
                http_request(f"{origin1}/api/health")
            except OSError:
                exited = True
                break
        self.assertTrue(exited, "Expected idle server to exit after all rounds closed")

        # Reopening Round 2 reuses `preferred_port` (port1) and recovers Round 1 data!
        op_r2 = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "idle-web",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            extra_env=idle_env,
        )
        assert op_r2 is not None
        origin2, port2 = self._origin_from_board_url(op_r2["board_url"])
        self.assertEqual(port2, port1)
        r1_recovered = json.loads(http_request(f"{origin2}/api/boards/{bid}/rounds/1", headers={"X-Review-Board": "1"})[2])
        self.assertEqual(r1_recovered["round"], 1)

        # Stop server, occupy `port1` with a dummy socket, verify restart falls back to a new port!
        self.cli("serve", "--stop")
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(blocker.close)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", port1))
        blocker.listen(1)

        srv_new = self.cli("serve", "--board", bid)
        assert srv_new is not None
        _, port3 = self._origin_from_board_url(srv_new["board_url"])
        self.assertNotEqual(port3, port1)

    def test_06_web_server_failure_degrades_gracefully_in_both_modes(self) -> None:
        write_fake_reviewer_script(
            self.reviewer_py,
            r"""
snap = re.search(r'snapshot_id:\s*(\S+)', sys.stdin.read()).group(1)
print(f'## 结论: 通过\n## 快照: {snap}\n### [R1] 小建议\n- 严重度: minor\n- 依据: src/app.py:1\n- 影响: 轻微\n- 建议: 微调')
""",
        )
        no_web = {"REVIEW_BOARD_DISABLE_WEB": "1"}

        # Auto mode succeeds completely when web server is unavailable
        op_a = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "degraded-auto",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            extra_env=no_web,
        )
        assert op_a is not None
        self.assertIsNone(op_a["board_url"])
        self.cli("dispatch", op_a["board_id"], "--poll-interval", "0.05", extra_env=no_web)
        self.cli("collect", op_a["board_id"], extra_env=no_web)
        self.assertTrue(self.cli("close", op_a["board_id"], extra_env=no_web)["converged"])

        # Attended mode proceeds cleanly via chat/CLI when web server is unavailable
        op_h = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "degraded-attended",
            "--attended",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            extra_env=no_web,
        )
        assert op_h is not None
        self.assertIsNone(op_h["board_url"])
        hbid = op_h["board_id"]
        self.cli("dispatch", hbid, "--poll-interval", "0.05", extra_env=no_web)
        self.cli("collect", hbid, extra_env=no_web)
        self.cli("analyze", hbid, "--round", "1", input_text=json.dumps({"groups": []}), extra_env=no_web)
        dr = self.cli("draft", hbid, "--round", "1", extra_env=no_web)
        assert dr is not None
        self.cli(
            "release",
            hbid,
            "--round",
            "1",
            "--draft-version",
            str(dr["draft"]["version"]),
            "--analysis-version",
            "1",
            extra_env=no_web,
        )
        self.assertTrue(self.cli("close", hbid, extra_env=no_web)["converged"])

    def test_07_mixed_optional_first_group_projection_and_code_fingerprint_reload(self) -> None:
        op = self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "mixed-group-web",
            "--attended",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
        )
        assert op is not None
        bid = op["board_id"]
        origin, port1 = self._origin_from_board_url(op["board_url"])
        self.cli("dispatch", bid, "--poll-interval", "0.05")
        self.cli("collect", bid)

        # Put minor (optional) item R2 FIRST and major (finding) item R1 SECOND in a merged root-cause group
        self.cli(
            "analyze",
            bid,
            "--round",
            "1",
            input_text=json.dumps({
                "groups": [
                    {
                        "item_ids": ["r01-seat01-R2", "r01-seat01-R1"],
                        "title": "同根因合并（minor 在前、major 在后）",
                        "verification": "两处指向同一边界条件",
                        "recommended_decision": "采纳",
                        "recommendation_note": "统一修复",
                    }
                ]
            }),
        )

        st_proj, _, raw_proj = http_request(f"{origin}/api/boards/{bid}", headers={"X-Review-Board": "1"})
        self.assertEqual(st_proj, 200)
        proj = json.loads(raw_proj)
        self.assertEqual(len(proj["cards"]), 1)
        card0 = proj["cards"][0]
        self.assertEqual(card0["entry_kind"], "finding")
        self.assertEqual(card0["severity"], "major")
        self.assertEqual(card0["item_ids"], ["r01-seat01-R1", "r01-seat01-R2"])

        # Mapped POST for mixed [finding, optional] group ("不触达" on finding + "归档" on optional) succeeds and releases cleanly
        st_post, _, raw_saved = http_request(
            f"{origin}/api/boards/{bid}/rounds/1/draft",
            method="POST",
            headers={"Origin": origin, "Content-Type": "application/json", "X-Review-Board": "1"},
            json_body={
                "scope": proj["scope"],
                "version": proj["draft"]["version"],
                "choice_updates": {"r01-seat01-R1": "不触达", "r01-seat01-R2": "归档"},
                "reason_updates": {"r01-seat01-R1": "无可达代码路径"},
            },
        )
        self.assertEqual(st_post, 200, raw_saved)
        saved_ver = json.loads(raw_saved)["version"]
        rel = self.cli("release", bid, "--round", "1", "--draft-version", str(saved_ver), "--analysis-version", "1")
        assert rel is not None and rel["released"]

        # Verify health endpoint exposes code_fingerprint and HTML avoids unconditional 64KiB keepalive & guards IME/focus
        st_health, _, raw_health = http_request(f"{origin}/api/health")
        self.assertEqual(st_health, 200)
        health = json.loads(raw_health)
        fp1 = health.get("code_fingerprint")
        pid1 = health.get("pid")
        self.assertTrue(fp1)

        _, _, html = http_request(op["board_url"])
        self.assertNotIn("keepalive: true", html)
        self.assertIn("compositionstart", html)
        self.assertIn("lastStateSignature", html)
        self.assertEqual(port1, health["port"])

        # Simulate stale running server fingerprint on any rb_lib module (e.g. parser.py) -> ensure_board_server reloads daemon
        parser_path = Path(__file__).resolve().parents[1] / "scripts/rb_lib/parser.py"
        orig_stat = parser_path.stat()
        try:
            os.utime(parser_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns + 1_000_000_000))
            srv_reloaded = self.cli("serve", "--board", bid)
            assert srv_reloaded is not None
            self.assertFalse(srv_reloaded["reused"])
            self.assertNotEqual(srv_reloaded["pid"], pid1)
            _, port_reloaded = self._origin_from_board_url(srv_reloaded["board_url"])
            self.assertEqual(port_reloaded, port1)
        finally:
            os.utime(parser_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

        # Unknown board returns uniform `not_found` 404 error without leaking registration state
        st_404, _, raw_404 = http_request(f"{origin}/api/boards/deadbeef", headers={"X-Review-Board": "1"})
        self.assertEqual(st_404, 404)
        self.assertEqual(json.loads(raw_404).get("error"), "not_found")

        # Privacy-blocked round projects `privacy_blocked=True` and `round_status='aborted:privacy'`
        vpath = Path(op["board_dir"]) / "round-01/verdict.md"
        vpath.write_text(
            vpath.read_text(encoding="utf-8").replace("- 说明: 待填写", "- 说明: src/app.py:1 边界不触达"),
            encoding="utf-8",
        )
        self.cli("close", bid)
        secret_plan = self.repo / "site/sessions/plans/2026-11-28-theme-switching.md"
        secret_plan.write_text("# Plan\nDEPLOY_" + "HOST=" + "198.18" + ".0.42\n", encoding="utf-8")
        self.cli(
            "open",
            "site/sessions/plans/2026-11-28-theme-switching.md",
            "--id",
            "mixed-group-web",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            rc=2,
        )
        st_priv, _, raw_priv = http_request(f"{origin}/api/boards/{bid}", headers={"X-Review-Board": "1"})
        self.assertEqual(st_priv, 200)
        priv_proj = json.loads(raw_priv)
        self.assertEqual(priv_proj["round"], 2)
        self.assertFalse(priv_proj["ready"])
        self.assertTrue(priv_proj["privacy_blocked"])
        self.assertEqual(priv_proj["round_status"], "aborted:privacy")


if __name__ == "__main__":
    unittest.main()
