"""Handlers for `open`, `dispatch`, `join`, and `submit` subcommands."""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any

from .locks import (
    BoardResolutionError,
    atomic_write_json,
    atomic_write_text,
    board_lock,
    get_state_root,
    make_ticket,
    parse_ticket,
    read_json,
    register_board,
    resolve_board,
    seal_and_board_lock,
    utc_now_iso,
)
from .parser import parse_review_markdown
from .privacy import scan_text
from .runners import (
    RETRYABLE_FAILURE_STATUSES,
    RunningSeat,
    allocate_inflight_stage_dir,
    build_seat_record,
    derive_vendor,
    finalize_finished_seat,
    kill_process_group,
    load_reviewers_config,
    should_trigger_fallback,
    spawn_seat,
    sync_seat_config_fields,
    trigger_author_wakeup,
    try_seal_round,
)
from .snapshots import (
    DirtyWorktreeError,
    SnapshotError,
    canonical_snapshot_worktree,
    cleanup_snapshot_worktree,
    compute_board_base_dir,
    create_round_snapshot,
    find_repo_roots,
    is_git_ignored,
    is_working_tree_dirty,
)
from .templates import build_request_markdown

SKILL_ROOT = Path(__file__).resolve().parents[2]
SAFE_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def detect_author_defaults(args: argparse.Namespace, preferred_cli: str = "") -> tuple[str, str, str]:
    cli = (getattr(args, "author_cli", None) or os.environ.get("REVIEW_BOARD_AUTHOR_CLI") or "").strip()
    model = (getattr(args, "author_model", None) or os.environ.get("REVIEW_BOARD_AUTHOR_MODEL") or "").strip()
    session = (getattr(args, "author_session", None) or os.environ.get("REVIEW_BOARD_AUTHOR_SESSION") or "").strip()

    pref = (cli or preferred_cli).lower()
    if pref == "codex" and os.environ.get("CODEX_THREAD_ID"):
        return "codex", model, session or os.environ["CODEX_THREAD_ID"].strip()
    if pref == "claude" and os.environ.get("CLAUDE_SESSION_ID"):
        return "claude", model, session or os.environ["CLAUDE_SESSION_ID"].strip()
    if pref == "agy" and os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "agy", model, session or os.environ["ANTIGRAVITY_CONVERSATION_ID"].strip()

    if not cli:
        if os.environ.get("CODEX_THREAD_ID"):
            cli = "codex"
        elif os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("CLAUDECODE"):
            cli = "claude"
        elif os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
            cli = "agy"
    if not session:
        session = (
            os.environ.get("CODEX_THREAD_ID")
            or os.environ.get("CLAUDE_SESSION_ID")
            or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
            or ""
        ).strip()
    return cli, model, session


def _validate_safe_alias(alias: str) -> None:
    if not alias or ".." in alias or "/" in alias or "\\" in alias or not SAFE_ALIAS_RE.fullmatch(alias):
        raise ValueError(f"非法讨论区别名 {alias!r}：必须是单个安全路径段（仅允许字母、数字、`.`、`_`、`-`，不得含 `/` 或 `..`）")


def _derive_default_alias(kind: str, plan_paths: list[Path], live_top: Path, base_ref: str, head_ref: str) -> str:
    if kind == "plan" and plan_paths:
        stem = re.sub(r"\.{2,}", "-", re.sub(r"[^A-Za-z0-9._-]+", "-", plan_paths[0].stem)).strip(".-")
        return stem or "plan"
    res = subprocess.run(
        ["git", "-C", str(live_top), "rev-parse", "--abbrev-ref", "HEAD"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    branch = re.sub(r"\.{2,}", "-", re.sub(r"[^A-Za-z0-9._-]+", "-", res.stdout.strip() or "detached")).strip(".-") or "detached"
    b_short = re.sub(r"\.{2,}", "-", re.sub(r"[^A-Za-z0-9._-]+", "-", base_ref)).strip(".-")[:12] or "base"
    h_short = re.sub(r"\.{2,}", "-", re.sub(r"[^A-Za-z0-9._-]+", "-", head_ref)).strip(".-")[:12] or "head"
    return f"{branch}-{b_short}-{h_short}"


def _collect_uningested_late_notes(
    board_dir: Path,
    upto_round: int,
    already_ingested: list[str],
) -> tuple[list[tuple[str, str]], list[str]]:
    ingested_set = set(already_ingested)
    notes: list[tuple[str, str]] = []
    newly_ingested: list[str] = []
    for rnum in range(1, upto_round + 1):
        late_dir = board_dir / f"round-{rnum:02d}" / "late"
        if not late_dir.is_dir():
            continue
        for p in sorted(late_dir.glob("*.md")):
            rel_key = f"round-{rnum:02d}/late/{p.name}"
            if rel_key in ingested_set:
                continue
            notes.append((f"r{rnum:02d}-{p.stem}", p.read_text(encoding="utf-8", errors="replace")))
            newly_ingested.append(rel_key)
    return notes, newly_ingested


def _parse_out_of_scope(raw_list: list[str] | None) -> list[str]:
    items: list[str] = []
    for raw in raw_list or []:
        for part in raw.split(";"):
            cleaned = part.strip()
            if cleaned and cleaned not in items:
                items.append(cleaned)
    return items


def _scan_round_inputs(request_md_text: str, full_scan_sources: list[tuple[str, str]]) -> list[dict[str, Any]]:
    combined: list[dict[str, Any]] = []
    seen: set[tuple[str, int, str]] = set()
    for label, text in [("input/request.md", request_md_text), *full_scan_sources]:
        for hit in scan_text(text, source_label=label):
            key = (hit["source"], int(hit["line"]), hit["rule"])
            if key not in seen:
                seen.add(key)
                combined.append(hit)
    return combined


def _compute_exclude_prefixes(live_top: Path, reviews_base: Path) -> tuple[str, ...]:
    prefixes = ["sessions/reviews"]
    try:
        rel_reviews = str(reviews_base.resolve().relative_to(live_top.resolve()))
        if rel_reviews and rel_reviews not in prefixes:
            prefixes.append(rel_reviews)
    except ValueError:
        pass
    return tuple(prefixes)


def cmd_open(args: argparse.Namespace) -> int:
    cwd = Path(args.cwd).resolve() if args.cwd else Path.cwd().resolve()
    state_root = get_state_root()
    wt_base = state_root.resolve() / "worktrees"
    live_top, main_root = find_repo_roots(cwd)

    kind = "code" if args.code else "plan"
    plan_paths = [Path(p if Path(p).is_absolute() else (cwd / p)).resolve() for p in (args.targets or [])]
    if kind == "plan" and not plan_paths:
        print("错误: plan 模式必须提供至少一个方案文档路径（或使用 --code 开启代码评审）", file=sys.stderr)
        return 2
    if kind == "code" and plan_paths:
        print("错误: --code 模式不接受位置文档参数", file=sys.stderr)
        return 2

    snapshot_type = args.snapshot or ("commits" if kind == "code" else "docs")
    if kind == "plan" and snapshot_type not in ("docs", "worktree"):
        print(f"错误: plan 模式不支持快照类型 {snapshot_type}", file=sys.stderr)
        return 2
    if kind == "code" and snapshot_type not in ("commits", "worktree"):
        print(f"错误: code 模式仅支持 commits 或 worktree 快照，收到 {snapshot_type}", file=sys.stderr)
        return 2

    alias = (args.id or _derive_default_alias(kind, plan_paths, live_top, args.base, args.head)).strip()
    try:
        _validate_safe_alias(alias)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    reviews_base = compute_board_base_dir(main_root, live_top, kind, plan_paths)
    exclude_prefixes = _compute_exclude_prefixes(live_top, reviews_base)

    # Pre-validate reviewers config & working tree dirtiness BEFORE creating any directory/lock inside repo (R7, RG2-4)!
    cfg_path = Path(args.reviewers_config).resolve() if args.reviewers_config else None
    try:
        rev_cfg = load_reviewers_config(SKILL_ROOT, state_root, cfg_path)
    except Exception as exc:
        print(f"错误: 读取 reviewers 配置失败: {exc}", file=sys.stderr)
        return 2

    seat_names = (
        [s.strip() for s in args.seats.split(",") if s.strip()]
        if args.seats
        else list(rev_cfg.get("default_seats", ["codex", "agy"]))
    )
    for sname in seat_names:
        if sname not in (rev_cfg.get("seats") or {}):
            print(f"错误: 未在 reviewers 配置中找到席位 `{sname}`", file=sys.stderr)
            return 2

    if kind == "code" and snapshot_type == "commits" and not args.allow_dirty:
        if is_working_tree_dirty(live_top, exclude_prefixes):
            print(
                "错误: 检测到工作区存在未提交改动，但当前选择了 `--snapshot commits`（仅评审已提交的 base...head）。\n"
                "请先 git commit，或改用 `--snapshot worktree` 评审本地未提交改动，或显式传 `--allow-dirty` 确认只评已提交部分。",
                file=sys.stderr,
            )
            return 2

    board_dir = (reviews_base / alias).resolve()
    if board_dir.parent != reviews_base.resolve():
        print(f"错误: 讨论区目录越出允许范围: {board_dir}", file=sys.stderr)
        return 2

    existing_board_meta: dict[str, Any] | None = None
    if (board_dir / "board.json").is_file():
        existing_board_meta = read_json(board_dir / "board.json")
        if existing_board_meta.get("repo_root") != str(main_root):
            board_dir = (reviews_base / f"{alias}-{int(time.time())}").resolve()
            existing_board_meta = None
    elif board_dir.exists() and any(board_dir.iterdir()):
        # R1: Never clobber a non-empty pre-existing directory that lacks board.json!
        print(f"错误: 目标讨论区路径已存在非空目录且不含 board.json，保留现场并中止: {board_dir}", file=sys.stderr)
        return 2

    if not is_git_ignored(main_root, board_dir / "board.json"):
        print(
            f"警告: 讨论区路径未被 Git 忽略 ({board_dir})。建议加入 .git/info/exclude 或 .gitignore（本技能不会自动修改仓库文件）。",
            file=sys.stderr,
        )

    author_cli, author_model, author_session = detect_author_defaults(args)
    out_of_scope_new = _parse_out_of_scope(args.out_of_scope)

    board_dir.mkdir(parents=True, exist_ok=True)
    reg_info = register_board(
        board_dir=board_dir,
        alias=alias,
        repo_root=main_root,
        kind=kind,
        forced_board_id=existing_board_meta.get("board_id") if existing_board_meta else None,
        state_root=state_root,
    )
    board_id = reg_info["board_id"]

    with board_lock(board_dir):
        reuse_aborted_round = False
        if (board_dir / "board.json").is_file():
            board_meta = read_json(board_dir / "board.json")
            cur_round = int(board_meta.get("current_round", 0))
            if cur_round >= 1:
                cur_rdir = board_dir / f"round-{cur_round:02d}"
                cur_rfile = cur_rdir / "round.json"
                if cur_rdir.is_dir() and not (cur_rdir / ".closed").exists():
                    cur_rmeta = read_json(cur_rfile) if cur_rfile.is_file() else {}
                    if cur_rmeta.get("status") == "aborted:privacy" and cur_rmeta.get("board_id") == board_id:
                        reuse_aborted_round = True
                    else:
                        print(
                            f"错误: 讨论区 {board_id} ({alias}) 的第 {cur_round:02d} 轮尚未 close，同时只允许一个 open 轮次。",
                            file=sys.stderr,
                        )
                        return 2
            max_rounds = int(args.max_rounds if args.max_rounds is not None else board_meta.get("max_rounds", 4))
            next_round = cur_round if reuse_aborted_round else (cur_round + 1)
            if next_round > max_rounds and not args.force_extra_round:
                print(
                    f"错误: 已达轮次上限 ({cur_round}/{max_rounds})，停止自动开新轮，请转人工决断（或显式传 --force-extra-round）。",
                    file=sys.stderr,
                )
                return 1
            merged_oos = list(board_meta.get("out_of_scope") or [])
            for item in out_of_scope_new:
                if item not in merged_oos:
                    merged_oos.append(item)
            board_meta["out_of_scope"] = merged_oos
            board_meta["max_rounds"] = max_rounds
            board_meta["source_worktree"] = str(live_top)
            if args.require_clean is not None:
                board_meta["require_clean"] = int(args.require_clean)
            if author_cli:
                board_meta["author_cli"] = author_cli
            if author_model:
                board_meta["author_model"] = author_model
                board_meta["author_vendor"] = derive_vendor(author_model)
            if author_session:
                board_meta["author_session"] = author_session
        else:
            next_round = 1
            board_meta = {
                "board_id": board_id,
                "alias": alias,
                "kind": kind,
                "repo_root": str(main_root),
                "source_worktree": str(live_top),
                "targets": [str(p) for p in plan_paths] if kind == "plan" else {"base": args.base, "head": args.head},
                "author_cli": author_cli,
                "author_model": author_model,
                "author_vendor": derive_vendor(author_model),
                "author_session": author_session,
                "current_round": 0,
                "clean_streak": 0,
                "require_clean": int(args.require_clean if args.require_clean is not None else 1),
                "max_rounds": int(args.max_rounds if args.max_rounds is not None else 4),
                "out_of_scope": out_of_scope_new,
                "ingested_late_files": [],
                "created_at": utc_now_iso(),
            }

        round_dir = board_dir / f"round-{next_round:02d}"
        round_input_dir = round_dir / "input"
        if reuse_aborted_round and round_input_dir.exists():
            shutil.rmtree(round_input_dir, ignore_errors=True)
        elif not reuse_aborted_round and round_dir.exists() and any(round_dir.iterdir()):
            print(f"错误: 轮次目录已存在且不可覆盖: {round_dir}", file=sys.stderr)
            return 2

        for sub in ("reviews", "logs", "late", "input"):
            (round_dir / sub).mkdir(parents=True, exist_ok=True)

        try:
            snapshot = create_round_snapshot(
                kind=kind,
                snapshot_type=snapshot_type,
                live_top=live_top,
                main_root=main_root,
                state_root=state_root,
                board_id=board_id,
                round_num=next_round,
                round_input_dir=round_input_dir,
                plan_paths=plan_paths,
                base_ref=args.base,
                head_ref=args.head,
                allow_dirty=bool(args.allow_dirty),
                max_inline_bytes=int(args.max_inline_bytes),
                exclude_rel_prefixes=exclude_prefixes,
            )
        except (DirtyWorktreeError, SnapshotError) as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2

        deferred_md = (board_dir / "deferred.md").read_text(encoding="utf-8") if (board_dir / "deferred.md").is_file() else ""
        history_md = (board_dir / "history.md").read_text(encoding="utf-8") if (board_dir / "history.md").is_file() else ""
        prior_late, newly_ingested_late = _collect_uningested_late_notes(
            board_dir,
            next_round - 1,
            list(board_meta.get("ingested_late_files") or []),
        )

        request_md_text = build_request_markdown(
            board_meta=board_meta,
            round_num=next_round,
            snapshot=snapshot,
            deferred_md=deferred_md,
            history_md=history_md,
            prior_late_notes=prior_late,
            extra_probe_instruction=args.probe_instruction or "",
        )
        request_md_path = round_input_dir / "request.md"
        atomic_write_text(request_md_path, request_md_text)

        hits = _scan_round_inputs(request_md_text, snapshot.get("full_scan_sources") or [])
        bypassed = False
        if hits and args.skip_scan:
            if kind == "code" and not args.i_know:
                print(
                    "错误: code 模式命中隐私扫描规则；默认禁止跳过（如确认安全，必须同时传 `--skip-scan --i-know`）。",
                    file=sys.stderr,
                )
            else:
                bypassed = True
                print(
                    f"警告: 已通过 --skip-scan 强制放行 {len(hits)} 处隐私扫描命中，已记录至 round.json！",
                    file=sys.stderr,
                )

        author_vendor = str(board_meta.get("author_vendor") or "unknown")
        seats_roster: list[dict[str, Any]] = []
        for idx, sname in enumerate(seat_names, start=1):
            scfg = rev_cfg["seats"][sname]
            rec = build_seat_record(
                seat_id=f"seat-{idx:02d}",
                seat_key=sname,
                display_name=sname,
                origin="headless",
                model=scfg.get("model"),
                author_vendor=author_vendor,
                egress=str(scfg.get("egress") or "run_with_proxy"),
                delivered=snapshot["delivered_default"],
            )
            if kind == "plan" and rec["independence"] == "peer" and author_vendor != "unknown":
                print(f"警告: 席位 `{sname}` ({rec['model'] or 'unpinned'}) 与作者同源或未钉模型，记为 peer。", file=sys.stderr)
            seats_roster.append(rec)

        canonical_wt = canonical_snapshot_worktree(state_root, board_id, next_round)
        blocked_by_privacy = bool(hits) and not bypassed
        if blocked_by_privacy:
            cleanup_snapshot_worktree(main_root, canonical_wt, canonical_wt, trusted_worktrees_root=wt_base)
            shutil.rmtree(round_input_dir, ignore_errors=True)
            round_input_dir.mkdir(parents=True, exist_ok=True)
        else:
            board_meta["ingested_late_files"] = list(board_meta.get("ingested_late_files") or []) + newly_ingested_late

        expect_ext = max(0, int(args.expect or 0))
        join_grace = float(args.join_grace) if args.join_grace is not None else 0.0
        timeout_sec = int(args.timeout or 600)
        deadline_dt = datetime.now(timezone.utc) + timedelta(seconds=timeout_sec)

        round_meta = {
            "board_id": board_id,
            "round": next_round,
            "status": "aborted:privacy" if blocked_by_privacy else "open",
            "kind": kind,
            "source_worktree": str(live_top),
            "prior_clean_streak": int(board_meta.get("clean_streak", 0)),
            "snapshot_type": snapshot["snapshot_type"],
            "snapshot_id": snapshot["snapshot_id"],
            "snapshot_sha256": snapshot["snapshot_sha256"],
            "base_sha": snapshot.get("base_sha"),
            "head_sha": snapshot.get("head_sha"),
            "reviewed_head_sha": snapshot.get("reviewed_head_sha"),
            "endorsement_scope": snapshot["endorsement_scope"],
            "delivered_default": snapshot["delivered_default"],
            "snapshot_worktree": None if blocked_by_privacy else snapshot["snapshot_worktree"],
            "changed_files": snapshot["changed_files"],
            "reviewers_config": str(cfg_path) if cfg_path else None,
            "fallback_seats": [] if args.no_fallback else list(rev_cfg.get("fallback_seats", ["dsh"])),
            "fallback_triggered": False,
            "expect_external": expect_ext,
            "join_grace_sec": join_grace,
            "timeout_sec": timeout_sec,
            "deadline": deadline_dt.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            "sealed": blocked_by_privacy,
            "sealed_at": utc_now_iso() if blocked_by_privacy else None,
            "consumed_by": None,
            "privacy_scan": {
                "scanned_at": utc_now_iso(),
                "passed": len(hits) == 0,
                "bypassed": bypassed,
                "hits": hits,
            },
            "seats": seats_roster,
            "late_tickets": {},
            "late_submissions": [],
            "created_at": utc_now_iso(),
        }

        board_meta["current_round"] = next_round
        board_meta["updated_at"] = utc_now_iso()
        atomic_write_json(round_dir / "round.json", round_meta)
        atomic_write_json(board_dir / "board.json", board_meta)

    if blocked_by_privacy:
        print(f"隐私闸门拦截: 快照内容命中 {len(hits)} 处敏感模式，已清理快照并中止本轮（修复后可直接重新运行 open）：", file=sys.stderr)
        for h in hits[:20]:
            print(f"  - {h['source']}:{h['line']} [{h['rule']}]: {h['excerpt']}", file=sys.stderr)
        return 2

    print(json.dumps({
        "board_id": board_id,
        "alias": alias,
        "round": next_round,
        "kind": kind,
        "snapshot_type": snapshot["snapshot_type"],
        "snapshot_id": snapshot["snapshot_id"],
        "board_dir": str(board_dir),
        "request_md": str(request_md_path),
        "snapshot_worktree": snapshot["snapshot_worktree"],
        "seats": [s["seat_id"] + ":" + s["display_name"] for s in seats_roster],
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_dispatch(args: argparse.Namespace) -> int:
    state_root = get_state_root()
    repo_hint: Path | None = None
    try:
        _, repo_hint = find_repo_roots(Path.cwd())
    except SnapshotError:
        pass

    try:
        board_id, board_dir, _ = resolve_board(args.board, repo_hint=repo_hint, state_root=state_root)
    except BoardResolutionError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    board_meta = read_json(board_dir / "board.json")
    round_num = int(args.round or board_meta["current_round"])
    round_dir = board_dir / f"round-{round_num:02d}"
    round_file = round_dir / "round.json"
    if not round_file.is_file():
        print(f"错误: 未找到第 {round_num:02d} 轮元数据: {round_file}", file=sys.stderr)
        return 2

    round_meta = read_json(round_file)
    pscan = round_meta.get("privacy_scan") or {}
    if not pscan.get("passed") and not pscan.get("bypassed"):
        print(f"隐私闸门拦截: 第 {round_num:02d} 轮未通过隐私扫描，拒绝派发。", file=sys.stderr)
        for h in (pscan.get("hits") or [])[:20]:
            print(f"  - {h['source']}:{h['line']} [{h['rule']}]: {h['excerpt']}", file=sys.stderr)
        return 2

    cfg_path_str = args.reviewers_config or round_meta.get("reviewers_config")
    cfg_path = Path(cfg_path_str).resolve() if cfg_path_str else None
    rev_cfg = load_reviewers_config(SKILL_ROOT, state_root, cfg_path)
    global_rwp = rev_cfg.get("rwp_script")
    snapshot_wt = canonical_snapshot_worktree(state_root, board_id, round_num)
    expected_snapshot_id = str(round_meta["snapshot_id"])
    author_vendor = str(board_meta.get("author_vendor") or "unknown")

    timeout_sec = int(args.timeout or round_meta.get("timeout_sec", 600))
    poll_interval = float(args.poll_interval or 1.0)
    dispatch_start = time.monotonic()
    deadline_mono = dispatch_start + timeout_sec
    effective_deadline_iso = (
        (datetime.now(timezone.utc) + timedelta(seconds=timeout_sec))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )

    active_procs: dict[str, RunningSeat] = {}

    def _launch_seat_record(srec: dict[str, Any]) -> None:
        skey = srec.get("seat_key") or srec["display_name"]
        scfg = rev_cfg.get("seats", {}).get(skey)
        if not scfg:
            srec["status"] = "failed"
            srec["parse_state"] = "incomplete"
            srec["failure_reason"] = f"missing seat config: {skey}"
            return
        sync_seat_config_fields(srec, scfg, author_vendor)
        try:
            running = spawn_seat(
                seat_meta=srec,
                seat_cfg=scfg,
                skill_root=SKILL_ROOT,
                state_root=state_root,
                board_id=board_id,
                round_num=round_num,
                round_dir=round_dir,
                snapshot_wt=snapshot_wt,
                global_rwp_script=global_rwp,
            )
            srec["status"] = "running"
            srec["started_at"] = utc_now_iso()
            active_procs[srec["seat_id"]] = running
        except FileNotFoundError as exc:
            is_rwp = "住宅出口校验脚本" in str(exc)
            srec["status"] = "blocked:egress" if is_rwp else "failed"
            srec["parse_state"] = "incomplete"
            srec["failure_reason"] = str(exc)
        except Exception as exc:
            srec["status"] = "failed"
            srec["parse_state"] = "incomplete"
            srec["failure_reason"] = str(exc)

    with seal_and_board_lock(round_dir, board_dir):
        round_meta = read_json(round_file)
        # RG2-1: Never reopen or mutate an already closed round!
        if (round_dir / ".closed").is_file() or round_meta.get("closed_at"):
            print(f"错误: 第 {round_num:02d} 轮已结算关闭 (.closed)，禁止重新派发或解封；请通过 open 开启新一轮。", file=sys.stderr)
            return 2

        if args.retry_failed:
            round_meta["sealed"] = False
            round_meta["sealed_at"] = None
        if not round_meta.get("sealed"):
            round_meta["deadline"] = effective_deadline_iso
            round_meta["timeout_sec"] = timeout_sec
            for srec in round_meta.get("seats", []):
                if srec.get("origin") != "headless":
                    continue
                st = str(srec.get("status") or "pending")
                if st == "pending" or (args.retry_failed and st in RETRYABLE_FAILURE_STATUSES):
                    _launch_seat_record(srec)
            atomic_write_json(round_file, round_meta)

    def _reap_finished(at_deadline: bool = False) -> None:
        finished_updates: dict[str, dict[str, Any]] = {}
        for sid, running in list(active_procs.items()):
            rc = running.proc.poll()
            killed_by_timeout = False
            if rc is None and at_deadline:
                kill_process_group(running.proc)
                killed_by_timeout = True
                rc = running.proc.poll()
                if rc is None:
                    rc = -9
            if rc is not None:
                active_procs.pop(sid, None)
                finished_updates[sid] = finalize_finished_seat(
                    running,
                    rc=rc,
                    expected_snapshot_id=expected_snapshot_id,
                    round_num=round_num,
                    timed_out=killed_by_timeout,
                )

        if not finished_updates:
            return

        with board_lock(board_dir):
            rdata = read_json(round_file)
            seats_list = rdata.get("seats", [])
            for idx, s in enumerate(seats_list):
                if s["seat_id"] in finished_updates:
                    seats_list[idx] = finished_updates[s["seat_id"]]

            if (
                not at_deadline
                and not rdata.get("sealed")
                and not rdata.get("fallback_triggered")
                and (time.monotonic() + 5.0 < deadline_mono)
                and any(should_trigger_fallback(u) for u in finished_updates.values())
            ):
                existing_keys = {s.get("seat_key") for s in seats_list}
                for fb_key in rdata.get("fallback_seats") or []:
                    if fb_key in existing_keys:
                        continue
                    fb_cfg = rev_cfg.get("seats", {}).get(fb_key)
                    if not fb_cfg:
                        continue
                    fb_rec = build_seat_record(
                        seat_id=f"seat-{len(seats_list) + 1:02d}",
                        seat_key=fb_key,
                        display_name=f"{fb_key}(fallback)",
                        origin="headless",
                        model=fb_cfg.get("model"),
                        author_vendor=author_vendor,
                        egress=str(fb_cfg.get("egress") or "run_with_proxy"),
                        delivered=rdata.get("delivered_default") or "full",
                        is_fallback=True,
                    )
                    _launch_seat_record(fb_rec)
                    seats_list.append(fb_rec)
                    rdata["fallback_triggered"] = True
                    break

            atomic_write_json(round_file, rdata)

    while True:
        _reap_finished(at_deadline=False)
        sealed, final_rdata = try_seal_round(
            board_dir=board_dir,
            round_dir=round_dir,
            round_file=round_file,
            state_root=state_root,
            dispatch_started_monotonic=dispatch_start,
            force_deadline=False,
        )
        if sealed:
            break
        if time.monotonic() >= deadline_mono:
            _reap_finished(at_deadline=True)
            _, final_rdata = try_seal_round(
                board_dir=board_dir,
                round_dir=round_dir,
                round_file=round_file,
                state_root=state_root,
                dispatch_started_monotonic=dispatch_start,
                force_deadline=True,
            )
            break
        time.sleep(poll_interval)

    board_meta_latest = read_json(board_dir / "board.json")
    wake_info = trigger_author_wakeup(board_meta_latest, round_num, board_dir)
    with board_lock(board_dir):
        final_rdata = read_json(round_file)
        final_rdata["wakeup"] = wake_info
        atomic_write_json(round_file, final_rdata)

    print(json.dumps({
        "board_id": board_id,
        "alias": board_meta_latest["alias"],
        "round": round_num,
        "sealed": final_rdata.get("sealed"),
        "seal_reason": final_rdata.get("seal_reason"),
        "seats": [
            {
                "seat_id": s["seat_id"],
                "display_name": s.get("display_name"),
                "status": s.get("status"),
                "parse_state": s.get("parse_state"),
                "verdict": s.get("verdict"),
                "exit_code": s.get("exit_code"),
            }
            for s in final_rdata.get("seats", [])
        ],
        "wakeup": wake_info,
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_join(args: argparse.Namespace) -> int:
    state_root = get_state_root()
    repo_hint = Path(args.repo).resolve() if args.repo else None

    if args.ticket:
        try:
            t_bid, t_round, t_seat, t_secret = parse_ticket(args.ticket)
            _, board_dir, _ = resolve_board(t_bid, state_root=state_root)
        except (ValueError, BoardResolutionError) as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 2
        round_dir = board_dir / f"round-{t_round:02d}"
        rdata = read_json(round_dir / "round.json")
        is_late = bool(rdata.get("sealed")) or (round_dir / ".closed").exists()
        for s in rdata.get("seats", []):
            if s["seat_id"] == t_seat and s.get("ticket_secret") == t_secret:
                print(json.dumps({
                    "mode": "late" if is_late else "active_round",
                    "board_id": t_bid,
                    "round": t_round,
                    "seat_id": t_seat,
                    "ticket": args.ticket,
                    "snapshot_id": rdata["snapshot_id"],
                    "request_md": str(round_dir / "input/request.md"),
                    "snapshot_worktree": rdata["snapshot_worktree"],
                    "deadline": rdata["deadline"],
                }, ensure_ascii=False, indent=2))
                return 0
        # RG2-5: Also match late_tickets!
        late_entry = (rdata.get("late_tickets") or {}).get(t_seat)
        if late_entry and late_entry.get("ticket_secret") == t_secret:
            print(json.dumps({
                "mode": "late",
                "board_id": t_bid,
                "round": t_round,
                "seat_id": t_seat,
                "ticket": args.ticket,
                "snapshot_id": rdata["snapshot_id"],
                "request_md": str(round_dir / "input/request.md"),
                "snapshot_worktree": rdata["snapshot_worktree"],
                "deadline": rdata["deadline"],
            }, ensure_ascii=False, indent=2))
            return 0
        print("错误: 凭据校验不匹配", file=sys.stderr)
        return 2

    try:
        board_id, board_dir, _ = resolve_board(args.board, repo_hint=repo_hint, state_root=state_root)
    except BoardResolutionError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    board_meta = read_json(board_dir / "board.json")
    round_num = int(args.round or board_meta["current_round"])
    round_dir = board_dir / f"round-{round_num:02d}"
    round_file = round_dir / "round.json"
    if not round_file.is_file():
        print(f"错误: 讨论区尚未开启第 {round_num:02d} 轮", file=sys.stderr)
        return 2

    with seal_and_board_lock(round_dir, board_dir):
        rdata = read_json(round_file)
        pscan = rdata.get("privacy_scan") or {}
        if not pscan.get("passed") and not pscan.get("bypassed"):
            print(f"隐私闸门拦截: 第 {round_num:02d} 轮未通过隐私扫描，拒绝加入评审。", file=sys.stderr)
            return 2

        display_name = (args.as_name or "interactive").strip()
        smodel = (args.model or "").strip() or None
        author_vendor = str(board_meta.get("author_vendor") or "unknown")
        # R3: Inherit actual round delivered scope rather than hardcoding "full"!
        delivered_scope = str(rdata.get("delivered_default") or "full")

        if rdata.get("sealed") or (round_dir / ".closed").exists():
            late_idx = len(rdata.get("late_tickets") or {}) + 1
            seat_id = f"seat-late-{late_idx:02d}"
            ticket, secret = make_ticket(board_id, round_num, seat_id)
            late_tickets = dict(rdata.get("late_tickets") or {})
            late_tickets[seat_id] = {
                "display_name": display_name,
                "model": smodel,
                "vendor": derive_vendor(smodel),
                "delivered": delivered_scope,
                "ticket_secret": secret,
                "joined_at": utc_now_iso(),
            }
            rdata["late_tickets"] = late_tickets
            atomic_write_json(round_file, rdata)
            mode = "late"
            notice = f"第 {round_num:02d} 轮已封轮；你的提交将归入 round-{round_num:02d}/late/，不阻塞当前轮次，后续开启的新轮次将自动带入。"
        else:
            seats_list = rdata.get("seats", [])
            seat_id = f"seat-{len(seats_list) + 1:02d}"
            ticket, secret = make_ticket(board_id, round_num, seat_id)
            seats_list.append(
                build_seat_record(
                    seat_id=seat_id,
                    seat_key="interactive",
                    display_name=display_name,
                    origin="interactive_join",
                    model=smodel,
                    author_vendor=author_vendor,
                    egress="interactive",
                    delivered=delivered_scope,
                    status="joined",
                    extra={"ticket_secret": secret, "joined_at": utc_now_iso()},
                )
            )
            rdata["seats"] = seats_list
            atomic_write_json(round_file, rdata)
            mode = "active_round"
            notice = f"已成功占席 {seat_id}；dispatch 将等待你通过 `submit --ticket` 交稿（直至 deadline）。"

    print(json.dumps({
        "mode": mode,
        "notice": notice,
        "board_id": board_id,
        "alias": board_meta["alias"],
        "round": round_num,
        "seat_id": seat_id,
        "display_name": display_name,
        "ticket": ticket,
        "delivered": delivered_scope,
        "snapshot_id": rdata["snapshot_id"],
        "request_md": str(round_dir / "input/request.md"),
        "snapshot_worktree": rdata["snapshot_worktree"],
        "deadline": rdata["deadline"],
    }, ensure_ascii=False, indent=2))
    return 0


def cmd_submit(args: argparse.Namespace) -> int:
    state_root = get_state_root()
    try:
        board_id, round_num, seat_id, secret = parse_ticket(args.ticket)
        _, board_dir, _ = resolve_board(board_id, state_root=state_root)
    except (ValueError, BoardResolutionError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    round_dir = board_dir / f"round-{round_num:02d}"
    round_file = round_dir / "round.json"
    if not round_file.is_file():
        print(f"错误: 凭据指向的轮次不存在: round-{round_num:02d}", file=sys.stderr)
        return 2

    if args.file:
        fpath = Path(args.file).expanduser()
        if not fpath.is_file():
            print(f"错误: 评审文件不存在: {fpath}", file=sys.stderr)
            return 2
        content = fpath.read_text(encoding="utf-8")
    else:
        content = sys.stdin.read()

    rdata_preview = read_json(round_file)
    expected_snapshot_id = str(rdata_preview["snapshot_id"])
    parsed = parse_review_markdown(
        content,
        expected_snapshot_id=expected_snapshot_id,
        round_num=round_num,
        seat_id=seat_id,
        seat_label=seat_id,
    )
    if parsed["seat_state"] == "incomplete":
        print(
            f"错误: 提交内容不符合输出契约 ({parsed['reason']}): {'; '.join(parsed['warnings'])}\n"
            f"请确保包含 `## 结论: 通过 | 请求修改 | 需人工判断` 与 `## 快照: {expected_snapshot_id}`。",
            file=sys.stderr,
        )
        return 2

    with seal_and_board_lock(round_dir, board_dir):
        rdata = read_json(round_file)
        is_round_sealed = bool(rdata.get("sealed")) or (round_dir / ".closed").exists()

        matched_seat: dict[str, Any] | None = None
        for s in rdata.get("seats", []):
            if s["seat_id"] == seat_id:
                if s.get("ticket_secret") != secret:
                    print("错误: 提交凭据密钥不匹配", file=sys.stderr)
                    return 2
                matched_seat = s
                break

        late_tickets = rdata.get("late_tickets") or {}
        matched_late = late_tickets.get(seat_id)
        if matched_seat is None and (not matched_late or matched_late.get("ticket_secret") != secret):
            print(f"错误: 未找到与凭据匹配的席位 {seat_id}", file=sys.stderr)
            return 2

        if is_round_sealed or matched_seat is None:
            late_dir = round_dir / "late"
            late_dir.mkdir(parents=True, exist_ok=True)
            late_path = late_dir / f"{seat_id}.md"
            if late_path.is_file() and not args.replace:
                print(f"错误: 迟到席位报告 {late_path} 已存在；如需覆盖请传 --replace", file=sys.stderr)
                return 2
            atomic_write_text(late_path, content.rstrip() + "\n")
            late_subs = list(rdata.get("late_submissions") or [])
            late_subs.append({
                "seat_id": seat_id,
                "display_name": (matched_seat or matched_late or {}).get("display_name", seat_id),
                "path": str(late_path),
                "submitted_at": utc_now_iso(),
            })
            rdata["late_submissions"] = late_subs
            atomic_write_json(round_file, rdata)
            print(json.dumps({
                "destination": "late",
                "board_id": board_id,
                "round": round_num,
                "seat_id": seat_id,
                "path": str(late_path),
            }, ensure_ascii=False, indent=2))
            return 0

        if matched_seat.get("status") == "done" and not args.replace:
            print(f"错误: 席位 {seat_id} 已完成交稿，拒绝重复覆盖（如需覆盖请显式传 --replace）", file=sys.stderr)
            return 2

        # R8: Stage interactive review in inflight dir outside <board> until seal so running peers cannot read it!
        existing_stage = matched_seat.get("staged_dir")
        stage_dir = (
            Path(str(existing_stage))
            if existing_stage and Path(str(existing_stage)).is_dir()
            else allocate_inflight_stage_dir(state_root, board_id, round_num, seat_id)
        )
        staged_review = stage_dir / f"{seat_id}.md"
        atomic_write_text(staged_review, content.rstrip() + "\n")
        matched_seat["staged_dir"] = str(stage_dir)
        matched_seat["status"] = "done"
        matched_seat["parse_state"] = parsed["seat_state"]
        matched_seat["verdict"] = parsed["verdict"]
        matched_seat["finished_at"] = utc_now_iso()
        atomic_write_json(round_file, rdata)

    print(json.dumps({
        "destination": "reviews",
        "staged_until_seal": True,
        "board_id": board_id,
        "round": round_num,
        "seat_id": seat_id,
        "parse_state": parsed["seat_state"],
        "verdict": parsed["verdict"],
        "path": str(round_dir / "reviews" / f"{seat_id}.md"),
    }, ensure_ascii=False, indent=2))
    return 0
