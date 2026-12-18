"""Read-only observability helpers for `dispatch` completion summaries and `status <board>` live progress."""

from __future__ import annotations

import copy
import time
from typing import Any

from .entrypoint import format_self_board_command
from .privacy import redact_text
from .scheduling import as_epoch, parse_utc_iso

SAFE_STRUCTURAL_REASONS = frozenset({
    "seat_timeout",
    "deadline_timeout",
    "empty_output",
    "insufficient_budget",
    "invalid_staged_dir",
    "redaction_list_unreadable",
    "seat_config_missing",
    "egress_script_missing",
    "cli_binary_not_found",
    "invalid_seat_config",
    "launch_error_redaction_unavailable",
})
UNVERIFIED_LEGACY_DIAGNOSTIC = "<unverified_legacy_diagnostic>"


def _sanitize_failure_reason(raw_reason: Any, *, origin: Any, redaction_verified: Any) -> str | None:
    """Mask unverified pre-upgrade headless free-text failure reasons; redact verified/interactive diagnostics."""
    if raw_reason is None:
        return None
    reason = str(raw_reason)
    if not reason:
        return reason
    if (
        str(origin or "headless") != "interactive_join"
        and not bool(redaction_verified)
        and reason not in SAFE_STRUCTURAL_REASONS
    ):
        return UNVERIFIED_LEGACY_DIAGNOSTIC
    return redact_text(reason)


def _sanitize_attempts(attempts_raw: Any, *, seat_origin: Any) -> list[dict[str, Any]]:
    if not isinstance(attempts_raw, list):
        return []
    out: list[dict[str, Any]] = []
    for att in attempts_raw:
        if not isinstance(att, dict):
            continue
        att_copy = copy.deepcopy(att)
        att_copy["failure_reason"] = _sanitize_failure_reason(
            att.get("failure_reason"),
            origin=att.get("origin") or seat_origin,
            redaction_verified=att.get("redaction_verified"),
        )
        out.append(att_copy)
    return out


def build_cli_upgrade_hints(alias: str, final_rdata: dict[str, Any]) -> list[dict[str, Any]]:
    """Human-facing reminders for seats whose CLI rejected the requested model (likely an outdated CLI)."""
    hints: list[dict[str, Any]] = []
    for s in final_rdata.get("seats", []):
        if not s.get("model_unsupported"):
            continue
        name = s.get("display_name") or s.get("seat_key") or s.get("seat_id")
        model = s.get("model") or "<未指定>"
        retry_cmd = format_self_board_command("dispatch", str(alias), "--retry-failed")
        hints.append({
            "seat_id": s.get("seat_id"),
            "display_name": name,
            "model": model,
            "message": (
                f"席位 {name} 报告模型 `{model}` 不受支持，可能是本机 `{name}` CLI 版本过旧。"
                f"请升级该 CLI 后执行 `{retry_cmd}`；"
                "若已是最新版，请确认账号有该模型的使用权限。"
            ),
        })
    return hints


def build_dispatch_summary(
    board_id: str,
    alias: str,
    round_num: int,
    final_rdata: dict[str, Any],
    wake_info: dict[str, Any],
) -> dict[str, Any]:
    """Build the JSON completion summary emitted at the end of `dispatch`."""
    round_budget_sec = (
        final_rdata.get("round_budget_sec")
        if final_rdata.get("round_budget_sec") is not None
        else final_rdata.get("timeout_sec")
    )
    seats_out: list[dict[str, Any]] = []
    for s in final_rdata.get("seats", []):
        seats_out.append({
            "seat_id": s["seat_id"],
            "display_name": s.get("display_name"),
            "status": s.get("status"),
            "parse_state": s.get("parse_state"),
            "verdict": s.get("verdict"),
            "exit_code": s.get("exit_code"),
            "duration_sec": s.get("duration_sec"),
            "timeout_sec": s.get("timeout_sec"),
            "auto_retries_used": int(s.get("auto_retries_used") or 0),
            "failure_reason": _sanitize_failure_reason(
                s.get("failure_reason"),
                origin=s.get("origin"),
                redaction_verified=s.get("redaction_verified"),
            ),
            "retry_skipped": s.get("retry_skipped"),
            "model_unsupported": bool(s.get("model_unsupported")),
            "attempts": _sanitize_attempts(s.get("attempts"), seat_origin=s.get("origin")),
        })
    return {
        "board_id": board_id,
        "alias": alias,
        "round": round_num,
        "sealed": final_rdata.get("sealed"),
        "seal_reason": final_rdata.get("seal_reason"),
        "timeout_mode": final_rdata.get("timeout_mode"),
        "round_budget_sec": round_budget_sec,
        "fallback_skipped": copy.deepcopy(final_rdata.get("fallback_skipped")),
        "cli_upgrade_hints": build_cli_upgrade_hints(alias, final_rdata),
        "seats": seats_out,
        "wakeup": copy.deepcopy(wake_info),
    }


def enrich_round_status_readonly(rdata: dict[str, Any], *, now_epoch: float | None = None) -> dict[str, Any]:
    """Return a deep copy of `rdata` enriched with live `elapsed_sec`, `remaining_sec`, and `progress`."""
    out = copy.deepcopy(rdata)
    if not out or out.get("sealed"):
        return out

    now = float(time.time() if now_epoch is None else now_epoch)
    win_start = as_epoch(out.get("dispatch_started_epoch"))
    if win_start is None:
        win_start = parse_utc_iso(out.get("dispatch_started_at"))
    legacy_started = any(
        s.get("origin") == "headless" and str(s.get("status") or "pending") != "pending"
        for s in out.get("seats", [])
    )
    window_started = (win_start is not None) or legacy_started

    round_dl = as_epoch(out.get("deadline_epoch"))
    if round_dl is None:
        round_dl = parse_utc_iso(out.get("deadline"))
    if win_start is None and window_started and round_dl is not None:
        t_round = as_epoch(out.get("timeout_sec"))
        if t_round is not None:
            win_start = round_dl - t_round

    if window_started:
        out["elapsed_sec"] = round(max(0.0, now - win_start), 1) if win_start is not None else None
        out["remaining_sec"] = round(max(0.0, round_dl - now), 1) if round_dl is not None else None

    for s in out.get("seats", []):
        st = str(s.get("status") or "")
        if st == "running":
            started = as_epoch(s.get("started_epoch"))
            if started is None:
                started = parse_utc_iso(s.get("started_at"))
            t_sec = as_epoch(s.get("timeout_sec"))
            seat_dl = as_epoch(s.get("seat_deadline_epoch"))
            if seat_dl is None and started is not None and t_sec is not None:
                seat_dl = started + t_sec
            win_dl = as_epoch(s.get("attempt_round_deadline_epoch"))
            if win_dl is None and window_started:
                win_dl = round_dl
            cands = [dl for dl in (seat_dl, win_dl) if dl is not None]
            eff_dl = min(cands) if cands else None
            elapsed = round(max(0.0, now - started), 1) if started is not None else None
            rem = round(max(0.0, eff_dl - now), 1) if eff_dl is not None else None
            capped = bool(seat_dl is not None and win_dl is not None and win_dl < seat_dl)
            if elapsed is not None and rem is not None:
                progress = (
                    f"running {elapsed}s, {rem}s left (capped by round deadline)"
                    if capped
                    else f"running {elapsed}s, {rem}s left"
                )
            elif elapsed is not None:
                progress = f"running {elapsed}s"
            else:
                progress = "running"
            s["elapsed_sec"] = elapsed
            s["remaining_sec"] = rem
            s["progress"] = progress
        elif st == "joined":
            joined_ep = as_epoch(s.get("joined_epoch"))
            if joined_ep is None:
                joined_ep = parse_utc_iso(s.get("joined_at"))
            elapsed = round(max(0.0, now - joined_ep), 1) if joined_ep is not None else None
            rem = round(max(0.0, round_dl - now), 1) if (window_started and round_dl is not None) else None
            if elapsed is not None and rem is not None:
                progress = f"joined {elapsed}s ago, {rem}s left"
            elif elapsed is not None:
                progress = f"joined {elapsed}s ago (awaiting dispatch)"
            else:
                progress = "joined"
            s["elapsed_sec"] = elapsed
            s["remaining_sec"] = rem
            s["progress"] = progress
        elif st == "retrying":
            nb = as_epoch(s.get("retry_not_before_epoch"))
            if nb is None:
                nb = parse_utc_iso(s.get("retry_not_before"))
            fin_ep = as_epoch(s.get("completed_epoch"))
            if fin_ep is None:
                atts = s.get("attempts") or []
                last_fin = atts[-1].get("finished_at") if atts and isinstance(atts[-1], dict) else None
                fin_ep = parse_utc_iso(last_fin) or parse_utc_iso(s.get("finished_at"))
            elapsed = round(max(0.0, now - fin_ep), 1) if fin_ep is not None else None
            rem = round(max(0.0, nb - now), 1) if nb is not None else None
            used = int(s.get("auto_retries_used") or 0)
            progress = f"retrying #{used} in {rem}s" if rem is not None else f"retrying #{used}"
            s["elapsed_sec"] = elapsed
            s["remaining_sec"] = rem
            s["progress"] = progress

    return out
