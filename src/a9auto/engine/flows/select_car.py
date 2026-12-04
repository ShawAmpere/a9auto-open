"""Windows PC car selection, multi-row garage navigation, and division/feature scanning.

Reconstructed 1-to-1 for Windows PC from A9Auto 8.3.21 `core.actions.select_car`
(zero Switch/serial dependencies, zero auth/DRM, full SpendGuard/Dry-Run respect).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from a9auto.domain.rules import (
    MODE_CAR_HUNT,
    MODE_CAREER,
    MODE_CUSTOM_EVENT,
    MODE_LEGENDARY_HUNT,
    MODE_MP1,
    MODE_MP2,
    MODE_MP3,
    MODE_SHOWROOM,
    MODE_SPECIAL_HUNT,
    MODE_SPOTLIGHT,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants & Division Tables (from core_actions_select_car.txt)
# ---------------------------------------------------------------------------

MP3_REFILL_SLOTS: frozenset[tuple[int, int]] = frozenset({(1, 3), (2, 3)})

DIVISION_DEMOTE: dict[str, str] = {
    "传奇": "冠军",
    "冠军": "铂金",
    "铂金": "黄金",
    "黄金": "白银",
    "白银": "青铜",
    "青铜": "青铜",
}

DIVISION_UPGRADE: dict[str, str] = {
    "青铜": "白银",
    "白银": "黄金",
    "黄金": "铂金",
    "铂金": "冠军",
    "冠军": "传奇",
    "传奇": "传奇",
}

DIVISION_RIGHT_COUNT: dict[str, int] = {
    "青铜": 0,
    "白银": 1,
    "黄金": 2,
    "铂金": 3,
    "冠军": 4,
    "传奇": 5,
}

POSITION_SELECTION_MODES: frozenset[str] = frozenset(
    (MODE_MP3, MODE_SHOWROOM, MODE_SPOTLIGHT)
)

FEATURE_SELECTION_MODES: frozenset[str] = frozenset(
    (
        MODE_MP1,
        MODE_MP2,
        MODE_CAR_HUNT,
        MODE_LEGENDARY_HUNT,
        MODE_SPECIAL_HUNT,
        MODE_CAREER,
        MODE_CUSTOM_EVENT,
    )
)

_MODE_CANONICAL: dict[str, str] = {
    "mp1": MODE_MP1,
    "mp1_zh": MODE_MP1,
    MODE_MP1: MODE_MP1,
    "mp2": MODE_MP2,
    "mp2_zh": MODE_MP2,
    MODE_MP2: MODE_MP2,
    "mp3": MODE_MP3,
    "mp3_zh": MODE_MP3,
    MODE_MP3: MODE_MP3,
    "carhunt": MODE_CAR_HUNT,
    "car_hunt": MODE_CAR_HUNT,
    "car_hunt_zh": MODE_CAR_HUNT,
    MODE_CAR_HUNT: MODE_CAR_HUNT,
    "legendary_hunt": MODE_LEGENDARY_HUNT,
    "legendary_hunt_zh": MODE_LEGENDARY_HUNT,
    MODE_LEGENDARY_HUNT: MODE_LEGENDARY_HUNT,
    "special_hunt": MODE_SPECIAL_HUNT,
    "special_hunt_zh": MODE_SPECIAL_HUNT,
    MODE_SPECIAL_HUNT: MODE_SPECIAL_HUNT,
    "showroom": MODE_SHOWROOM,
    "showroom_zh": MODE_SHOWROOM,
    MODE_SHOWROOM: MODE_SHOWROOM,
    "spotlight": MODE_SPOTLIGHT,
    "spotlight_zh": MODE_SPOTLIGHT,
    MODE_SPOTLIGHT: MODE_SPOTLIGHT,
    "career": MODE_CAREER,
    "career_zh": MODE_CAREER,
    MODE_CAREER: MODE_CAREER,
    "custom": MODE_CUSTOM_EVENT,
    "custom_event": MODE_CUSTOM_EVENT,
    "custom_event_zh": MODE_CUSTOM_EVENT,
    MODE_CUSTOM_EVENT: MODE_CUSTOM_EVENT,
}

_MODE_CONFIG_SECTIONS: dict[str, tuple[str, ...]] = {
    MODE_MP1: ("mp1", MODE_MP1),
    MODE_MP2: ("mp2", MODE_MP2),
    MODE_MP3: ("mp3", MODE_MP3),
    MODE_CAR_HUNT: ("carhunt", "car_hunt", MODE_CAR_HUNT),
    MODE_LEGENDARY_HUNT: ("legendary_hunt", "carhunt", MODE_LEGENDARY_HUNT, MODE_CAR_HUNT),
    MODE_SPECIAL_HUNT: ("special_hunt", MODE_SPECIAL_HUNT),
    MODE_SHOWROOM: ("showroom", MODE_SHOWROOM),
    MODE_SPOTLIGHT: ("spotlight", MODE_SPOTLIGHT),
    MODE_CAREER: ("career", MODE_CAREER),
    MODE_CUSTOM_EVENT: ("custom", "custom_event", MODE_CUSTOM_EVENT),
}

_DEFAULT_MP3_POSITIONS: tuple[tuple[int, int], ...] = (
    (1, 1),
    (1, 2),
    (1, 3),
    (2, 1),
    (2, 2),
)

_VALID_MP3_FALLBACKS: frozenset[str] = frozenset((MODE_MP1, MODE_MP2, MODE_CAREER))


def _normalize_mode(mode: str | None) -> str:
    raw = str(mode or "").strip()
    if not raw:
        return MODE_MP2
    return _MODE_CANONICAL.get(raw.lower(), _MODE_CANONICAL.get(raw, raw))


def _as_mapping(obj: Any) -> Mapping[str, Any]:
    if not obj:
        return {}
    if isinstance(obj, Mapping):
        return obj
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return obj.to_dict()
    if hasattr(obj, "__dict__"):
        return vars(obj)
    return {}


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "启用"}:
        return True
    if text in {"0", "false", "no", "off", "禁用", ""}:
        return False
    return default


# ---------------------------------------------------------------------------
# Backwards-compatible pure helpers
# ---------------------------------------------------------------------------


def split_features(feature: str | Sequence[str] | None) -> list[str]:
    """Normalize comma-separated or list car features into clean tokens."""
    if isinstance(feature, str):
        return [
            token.strip()
            for token in feature.replace("!", "").split(",")
            if token.strip()
        ]
    out: list[str] = []
    for item in feature or ():
        tok = str(item).replace("!", "").strip()
        if tok:
            out.append(tok)
    return out


def is_available_car(car_name: str, available_cars: Sequence[str]) -> str | None:
    """Return the first matching feature substring in `car_name`, or None."""
    if not car_name:
        return None
    upper_name = car_name.upper()
    for feat in available_cars:
        if not feat:
            continue
        if feat in car_name or feat.upper() in upper_name:
            return feat
    return None


def _parse_position(value: Any) -> tuple[int, int]:
    if isinstance(value, Mapping):
        row, col = value.get("row"), value.get("col")
    else:
        row, col = value
    return int(row), int(col)


def get_mp3_free_gas_indexes(positions: Sequence[Any]) -> list[int]:
    """Allow only explicitly configured [1, 3] and [2, 3] MP3 refill slots."""
    indexes: list[int] = []
    for idx, pos in enumerate(positions):
        try:
            if _parse_position(pos) in MP3_REFILL_SLOTS:
                indexes.append(idx)
        except (TypeError, ValueError):
            continue
    return indexes


def position_key_groups(position: Any) -> list[tuple[str, int]]:
    """Return 1-based directional moves relative to reset top-left garage slot."""
    row, col = _parse_position(position)
    if row < 1 or col < 1:
        raise ValueError("Garage positions must be 1-based (row >= 1, col >= 1)")
    return [("DPAD_RIGHT", col - 1), ("DPAD_DOWN", row - 1)]


@dataclass(frozen=True)
class CarChoice:
    """Result of pure car-selection policy evaluation."""

    index: int | None
    position: tuple[int, int] | None
    action: str  # "select" | "free_refill" | "exhausted"
    feature: str | None = None


def choose_car(
    positions: Sequence[Any],
    observations: Mapping[int, Mapping[str, Any]],
    *,
    feature: str | Sequence[str] = "",
    free_refill: bool = False,
    refill_used: bool = False,
    mp3: bool = False,
) -> CarChoice:
    """Select first car with gas > 0, else prefer longest refill time if allowed."""
    features = split_features(feature)
    eligible: list[tuple[int, tuple[int, int], Mapping[str, Any], str | None]] = []

    for idx, pos in enumerate(positions):
        obs = observations.get(idx)
        if not obs:
            continue
        matched = (
            is_available_car(str(obs.get("name", "")), features) if features else None
        )
        if features and matched is None:
            continue
        eligible.append((idx, _parse_position(pos), obs, matched))

    for idx, pos, obs, matched in eligible:
        if int(obs.get("gas", 0) or 0) > 0:
            return CarChoice(idx, pos, "select", matched)

    if free_refill and not refill_used:
        candidates = [
            entry
            for entry in eligible
            if (not mp3 or entry[1] in MP3_REFILL_SLOTS)
            and int(entry[2].get("refill_time", -1)) >= 0
        ]
        if candidates:
            idx, pos, _, matched = max(
                candidates, key=lambda x: int(x[2]["refill_time"])
            )
            return CarChoice(idx, pos, "free_refill", matched)

    return CarChoice(None, None, "exhausted", None)


# ---------------------------------------------------------------------------
# Division helpers (MP1)
# ---------------------------------------------------------------------------


def get_division(rating: int | None = None, *, ctx: Any = None) -> str:
    """Map MP1 rating score (or OCR division reading) to Chinese league name."""
    if rating is not None:
        score = int(rating)
        if score < 1200:
            return "青铜"
        if score < 1500:
            return "白银"
        if score < 1800:
            return "黄金"
        if score < 2400:
            return "铂金"
        if score < 3000:
            return "冠军"
        return "传奇"

    if ctx is not None and getattr(ctx, "ocr", None) is not None:
        snap = _get_snapshot(ctx)
        div = _call_ocr(ctx.ocr, "get_division", snap, default="")
        if isinstance(div, str) and div in DIVISION_RIGHT_COUNT:
            return div
        rating_val = _call_ocr(ctx.ocr, "get_rating", snap, default=-1)
        if isinstance(rating_val, int) and rating_val > 0:
            return get_division(rating_val)
    return "青铜"


def get_demoted_division(division: str) -> str:
    return DIVISION_DEMOTE.get(division, "青铜")


def get_upgrade_division(division: str) -> str:
    return DIVISION_UPGRADE.get(division, "传奇")


# ---------------------------------------------------------------------------
# Config extraction for car selection
# ---------------------------------------------------------------------------


def get_race_config(mode: str, config: Any = None) -> dict[str, Any]:
    """Extract normalized car-selection settings for `mode` from YAML or legacy config."""
    norm = _normalize_mode(mode)
    cfg = _as_mapping(config)
    section: Mapping[str, Any] = {}
    for key in _MODE_CONFIG_SECTIONS.get(norm, (norm,)):
        if key in cfg and cfg[key] is not None:
            section = _as_mapping(cfg[key])
            break

    # Extract garage positions
    raw_positions = section.get("garage_positions", section.get("车库位置"))
    positions: list[tuple[int, int]] = []
    if isinstance(raw_positions, Sequence) and not isinstance(raw_positions, (str, bytes)):
        for item in raw_positions:
            try:
                r, c = _parse_position(item)
                if r >= 1 and c >= 1:
                    positions.append((r, c))
            except (TypeError, ValueError):
                continue

    # Extract car feature filters (preserve MP1 `feature` vs event `page_feature`)
    if norm == MODE_MP1:
        raw_features = section.get(
            "car_features", section.get("车辆特征", section.get("feature", ()))
        )
    elif norm == MODE_MP2:
        raw_features = section.get(
            "car_features", section.get("车辆特征", section.get("feature", ()))
        )
    else:
        raw_features = section.get("car_features", section.get("车辆特征", ()))
    features = split_features(raw_features)

    free_refuel = _as_bool(
        section.get(
            "free_refuel",
            section.get("免费补油", section.get("free_gas", False)),
        ),
        default=False,
    )

    if norm in (MODE_MP3, MODE_SPOTLIGHT):
        reset_type = "left_top"
    elif norm == MODE_MP1:
        reset_type = "world_series"
    else:
        reset_type = "other_series"

    return {
        "mode": norm,
        "positions": positions,
        "features": features,
        "free_refuel": free_refuel,
        "reset_type": reset_type,
        "raw": dict(section),
    }


# ---------------------------------------------------------------------------
# OCR & Flow invocation helpers (safe duck-typing across live & test doubles)
# ---------------------------------------------------------------------------


def _get_snapshot(ctx: Any) -> Any:
    snap_fn = getattr(ctx, "snapshot", None)
    if callable(snap_fn):
        return snap_fn()
    return None


def _call_ocr(
    ocr: Any,
    method_name: str,
    snapshot: Any = None,
    *,
    default: Any = None,
    **kwargs: Any,
) -> Any:
    if ocr is None:
        return default
    fn = getattr(ocr, method_name, None)
    if callable(fn):
        try:
            if snapshot is not None:
                return fn(snapshot, **kwargs)
            return fn(**kwargs)
        except TypeError:
            try:
                if snapshot is not None:
                    return fn(snapshot)
                return fn()
            except TypeError:
                try:
                    return fn()
                except Exception:
                    return default
        except Exception:
            logger.debug("OCR.%s raised an exception", method_name, exc_info=True)
            return default

    # Fallback to YAML rule predicate if available
    eval_fn = getattr(ocr, "evaluate_rule", None) or getattr(ocr, "check_rule", None)
    if callable(eval_fn) and isinstance(default, bool):
        try:
            return bool(eval_fn(method_name, snapshot))
        except (KeyError, Exception):
            return default
    return default


def _ocr_car_name(ocr: Any, snapshot: Any) -> str:
    val = _call_ocr(ocr, "get_car_name", snapshot, default="")
    return str(val or "").strip()


def _ocr_refill_time(ocr: Any, snapshot: Any) -> int:
    val = _call_ocr(ocr, "get_refill_time", snapshot, default=-1)
    try:
        return int(val)
    except (TypeError, ValueError):
        return -1


def _ocr_is_fill_gas(ocr: Any, snapshot: Any) -> bool:
    return bool(_call_ocr(ocr, "is_fill_gas", snapshot, default=False))


def _ocr_is_car_info(ocr: Any, snapshot: Any, *, ctx: Any = None) -> bool:
    if ocr is not None:
        val = _call_ocr(ocr, "is_car_info", snapshot, default=None)
        if val is not None:
            return bool(val)
    if ctx is not None and getattr(ctx, "page_fsm", None) is not None:
        try:
            match = ctx.page_fsm.identify(snapshot=snapshot)
            return match.name == "car_info"
        except Exception:
            pass
    return False


def _ocr_is_ticket_page(ocr: Any, snapshot: Any) -> bool:
    return bool(_call_ocr(ocr, "is_ticket_page", snapshot, default=False))


def _inspect_gas_state(
    ocr: Any, snapshot: Any, *, mode: str | None = None
) -> tuple[bool, bool]:
    """Return `(has_gas, is_fill_gas_popup)` from the current frame snapshot."""
    if ocr is None:
        return False, False

    if _ocr_is_fill_gas(ocr, snapshot):
        return False, True

    # Prefer explicit fuel/gas state methods first (matches both OcrEngine and test doubles)
    if callable(getattr(ocr, "get_gas_state", None)):
        gs = _call_ocr(ocr, "get_gas_state", snapshot, default=None)
        if isinstance(gs, bool):
            return gs, False
        if isinstance(gs, int) and gs >= 0:
            return gs > 0, False

    if callable(getattr(ocr, "has_gas", None)):
        hg = _call_ocr(ocr, "has_gas", snapshot, default=None)
        if hg is not None:
            return bool(hg), False

    if callable(getattr(ocr, "is_car_available", None)):
        avail = _call_ocr(ocr, "is_car_available", snapshot, default=None)
        if avail is not None:
            return bool(avail), False

    if callable(getattr(ocr, "has_play_v2", None)):
        pv2 = _call_ocr(ocr, "has_play_v2", snapshot, default=None)
        if isinstance(pv2, tuple) and pv2:
            return bool(pv2[0]), False
        if pv2 is not None:
            return bool(pv2), False

    if callable(getattr(ocr, "has_play", None)):
        hp = _call_ocr(ocr, "has_play", snapshot, default=False)
        return bool(hp), False

    return False, False


def _invoke_common_flow(func_name: str, ctx: Any) -> Any:
    """Invoke a helper from `a9auto.engine.flows.common_flows` if available."""
    try:
        from a9auto.engine.flows import common_flows

        fn = getattr(common_flows, func_name, None)
        if callable(fn):
            try:
                return fn(ctx=ctx)
            except TypeError:
                return fn(ctx)
    except ImportError:
        pass
    return None


def _handle_gas_refill(ctx: Any) -> Any:
    """Open gas refill dialog if needed and trigger `common_flows.process_gas_page`."""
    snap = _get_snapshot(ctx)
    if not _ocr_is_fill_gas(ctx.ocr, snap) and not _call_ocr(
        ctx.ocr, "is_gas_watch_ad", snap, default=False
    ):
        # Open refill dialog from car_info by focusing the refill/play button
        ctx.press_group(["DPAD_DOWN"] * 2, 0.2)
        ctx.press_group(["DPAD_RIGHT"] * 5, 0.2)
        ctx.press_group(["A"], 1.0)

    res = _invoke_common_flow("process_gas_page", ctx)
    if res is not None:
        return res

    # Safe standalone PC fallback when common_flows is unavailable
    snap = _get_snapshot(ctx)
    if _call_ocr(ctx.ocr, "is_gas_watch_ad", snap, default=False):
        ctx.press_group(["DPAD_RIGHT", "DPAD_RIGHT", "A"], 0.3)
        ctx.sleep(1.0)
        return {"action": "watch_ad", "refilled": True}

    left_gas = _call_ocr(ctx.ocr, "get_left_gas", snap, default=0)
    if isinstance(left_gas, int) and left_gas > 0:
        ctx.press_group(["A"] * 2, 0.5)
        return {"action": "extra_gas", "refilled": True, "left_gas": left_gas}

    return {"action": "no_gas", "refilled": False}


def _handle_ticket_page(ctx: Any) -> Any:
    res = _invoke_common_flow("process_ticket_page", ctx)
    if res is not None:
        return res
    # Safe fallback: back out without spending premium currency
    ctx.press_group(["B"], 0.3)
    return {"action": "leave"}


def _mark_task_done(ctx: Any, task_name: str | None = None) -> None:
    sched = getattr(ctx, "task_scheduler", None)
    if sched is None:
        return
    now_val = ctx.clock() if callable(getattr(ctx, "clock", None)) else time.monotonic()
    mark_fn = getattr(sched, "mark_task_done", None)
    if callable(mark_fn):
        try:
            mark_fn(task_name, now=now_val)
            return
        except TypeError:
            pass
    set_done = getattr(sched, "set_done", None)
    if callable(set_done):
        try:
            set_done(now_val)
        except TypeError:
            set_done()


def _resolve_mp3_fallback(ctx: Any) -> str:
    """Resolve MP3 exhaustion fallback mode constrained to MP1 / MP2 / Career."""
    sched = getattr(ctx, "task_scheduler", None)
    if sched is not None and callable(getattr(sched, "mp3_exhausted", None)):
        return str(sched.mp3_exhausted())

    cfg = _as_mapping(getattr(ctx, "config", {}))
    extra = _as_mapping(cfg.get("高级配置", cfg.get("extra", {})))
    raw = extra.get(
        "多三备选任务",
        extra.get("mp3_fallback_mode", extra.get("mp3_fallback", MODE_MP2)),
    )
    candidate = _normalize_mode(str(raw or MODE_MP2))
    if candidate not in _VALID_MP3_FALLBACKS:
        candidate = MODE_MP2
    enqueue = getattr(ctx, "enqueue_task", None)
    if callable(enqueue):
        enqueue(candidate)
    return candidate


# ---------------------------------------------------------------------------
# Garage Cursor Resets & Multi-Row / Multi-Column Navigation
# ---------------------------------------------------------------------------


def left_top_reset(
    ctx: Any,
    *,
    max_col: int = 6,
    mode: str | None = None,
) -> None:
    """Reset the garage cursor deterministically to the top-left `(1, 1)` slot.

    Reconstructed from `core_actions_select_car_left_top_reset_12e96e0.c`:
      1. Move left by `max(6, max_col)` and up by 2 to anchor top-left.
      2. For long-scroll garages (`mp2`, `carhunt`) or when `ocr.get_reset_points`
         / `ocr.is_car_reseted` is available, verify scroll convergence up to 10
         iterations by sending `DPAD_LEFT * 20` until boundary pixels stop changing.
    """
    cols = max(6, int(max_col or 6))
    ctx.press_group(["DPAD_LEFT"] * cols, 0.1)
    ctx.press_group(["DPAD_UP"] * 2, 0.1)
    ctx.press_group(["DPAD_LEFT"] * 2, 0.1)

    norm_mode = _normalize_mode(mode) if mode else ""
    ocr = getattr(ctx, "ocr", None)
    has_reset_points = ocr is not None and callable(getattr(ocr, "get_reset_points", None))
    has_car_reseted = ocr is not None and callable(getattr(ocr, "is_car_reseted", None))

    if norm_mode not in (MODE_MP2, MODE_CAR_HUNT) or not (has_reset_points or has_car_reseted):
        return

    last_up: Any = None
    last_down: Any = None
    for _ in range(10):
        snap = _get_snapshot(ctx)
        if snap is None:
            break
        if has_car_reseted and bool(_call_ocr(ocr, "is_car_reseted", snap, default=False)):
            logger.info("Car is reseted (is_car_reseted=True).")
            break
        if has_reset_points:
            pts = _call_ocr(ocr, "get_reset_points", snap, default=None)
            if isinstance(pts, (tuple, list)) and len(pts) == 2:
                up_pt, down_pt = pts[0], pts[1]
                logger.debug(
                    "left_top_reset up_point=%s last_up=%s down_point=%s last_down=%s",
                    up_pt,
                    last_up,
                    down_pt,
                    last_down,
                )
                if up_pt == last_up and down_pt == last_down:
                    logger.info("Car is reseted.")
                    break
                last_up, last_down = up_pt, down_pt
            else:
                break
        ctx.sleep(0.5)
        ctx.press_group(["DPAD_LEFT"] * 20, 0.1)


def other_series_reset(
    ctx: Any,
    *,
    mode: str | None = None,
    max_col: int = 6,
) -> None:
    """Reset class/filter tabs for MP2 / CarHunt / Career / Custom / Showroom."""
    norm = _normalize_mode(mode) if mode else ""
    if norm == MODE_MP2:
        ctx.press_group(["L"] * 6, 0.2)
    elif norm in (MODE_CAR_HUNT, MODE_CAREER, MODE_CUSTOM_EVENT):
        ctx.press_group(["L"] * 3, 0.2)
    left_top_reset(ctx, max_col=max_col, mode=norm)


def world_series_reset(
    ctx: Any,
    *,
    division: str | None = None,
) -> str:
    """Reset MP1 world-series league selector and align to target division tab."""
    logger.info("Start world series reset.")
    target_div = division or get_division(ctx=ctx)
    upgrade_div = get_upgrade_division(target_div)
    right_count = DIVISION_RIGHT_COUNT.get(upgrade_div, 0)

    # Reset to leftmost class/league tab, then advance to target league
    ctx.press_group(["L"] * 5, 0.2)
    if right_count > 0:
        ctx.press_group(["ZR"] * right_count, 0.3)
    return target_div


def move_to_position_v2(
    positions: Sequence[Any],
    select_count: int = 0,
    *,
    reset: bool = True,
    mode: str | None = None,
    ctx: Any,
    previous_position: tuple[int, int] | None = None,
    settle_s: float = 0.5,
) -> bool:
    """Navigate multi-row / multi-column garage grid to `positions[select_count]`.

    Supports arbitrary 1-based `(row, col)` coordinates (row >= 1, col >= 1),
    including grids deeper than 2 rows. When `reset=True`, resets to top-left
    `(1, 1)` via `left_top_reset` before stepping right (`col - 1`) and down
    (`row - 1`). When `reset=False` and `previous_position` is provided, steps
    by the relative `(d_col, d_row)` delta cleanly.
    """
    if not 0 <= select_count < len(positions):
        return False

    target_row, target_col = _parse_position(positions[select_count])
    if target_row < 1 or target_col < 1:
        raise ValueError("Garage positions must be 1-based (row >= 1, col >= 1)")

    max_col = max((_parse_position(p)[1] for p in positions), default=6)
    logger.info(
        "Start try position = (%d, %d), count = %d (mode=%s, reset=%s)",
        target_row,
        target_col,
        select_count,
        mode,
        reset,
    )

    if reset:
        left_top_reset(ctx, max_col=max(6, max_col), mode=mode)
        d_col = target_col - 1
        d_row = target_row - 1
    elif previous_position is not None:
        prev_row, prev_col = _parse_position(previous_position)
        d_col = target_col - prev_col
        d_row = target_row - prev_row
    else:
        d_col = target_col - 1
        d_row = target_row - 1

    # Horizontal traversal first, then vertical traversal for arbitrary multi-row grids
    if d_col > 0:
        ctx.press_group(["DPAD_RIGHT"] * d_col, 0.15)
    elif d_col < 0:
        ctx.press_group(["DPAD_LEFT"] * (-d_col), 0.15)

    if d_row > 0:
        ctx.press_group(["DPAD_DOWN"] * d_row, 0.15)
    elif d_row < 0:
        ctx.press_group(["DPAD_UP"] * (-d_row), 0.15)

    if settle_s > 0:
        ctx.sleep(settle_s)
    return True


def move_to_garage_position(
    positions: Sequence[Any],
    *,
    select_count: int = 0,
    reset: bool = True,
    ctx: Any,
) -> bool:
    """Backwards-compatible wrapper navigating garage grid to `positions[select_count]`."""
    if not 0 <= select_count < len(positions):
        return False
    if reset:
        if callable(getattr(ctx, "on_left_top_reset", None)):
            ctx.left_top_reset()
        else:
            left_top_reset(ctx)
    for key, count in position_key_groups(positions[select_count]):
        if count > 0:
            ctx.press_group([key] * count, 0.15)
    ctx.sleep(2.0)
    return True


# ---------------------------------------------------------------------------
# Full interactive PC car-selection flows
# ---------------------------------------------------------------------------


def _select_by_positions(
    mode: str,
    positions: Sequence[tuple[int, int]],
    *,
    free_refuel: bool,
    refill_used: bool,
    ctx: Any,
) -> dict[str, Any]:
    """Garage-position selection loop (MP3, Showroom, Spotlight)."""
    effective_positions = list(positions)
    if not effective_positions:
        effective_positions = (
            list(_DEFAULT_MP3_POSITIONS) if mode == MODE_MP3 else [(1, 1)]
        )

    observations: dict[int, dict[str, Any]] = {}

    for idx, pos in enumerate(effective_positions):
        moved = move_to_position_v2(
            effective_positions,
            idx,
            reset=True,
            mode=mode,
            ctx=ctx,
        )
        if not moved:
            continue

        # Press A to open car_info and inspect fuel/name
        ctx.press_group(["A"], 0.5)
        ctx.sleep(0.5)
        snap = _get_snapshot(ctx)

        if _ocr_is_ticket_page(ctx.ocr, snap):
            _handle_ticket_page(ctx)
            snap = _get_snapshot(ctx)

        car_name = _ocr_car_name(ctx.ocr, snap)
        has_gas, is_fill_gas = _inspect_gas_state(ctx.ocr, snap, mode=mode)

        logger.info(
            "开始%s选车 slot=%s, 油量状态=%s, 补油弹窗=%s, 当前车名=%s",
            mode,
            pos,
            has_gas,
            is_fill_gas,
            car_name,
        )

        if has_gas:
            observations[idx] = {"name": car_name, "gas": 1, "refill_time": 0}
            logger.info("Select car: %s at %s", car_name or "<unnamed>", pos)
            return {
                "status": "selected",
                "action": "select",
                "mode": mode,
                "index": idx,
                "position": pos,
                "car_name": car_name,
                "feature": None,
                "observations": observations,
            }

        refill_time = _ocr_refill_time(ctx.ocr, snap)
        observations[idx] = {
            "name": car_name,
            "gas": 0,
            "refill_time": refill_time,
        }

        # Close fill-gas popup if present, then exit car_info back to select_car
        if is_fill_gas:
            logger.info("检测到显示补充燃油界面，退回重新选车")
            ctx.press_group(["B"], 0.3)
            snap = _get_snapshot(ctx)
        if _ocr_is_car_info(ctx.ocr, snap, ctx=ctx) or not is_fill_gas:
            ctx.press_group(["B"], 0.5)

    # All configured positions are out of gas
    logger.info("检测到所有的车均已没油 (mode=%s, free_refuel=%s)", mode, free_refuel)

    if mode == MODE_MP3 and free_refuel and not refill_used:
        allowed_indexes = get_mp3_free_gas_indexes(effective_positions)
        if not allowed_indexes:
            logger.info("多人三配置未包含[1,3]或[2,3]，跳过自动补油")

    choice = choose_car(
        effective_positions,
        observations,
        free_refill=free_refuel,
        refill_used=refill_used,
        mp3=(mode == MODE_MP3),
    )

    if choice.action == "free_refill" and choice.index is not None and choice.position is not None:
        logger.info(
            "选择配置中的补油车位: %s (index=%d, refill_time=%ss)",
            choice.position,
            choice.index,
            observations[choice.index].get("refill_time"),
        )
        move_to_position_v2(
            effective_positions,
            choice.index,
            reset=True,
            mode=mode,
            ctx=ctx,
        )
        ctx.press_group(["A"], 0.5)
        ctx.sleep(0.5)
        refill_result = _handle_gas_refill(ctx)
        return {
            "status": "refilled",
            "action": "free_refill",
            "mode": mode,
            "index": choice.index,
            "position": choice.position,
            "car_name": str(observations[choice.index].get("name", "")),
            "refill_time": int(observations[choice.index].get("refill_time", -1)),
            "refill_result": refill_result,
            "observations": observations,
        }

    # Exhausted: MP3 switches to mp3_fallback_mode; other modes mark task done
    if mode == MODE_MP3:
        sched = getattr(ctx, "task_scheduler", None)
        if sched is not None and callable(getattr(sched, "is_custom_dispatch", None)) and sched.is_custom_dispatch():
            logger.info("开启了自定义任务调度，多人三无油设置为完成")
            _mark_task_done(ctx, MODE_MP3)
            ctx.reset_to_page("daily_events")
            return {
                "status": "exhausted",
                "action": "exhausted",
                "mode": mode,
                "observations": observations,
            }
        fallback = _resolve_mp3_fallback(ctx)
        logger.info("多人三所有车辆无油，切换至备选任务: %s", fallback)
        ctx.reset_to_page("daily_events")
        return {
            "status": "mp3_fallback",
            "action": "mp3_fallback",
            "mode": mode,
            "fallback_mode": fallback,
            "observations": observations,
        }

    logger.info("车辆油量不足，设置任务 %s 为完成", mode)
    _mark_task_done(ctx, mode)
    ctx.reset_to_page("daily_events")
    return {
        "status": "exhausted",
        "action": "exhausted",
        "mode": mode,
        "observations": observations,
    }


def _select_by_features(
    mode: str,
    features: Sequence[str],
    *,
    free_refuel: bool,
    refill_used: bool,
    max_scan_steps: int,
    ctx: Any,
) -> dict[str, Any]:
    """Feature / division scanning loop (MP1, MP2, CarHunt, SpecialHunt, Career, Custom)."""
    available_cars = split_features(features)
    division: str | None = None

    if mode == MODE_MP1:
        division = world_series_reset(ctx)
        step_button = "ZL"
        reverse_button = "ZR"
    else:
        step_button = "ZR"
        reverse_button = "ZL"

    # Enter car_info on the first highlighted car
    ctx.press_group(["A"], 0.5)
    ctx.sleep(0.5)

    out_of_gas_candidates: list[dict[str, Any]] = []
    seen_out_of_gas_features: set[str] = set()
    first_car_name: str = ""
    last_car_name: str = ""
    consecutive_same = 0
    current_step = 0
    limit = max(1, int(max_scan_steps))

    for step_idx in range(limit):
        snap = _get_snapshot(ctx)

        if _ocr_is_ticket_page(ctx.ocr, snap):
            _handle_ticket_page(ctx)
            snap = _get_snapshot(ctx)

        car_name = _ocr_car_name(ctx.ocr, snap)
        matched_feat = (
            is_available_car(car_name, available_cars) if available_cars else None
        )
        eligible = (not available_cars) or (matched_feat is not None)
        has_gas, is_fill_gas = _inspect_gas_state(ctx.ocr, snap, mode=mode)

        logger.info(
            "开始%s选车 step=%d, 油量状态=%s, 当前可用车=%s, 当前车名=%s",
            mode,
            step_idx,
            has_gas,
            matched_feat,
            car_name,
        )

        if eligible and has_gas:
            logger.info("Select car: %s (feature=%s)", car_name or "<unnamed>", matched_feat)
            return {
                "status": "selected",
                "action": "select",
                "mode": mode,
                "index": step_idx,
                "position": None,
                "car_name": car_name,
                "feature": matched_feat,
                "division": division,
            }

        if eligible and not has_gas:
            refill_time = _ocr_refill_time(ctx.ocr, snap)
            out_of_gas_candidates.append(
                {
                    "step": current_step,
                    "name": car_name,
                    "feature": matched_feat,
                    "gas": 0,
                    "refill_time": refill_time,
                }
            )
            if matched_feat:
                seen_out_of_gas_features.add(matched_feat)
            if is_fill_gas:
                logger.info("检测到显示补充燃油界面，退回继续扫描下一辆车")
                ctx.press_group(["B"], 0.3)

        # Detect wrap-around / end-of-garage stagnation
        if step_idx == 0:
            first_car_name = car_name
        elif car_name:
            if car_name == last_car_name:
                consecutive_same += 1
            else:
                consecutive_same = 0
            if consecutive_same >= 2 or (step_idx >= 2 and car_name == first_car_name):
                break
        last_car_name = car_name

        # If every configured feature was already checked and found empty, stop early
        if available_cars and len(seen_out_of_gas_features) >= len(set(available_cars)):
            break

        if step_idx + 1 >= limit:
            break

        # Advance to next car inside car_info via ZR (or ZL for MP1 reverse order)
        ctx.press_group([step_button], 0.3)
        current_step += 1
        ctx.sleep(0.2)

    # All eligible scanned cars are out of gas
    if free_refuel and not refill_used and out_of_gas_candidates:
        valid_refills = [c for c in out_of_gas_candidates if c["refill_time"] >= 0]
        if valid_refills:
            best = max(valid_refills, key=lambda c: int(c["refill_time"]))
            logger.info(
                "所有候选车无油，选择回油时间最长的车辆补油: %s (%ss)",
                best["name"],
                best["refill_time"],
            )
            steps_back = current_step - int(best["step"])
            if steps_back > 0:
                ctx.press_group([reverse_button] * steps_back, 0.3)
                ctx.sleep(0.2)
            elif steps_back < 0:
                ctx.press_group([step_button] * (-steps_back), 0.3)
                ctx.sleep(0.2)
            refill_result = _handle_gas_refill(ctx)
            return {
                "status": "refilled",
                "action": "free_refill",
                "mode": mode,
                "index": best["step"],
                "position": None,
                "car_name": best["name"],
                "feature": best["feature"],
                "refill_time": best["refill_time"],
                "refill_result": refill_result,
                "division": division,
            }

    logger.info("车辆油量不足，设置任务 %s 为完成", mode)
    _mark_task_done(ctx, mode)
    ctx.reset_to_page("daily_events")
    return {
        "status": "exhausted",
        "action": "exhausted",
        "mode": mode,
        "division": division,
        "candidates": out_of_gas_candidates,
    }


def select_mp1_car(*, ctx: Any, max_scan_steps: int = 40, refill_used: bool = False) -> dict[str, Any]:
    """MP1 World Series car selector (feature matching with division fallback)."""
    return select_car(
        MODE_MP1,
        ctx=ctx,
        max_scan_steps=max_scan_steps,
        refill_used=refill_used,
    )


def select_car(
    mode: str,
    *,
    ctx: Any,
    max_scan_steps: int = 40,
    refill_used: bool = False,
) -> dict[str, Any]:
    """Full interactive Windows PC car selection flow for all game modes.

    Supports both:
      - **Garage position mode** (`mp3`, `showroom`, `spotlight`) using configured
        `[[row, col], ...]` positions, multi-row/multi-column traversal, longest-refill
        free-gas selection (strictly enforcing `MP3_REFILL_SLOTS = {(1,3), (2,3)}` in MP3),
        and MP3 exhaustion fallback to `mp3_fallback_mode`.
      - **Feature / division scanning mode** (`mp1`, `mp2`, `carhunt`, `legendary_hunt`,
        `special_hunt`, `career`, `custom`) using `car_features` / `feature` substring
        matching (`is_available_car`) or MP1 division fallback.
    """
    norm_mode = _normalize_mode(mode)
    race_cfg = get_race_config(norm_mode, getattr(ctx, "config", {}))
    positions: list[tuple[int, int]] = race_cfg["positions"]
    features: list[str] = race_cfg["features"]
    free_refuel: bool = race_cfg["free_refuel"]

    use_position_mode = norm_mode in POSITION_SELECTION_MODES or (
        bool(positions) and not features
    )
    if use_position_mode:
        return _select_by_positions(
            norm_mode,
            positions,
            free_refuel=free_refuel,
            refill_used=refill_used,
            ctx=ctx,
        )

    return _select_by_features(
        norm_mode,
        features,
        free_refuel=free_refuel,
        refill_used=refill_used,
        max_scan_steps=max_scan_steps,
        ctx=ctx,
    )


__all__ = [
    "CarChoice",
    "DIVISION_DEMOTE",
    "DIVISION_RIGHT_COUNT",
    "DIVISION_UPGRADE",
    "FEATURE_SELECTION_MODES",
    "MP3_REFILL_SLOTS",
    "POSITION_SELECTION_MODES",
    "choose_car",
    "get_demoted_division",
    "get_division",
    "get_mp3_free_gas_indexes",
    "get_race_config",
    "get_upgrade_division",
    "is_available_car",
    "left_top_reset",
    "move_to_garage_position",
    "move_to_position_v2",
    "other_series_reset",
    "position_key_groups",
    "select_car",
    "select_mp1_car",
    "split_features",
    "world_series_reset",
]
