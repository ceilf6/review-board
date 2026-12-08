"""Scheduling helpers: heterogeneous seat selection, per-seat timeouts, round budget, and clock math.

No filesystem or process side effects (only `paired_now`/`dispatch_window_expired` read the clock), so
dispatch/open decisions can be unit-tested without spawning seats.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Iterable

SCHEDULING_VERSION = 2
DEFAULT_SEAT_TIMEOUT_SEC = 900
DEFAULT_MAX_RETRIES = 1
DEFAULT_RETRY_BACKOFF_SEC = 15.0
BUDGET_SLACK_SEC = 60
LEGACY_FALLBACK_MIN_REMAINING_SEC = 5.0
LEGACY_ISO_TRUNCATION_TOLERANCE_SEC = 1.0
DEFAULT_SEAT_COUNT = 2


def derive_vendor(model: str | None) -> str:
    """Derive vendor strictly from effective pinned model string prefix (§8.3)."""
    if not model:
        return "unknown"
    m = str(model).strip().lower()
    if not m:
        return "unknown"
    if m.startswith("claude-"):
        return "anthropic"
    if m.startswith(("gpt-", "codex")) or re.match(r"^o\d", m):
        return "openai"
    if m.startswith("gemini-"):
        return "google"
    if m.startswith("deepseek-"):
        return "deepseek"
    if m.startswith(("minimax/", "minimax-", "abab")):
        return "minimax"
    return "unknown"


def paired_now() -> tuple[float, float]:
    """Sample wall clock and monotonic clock back-to-back so persisted epochs and in-memory deadlines agree."""
    return time.time(), time.monotonic()


def parse_utc_iso(raw: Any) -> float | None:
    """Parse an ISO-8601 timestamp (Python 3.10 compatible `...Z` suffix, sub-second precision) into an epoch."""
    if raw is None:
        return None
    txt = str(raw).strip()
    if not txt:
        return None
    if txt.endswith(("Z", "z")):
        txt = txt[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def epoch_to_iso(epoch: float, *, millis: bool = True) -> str:
    dt = datetime.fromtimestamp(float(epoch), tz=timezone.utc)
    if millis:
        return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def is_scheduling_v2(round_meta: dict[str, Any]) -> bool:
    try:
        return int(round_meta.get("scheduling_version") or 0) >= SCHEDULING_VERSION
    except (TypeError, ValueError):
        return False


def _seat_cli_names(seat_key: str, seat_cfg: dict[str, Any]) -> set[str]:
    names = {str(seat_key or "").strip().lower(), str(seat_cfg.get("kind") or "").strip().lower()}
    cli_raw = str(seat_cfg.get("cli") or "").strip()
    if cli_raw:
        names.add(Path(cli_raw).name.lower())
    argv_raw = seat_cfg.get("argv")
    if isinstance(argv_raw, list) and argv_raw and str(argv_raw[0]).strip():
        names.add(Path(str(argv_raw[0]).strip()).name.lower())
    names.discard("")
    names.discard("command")
    return names


def is_same_origin_seat(
    seat_key: str,
    seat_cfg: dict[str, Any] | None,
    *,
    author_cli: str | None,
    author_vendor: str | None,
) -> bool:
    """True when the seat runs the author's own CLI or a model from the author's own vendor."""
    cfg = seat_cfg or {}
    cli = str(author_cli or "").strip().lower()
    if cli and cli in _seat_cli_names(seat_key, cfg):
        return True
    vendor = str(author_vendor or "").strip().lower()
    if vendor and vendor != "unknown" and derive_vendor(cfg.get("model")) == vendor:
        return True
    return False


def is_same_cli_seat(seat_key: str, seat_cfg: dict[str, Any] | None, author_cli: str | None) -> bool:
    cli = str(author_cli or "").strip().lower()
    return bool(cli) and cli in _seat_cli_names(seat_key, seat_cfg or {})


def is_seat_supported_on_platform(seat_cfg: dict[str, Any] | None) -> bool:
    """Return False for seats requiring macOS Seatbelt sandboxing (`mcode`) on unsupported hosts."""
    cfg = seat_cfg or {}
    if cfg.get("kind") == "mcode" and not cfg.get("allow_unsandboxed"):
        return sys.platform == "darwin" and os.access("/usr/bin/sandbox-exec", os.X_OK)
    return True


def _valid_fallbacks(
    cfg: dict[str, Any],
    primaries: list[str],
    *,
    author_cli: str | None,
    author_vendor: str | None,
) -> list[str]:
    seats = cfg.get("seats") or {}

    def _same(k: str) -> bool:
        return is_same_origin_seat(k, seats.get(k), author_cli=author_cli, author_vendor=author_vendor)

    def _ok(k: str) -> bool:
        return k in seats and k not in primaries and is_seat_supported_on_platform(seats.get(k))

    configured = [k for k in (cfg.get("fallback_seats") or []) if _ok(k)]
    picked = [k for k in configured if not _same(k)]
    if configured and not picked and cfg.get("candidate_seats"):
        picked = [k for k in cfg["candidate_seats"] if _ok(k) and not _same(k)]
    return picked


def select_round_seats(
    cfg: dict[str, Any],
    *,
    explicit_seats: list[str] | None,
    no_fallback: bool,
    author_cli: str | None,
    author_vendor: str | None,
) -> tuple[list[str], list[str], list[str]]:
    """Return `(primary_seats, fallback_seats, warnings)` for a new round.

    - Explicit `--seats` wins as-is (same-origin seats are kept but recorded as `peer`);
      unsupported platform seats (e.g. `mcode` on non-macOS) fail fast here.
    - Otherwise `candidate_seats` filtered by platform support and same-origin, first `default_seat_count` entries.
    - Otherwise legacy static `default_seats`.
    """
    seats = cfg.get("seats") or {}
    warnings: list[str] = []
    if explicit_seats is not None:
        primaries = list(explicit_seats)
        for key in primaries:
            if key in seats and not is_seat_supported_on_platform(seats.get(key)):
                raise ValueError(
                    f"席位 {key!r} 当前仅支持 macOS（需要 /usr/bin/sandbox-exec 只读沙箱），无法在当前平台使用。"
                )
    elif cfg.get("candidate_seats"):
        count = max(1, int(cfg.get("default_seat_count") or DEFAULT_SEAT_COUNT))
        cands = [
            k for k in cfg["candidate_seats"]
            if k in seats and is_seat_supported_on_platform(seats.get(k))
        ]
        filtered = [
            k for k in cands
            if not is_same_origin_seat(k, seats.get(k), author_cli=author_cli, author_vendor=author_vendor)
        ]
        if not filtered:
            filtered = cands
            if cands:
                warnings.append("所有候选席位均与作者同源，已回退使用未过滤候选列表，这些席位将记为 peer。")
        primaries = filtered[:count]
    else:
        primaries = list(cfg.get("default_seats") or [])
        for key in primaries:
            if key in seats and not is_seat_supported_on_platform(seats.get(key)):
                raise ValueError(
                    f"席位 {key!r} 当前仅支持 macOS（需要 /usr/bin/sandbox-exec 只读沙箱），无法在当前平台使用。"
                )
    fallbacks = [] if no_fallback else _valid_fallbacks(cfg, primaries, author_cli=author_cli, author_vendor=author_vendor)
    return primaries, fallbacks, warnings


def _positive_or_zero(raw: Any, fallback: float) -> float:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return fallback
    return val if math.isfinite(val) and val >= 0 else fallback


def _positive_number(raw: Any) -> float | None:
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    return val


def seat_timeout(cfg: dict[str, Any], seat_key: str) -> float:
    """Per-seat wall-clock limit from the given config: seat `timeout_sec`, then the global default."""
    seat_cfg = (cfg.get("seats") or {}).get(seat_key) or {}
    for raw in (seat_cfg.get("timeout_sec"), cfg.get("default_seat_timeout_sec")):
        val = _positive_number(raw)
        if val is not None:
            return val
    return float(DEFAULT_SEAT_TIMEOUT_SEC)


def seat_max_retries(cfg: dict[str, Any], seat_key: str, *, is_fallback: bool = False) -> int:
    """Automatic retries for a primary seat (`max_retries` per seat, then `default_max_retries`, then 1)."""
    if is_fallback:
        return 0
    seat_cfg = (cfg.get("seats") or {}).get(seat_key) or {}
    for raw in (seat_cfg.get("max_retries"), cfg.get("default_max_retries")):
        if raw is None:
            continue
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            continue
    return int(DEFAULT_MAX_RETRIES)


def retry_backoff(cfg: dict[str, Any]) -> float:
    """Backoff seconds between automatic retry attempts."""
    return _positive_or_zero(cfg.get("retry_backoff_sec"), float(DEFAULT_RETRY_BACKOFF_SEC))


def compute_round_budget(
    cfg: dict[str, Any],
    primaries: Iterable[str],
    fallbacks: Iterable[str],
    *,
    join_grace_sec: float = 0.0,
) -> int:
    """Auto round budget = slowest primary (timeouts × attempts + backoffs) + first fallback + slack."""
    backoff = retry_backoff(cfg)
    primary_budget = 0.0
    for key in primaries:
        retries = seat_max_retries(cfg, key)
        primary_budget = max(primary_budget, seat_timeout(cfg, key) * (1 + retries) + backoff * retries)
    fb_list = list(fallbacks)
    fallback_budget = seat_timeout(cfg, fb_list[0]) if fb_list else 0.0
    grace = math.ceil(max(0.0, float(join_grace_sec or 0.0)))
    return int(math.ceil(max(primary_budget + fallback_budget, grace))) + BUDGET_SLACK_SEC


def explicit_timeout_warnings(
    cfg: dict[str, Any],
    primaries: Iterable[str],
    timeout_sec: float,
    fallbacks: Iterable[str] = (),
) -> list[str]:
    warnings = []
    for key in primaries:
        t = seat_timeout(cfg, key)
        if t > timeout_sec:
            warnings.append(f"显式 --timeout {int(timeout_sec)}s 小于席位 `{key}` 的时限 {int(t)}s，该席位可能在交稿前被整轮截止终止。")
    fb_list = list(fallbacks)
    if fb_list:
        t = seat_timeout(cfg, fb_list[0])
        if t >= timeout_sec:
            cmp_word = "小于" if t > timeout_sec else "等于"
            warnings.append(
                f"显式 --timeout {int(timeout_sec)}s {cmp_word}替补席位 `{fb_list[0]}` 的时限 {int(t)}s，主席位失败时补位不会触发（记 fallback_skipped）。"
            )
    return warnings


def compute_next_poll_sleep(poll_interval: float, now_mono: float, deadlines_mono: Iterable[float | None]) -> float:
    """Sleep no longer than the poll interval and never past the nearest pending deadline."""
    sleep_for = max(0.0, float(poll_interval))
    for dl in deadlines_mono:
        if dl is None:
            continue
        sleep_for = min(sleep_for, max(0.0, dl - now_mono))
    return sleep_for


def as_epoch(raw: Any) -> float | None:
    """Read a persisted float epoch field (ints accepted, bools and strings rejected)."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def dispatch_window_expired(rdata: dict[str, Any], now_epoch: float | None = None) -> bool:
    """True once a started dispatch window passed its deadline, even if the dispatch process is offline."""
    now = time.time() if now_epoch is None else now_epoch
    if rdata.get("dispatch_started_epoch"):
        dl = as_epoch(rdata.get("deadline_epoch"))
        return dl is not None and now >= dl
    if is_scheduling_v2(rdata):
        return False
    # Legacy rounds dispatched by older versions: a started headless seat plus a passed ISO deadline.
    started = any(
        s.get("origin") == "headless" and str(s.get("status") or "pending") != "pending"
        for s in rdata.get("seats", [])
    )
    dl_iso = parse_utc_iso(rdata.get("deadline"))
    # Legacy ISO deadlines were truncated to whole seconds.
    return started and dl_iso is not None and now >= dl_iso + LEGACY_ISO_TRUNCATION_TOLERANCE_SEC


WINDOW_SAME = "same"  # crash re-entry of the persisted v2 window (possibly with a `--timeout` override)
WINDOW_RETRY = "retry"  # `--retry-failed` opened a new window
WINDOW_RENEWED = "renewed"  # first dispatch, or a legacy round (every dispatch opens a new window)


@dataclass(frozen=True)
class DispatchWindow:
    """Resolved window for one `dispatch` invocation (pure result of `resolve_dispatch_window`)."""

    mode: str
    timeout_sec: int
    timeout_mode: str | None
    start_epoch: float
    deadline_epoch: float
    warnings: list[str]
    launch_allowed: bool  # False when re-entering a window that already expired offline

    @property
    def renewed(self) -> bool:
        return self.mode != WINDOW_SAME


def round_primary_keys(round_meta: dict[str, Any]) -> list[str]:
    return [
        str(s.get("seat_key"))
        for s in round_meta.get("seats", [])
        if s.get("origin") == "headless" and not s.get("is_fallback")
    ]


def pending_fallback_keys(round_meta: dict[str, Any], cfg: dict[str, Any]) -> list[str]:
    """The round's single, not-yet-used fallback (first valid key not already on the roster), if any."""
    if round_meta.get("fallback_triggered"):
        return []
    if any(s.get("is_fallback") for s in round_meta.get("seats", [])):
        # The single fallback slot is already on the roster (running, done, or budget-skipped placeholder).
        return []
    seats_cfg = cfg.get("seats") or {}
    roster_keys = {str(s.get("seat_key")) for s in round_meta.get("seats", [])}
    return [k for k in (round_meta.get("fallback_seats") or []) if k in seats_cfg and k not in roster_keys][:1]


def resolve_dispatch_window(
    round_meta: dict[str, Any],
    cfg: dict[str, Any],
    *,
    explicit_timeout: int | None,
    retry_failed: bool,
    now_epoch: float,
) -> DispatchWindow:
    """Decide window renewal, round timeout, and warnings for a dispatch invocation.

    - v2 crash re-entry continues the persisted window; `--retry-failed`, the first dispatch, and legacy
      rounds open a new one.
    - An explicit `--timeout` is a hard cap measured from the window start (re-entry may shorten or extend it).
    - A new auto-mode window recomputes the budget from the current config.
    - Warnings always use the primary seats (same basis as `open`).
    """
    v2 = is_scheduling_v2(round_meta)
    resuming_inflight_retry = (
        not retry_failed
        and bool(round_meta.get("retry_window_inflight"))
        and bool(round_meta.get("dispatch_started_epoch"))
    )
    renewed = retry_failed or (not v2 and not resuming_inflight_retry) or not round_meta.get("dispatch_started_epoch")
    mode = round_meta.get("timeout_mode") if v2 else None
    warnings: list[str] = []
    primaries = round_primary_keys(round_meta)
    if explicit_timeout is not None:
        timeout_sec = int(explicit_timeout)
        if v2:
            mode = "explicit"
    else:
        timeout_sec = int(round_meta.get("timeout_sec") or 600)
        if v2 and renewed and mode == "auto":
            triggered_fallbacks = [
                str(s.get("seat_key"))
                for s in round_meta.get("seats", [])
                if s.get("origin") == "headless" and s.get("is_fallback")
            ]
            # Only the round's single, not-yet-used fallback still needs budget on top of the primaries.
            timeout_sec = compute_round_budget(
                cfg, primaries, pending_fallback_keys(round_meta, cfg), join_grace_sec=float(round_meta.get("join_grace_sec") or 0)
            )
            # An already-triggered fallback reruns in parallel with the primaries in the new window.
            for fb_key in triggered_fallbacks:
                timeout_sec = max(timeout_sec, int(math.ceil(seat_timeout(cfg, fb_key))) + BUDGET_SLACK_SEC)
    if v2 and mode == "explicit" and (explicit_timeout is not None or renewed):
        warnings = explicit_timeout_warnings(cfg, primaries, timeout_sec, pending_fallback_keys(round_meta, cfg))
    start = now_epoch if renewed else float(round_meta["dispatch_started_epoch"])
    return DispatchWindow(
        mode=WINDOW_RETRY if retry_failed else (WINDOW_RENEWED if renewed else WINDOW_SAME),
        timeout_sec=timeout_sec,
        timeout_mode=mode,
        start_epoch=start,
        deadline_epoch=start + timeout_sec,
        warnings=warnings,
        launch_allowed=now_epoch < start + timeout_sec,
    )
