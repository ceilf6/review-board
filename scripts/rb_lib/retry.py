"""Seat failure retry policy (§3.3): failure classification, egress-transient detection and backoff decisions.

Pure functions only; `cmd_round` owns persistence and orchestration.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .scheduling import retry_backoff, seat_max_retries, seat_timeout

RETRYING_STATUS = "retrying"
INSUFFICIENT_BUDGET = "insufficient_budget"

EGRESS_DETERMINISTIC_MARKERS = ("[纯净度不达标]", "[机房", "[非目标地区]", "黑名单")
_TRANSIENT_EGRESS_RE = re.compile(
    r"\bcurl=(?:7|16|28|35|52|55|56)\b|curl:\s*\((?:7|16|28|35|52|55|56)\)|SSL connection timeout|SSL_ERROR_SYSCALL"
)
ARCHIVED_ATTEMPT_FIELDS = (
    "attempt_id",
    "status",
    "failure_reason",
    "exit_code",
    "duration_sec",
    "finished_at",
    "verdict",
    "parse_state",
)


def is_transient_egress_failure(egress_log_text: str) -> bool:
    """A deterministic policy rejection always wins over any earlier transient curl error in the same log."""
    if any(marker in egress_log_text for marker in EGRESS_DETERMINISTIC_MARKERS):
        return False
    return bool(_TRANSIENT_EGRESS_RE.search(egress_log_text))


def is_retryable_failure(srec: dict[str, Any]) -> bool:
    if srec.get("origin") != "headless" or srec.get("is_fallback") or srec.get("non_retryable"):
        return False
    status = str(srec.get("status") or "")
    reason = str(srec.get("failure_reason") or "")
    if status == "timeout":
        return reason == "seat_timeout"
    if status == "blocked:egress":
        return bool(srec.get("egress_transient"))
    return status == "failed"


def retry_policy(rev_cfg: dict[str, Any], srec: dict[str, Any], *, scheduling_v2: bool) -> tuple[int, float]:
    """`(max_auto_retries, backoff_sec)`; legacy rounds never auto-retry."""
    if not scheduling_v2:
        return 0, 0.0
    max_retries = seat_max_retries(rev_cfg, str(srec.get("seat_key") or ""), is_fallback=bool(srec.get("is_fallback")))
    return max_retries, retry_backoff(rev_cfg)


@dataclass(frozen=True)
class RetryDecision:
    retry: bool
    reason: str | None = None
    backoff_sec: float = 0.0


def decide_retry(
    srec: dict[str, Any],
    rev_cfg: dict[str, Any],
    *,
    scheduling_v2: bool,
    now_epoch: float,
    deadline_epoch: float,
) -> RetryDecision:
    if not is_retryable_failure(srec):
        return RetryDecision(False, "non_retryable")
    max_retries, backoff = retry_policy(rev_cfg, srec, scheduling_v2=scheduling_v2)
    if int(srec.get("auto_retries_used") or 0) >= max_retries:
        return RetryDecision(False, "exhausted")
    seat_key = srec.get("seat_key")
    if seat_key not in (rev_cfg.get("seats") or {}):
        return RetryDecision(False, "non_retryable")
    if deadline_epoch - now_epoch < backoff + seat_timeout(rev_cfg, seat_key):
        return RetryDecision(False, INSUFFICIENT_BUDGET)
    return RetryDecision(True, None, backoff)


def archive_attempt(srec: dict[str, Any]) -> None:
    """Idempotently append the current finished attempt to `srec["attempts"]` keyed by `attempt_id`."""
    attempt_id = srec.get("attempt_id")
    if not attempt_id:
        return
    attempts = list(srec.get("attempts") or [])
    entry = {k: srec.get(k) for k in ARCHIVED_ATTEMPT_FIELDS}
    entry["auto_retry"] = int(srec.get("auto_retries_used") or 0) > 0
    attempts[:] = [a for a in attempts if a.get("attempt_id") != attempt_id]
    attempts.append(entry)
    srec["attempts"] = attempts
