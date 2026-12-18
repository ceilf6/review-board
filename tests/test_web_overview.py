"""TDD tests for local review board overview (/board), workspace grouping, siblings bar, and preferred port."""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request

from scripts.rb_lib.locks import atomic_write_json, read_json, try_file_lock
from scripts.rb_lib import web_projection, web_server
from scripts.rb_lib.web_projection import WebBoardNotFoundError, build_board_round_payload
from tests.test_board_core import init_temp_git_repo, run_board, write_fake_reviewer_script
from tests.test_web_board import http_request


class WebOverviewProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_overview_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state"
        self.repo_a = self.base / "team-alpha"
        self.repo_b = self.base / "team-beta"
        init_temp_git_repo(self.repo_a)
        init_temp_git_repo(self.repo_b)

        self.wt_a = self.base / "worktrees" / "alpha-feat"
        self.wt_a.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-C", str(self.repo_a), "worktree", "add", "-b", "feat/alpha", str(self.wt_a)],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        (self.wt_a / "src/app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b + 0\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.wt_a), "add", "src/app.py"], check=True)
        subprocess.run(
            ["git", "-C", str(self.wt_a), "commit", "-m", "feat: alpha change"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        self.reviewer_py = self.base / "reviewer.py"
        self._set_reviewer("请求修改", "### [R1] 需核实边界\n- 严重度: major\n- 依据: src/app.py:1\n- 影响: 错误\n- 建议: 修复")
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
        run_board(["serve", "--stop"], state_home=self.state_home, cwd=self.repo_a)
        self._tmp.cleanup()

    def _set_reviewer(self, verdict: str, body: str = "") -> None:
        write_fake_reviewer_script(
            self.reviewer_py,
            f"""
snap = re.search(r'snapshot_id:\\s*(\\S+)', sys.stdin.read()).group(1)
print(f'## 结论: {verdict}\\n## 快照: {{snap}}')
if {bool(body)!r}:
    print({body!r})
""",
        )

    def cli(
        self,
        *args: str,
        cwd: Path | None = None,
        rc: int = 0,
        session: str | None = "sess-alpha-secret",
        extra_env: dict[str, str] | None = None,
        input_text: str | None = None,
    ) -> dict | None:
        env: dict[str, str] = {"REVIEW_BOARD_NO_BROWSER": "1", "REVIEW_BOARD_DISABLE_WEB": "1"}
        if session is not None:
            env["CODEX_THREAD_ID"] = session
        if extra_env:
            env.update(extra_env)
        res = run_board(
            list(args),
            state_home=self.state_home,
            cwd=cwd or self.repo_a,
            extra_env=env,
            input_text=input_text,
        )
        self.assertEqual(res.returncode, rc, f"args={args}\nstdout={res.stdout}\nstderr={res.stderr}")
        return json.loads(res.stdout) if (rc == 0 and res.stdout.strip().startswith("{")) else None

    def test_01_index_projection_decoupled_from_env_and_projects_activity_states_and_sessions(self) -> None:
        # 1) Repo B: passing converged archived board
        self._set_reviewer("通过", "")
        op_b = self.cli(
            "open",
            "docs/sessions/plans/input-validation.md",
            "--id",
            "beta-plan",
            "--author-cli",
            "codex",
            "--author-model",
            "gpt-6.3-astra",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            cwd=self.repo_b,
            session="sess-beta-only",
        )
        assert op_b is not None
        bid_b = op_b["board_id"]
        self.cli("dispatch", bid_b, "--poll-interval", "0.05", cwd=self.repo_b, session="sess-beta-only")
        self.cli("collect", bid_b, cwd=self.repo_b, session="sess-beta-only")
        self.cli("close", bid_b, cwd=self.repo_b, session="sess-beta-only")

        # 2) Repo A Board 1: archived plan board (settled without extra round -> converged=False)
        self._set_reviewer("请求修改", "### [R1] 方案边界\n- 严重度: major\n- 依据: §1\n- 影响: 偏差\n- 建议: 补充")
        op_a1 = self.cli(
            "open",
            "docs/sessions/plans/input-validation.md",
            "--id",
            "alpha-plan",
            "--author-cli",
            "codex",
            "--author-model",
            "gpt-6.3-astra",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            cwd=self.repo_a,
            session="sess-alpha-secret",
        )
        assert op_a1 is not None
        bid_a1 = op_a1["board_id"]
        self.cli("dispatch", bid_a1, "--poll-interval", "0.05", cwd=self.repo_a)
        self.cli("collect", bid_a1, cwd=self.repo_a)
        v1 = Path(op_a1["board_dir"]) / "round-01/verdict.md"
        v1.write_text(
            v1.read_text(encoding="utf-8")
            .replace("- 裁决: 待填写", "- 裁决: 采纳")
            .replace("- 说明: 待填写", "- 说明: 已在方案 §2 补充"),
            encoding="utf-8",
        )
        self.cli("close", bid_a1, cwd=self.repo_a)

        # 3) Repo A Board 2: code review opened from linked worktree `self.wt_a`, attended mode, sealed in staging (no collect yet!)
        op_a2 = self.cli(
            "open",
            "--code",
            "--base",
            "HEAD~1",
            "--head",
            "HEAD",
            "--id",
            "alpha-code-wt",
            "--attended",
            "--author-cli",
            "codex",
            "--author-model",
            "gpt-6.3-astra",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            cwd=self.wt_a,
            session="sess-alpha-secret",
        )
        assert op_a2 is not None
        bid_a2 = op_a2["board_id"]
        self.cli("dispatch", bid_a2, "--poll-interval", "0.05", cwd=self.wt_a)

        # 4) Repo A Board 3: unsealed board with singleton session (pending -> running -> unsealed timeout fallback)
        op_a3 = self.cli(
            "open",
            "docs/sessions/plans/input-validation.md",
            "--id",
            "alpha-extra",
            "--author-cli",
            "claude",
            "--author-model",
            "claude-opus-5-5",
            "--attended",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            cwd=self.repo_a,
            session=None,
        )
        assert op_a3 is not None
        bid_a3 = op_a3["board_id"]
        gate_tok_a3 = op_a3["author_gate_token"]

        # Point REVIEW_BOARD_HOME at an unrelated empty directory to prove pure `state_root` decoupling (R2)
        unrelated_home = self.base / "unrelated-empty-home"
        unrelated_home.mkdir(parents=True, exist_ok=True)
        with patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(unrelated_home)}, clear=False):
            idx = web_projection.build_boards_index_payload(self.state_home)

        serialized = json.dumps(idx, ensure_ascii=False)
        self.assertNotIn("sess-alpha-secret", serialized)
        self.assertNotIn("sess-beta-only", serialized)
        self.assertNotIn(gate_tok_a3, serialized)

        self.assertEqual(idx["totals"], {
            "workspaces": 2,
            "boards": 4,
            "awaiting_release": 1,
            "active": 1,
            "archived": 2,
        })
        ws_a, ws_b = idx["workspaces"]
        self.assertEqual(ws_a["repo_root"], str(self.repo_a.resolve()))
        self.assertEqual(ws_a["activity_state"], "awaiting_release")
        self.assertEqual(ws_a["primary_board_id"], bid_a2)
        self.assertEqual(ws_b["repo_root"], str(self.repo_b.resolve()))
        self.assertEqual(ws_b["activity_state"], "archived")
        self.assertEqual(ws_b["boards"][0]["status_label"], "已收敛 · 共 1 轮")
        self.assertEqual(ws_b["boards"][0]["session_group"], "")

        by_id_a = {b["board_id"]: b for b in ws_a["boards"]}
        self.assertEqual(by_id_a[bid_a1]["activity_state"], "archived")
        self.assertEqual(by_id_a[bid_a1]["status_label"], "已结算 · 共 1 轮")
        self.assertEqual(by_id_a[bid_a1]["worktree_label"], "")
        self.assertEqual(by_id_a[bid_a1]["session_group"], "S1")

        self.assertEqual(by_id_a[bid_a2]["activity_state"], "awaiting_release")
        self.assertEqual(by_id_a[bid_a2]["status_label"], "待把关 · 第 1 轮")
        self.assertEqual(by_id_a[bid_a2]["worktree_label"], "alpha-feat")
        self.assertEqual(by_id_a[bid_a2]["session_group"], "S1")
        self.assertEqual(by_id_a[bid_a2]["seats_done"], 1)
        self.assertEqual(by_id_a[bid_a2]["seats_total"], 1)

        self.assertEqual(by_id_a[bid_a3]["activity_state"], "active")
        self.assertEqual(by_id_a[bid_a3]["status_label"], "待派发 · 第 1 轮")
        self.assertEqual(by_id_a[bid_a3]["session_group"], "")

        # Verify unsealed running and unsealed failed/timeout fallback labels on bid_a3
        r3_file = Path(op_a3["board_dir"]) / "round-01/round.json"
        r3_meta = read_json(r3_file)
        r3_meta["seats"][0]["status"] = "running"
        atomic_write_json(r3_file, r3_meta)
        idx_run = web_projection.build_boards_index_payload(self.state_home)
        b3_run = {b["board_id"]: b for b in idx_run["workspaces"][0]["boards"]}[bid_a3]
        self.assertEqual(b3_run["status_label"], "评审中 · 第 1 轮 (0/1)")

        r3_meta["seats"][0]["status"] = "timeout"
        atomic_write_json(r3_file, r3_meta)
        idx_unsealed = web_projection.build_boards_index_payload(self.state_home)
        b3_unsealed = {b["board_id"]: b for b in idx_unsealed["workspaces"][0]["boards"]}[bid_a3]
        self.assertEqual(b3_unsealed["status_label"], "未封轮 · 第 1 轮 (0/1)")

        # Set stale registry timestamps on bid_a2 & bid_a3 so lifecycle `release.released_at` deterministically wins
        reg_path = self.state_home / "boards.json"
        reg_data = read_json(reg_path)
        reg_data["boards"][bid_a2]["updated_at"] = "2026-01-01T00:00:00Z"
        reg_data["boards"][bid_a3]["updated_at"] = "2026-01-01T00:00:05Z"
        atomic_write_json(reg_path, reg_data)
        b3_file = Path(op_a3["board_dir"]) / "board.json"
        b3_meta = read_json(b3_file)
        b3_meta["created_at"] = "2026-01-01T00:00:05Z"
        b3_meta["updated_at"] = "2026-01-01T00:00:05Z"
        atomic_write_json(b3_file, b3_meta)
        r3_meta["created_at"] = "2026-01-01T00:00:05Z"
        atomic_write_json(r3_file, r3_meta)

        # Release bid_a2 -> transitions from `awaiting_release` to `active` ("已放行执行中 · 第 1 轮")
        self.cli("collect", bid_a2, cwd=self.wt_a)
        dr_a2 = self.cli("draft", bid_a2, "--round", "1", "--set", "r01-seat01-R1=驳回", cwd=self.wt_a)
        assert dr_a2 is not None
        self.cli("release", bid_a2, "--round", "1", "--draft-version", str(dr_a2["draft"]["version"]), cwd=self.wt_a)
        with patch.dict(os.environ, {"REVIEW_BOARD_HOME": str(unrelated_home)}, clear=False):
            idx_rel = web_projection.build_boards_index_payload(self.state_home)
        ws_a_rel = idx_rel["workspaces"][0]
        by_id_rel = {b["board_id"]: b for b in ws_a_rel["boards"]}
        self.assertEqual(by_id_rel[bid_a2]["activity_state"], "active")
        self.assertEqual(by_id_rel[bid_a2]["status_label"], "已放行执行中 · 第 1 轮")
        # Timestamp in round.json (`release.released_at`) is newer than stale registry entry & bid_a3, so primary_board_id picks bid_a2
        self.assertGreater(by_id_rel[bid_a2]["updated_at"], "2026-01-01T00:00:05Z")
        self.assertEqual(ws_a_rel["primary_board_id"], bid_a2)

    def test_02_siblings_parity_unsealed_symlink_missing_repo_root_and_lock_discipline(self) -> None:
        self._set_reviewer("通过", "")
        op1 = self.cli(
            "open",
            "docs/sessions/plans/input-validation.md",
            "--id",
            "sib-plan",
            "--author-cli",
            "codex",
            "--author-model",
            "gpt-6.3-astra",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            session="shared-sib-sess",
        )
        assert op1 is not None
        bid1 = op1["board_id"]
        self.cli("dispatch", bid1, "--poll-interval", "0.05", session="shared-sib-sess")
        self.cli("collect", bid1, session="shared-sib-sess")
        self.cli("close", bid1, session="shared-sib-sess")

        # Second board remains unsealed (`ready=False`)
        op2 = self.cli(
            "open",
            "--code",
            "--base",
            "HEAD~1",
            "--head",
            "HEAD",
            "--id",
            "sib-code",
            "--author-cli",
            "codex",
            "--author-model",
            "gpt-6.3-astra",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
            cwd=self.wt_a,
            session="shared-sib-sess",
        )
        assert op2 is not None
        bid2 = op2["board_id"]

        # Rewrite registry path of bid1 through a symlink AND strip `repo_root` from bid2's board.json
        sym_link = self.base / "sym-sib-plan"
        sym_link.symlink_to(Path(op1["board_dir"]))
        reg_path = self.state_home / "boards.json"
        reg = read_json(reg_path)
        reg["boards"][bid1]["path"] = str(sym_link)
        reg["boards"][bid2]["created_at"] = "2099-01-01T00:00:01Z"
        atomic_write_json(reg_path, reg)

        b2_json = Path(op2["board_dir"]) / "board.json"
        b2_meta = read_json(b2_json)
        del b2_meta["repo_root"]
        b2_meta["created_at"] = "2099-01-01T00:00:01Z"
        atomic_write_json(b2_json, b2_meta)

        idx = web_projection.build_boards_index_payload(self.state_home)
        det_unsealed = build_board_round_payload(self.state_home, bid2)
        det_sealed = build_board_round_payload(self.state_home, bid1)

        self.assertFalse(det_unsealed["ready"])
        self.assertTrue(det_sealed["ready"])
        self.assertEqual(det_unsealed["repo_root"], str(self.repo_a.resolve()))
        self.assertEqual(det_unsealed["repo_name"], "team-alpha")
        self.assertEqual(det_unsealed["worktree_label"], "alpha-feat")
        self.assertEqual(det_unsealed["session_group"], "S1")

        expected_keys = {
            "board_id", "alias", "kind", "repo_root", "repo_name", "worktree_label",
            "session_group", "decision_mode", "current_round", "converged",
            "activity_state", "round_status", "status_label", "seats_done",
            "seats_total", "created_at", "updated_at",
        }
        idx_boards = idx["workspaces"][0]["boards"]
        self.assertEqual([b["board_id"] for b in idx_boards], [bid1, bid2])
        for item in idx_boards:
            self.assertEqual(set(item.keys()), expected_keys)
        self.assertEqual(det_unsealed["siblings"], idx_boards)
        self.assertEqual(det_sealed["siblings"], idx_boards)

        # Verify `.registry.lock` is completely released after calls
        with try_file_lock(self.state_home / ".registry.lock"):
            pass

        # Verify `anchor_pair is None` fallback does not raise TypeError
        fb_res = web_projection._collect_repo_boards(
            self.state_home,
            anchor_board_id="deadbeef",
            fallback_repo_root=str(self.repo_a.resolve()),
        )
        self.assertEqual([b["board_id"] for b in fb_res[str(self.repo_a.resolve())]], [bid1, bid2])

    def test_03_fault_isolation_corrupt_siblings_anchors_and_registry(self) -> None:
        self._set_reviewer("通过", "")
        op_ok = self.cli(
            "open",
            "docs/sessions/plans/input-validation.md",
            "--id",
            "healthy-board",
            "--author-cli",
            "codex",
            "--author-model",
            "gpt-6.3-astra",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
        )
        assert op_ok is not None
        bid_ok = op_ok["board_id"]
        repo_str = str(self.repo_a.resolve())

        corrupt_root = self.base / "corrupt_cases"
        corrupt_root.mkdir(parents=True, exist_ok=True)

        # Case A: malformed JSON in board.json
        d_bad_json = corrupt_root / "bad_json"
        d_bad_json.mkdir()
        (d_bad_json / "board.json").write_text("{not-valid-json", encoding="utf-8")

        # Case B: scalar non-dict JSON in board.json
        d_scalar = corrupt_root / "scalar_board"
        d_scalar.mkdir()
        (d_scalar / "board.json").write_text('"just-a-string"', encoding="utf-8")

        # Case C: mismatched board_id in board.json
        d_mismatch = corrupt_root / "mismatch_id"
        d_mismatch.mkdir()
        atomic_write_json(d_mismatch / "board.json", {"board_id": "11111111", "current_round": 1, "repo_root": repo_str})

        # Case D: sealed attended round.json missing `snapshot_id`
        d_no_snap = corrupt_root / "no_snap"
        (d_no_snap / "round-01").mkdir(parents=True)
        atomic_write_json(
            d_no_snap / "board.json",
            {"board_id": "aaaa0004", "alias": "no-snap", "kind": "plan", "current_round": 1, "repo_root": repo_str, "decision_mode": "attended"},
        )
        atomic_write_json(
            d_no_snap / "round-01/round.json",
            {
                "board_id": "aaaa0004",
                "round": 1,
                "sealed": True,
                "decision_mode": "attended",
                "privacy_scan": {"passed": True, "bypassed": False, "hits": []},
                "seats": [{"seat_id": "seat-01", "status": "done"}],
            },
        )
        (d_no_snap / "round-01/reviews").mkdir()
        (d_no_snap / "round-01/reviews/seat-01.md").write_text("## 结论: 请求修改\n## 快照: s\n### [R1] x\n- 严重度: major\n- 依据: a\n- 影响: b\n- 建议: c\n", encoding="utf-8")

        # Case E: round.json is a JSON array `[]` instead of object
        d_list_round = corrupt_root / "list_round"
        (d_list_round / "round-01").mkdir(parents=True)
        atomic_write_json(
            d_list_round / "board.json",
            {"board_id": "aaaa0005", "alias": "list-round", "kind": "plan", "current_round": 1, "repo_root": repo_str},
        )
        (d_list_round / "round-01/round.json").write_text("[]", encoding="utf-8")

        reg_path = self.state_home / "boards.json"
        reg = read_json(reg_path)
        reg["boards"]["aaaa0000"] = {"path": str(corrupt_root / "deleted_dir"), "repo_root": repo_str}
        reg["boards"]["aaaa0001"] = {"path": str(d_bad_json), "repo_root": repo_str}
        reg["boards"]["aaaa0002"] = {"path": str(d_scalar), "repo_root": repo_str}
        reg["boards"]["aaaa0003"] = {"path": str(d_mismatch), "repo_root": repo_str}
        reg["boards"]["aaaa0004"] = {"path": str(d_no_snap), "repo_root": repo_str}
        reg["boards"]["aaaa0005"] = {"path": str(d_list_round), "repo_root": repo_str}
        reg["boards"]["aaaa0006"] = "not-a-dict-entry"
        atomic_write_json(reg_path, reg)

        idx = web_projection.build_boards_index_payload(self.state_home)
        self.assertEqual(idx["totals"]["boards"], 1)
        self.assertEqual(idx["workspaces"][0]["boards"][0]["board_id"], bid_ok)

        det_ok = build_board_round_payload(self.state_home, bid_ok)
        self.assertEqual([s["board_id"] for s in det_ok["siblings"]], [bid_ok])

        for bad_bid in ("aaaa0000", "aaaa0001", "aaaa0002", "aaaa0003", "aaaa0004", "aaaa0005", "aaaa0006"):
            with self.assertRaises(WebBoardNotFoundError, msg=f"expected WebBoardNotFoundError for {bad_bid}"):
                build_board_round_payload(self.state_home, bad_bid)

        # When unclosed rounds are closed, watchdog scans all corrupt entries (scalar/array/bad JSON) without raising and returns False
        (Path(op_ok["board_dir"]) / "round-01/.closed").write_text("closed_at=2026-12-17T00:00:00Z\n", encoding="utf-8")
        (d_no_snap / "round-01/.closed").write_text("closed_at=2026-12-17T00:00:00Z\n", encoding="utf-8")
        self.assertFalse(web_server.has_active_unclosed_rounds(self.state_home))

        # Corrupt top-level boards.json -> index returns empty workspaces, detail raises WebBoardNotFoundError, watchdog returns False
        reg_path.write_text("{corrupt-top-level-registry", encoding="utf-8")
        self.assertFalse(web_server.has_active_unclosed_rounds(self.state_home))
        idx_corrupt_reg = web_projection.build_boards_index_payload(self.state_home)
        self.assertEqual(idx_corrupt_reg["workspaces"], [])
        self.assertEqual(idx_corrupt_reg["totals"]["boards"], 0)
        with self.assertRaises(WebBoardNotFoundError):
            build_board_round_payload(self.state_home, bid_ok)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


NO_REDIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def http_request_no_redirect(url: str, *, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url, method="GET")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with NO_REDIRECT_OPENER.open(req, timeout=3.0) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, body


class WebOverviewServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rb_web_srv_")
        self.base = Path(self._tmp.name).resolve()
        self.state_home = self.base / "state"
        self.repo = self.base / "demo-repo"
        init_temp_git_repo(self.repo)
        self.reviewer_py = self.base / "reviewer.py"
        write_fake_reviewer_script(
            self.reviewer_py,
            r"""
snap = re.search(r'snapshot_id:\s*(\S+)', sys.stdin.read()).group(1)
print(f'## 结论: 通过\n## 快照: {snap}')
""",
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

    def cli(
        self,
        *args: str,
        rc: int = 0,
        session: str | None = "srv-secret-sess",
        extra_env: dict[str, str] | None = None,
    ) -> dict | None:
        env: dict[str, str] = {"REVIEW_BOARD_NO_BROWSER": "1", "REVIEW_BOARD_WEB_PORT": ""}
        if session is not None:
            env["CODEX_THREAD_ID"] = session
        if extra_env:
            env.update(extra_env)
        res = run_board(list(args), state_home=self.state_home, cwd=self.repo, extra_env=env)
        self.assertEqual(res.returncode, rc, f"args={args}\nstdout={res.stdout}\nstderr={res.stderr}")
        return json.loads(res.stdout) if (rc == 0 and res.stdout.strip().startswith("{")) else None

    def test_04_root_redirect_overview_routes_auth_headers_and_dual_page_html(self) -> None:
        srv = self.cli("serve")
        assert srv is not None
        port = int(srv["port"])
        origin = f"http://127.0.0.1:{port}"
        self.assertEqual(srv["board_url"], f"{origin}/board")

        # 1) GET / -> 302 Location: /board (and rejects spoofed Host)
        st_root, hdr_root, body_root = http_request_no_redirect(f"{origin}/")
        self.assertEqual(st_root, 302)
        self.assertEqual(hdr_root.get("location"), "/board")
        self.assertEqual(body_root, "")
        self.assertEqual(http_request_no_redirect(f"{origin}/", headers={"Host": f"evil.example:{port}"})[0], 403)

        # 2) GET /board and /board/ serve overview HTML with CSP
        for p_overview in ("/board", "/board/"):
            st_ov, hdr_ov, html_ov = http_request(f"{origin}{p_overview}")
            self.assertEqual(st_ov, 200)
            self.assertIn("content-security-policy", hdr_ov)
            self.assertIn("本机评审总览", html_ov)
            self.assertIn("/api/boards", html_ov)
            self.assertIn("document.hidden", html_ov)
            self.assertIn("visibilitychange", html_ov)
            self.assertIn("session-chain", html_ov)

        # 3) GET /api/boards requires X-Review-Board: 1 and rejects cross-site Sec-Fetch-Site
        self.assertEqual(http_request(f"{origin}/api/boards")[0], 403)
        self.assertEqual(
            http_request(f"{origin}/api/boards", headers={"X-Review-Board": "1", "Sec-Fetch-Site": "cross-site"})[0],
            403,
        )
        st_empty, _, raw_empty = http_request(f"{origin}/api/boards", headers={"X-Review-Board": "1"})
        self.assertEqual(st_empty, 200)
        self.assertEqual(json.loads(raw_empty)["workspaces"], [])

        # 4) POST on /, /board, /board/, /api/boards, /api/boards/ returns 405
        for ro_path in ("/", "/board", "/board/", "/api/boards", "/api/boards/"):
            st_post, _, _ = http_request(
                f"{origin}{ro_path}",
                method="POST",
                headers={"Origin": origin, "Content-Type": "application/json", "X-Review-Board": "1"},
                json_body={},
            )
            self.assertEqual(st_post, 405, f"expected 405 on POST {ro_path}")

        # 5) Open plan + code boards in same session -> verify /api/boards, /api/boards/<id>, and /board/<id> HTML
        op_plan = self.cli(
            "open",
            "docs/sessions/plans/input-validation.md",
            "--id",
            "ov-plan",
            "--author-cli",
            "codex",
            "--author-model",
            "gpt-6.3-astra",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
        )
        assert op_plan is not None
        bid_plan = op_plan["board_id"]
        self.cli("dispatch", bid_plan, "--poll-interval", "0.05")
        self.cli("collect", bid_plan)
        self.cli("close", bid_plan)

        op_code = self.cli(
            "open",
            "--code",
            "--base",
            "HEAD",
            "--head",
            "HEAD",
            "--id",
            "ov-code",
            "--author-cli",
            "codex",
            "--author-model",
            "gpt-6.3-astra",
            "--wakeup",
            "wait",
            "--reviewers-config",
            str(self.cfg_path),
        )
        assert op_code is not None
        bid_code = op_code["board_id"]

        st_idx, _, raw_idx = http_request(f"{origin}/api/boards/", headers={"X-Review-Board": "1"})
        self.assertEqual(st_idx, 200)
        self.assertNotIn("srv-secret-sess", raw_idx)
        idx_data = json.loads(raw_idx)
        self.assertEqual(len(idx_data["workspaces"]), 1)
        self.assertEqual(idx_data["workspaces"][0]["primary_board_id"], bid_code)
        self.assertEqual([b["session_group"] for b in idx_data["workspaces"][0]["boards"]], ["S1", "S1"])

        st_det_html, _, det_html = http_request(f"{origin}/board/{bid_code}")
        self.assertEqual(st_det_html, 200)
        self.assertIn('href="/board"', det_html)
        self.assertIn("全部看板", det_html)
        self.assertIn("siblings-bar", det_html)
        self.assertIn("session-chain", det_html)
        self.assertIn("document.hidden", det_html)
        self.assertIn("visibilitychange", det_html)
        self.assertIn("review-board serve --board", det_html)

        # 6) Modifying assets/board_index.html mtime triggers code_fingerprint daemon reload
        pid_before = srv["pid"]
        index_html_path = Path(web_server.BOARD_INDEX_HTML_PATH)
        orig_stat = index_html_path.stat()
        try:
            os.utime(index_html_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns + 1_000_000_000))
            srv_reloaded = self.cli("serve")
            assert srv_reloaded is not None
            self.assertFalse(srv_reloaded["reused"])
            self.assertNotEqual(srv_reloaded["pid"], pid_before)
        finally:
            os.utime(index_html_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

    def test_05_preferred_port_resolution_isolation_fallback_and_recovery(self) -> None:
        default_home_root = (Path.home() / ".review-board").resolve()
        clean_env = dict(os.environ)
        clean_env.pop("REVIEW_BOARD_WEB_PORT", None)

        # 1) Pure in-memory tests: zero file I/O, zero socket bind on 18420, zero signals to host ~/.review-board
        with patch.dict(os.environ, clean_env, clear=True):
            self.assertEqual(web_server.DEFAULT_PREFERRED_PORT, 18420)
            self.assertEqual(
                web_server._resolve_preferred_port(default_home_root, {"preferred_port": 60577, "port": 60577}),
                18420,
            )
            self.assertEqual(web_server._resolve_preferred_port(self.state_home, {}), 0)
            self.assertEqual(web_server._resolve_preferred_port(self.state_home, {"preferred_port": 54321}), 54321)

        with patch.dict(os.environ, {**clean_env, "REVIEW_BOARD_WEB_PORT": "19456"}, clear=True):
            self.assertEqual(web_server._resolve_preferred_port(default_home_root, {}), 19456)
            self.assertEqual(web_server._resolve_preferred_port(self.state_home, {"preferred_port": 54321}), 19456)

        with patch.dict(os.environ, {**clean_env, "REVIEW_BOARD_WEB_PORT": "0"}, clear=True):
            self.assertEqual(web_server._resolve_preferred_port(default_home_root, {}), 0)

        for bad_port in ("not-a-port", "-5", "70000"):
            with patch.dict(os.environ, {**clean_env, "REVIEW_BOARD_WEB_PORT": bad_port}, clear=True):
                self.assertEqual(web_server._resolve_preferred_port(default_home_root, {}), 18420)
                self.assertEqual(web_server._resolve_preferred_port(self.state_home, {}), 0)

        # 2) Isolated daemon test: occupied preferred port falls back cleanly, and releasing blocker recovers preferred port
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        target_port = int(blocker.getsockname()[1])
        blocker_closed = False
        try:
            srv_fallback = self.cli("serve", extra_env={"REVIEW_BOARD_WEB_PORT": str(target_port)})
            assert srv_fallback is not None
            fallback_port = int(srv_fallback["port"])
            self.assertNotEqual(fallback_port, target_port)
            self.assertEqual(http_request(f"http://127.0.0.1:{fallback_port}/api/health")[0], 200)

            self.cli("serve", "--stop")
            blocker.close()
            blocker_closed = True

            srv_recovered = self.cli("serve", extra_env={"REVIEW_BOARD_WEB_PORT": str(target_port)})
            assert srv_recovered is not None
            self.assertEqual(int(srv_recovered["port"]), target_port)
            self.assertEqual(srv_recovered["board_url"], f"http://127.0.0.1:{target_port}/board")
        finally:
            if not blocker_closed:
                blocker.close()


if __name__ == "__main__":
    unittest.main()
