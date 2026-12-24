"""Crash-window recovery, window generation tracking, fallback admission, and orphan adoption."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import sys
import time
from typing import Any, Callable

from .egress_config import PUBLIC_DEFAULT_EGRESS, validate_egress_value
from .locks import utc_now_iso
from .retry import (
    INSUFFICIENT_BUDGET,
    RETRYING_STATUS,
    archive_attempt,
    backfill_attempt_auto_retry,
    reset_manual_retry_state,
)
from .runners import (
    RunningSeat,
    build_running_seat_handle,
    build_seat_record,
    finalize_finished_seat,
    kill_running_seat,
    load_persisted_launch_spec,
    poll_running_seat,
    read_persisted_seat_pgid,
    should_trigger_fallback,
    validate_seat_stage_dir,
)
from .scheduling import (
    LEGACY_FALLBACK_MIN_REMAINING_SEC,
    LEGACY_ISO_TRUNCATION_TOLERANCE_SEC,
    WINDOW_RENEWED,
    WINDOW_RETRY,
    WINDOW_SAME,
    as_epoch,
    epoch_to_iso,
    is_same_cli_seat,
    is_scheduling_v2,
    paired_now,
    parse_utc_iso,
    pending_fallback_keys,
    resolve_dispatch_window,
    seat_timeout,
)
from .staging import is_empty_prefork_stage_dir, is_stage_quarantined

_SPAWNED_OUTPUT_SUFFIXES = ("pgid", "exit.rc", "md.part", "raw.json.part", "codex-last.part", "stderr.log", "md", "raw.json")


def cleanup_unspawned_stage_dir(stage_dir: Path, seat_id: str) -> bool:
    """Remove `stage_dir` after a pre-`Popen` startup error only when unquarantined and devoid of child outputs."""
    if not is_stage_quarantined(stage_dir, seat_id) and not any(
        (stage_dir / f"{seat_id}.{sfx}").exists() for sfx in _SPAWNED_OUTPUT_SUFFIXES
    ):
        shutil.rmtree(stage_dir, ignore_errors=True)
        return True
    return False


def fallback_eligible(seat: dict[str, Any]) -> bool:
    """A finished failure that may trigger the round's single fallback (never after a window-deadline kill)."""
    return (
        seat.get("status") not in (RETRYING_STATUS, "skipped")
        and should_trigger_fallback(seat)
        and seat.get("failure_reason") != "deadline_timeout"
    )


def _resolve_fallback_egress(fb_key: str, fb_cfg: dict[str, Any], rev_cfg: dict[str, Any]) -> str:
    if "egress" in fb_cfg:
        return validate_egress_value(fb_cfg["egress"], f"seats.{fb_key}.egress")
    if "default_egress" in rev_cfg:
        return validate_egress_value(rev_cfg["default_egress"], "default_egress")
    return PUBLIC_DEFAULT_EGRESS


def maybe_spawn_fallback_unlocked(
    rdata: dict[str, Any],
    rev_cfg: dict[str, Any],
    author_vendor: str,
    launch_fn: Callable[[dict[str, Any]], None],
    *,
    author_cli: str = "",
    now_epoch: float | None = None,
) -> None:
    """Launch at most one fallback seat per round, only if the remaining window can fit its timeout."""
    if rdata.get("sealed") or rdata.get("fallback_triggered"):
        return
    fb_key = next(iter(pending_fallback_keys(rdata, rev_cfg)), None)
    if fb_key is None:
        return
    now = time.time() if now_epoch is None else now_epoch
    dl = as_epoch(rdata.get("deadline_epoch"))
    if dl is None:
        dl = parse_utc_iso(rdata.get("deadline"))
    remaining = (dl - now) if dl is not None else 0.0
    v2 = is_scheduling_v2(rdata)
    if v2:
        required = seat_timeout(rev_cfg, fb_key)
        if remaining < required:
            fb_cfg = rev_cfg["seats"][fb_key]
            seats_list = rdata.get("seats", [])
            seats_list.append(
                build_seat_record(
                    seat_id=f"seat-{len(seats_list) + 1:02d}",
                    seat_key=fb_key,
                    display_name=f"{fb_key}(fallback)",
                    origin="headless",
                    model=fb_cfg.get("model"),
                    author_vendor=author_vendor,
                    egress=_resolve_fallback_egress(fb_key, fb_cfg, rev_cfg),
                    delivered=rdata.get("delivered_default") or "full",
                    is_fallback=True,
                    same_cli=is_same_cli_seat(fb_key, fb_cfg, author_cli),
                    extra={
                        "timeout_sec": required,
                        "status": "skipped",
                        "parse_state": "incomplete",
                        "failure_reason": "insufficient_budget",
                        "redaction_verified": True,
                        "attempt_window_generation": int(rdata.get("window_generation") or 1),
                    },
                )
            )
            rdata["seats"] = seats_list
            rdata["fallback_skipped"] = {
                "seat_key": fb_key,
                "reason": "insufficient_budget",
                "remaining_sec": round(max(0.0, remaining), 1),
                "required_sec": required,
                "at": utc_now_iso(),
            }
            return
    elif remaining <= LEGACY_FALLBACK_MIN_REMAINING_SEC:
        return
    fb_cfg = rev_cfg["seats"][fb_key]
    seats_list = rdata.get("seats", [])
    fb_rec = build_seat_record(
        seat_id=f"seat-{len(seats_list) + 1:02d}",
        seat_key=fb_key,
        display_name=f"{fb_key}(fallback)",
        origin="headless",
        model=fb_cfg.get("model"),
        author_vendor=author_vendor,
        egress=_resolve_fallback_egress(fb_key, fb_cfg, rev_cfg),
        delivered=rdata.get("delivered_default") or "full",
        is_fallback=True,
        same_cli=is_same_cli_seat(fb_key, fb_cfg, author_cli),
        extra={"timeout_sec": seat_timeout(rev_cfg, fb_key)} if v2 else None,
    )
    seats_list.append(fb_rec)
    rdata["seats"] = seats_list
    rdata["fallback_triggered"] = True
    rdata.pop("fallback_skipped", None)
    launch_fn(fb_rec)


def infer_prev_window_generation(round_meta: dict[str, Any]) -> int:
    """Infer persisted or pre-upgrade window generation (`0` before first dispatch, `>= 1` once dispatched)."""
    raw = round_meta.get("window_generation")
    if raw is not None and not isinstance(raw, bool):
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            pass
    already_dispatched = bool(round_meta.get("dispatch_started_epoch")) or any(
        s.get("origin") == "headless" and str(s.get("status") or "pending") != "pending"
        for s in round_meta.get("seats", [])
    )
    return 1 if already_dispatched else 0


def seat_attempt_generation(srec: dict[str, Any]) -> int:
    """Return the window generation an attempt belongs to (pre-upgrade attempts default to generation 1)."""
    raw = srec.get("attempt_window_generation")
    if raw is not None and not isinstance(raw, bool):
        try:
            val = int(raw)
            if val >= 1:
                return val
        except (TypeError, ValueError):
            pass
    return 1


def freeze_existing_attempts_before_renewal(
    round_meta: dict[str, Any],
    *,
    prev_gen: int,
    prev_deadline_epoch: float | None,
) -> None:
    """Single source of truth freezing previous window generation, auto-retry provenance, and legacy ISO deadlines."""
    frozen_gen = max(1, int(prev_gen))
    for srec in round_meta.get("seats", []):
        if srec.get("origin") != "headless":
            continue
        st = str(srec.get("status") or "pending")
        if st != "pending" and srec.get("attempt_window_generation") is None:
            srec["attempt_window_generation"] = frozen_gen
        if st == "running":
            backfill_attempt_auto_retry(srec)
            if as_epoch(srec.get("attempt_round_deadline_epoch")) is None and prev_deadline_epoch is not None:
                srec["attempt_round_deadline_epoch"] = prev_deadline_epoch
            if as_epoch(srec.get("started_epoch")) is None:
                legacy_start = parse_utc_iso(srec.get("started_at"))
                if legacy_start is not None:
                    srec["started_epoch"] = legacy_start


@dataclass(frozen=True)
class WindowBinding:
    """How pre-existing seats and running attempts relate to the dispatch window of this invocation."""

    mode: str
    window_generation: int
    start_epoch: float
    deadline_epoch: float
    launch_allowed: bool = True
    resuming_incomplete_retry: bool = False

    def bind_before_classification(self, srec: dict[str, Any]) -> None:
        if self.mode == WINDOW_SAME and seat_attempt_generation(srec) == self.window_generation:
            srec["attempt_round_deadline_epoch"] = self.deadline_epoch

    def live_window_deadline(self, srec: dict[str, Any]) -> float | None:
        """Window deadline a live orphan must already respect (plain legacy `WINDOW_RENEWED` adopts live orphans)."""
        if self.mode == WINDOW_RENEWED:
            return None
        return as_epoch(srec.get("attempt_round_deadline_epoch"))

    def is_manual_retry_for(self, srec: dict[str, Any]) -> bool:
        if self.mode == WINDOW_RETRY:
            return True
        return self.resuming_incomplete_retry and seat_attempt_generation(srec) < self.window_generation


def prepare_dispatch_window_locked(
    round_meta: dict[str, Any],
    rev_cfg: dict[str, Any],
    *,
    explicit_timeout: int | None,
    retry_failed: bool,
    now_epoch: float,
) -> WindowBinding:
    """Resolve and apply window metadata, freeze prior-generation attempts, and revive budget-eligible `skipped` fallbacks."""
    v2 = is_scheduling_v2(round_meta)
    prev_gen = infer_prev_window_generation(round_meta)
    prev_deadline_epoch = as_epoch(round_meta.get("deadline_epoch"))
    if prev_deadline_epoch is None and not v2:
        legacy_iso = parse_utc_iso(round_meta.get("deadline"))
        if legacy_iso is not None:
            prev_deadline_epoch = legacy_iso + LEGACY_ISO_TRUNCATION_TOLERANCE_SEC

    if retry_failed:
        round_meta["sealed"] = False
        round_meta["sealed_at"] = None
        round_meta["consumed_by"] = None
        round_meta["seal_generation"] = int(round_meta.get("seal_generation") or 1) + 1
        round_meta["retry_window_inflight"] = True
        round_meta.pop("wakeup", None)
        round_meta.pop("fallback_skipped", None)

    window = resolve_dispatch_window(
        round_meta, rev_cfg, explicit_timeout=explicit_timeout, retry_failed=retry_failed, now_epoch=now_epoch
    )
    if window.renewed:
        freeze_existing_attempts_before_renewal(round_meta, prev_gen=max(1, prev_gen), prev_deadline_epoch=prev_deadline_epoch)
        window_generation = prev_gen + 1
    else:
        window_generation = max(1, prev_gen)
    round_meta["window_generation"] = window_generation

    if window.timeout_mode is not None:
        round_meta["timeout_mode"] = window.timeout_mode
    if v2:
        round_meta["round_budget_sec"] = window.timeout_sec
    if window.timeout_mode == "explicit" and (explicit_timeout is not None or window.renewed):
        round_meta["timeout_warnings"] = window.warnings
        for warn in window.warnings:
            print(f"警告: {warn}", file=sys.stderr)

    round_meta["timeout_sec"] = window.timeout_sec
    round_meta["dispatch_started_epoch"] = window.start_epoch
    round_meta["dispatch_started_at"] = epoch_to_iso(window.start_epoch)
    round_meta["deadline_epoch"] = window.deadline_epoch
    round_meta["deadline"] = epoch_to_iso(window.deadline_epoch, millis=False)

    binding = WindowBinding(
        mode=window.mode,
        window_generation=window_generation,
        start_epoch=window.start_epoch,
        deadline_epoch=window.deadline_epoch,
        launch_allowed=window.launch_allowed,
        resuming_incomplete_retry=bool(round_meta.get("retry_window_inflight") and not retry_failed),
    )

    for srec in round_meta.get("seats", []):
        if (
            srec.get("status") == "skipped"
            and srec.get("failure_reason") == INSUFFICIENT_BUDGET
            and binding.is_manual_retry_for(srec)
            and window.deadline_epoch - now_epoch >= seat_timeout(rev_cfg, str(srec.get("seat_key") or ""))
        ):
            reset_manual_retry_state(srec)
            srec["status"] = "pending"
            srec["parse_state"] = None
            srec.pop("failure_reason", None)
            srec["attempt_window_generation"] = window_generation
            round_meta["fallback_triggered"] = True
            round_meta.pop("fallback_skipped", None)

    return binding


def mark_done_seats_past_deadline(
    round_meta: dict[str, Any],
    *,
    state_root: Path,
    board_id: str,
    round_num: int,
    window_deadline_epoch: float,
    window_generation: int | None = None,
) -> bool:
    """Step 1 of `WINDOW_SAME` tightened-deadline capping (never uses post-deadline publish mtimes in `reviews/`)."""
    cur_gen = window_generation if window_generation is not None else max(1, infer_prev_window_generation(round_meta))
    marked = False
    for srec in round_meta.get("seats", []):
        if str(srec.get("status") or "") != "done":
            continue
        sid = str(srec.get("seat_id") or "")
        completed_epoch = as_epoch(srec.get("completed_epoch"))
        if completed_epoch is None:
            sdir = validate_seat_stage_dir(state_root, board_id, round_num, sid, srec.get("staged_dir"))
            if sdir is not None:
                for cand in (sdir / f"{sid}.exit.rc", sdir / f"{sid}.md"):
                    if cand.is_file():
                        completed_epoch = cand.stat().st_mtime
                        break
        if completed_epoch is None:
            started = as_epoch(srec.get("started_epoch"))
            dur = as_epoch(srec.get("duration_sec"))
            if started is not None and dur is not None:
                completed_epoch = started + dur
            else:
                completed_epoch = parse_utc_iso(srec.get("finished_at"))
        if srec.get("origin") == "headless" and seat_attempt_generation(srec) == cur_gen:
            srec["attempt_round_deadline_epoch"] = window_deadline_epoch
        if completed_epoch is not None and completed_epoch > window_deadline_epoch:
            srec["status"] = "timeout"
            srec["parse_state"] = "incomplete"
            srec["verdict"] = None
            srec["failure_reason"] = "deadline_timeout"
            srec["redaction_verified"] = True
            srec["attempt_round_deadline_epoch"] = window_deadline_epoch
            srec["pending_cap_archive"] = True
            if srec.get("origin") == "headless":
                archive_attempt(srec)
            marked = True
    return marked


def recover_running_seat(
    *,
    srec: dict[str, Any],
    seats_list: list[dict[str, Any]],
    idx: int,
    state_root: Path,
    board_id: str,
    round_num: int,
    expected_snapshot_id: str,
    dispatch_start: float,
    binding: WindowBinding,
    active_procs: dict[str, RunningSeat],
    launch_fn: Callable[[dict[str, Any]], None],
    clock_fn: Callable[[], tuple[float, float]] | None = None,
    same_cli_fn: Callable[[dict[str, Any]], bool] | None = None,
    settle_fn: Callable[..., None] | None = None,
) -> None:
    """Adopt a live orphan seat, finalize a terminated orphan seat, or relaunch if interrupted before fork."""
    now_epoch, now_mono = clock_fn() if clock_fn is not None else paired_now()
    manual_retry = binding.is_manual_retry_for(srec)
    launch_allowed = binding.launch_allowed
    binding.bind_before_classification(srec)

    sdir_raw = srec.get("staged_dir")
    sdir_valid = validate_seat_stage_dir(state_root, board_id, round_num, srec["seat_id"], sdir_raw)
    if sdir_raw and sdir_valid is None and Path(str(sdir_raw)).exists():
        srec["staged_dir"] = None
        srec["pid"] = None
        if manual_retry and launch_allowed:
            reset_manual_retry_state(srec)
            launch_fn(srec)
        else:
            srec["status"] = "failed"
            srec["parse_state"] = "incomplete"
            srec["failure_reason"] = "invalid_staged_dir"
            srec["redaction_verified"] = True
            srec["finished_at"] = utc_now_iso()
        return

    if sdir_valid is not None:
        adopted_cfg = load_persisted_launch_spec(sdir_valid, srec)
        if "same_cli" not in adopted_cfg and same_cli_fn is not None and same_cli_fn(srec):
            srec["same_cli"] = True
            srec["independence"] = "peer"
            if isinstance(srec.get("launch_spec"), dict):
                srec["launch_spec"]["independence"] = "peer"
        recovered_pid = read_persisted_seat_pgid(sdir_valid, srec["seat_id"], int(srec.get("pid") or 0))
        if recovered_pid > 0:
            srec["pid"] = recovered_pid
        started_epoch = as_epoch(srec.get("started_epoch"))
        seat_dl_epoch = as_epoch(srec.get("seat_deadline_epoch"))
        adopted = build_running_seat_handle(
            seat_meta=srec,
            seat_cfg=adopted_cfg,
            state_root=state_root,
            board_id=board_id,
            round_num=round_num,
            stage_dir=sdir_valid,
            proc=None,
            pid=recovered_pid,
            started_at=(now_mono - max(0.0, now_epoch - started_epoch)) if started_epoch is not None else dispatch_start,
            seat_deadline_mono=(now_mono + (seat_dl_epoch - now_epoch)) if seat_dl_epoch is not None else None,
        )
        rc = poll_running_seat(adopted)
        if rc is None:
            now_epoch, now_mono = clock_fn() if clock_fn is not None else paired_now()
            window_dl = binding.live_window_deadline(srec)
            exceeded: list[tuple[float, str]] = []
            if seat_dl_epoch is not None and now_epoch >= seat_dl_epoch:
                exceeded.append((seat_dl_epoch, "seat_timeout"))
            if window_dl is not None and now_epoch >= window_dl:
                exceeded.append((window_dl, "deadline_timeout"))
            if not exceeded:
                if manual_retry:
                    backfill_attempt_auto_retry(srec)
                    reset_manual_retry_state(srec)
                srec["attempt_window_generation"] = binding.window_generation
                srec["attempt_round_deadline_epoch"] = binding.deadline_epoch
                adopted.seat_deadline_mono = (now_mono + (seat_dl_epoch - now_epoch)) if seat_dl_epoch is not None else None
                active_procs[srec["seat_id"]] = adopted
                return
            kill_running_seat(adopted)
            rc = poll_running_seat(adopted)
            finalized = finalize_finished_seat(
                adopted,
                rc=-9 if rc is None else rc,
                expected_snapshot_id=expected_snapshot_id,
                round_num=round_num,
                timeout_reason=min(exceeded)[1],
            )
            seats_list[idx] = finalized
            if settle_fn is not None:
                settle_fn(finalized, allow_retry=not manual_retry)
            if manual_retry and launch_allowed:
                reset_manual_retry_state(finalized)
                launch_fn(finalized)
            return

        invalid_md = adopted.stage_dir / f"{srec['seat_id']}.invalid.md"
        was_spawned = (
            is_stage_quarantined(sdir_valid, srec["seat_id"], srec)
            or adopted.exit_rc_file.is_file()
            or adopted.pgid_file.is_file()
            or any(
                p.is_file() and p.stat().st_size > 0
                for p in (
                    adopted.staged_review,
                    adopted.staged_raw_json,
                    invalid_md,
                    adopted.fd3_part,
                    adopted.codex_out_part,
                    adopted.staged_stderr,
                )
            )
        )
        if was_spawned:
            finalized = finalize_finished_seat(
                adopted,
                rc=rc,
                expected_snapshot_id=expected_snapshot_id,
                round_num=round_num,
            )
            seats_list[idx] = finalized
            if settle_fn is not None:
                settle_fn(finalized, allow_retry=not manual_retry)
            if finalized.get("status") != "done" and manual_retry and launch_allowed:
                reset_manual_retry_state(finalized)
                launch_fn(finalized)
            return

        if is_empty_prefork_stage_dir(sdir_valid, srec["seat_id"]):
            shutil.rmtree(sdir_valid, ignore_errors=True)
        srec["staged_dir"] = None

    if srec.get("session_fingerprint") and not manual_retry:
        # Even absent receipts cannot prove that a persistent session wasn't written.
        srec.update(status="failed", parse_state="incomplete", non_retryable=True,
                    failure_reason="session_delivery_unknown", redaction_verified=True,
                    finished_at=utc_now_iso())
        return
    if not launch_allowed:
        srec["status"] = "pending"
        return
    if manual_retry:
        reset_manual_retry_state(srec)
    launch_fn(srec)
