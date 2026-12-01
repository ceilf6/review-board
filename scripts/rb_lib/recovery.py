"""Crash-window recovery, window generation tracking, retroactive deadline capping, and orphan adoption."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
from typing import Any, Callable

from .locks import utc_now_iso
from .retry import archive_attempt, backfill_attempt_auto_retry, reset_manual_retry_state
from .runners import (
    RunningSeat,
    build_running_seat_handle,
    finalize_finished_seat,
    kill_running_seat,
    load_persisted_launch_spec,
    poll_running_seat,
    read_persisted_seat_pgid,
    validate_seat_stage_dir,
)
from .scheduling import (
    LEGACY_ISO_TRUNCATION_TOLERANCE_SEC,
    WINDOW_RENEWED,
    WINDOW_RETRY,
    WINDOW_SAME,
    as_epoch,
    paired_now,
    parse_utc_iso,
)
from .staging import is_empty_prefork_stage_dir, is_stage_quarantined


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
    """Freeze previous window generation, auto-retry provenance, and legacy ISO deadline onto pre-existing seats."""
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
    deadline_epoch: float
    legacy_prev_deadline_epoch: float | None = None
    launch_allowed: bool = True
    resuming_incomplete_retry: bool = False

    def bind_before_classification(self, srec: dict[str, Any]) -> None:
        if self.mode == WINDOW_SAME:
            # Only attempts launched in the current window follow same-window `--timeout` updates;
            # older-generation orphans keep their frozen old-window deadline until classified.
            if seat_attempt_generation(srec) == self.window_generation:
                srec["attempt_round_deadline_epoch"] = self.deadline_epoch
        elif self.mode in (WINDOW_RENEWED, WINDOW_RETRY) and self.legacy_prev_deadline_epoch is not None:
            if as_epoch(srec.get("attempt_round_deadline_epoch")) is None:
                srec["attempt_round_deadline_epoch"] = self.legacy_prev_deadline_epoch + LEGACY_ISO_TRUNCATION_TOLERANCE_SEC
            if as_epoch(srec.get("started_epoch")) is None:
                legacy_start = parse_utc_iso(srec.get("started_at"))
                if legacy_start is not None:
                    srec["started_epoch"] = legacy_start

    def live_window_deadline(self, srec: dict[str, Any]) -> float | None:
        """Window deadline a live orphan must already respect (plain legacy `WINDOW_RENEWED` adopts live orphans)."""
        if self.mode == WINDOW_RENEWED:
            return None
        return as_epoch(srec.get("attempt_round_deadline_epoch"))

    def is_manual_retry_for(self, srec: dict[str, Any]) -> bool:
        if self.mode == WINDOW_RETRY:
            return True
        return self.resuming_incomplete_retry and seat_attempt_generation(srec) < self.window_generation


def mark_done_seats_past_deadline(
    round_meta: dict[str, Any],
    *,
    round_dir: Path,
    state_root: Path,
    board_id: str,
    round_num: int,
    window_deadline_epoch: float,
) -> bool:
    """Step 1 of `WINDOW_SAME` tightened-deadline capping: mutate `srec` in-memory with `pending_cap_archive=True`."""
    cur_gen = max(1, infer_prev_window_generation(round_meta))
    marked = False
    for srec in round_meta.get("seats", []):
        if str(srec.get("status") or "") != "done":
            continue
        sid = str(srec.get("seat_id") or "")
        sdir = validate_seat_stage_dir(state_root, board_id, round_num, sid, srec.get("staged_dir"))
        completed_epoch: float | None = None
        candidates: list[Path] = []
        if sdir is not None:
            candidates.extend((sdir / f"{sid}.exit.rc", sdir / f"{sid}.md"))
        candidates.append(round_dir / "reviews" / f"{sid}.md")
        for cand in candidates:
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

    if not launch_allowed:
        srec["status"] = "pending"
        return
    if manual_retry:
        reset_manual_retry_state(srec)
    launch_fn(srec)
