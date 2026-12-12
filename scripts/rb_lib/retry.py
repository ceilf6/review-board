"""Seat failure retry policy (§3.3): failure classification, egress-transient detection, backoff & state transitions.

Pure functions only; `cmd_round` and `staging` own lock acquisition and disk persistence.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .scheduling import epoch_to_iso, retry_backoff, seat_max_retries, seat_timeout

RETRYING_STATUS = "retrying"
INSUFFICIENT_BUDGET = "insufficient_budget"

EGRESS_DETERMINISTIC_MARKERS = ("[纯净度不达标]", "[机房", "[非目标地区]", "黑名单")
_TRANSIENT_EGRESS_RE = re.compile(
    r"\bcurl=(?:7|16|28|35|52|55|56)\b|curl:\s*\((?:7|16|28|35|52|55|56)\)|SSL connection timeout|SSL_ERROR_SYSCALL"
)
# CLI 不认识所请求模型的报错特征（常见于本机 CLI 版本过旧）。命中时只提醒用户升级，不自动升级。
_MODEL_UNSUPPORTED_RE = re.compile(
    r"model\b[^\n]{0,120}?\bis not supported"
    r"|\bunsupported model\b"
    r"|\bunknown model\b"
    r"|\bmodel_not_found\b"
    r"|model[^\n]{0,120}?\bdoes not exist"
    r"|may not exist or you may not have access",
    re.IGNORECASE,
)
ARCHIVED_ATTEMPT_FIELDS = (
    "attempt_id",
    "status",
    "failure_reason",
    "model_unsupported",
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


def is_model_unsupported_failure(output_text: str) -> bool:
    """CLI output says the requested model is unknown/unsupported: retrying the same binary cannot help."""
    return bool(_MODEL_UNSUPPORTED_RE.search(output_text or ""))


def is_retryable_failure(srec: dict[str, Any]) -> bool:
    if (
        srec.get("origin") != "headless"
        or srec.get("is_fallback")
        or srec.get("non_retryable")
        or srec.get("model_unsupported")
    ):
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


def plan_retry(srec: dict[str, Any], decision: RetryDecision, *, now_epoch: float) -> None:
    """Park a failed primary seat in `retrying` backoff until `now_epoch + decision.backoff_sec`."""
    not_before = now_epoch + decision.backoff_sec
    srec["auto_retries_used"] = int(srec.get("auto_retries_used") or 0) + 1
    srec["last_failure"] = {
        "attempt_id": srec.get("attempt_id"),
        "status": srec.get("status"),
        "failure_reason": srec.get("failure_reason"),
    }
    srec["status"] = RETRYING_STATUS
    srec["retry_not_before_epoch"] = not_before
    srec["retry_not_before"] = epoch_to_iso(not_before)


def release_retry_plan(srec: dict[str, Any], reason: str, fallback_failure_reason: Any = None) -> None:
    """Roll back a planned retry that will not execute, restoring the previous terminal failure."""
    last = srec.pop("last_failure", None) or {}
    srec["status"] = last.get("status") or "failed"
    srec["failure_reason"] = last.get("failure_reason") if last.get("failure_reason") is not None else fallback_failure_reason
    srec["retry_skipped"] = reason
    srec.pop("retry_not_before", None)
    srec.pop("retry_not_before_epoch", None)
    srec["auto_retries_used"] = max(0, int(srec.get("auto_retries_used") or 0) - 1)


def backfill_attempt_auto_retry(srec: dict[str, Any]) -> None:
    """Preserve whether an in-flight pre-upgrade attempt was launched as an auto-retry before resetting window quota."""
    if "attempt_auto_retry" not in srec and srec.get("status") == "running":
        srec["attempt_auto_retry"] = int(srec.get("auto_retries_used") or 0) > 0


def reset_manual_retry_state(srec: dict[str, Any]) -> None:
    """Clear per-window retry counters and transient backoff fields for `--retry-failed` or incomplete-retry resume."""
    srec["auto_retries_used"] = 0
    srec.pop("retry_skipped", None)
    srec.pop("retry_not_before", None)
    srec.pop("retry_not_before_epoch", None)
    srec.pop("last_failure", None)


def archive_attempt(srec: dict[str, Any]) -> None:
    """Idempotently append or update the current finished attempt in `srec["attempts"]` keyed by `attempt_id`."""
    attempt_id = srec.get("attempt_id")
    if not attempt_id:
        return
    attempts = list(srec.get("attempts") or [])
    entry = {k: srec.get(k) for k in ARCHIVED_ATTEMPT_FIELDS}
    entry["auto_retry"] = (
        bool(srec["attempt_auto_retry"])
        if "attempt_auto_retry" in srec
        else (int(srec.get("auto_retries_used") or 0) > 0)
    )
    entry["redaction_verified"] = bool(srec.get("redaction_verified"))
    attempts[:] = [a for a in attempts if a.get("attempt_id") != attempt_id]
    attempts.append(entry)
    srec["attempts"] = attempts
