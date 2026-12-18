"""Reviewers configuration validation, egress resolution, rwp_script ambiguity checks, and snapshot loading."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
from typing import Any, TextIO

from .locks import atomic_write_json

VALID_EGRESS_POLICIES = frozenset({"none", "run_with_proxy"})
PUBLIC_DEFAULT_EGRESS = "none"
LEGACY_DEFAULT_EGRESS = "run_with_proxy"

MERGEABLE_TOP_LEVEL_KEYS = (
    "default_egress",
    "candidate_seats",
    "default_seat_count",
    "default_seats",
    "fallback_seats",
    "rwp_script",
    "default_seat_timeout_sec",
    "default_max_retries",
    "retry_backoff_sec",
)


def validate_egress_value(value: Any, field_label: str) -> str:
    """Validate an explicit `egress` or `default_egress` field without echoing raw config content."""
    if not isinstance(value, str) or value not in VALID_EGRESS_POLICIES:
        raise ValueError(f"配置项 `{field_label}` 取值非法（仅允许字符串 'none' 或 'run_with_proxy'）")
    return value


def validate_rwp_script_value(value: Any, field_label: str) -> str:
    """Validate an explicit `rwp_script` path field is a non-empty string."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"配置项 `{field_label}` 必须为非空字符串路径")
    return value.strip()


def validate_raw_reviewers_dict(data: Any, source_label: str = "reviewers") -> dict[str, Any]:
    """Validate raw JSON structure of default, override, or frozen reviewers config."""
    if not isinstance(data, dict):
        raise ValueError(f"{source_label} 配置顶层必须为 JSON 对象")
    if "default_egress" in data:
        validate_egress_value(data["default_egress"], "default_egress")
    if "rwp_script" in data:
        validate_rwp_script_value(data["rwp_script"], "rwp_script")
    if "seats" in data:
        seats = data["seats"]
        if not isinstance(seats, dict):
            raise ValueError(f"{source_label} 配置的 `seats` 必须为 JSON 对象")
        for skey, sval in seats.items():
            if not isinstance(skey, str) or not skey.strip() or skey != skey.strip():
                raise ValueError(f"{source_label} 配置包含空白或带首尾空白的席位键名")
            if not isinstance(sval, dict):
                raise ValueError(f"{source_label} 配置的 `seats.{skey}` 必须为 JSON 对象")
            if "egress" in sval:
                validate_egress_value(sval["egress"], f"seats.{skey}.egress")
            if "rwp_script" in sval:
                validate_rwp_script_value(sval["rwp_script"], f"seats.{skey}.rwp_script")
    return data


def read_validated_config_file(path: Path, *, allow_missing: bool, source_label: str) -> dict[str, Any] | None:
    """Read and validate a config JSON file, using `lstat` to block dangling symlinks and non-regular files."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        if allow_missing:
            return None
        raise FileNotFoundError(f"{source_label} 不存在: {path}") from None
    except OSError as exc:
        raise ValueError(f"{source_label} 无法访问 ({path}): {exc.strerror or type(exc).__name__}") from exc

    try:
        st = os.stat(path)
    except FileNotFoundError as exc:
        raise ValueError(f"{source_label} 是悬空符号链接，拒绝静默回退默认配置: {path}") from exc
    except OSError as exc:
        raise ValueError(f"{source_label} 无法读取目标状态 ({path}): {exc.strerror or type(exc).__name__}") from exc

    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"{source_label} 不是普通文件: {path}")

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"{source_label} 读取失败 ({path}): {exc.strerror or type(exc).__name__}") from exc

    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        raise ValueError(f"{source_label} JSON 格式损坏 ({path}): line {getattr(exc, 'lineno', '?')}") from exc

    return validate_raw_reviewers_dict(parsed, source_label)


def merge_and_materialize_reviewers_cfg(
    base_raw: dict[str, Any],
    override_raw: dict[str, Any] | None,
    *,
    fallback_default_egress: str = PUBLIC_DEFAULT_EGRESS,
) -> tuple[dict[str, Any], frozenset[str]]:
    """Merge selected override into base config and write effective `egress` into every seat.

    Returns `(effective_cfg, inherited_public_default_seats)` where `inherited_public_default_seats`
    names seats whose effective `egress` was neither explicitly declared on the seat (in base or
    override) nor covered by an explicit `override.default_egress`.
    """
    validate_raw_reviewers_dict(base_raw, "默认 reviewers")
    override = validate_raw_reviewers_dict(override_raw, "覆盖 reviewers") if override_raw is not None else {}

    merged: dict[str, Any] = dict(base_raw)
    for top_key in MERGEABLE_TOP_LEVEL_KEYS:
        if top_key in override:
            merged[top_key] = override[top_key]
    if "default_seats" in override and "candidate_seats" not in override:
        merged.pop("candidate_seats", None)

    override_has_default_egress = "default_egress" in override
    if override_has_default_egress:
        effective_default = validate_egress_value(override["default_egress"], "default_egress")
    elif fallback_default_egress != PUBLIC_DEFAULT_EGRESS:
        effective_default = validate_egress_value(fallback_default_egress, "default_egress")
    else:
        effective_default = validate_egress_value(
            base_raw.get("default_egress", PUBLIC_DEFAULT_EGRESS),
            "default_egress",
        )
    merged["default_egress"] = effective_default

    base_seats = base_raw.get("seats") or {}
    seats: dict[str, dict[str, Any]] = {k: dict(v) for k, v in base_seats.items()}
    for k, v in (override.get("seats") or {}).items():
        base_seat = seats.get(k)
        if isinstance(base_seat, dict) and ("kind" not in v or v.get("kind") == base_seat.get("kind")):
            combined = dict(base_seat)
            combined.update(v)
            seats[k] = combined
        else:
            seats[k] = dict(v)

    inherited_public: set[str] = set()
    for skey, scfg in seats.items():
        if "egress" in scfg:
            scfg["egress"] = validate_egress_value(scfg["egress"], f"seats.{skey}.egress")
        else:
            scfg["egress"] = effective_default
            if not override_has_default_egress and fallback_default_egress == PUBLIC_DEFAULT_EGRESS:
                inherited_public.add(skey)

    merged["seats"] = seats
    validate_effective_reviewers_cfg(merged, "合并后 reviewers")
    return merged, frozenset(inherited_public)


def validate_effective_reviewers_cfg(cfg: Any, source_label: str = "生效 reviewers") -> dict[str, Any]:
    """Ensure a materialized or new-format frozen config has explicit valid `default_egress` and per-seat `egress`."""
    validate_raw_reviewers_dict(cfg, source_label)
    if "default_egress" not in cfg:
        raise ValueError(f"{source_label} 缺少顶层 `default_egress`")
    seats = cfg.get("seats")
    if not isinstance(seats, dict):
        raise ValueError(f"{source_label} 缺少有效的 `seats` 映射")
    for skey, scfg in seats.items():
        if "egress" not in scfg:
            raise ValueError(f"{source_label} 的 `seats.{skey}` 缺少生效 `egress` 字段")
        validate_egress_value(scfg["egress"], f"seats.{skey}.egress")
    return cfg


def validate_roster_egress_ambiguity(
    cfg: dict[str, Any],
    inherited_public_seats: frozenset[str],
    roster_seat_keys: list[str] | tuple[str, ...],
    *,
    env: dict[str, str] | None = None,
    explicit_config_path: Path | None = None,
) -> None:
    """Fail closed when `REVIEW_BOARD_RWP_SCRIPT` or `rwp_script` is configured in scope of a selected seat
    that has neither explicit seat `egress` nor explicit `default_egress` in the override config."""
    cur_env = os.environ if env is None else env
    env_rwp = str(cur_env.get("REVIEW_BOARD_RWP_SCRIPT") or "").strip()
    top_rwp = str(cfg.get("rwp_script") or "").strip()
    global_pointer = bool(env_rwp or top_rwp)
    seats = cfg.get("seats") or {}

    ambiguous: list[str] = []
    seen: set[str] = set()
    for skey in roster_seat_keys:
        if skey in seen or skey not in seats:
            continue
        seen.add(skey)
        if skey not in inherited_public_seats:
            continue
        scfg = seats[skey]
        seat_rwp = str(scfg.get("rwp_script") or "").strip()
        if global_pointer or bool(seat_rwp):
            ambiguous.append(skey)

    if ambiguous:
        joined = ", ".join(ambiguous)
        fix_hint = (
            f"请在该显式配置文件 ({explicit_config_path}) 中直接设置顶层 `default_egress`（'run_with_proxy' 或 'none'）"
            "或对应席位的 `egress`（若改用状态目录默认配置，可移除 `--reviewers-config` 后执行 `python3 scripts/apply_preset.py residential-egress`）。"
            if explicit_config_path is not None
            else "请在配置文件中显式设置顶层 `default_egress`（'run_with_proxy' 或 'none'）"
            "或对应席位的 `egress`（可执行 `python3 scripts/apply_preset.py residential-egress` 一键补齐）。"
        )
        raise ValueError(
            f"检测到已配置住宅出口脚本路径（REVIEW_BOARD_RWP_SCRIPT 或 rwp_script），但本轮入选席位 [{joined}] "
            f"未显式声明出口策略。为防止静默直连，{fix_hint}"
        )


def warn_unreferenced_default_xdg_rwp(
    inherited_public_seats: frozenset[str],
    roster_seat_keys: list[str] | tuple[str, ...],
    default_xdg_path: Path,
    *,
    stream: TextIO | None = None,
    explicit_config_path: Path | None = None,
) -> bool:
    """Emit a non-blocking stderr upgrade notice when an unreferenced default XDG wrapper exists on disk
    while at least one selected seat inherits public `default_egress = 'none'`."""
    if not any(skey in inherited_public_seats for skey in roster_seat_keys):
        return False
    try:
        is_reg = stat.S_ISREG(os.stat(default_xdg_path).st_mode)
    except OSError:
        is_reg = False
    if not is_reg:
        return False
    out = sys.stderr if stream is None else stream
    target_hint = (
        f"如需启用住宅出口校验请在该显式配置文件 ({explicit_config_path}) 设置 `\"default_egress\": \"run_with_proxy\"`（或移除 `--reviewers-config` 后执行 `python3 scripts/apply_preset.py residential-egress`）；"
        "如确认直连可在该显式配置文件显式写入 `\"default_egress\": \"none\"` 消除本提示。"
        if explicit_config_path is not None
        else "如需启用住宅出口校验请先执行 `python3 scripts/apply_preset.py residential-egress`"
        "（如确认直连可在 reviewers.json 显式写入 `\"default_egress\": \"none\"` 消除本提示）。"
    )
    print(
        f"警告: 检测到默认路径存在住宅出口脚本 ({default_xdg_path})，但配置未显式声明 `default_egress`，"
        f"本轮按公共默认 `none` 直连；{target_hint}",
        file=out,
    )
    return True


def normalize_frozen_dispatch_config(raw: Any, source_label: str) -> dict[str, Any]:
    """Validate and normalize a frozen per-round dispatch config snapshot (new or pre-upgrade format)."""
    validate_raw_reviewers_dict(raw, source_label)
    if "default_egress" in raw:
        return validate_effective_reviewers_cfg(raw, source_label)

    # Pre-upgrade frozen snapshot without `default_egress`: preserve historical `run_with_proxy` baseline
    # (keeping explicit seat values such as `mcode`'s `"none"`), then validate full effective structure.
    upgraded = dict(raw)
    upgraded["default_egress"] = LEGACY_DEFAULT_EGRESS
    raw_seats = raw.get("seats")
    if not isinstance(raw_seats, dict):
        raise ValueError(f"{source_label} 缺少有效的 `seats` 映射")
    new_seats: dict[str, dict[str, Any]] = {}
    for skey, scfg in raw_seats.items():
        s_copy = dict(scfg)
        if "egress" not in s_copy:
            s_copy["egress"] = LEGACY_DEFAULT_EGRESS
        new_seats[skey] = s_copy
    upgraded["seats"] = new_seats
    return validate_effective_reviewers_cfg(upgraded, source_label)


def compute_override_explicit_none_seats(
    effective_cfg: dict[str, Any],
    override_raw: dict[str, Any] | None,
) -> frozenset[str]:
    """Return seat keys for which `override_raw` itself explicitly authorized `egress == 'none'`
    (either via `override_raw.seats.<key>.egress == 'none'` or `override_raw.default_egress == 'none'`)."""
    if not isinstance(override_raw, dict):
        return frozenset()
    override_default_none = override_raw.get("default_egress") == PUBLIC_DEFAULT_EGRESS
    override_seats = override_raw.get("seats") if isinstance(override_raw.get("seats"), dict) else {}
    authorized: set[str] = set()
    for skey, scfg in (effective_cfg.get("seats") or {}).items():
        if not isinstance(scfg, dict) or scfg.get("egress") != PUBLIC_DEFAULT_EGRESS:
            continue
        raw_seat = override_seats.get(skey)
        if isinstance(raw_seat, dict) and raw_seat.get("egress") == PUBLIC_DEFAULT_EGRESS:
            authorized.add(skey)
        elif override_default_none and not (isinstance(raw_seat, dict) and "egress" in raw_seat):
            authorized.add(skey)
    return frozenset(authorized)


def validate_dispatch_override_no_implicit_downgrade(
    cfg: dict[str, Any],
    explicit_none_seats: frozenset[str],
    round_meta: dict[str, Any],
    *,
    prior_frozen_cfg: dict[str, Any] | None = None,
) -> None:
    """Prevent `dispatch --reviewers-config` from silently downgrading any primary or fallback seat
    that required `run_with_proxy` (at `open` or a prior frozen override, or whose historical policy is
    unverifiable because both `round.json` and the frozen snapshot lack an explicit record)."""
    prior_frozen_seats = (prior_frozen_cfg.get("seats") or {}) if isinstance(prior_frozen_cfg, dict) else {}
    recorded_fb_egress = round_meta.get("fallback_egress") if isinstance(round_meta.get("fallback_egress"), dict) else {}
    downgraded: list[str] = []
    checked_keys: set[str] = set()

    def _check_seat(skey: str, known_policies: set[str]) -> None:
        if not skey or skey in checked_keys:
            return
        checked_keys.add(skey)
        requires_proxy = (not known_policies) or (LEGACY_DEFAULT_EGRESS in known_policies)
        new_egress = ((cfg.get("seats") or {}).get(skey) or {}).get("egress")
        if (
            requires_proxy
            and new_egress == PUBLIC_DEFAULT_EGRESS
            and skey not in explicit_none_seats
            and skey not in downgraded
        ):
            downgraded.append(skey)

    for srec in round_meta.get("seats", []):
        if srec.get("origin") != "headless":
            continue
        raw_skey = srec.get("seat_key") if srec.get("seat_key") is not None else srec.get("display_name")
        skey = raw_skey if isinstance(raw_skey, str) else str(raw_skey or "")
        frozen_seat = prior_frozen_seats.get(skey)
        known_primary = {
            p
            for p in (
                srec.get("egress"),
                (srec.get("launch_spec") or {}).get("egress") if isinstance(srec.get("launch_spec"), dict) else None,
                recorded_fb_egress.get(skey),
                frozen_seat.get("egress") if isinstance(frozen_seat, dict) else None,
            )
            if isinstance(p, str) and p in VALID_EGRESS_POLICIES
        }
        _check_seat(skey, known_primary)

    for fb_raw in round_meta.get("fallback_seats") or []:
        fb_key = fb_raw if isinstance(fb_raw, str) else str(fb_raw or "")
        if not fb_key or fb_key in checked_keys:
            continue
        frozen_fb = prior_frozen_seats.get(fb_key)
        known_fb = {
            p
            for p in (
                recorded_fb_egress.get(fb_key),
                frozen_fb.get("egress") if isinstance(frozen_fb, dict) else None,
            )
            if isinstance(p, str) and p in VALID_EGRESS_POLICIES
        }
        _check_seat(fb_key, known_fb)

    if downgraded:
        joined = ", ".join(downgraded)
        raise ValueError(
            f"本轮席位 [{joined}] 历史策略要求或可能要求 `run_with_proxy`，但传入的 `--reviewers-config` 未显式声明直连策略，"
            "拒绝静默降级为直连 `none`。请在覆盖配置中显式设置 `default_egress`（'run_with_proxy' 或 'none'）或对应席位的 `egress`。"
        )


def load_reviewers_config_with_meta(
    skill_root: Path,
    state_root: Path,
    explicit_path: Path | None = None,
    *,
    fallback_default_egress: str = PUBLIC_DEFAULT_EGRESS,
) -> tuple[dict[str, Any], frozenset[str]]:
    default_cfg = read_validated_config_file(
        skill_root / "assets/reviewers.default.json",
        allow_missing=False,
        source_label="默认 reviewers",
    )
    assert default_cfg is not None
    if explicit_path is not None:
        override = read_validated_config_file(
            explicit_path,
            allow_missing=False,
            source_label=f"显式配置 {explicit_path.name}",
        )
    else:
        override = read_validated_config_file(
            state_root / "reviewers.json",
            allow_missing=True,
            source_label="状态目录 reviewers.json",
        )
    return merge_and_materialize_reviewers_cfg(
        default_cfg,
        override,
        fallback_default_egress=fallback_default_egress,
    )


def load_explicit_override_reviewers_config(
    skill_root: Path,
    explicit_path: Path,
) -> tuple[dict[str, Any], frozenset[str], frozenset[str]]:
    """Load an explicit `--reviewers-config` file, returning `(cfg, inherited_public_seats, explicit_none_seats)`."""
    default_cfg = read_validated_config_file(
        skill_root / "assets/reviewers.default.json",
        allow_missing=False,
        source_label="默认 reviewers",
    )
    assert default_cfg is not None
    override = read_validated_config_file(
        explicit_path,
        allow_missing=False,
        source_label=f"显式配置 {explicit_path.name}",
    )
    cfg, inherited_public = merge_and_materialize_reviewers_cfg(default_cfg, override)
    explicit_none = compute_override_explicit_none_seats(cfg, override)
    return cfg, inherited_public, explicit_none


def load_reviewers_config(skill_root: Path, state_root: Path, explicit_path: Path | None = None) -> dict[str, Any]:
    cfg, _ = load_reviewers_config_with_meta(skill_root, state_root, explicit_path)
    return cfg


def _merge_reviewer_cfg(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    cfg, _ = merge_and_materialize_reviewers_cfg(base, override)
    return cfg


def dispatch_config_snapshot_path(state_root: Path, board_id: str, round_num: int) -> Path:
    return state_root.resolve() / "configs" / board_id / f"round-{int(round_num):02d}.dispatch-config.json"


def write_dispatch_config_snapshot(state_root: Path, board_id: str, round_num: int, cfg: dict[str, Any]) -> Path:
    """Freeze the effective reviewers config for this round outside the repo (0600) for crash re-entry."""
    validated = validate_effective_reviewers_cfg(cfg, f"第 {int(round_num):02d} 轮冻结配置快照")
    snap = dispatch_config_snapshot_path(state_root, board_id, round_num)
    for d in (snap.parent.parent, snap.parent):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
    atomic_write_json(snap, validated, mode=0o600)
    return snap


def read_dispatch_config_snapshot(state_root: Path, board_id: str, round_num: int) -> dict[str, Any] | None:
    snap = dispatch_config_snapshot_path(state_root, board_id, round_num)
    label = f"第 {int(round_num):02d} 轮冻结配置快照"
    try:
        raw = read_validated_config_file(snap, allow_missing=True, source_label=label)
        if raw is None:
            return None
        return normalize_frozen_dispatch_config(raw, label)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"{label}读取失败或已损坏 ({snap}): {exc}（可通过 --reviewers-config 显式覆盖恢复）"
        ) from exc


def remove_dispatch_config_snapshot(state_root: Path, board_id: str, round_num: int) -> None:
    snap = dispatch_config_snapshot_path(state_root, board_id, round_num)
    try:
        snap.unlink()
    except FileNotFoundError:
        pass
    try:
        snap.parent.rmdir()
    except OSError:
        pass
