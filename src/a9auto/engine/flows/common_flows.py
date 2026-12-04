"""1-to-1 Windows PC common menu, stage, refill, settlement, error, and restart flows.

Pure Windows PC implementation (zero console/serial, zero auth/DRM).
Strictly respects ``ctx.spend_guard`` and ``ctx.dry_run`` across every flow.
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from a9auto.domain.rules import (
    MODE_BOUNTY_RACING,
    MODE_CAR_HUNT,
    MODE_CAREER,
    MODE_CUSTOM_EVENT,
    MODE_GAUNTLET,
    MODE_LEGENDARY_HUNT,
    MODE_MP1,
    MODE_MP2,
    MODE_MP3,
    MODE_SHOWROOM,
    MODE_SPECIAL_HUNT,
    MODE_SPOTLIGHT,
    SHOWROOM_FEATURE_CAR_MAPPING,
)
from a9auto.engine.actions import (
    ActionContext,
    SETTLEMENT_PAGES,
    get_black_screen_timeout,
    get_restart_wait_seconds,
)

logger = logging.getLogger(__name__)

# Windows PC Asphalt executables (Xbox/GDK, Steam, Epic)
ASPHALT_PROCESS_NAMES: tuple[str, ...] = (
    "Asphalt9_gdk_x64_rtl.exe",
    "Asphalt9.exe",
    "AsphaltLegendsUnite.exe",
    "Asphalt9_Steam_x64_rtl.exe",
    "Asphalt9_Epic_x64_rtl.exe",
)

STEAM_ASPHALT9_APP_ID = "1815780"
STEAM_ASPHALT9_COMMON_DIR = ("steamapps", "common", "Asphalt 9 Legends")
EPIC_ASPHALT_FOLDER_NAME = "AsphaltLegendsUnite"
DEFAULT_XBOX_AUMID = "A278AB0D.Asphalt9_h6adky7gbf63m!App"

HOME_TABS: frozenset[str] = frozenset(
    (
        "game_home",
        "daily_events",
        "special_events",
        "multi_player",
        "career",
        "legend_pass",
        "credits_shop",
    )
)

REWARD_EXIT_PAGES: frozenset[str] = frozenset(
    (
        "continue_page",
        "spotlight_event_start",
        "season_series",
        "world_series",
        "coop_series",
        "carhunt",
        "special_hunt_start",
    )
)

EXTENDED_SETTLEMENT_PAGES: frozenset[str] = SETTLEMENT_PAGES | frozenset(
    (
        "card_pack",
        "daily_goals",
        "completed_condition",
        "assemble",
        "club",
        "friends",
        "no_opponents",
        "select_user",
    )
)

_MODE_NORMALIZE_ZH: dict[str, str] = {
    "mp1": MODE_MP1,
    "mp1_zh": MODE_MP1,
    MODE_MP1: MODE_MP1,
    "mp2": MODE_MP2,
    "mp2_zh": MODE_MP2,
    MODE_MP2: MODE_MP2,
    "mp3": MODE_MP3,
    "mp3_zh": MODE_MP3,
    MODE_MP3: MODE_MP3,
    "career": MODE_CAREER,
    "career_zh": MODE_CAREER,
    MODE_CAREER: MODE_CAREER,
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
    "spotlight_event": MODE_SPOTLIGHT,
    "spotlight_zh": MODE_SPOTLIGHT,
    MODE_SPOTLIGHT: MODE_SPOTLIGHT,
    "bounty": MODE_BOUNTY_RACING,
    "bounty_racing": MODE_BOUNTY_RACING,
    "drive_syndicate": MODE_BOUNTY_RACING,
    MODE_BOUNTY_RACING: MODE_BOUNTY_RACING,
    "custom": MODE_CUSTOM_EVENT,
    "custom_event": MODE_CUSTOM_EVENT,
    MODE_CUSTOM_EVENT: MODE_CUSTOM_EVENT,
    "gauntlet": MODE_GAUNTLET,
    MODE_GAUNTLET: MODE_GAUNTLET,
}

_MODE_SECTION_KEYS: dict[str, tuple[str, ...]] = {
    MODE_CAR_HUNT: ("carhunt", MODE_CAR_HUNT),
    MODE_LEGENDARY_HUNT: ("carhunt", MODE_LEGENDARY_HUNT, MODE_CAR_HUNT),
    MODE_SPECIAL_HUNT: ("special_hunt", MODE_SPECIAL_HUNT),
    MODE_SHOWROOM: ("showroom", MODE_SHOWROOM),
    MODE_SPOTLIGHT: ("spotlight", MODE_SPOTLIGHT),
    MODE_MP3: ("mp3", MODE_MP3),
    MODE_MP2: ("mp2", MODE_MP2),
    MODE_MP1: ("mp1", MODE_MP1),
    MODE_CAREER: ("career", MODE_CAREER),
    MODE_CUSTOM_EVENT: ("custom", MODE_CUSTOM_EVENT),
}


# ---------------------------------------------------------------------------
# Internal helpers: state, config, OCR, page, and stop checks
# ---------------------------------------------------------------------------


def _as_mapping(obj: Any) -> Mapping[str, Any]:
    if not obj:
        return {}
    if isinstance(obj, Mapping):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        res = to_dict()
        if isinstance(res, Mapping):
            return res
    if hasattr(obj, "__dict__"):
        return vars(obj)
    return {}


def _get_state(ctx: ActionContext) -> dict[str, Any]:
    """Return an isolated per-ActionContext mutable state dictionary."""
    state = getattr(ctx, "state", None)
    if isinstance(state, dict):
        return state
    flow_state = getattr(ctx, "_flow_state", None)
    if not isinstance(flow_state, dict):
        flow_state = {}
        try:
            setattr(ctx, "_flow_state", flow_state)
        except Exception:
            pass
    return flow_state


def _is_stopped(ctx: ActionContext) -> bool:
    stop_event = getattr(ctx, "stop_event", None)
    if stop_event is not None and callable(getattr(stop_event, "is_set", None)):
        return bool(stop_event.is_set())
    return False


def _normalize_mode_zh(mode: Any, default: str = MODE_MP2) -> str:
    raw = str(mode or "").strip()
    if not raw:
        return default
    return _MODE_NORMALIZE_ZH.get(raw.lower(), _MODE_NORMALIZE_ZH.get(raw, raw))


def _config_section(config: Any, *names: str) -> Mapping[str, Any]:
    cfg = _as_mapping(config)
    for name in names:
        sec = cfg.get(name)
        if sec is not None:
            mapped = _as_mapping(sec)
            if mapped:
                return mapped
    return {}


def _get_extra_config(ctx: ActionContext) -> Mapping[str, Any]:
    return _config_section(ctx.config, "extra", "高级配置")


def _get_window_config(ctx: ActionContext) -> Mapping[str, Any]:
    return _config_section(ctx.config, "window", "窗口")


def _get_task_config(ctx: ActionContext) -> Mapping[str, Any]:
    return _config_section(ctx.config, "task", "任务")


def _get_current_mode(ctx: ActionContext) -> str:
    sched = getattr(ctx, "task_scheduler", None)
    if sched is not None:
        current = getattr(sched, "current_task", None)
        if current:
            return _normalize_mode_zh(current)
    cfg = _as_mapping(ctx.config)
    task_sec = _get_task_config(ctx)
    raw = cfg.get("模式") or task_sec.get("模式") or task_sec.get("mode") or MODE_MP2
    return _normalize_mode_zh(raw, MODE_MP2)


def _get_mode_section(ctx: ActionContext, mode: str | None = None) -> Mapping[str, Any]:
    norm = _normalize_mode_zh(mode or _get_current_mode(ctx))
    keys = _MODE_SECTION_KEYS.get(norm, (norm,))
    sec = _config_section(ctx.config, *keys)
    return sec if sec else _as_mapping(ctx.config)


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


def _as_int(value: Any, default: int = 0) -> int:
    if value is None or value == "":
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _is_ad_reset_enabled(ctx: ActionContext) -> bool:
    extra = _get_extra_config(ctx)
    raw = extra.get("广告重置", extra.get("ad_reset", False))
    return _as_bool(raw, default=False)


def _mark_task_done(ctx: ActionContext) -> None:
    sched = getattr(ctx, "task_scheduler", None)
    if sched is None:
        return
    set_done = getattr(sched, "set_done", None)
    if not callable(set_done):
        return
    try:
        set_done(ctx.clock())
    except TypeError:
        set_done()


def _identify_page(ctx: ActionContext, snapshot: Any = None) -> Any:
    if ctx.page_fsm is None:
        return None
    snap = snapshot if snapshot is not None else ctx.snapshot()
    identify = getattr(ctx.page_fsm, "identify", None)
    if callable(identify):
        try:
            return identify(snapshot=snap)
        except TypeError:
            return identify(snap)
    return None


def _get_page_name(ctx: ActionContext, snapshot: Any = None) -> str:
    match = _identify_page(ctx, snapshot=snapshot)
    if match is None:
        return "empty"
    return str(getattr(match, "name", match) or "empty")


def _get_page_text(ctx: ActionContext, snapshot: Any = None) -> str:
    match = _identify_page(ctx, snapshot=snapshot)
    if match is not None:
        txt = getattr(match, "text", None)
        if txt:
            return str(txt)
    return _read_ocr_text(ctx, snapshot=snapshot)


def _call_ocr_bool(
    ctx: ActionContext,
    name: str,
    snapshot: Any = None,
    *,
    default: bool = False,
    **kwargs: Any,
) -> bool:
    ocr = ctx.ocr
    if ocr is None:
        return default
    snap = snapshot if snapshot is not None else ctx.snapshot()
    method = getattr(ocr, name, None)
    if callable(method):
        try:
            return bool(method(snap, **kwargs))
        except TypeError:
            try:
                return bool(method(snap))
            except TypeError:
                try:
                    return bool(method(**kwargs))
                except TypeError:
                    return bool(method())
    eval_fn = getattr(ocr, "evaluate_rule", None) or getattr(ocr, "check_rule", None)
    if callable(eval_fn):
        try:
            return bool(eval_fn(name, snap))
        except KeyError:
            pass
    return default


def _call_ocr_value(
    ctx: ActionContext,
    name: str,
    snapshot: Any = None,
    *,
    default: Any = None,
    **kwargs: Any,
) -> Any:
    ocr = ctx.ocr
    if ocr is None:
        return default
    snap = snapshot if snapshot is not None else ctx.snapshot()
    method = getattr(ocr, name, None)
    if not callable(method):
        return default
    try:
        return method(snap, **kwargs)
    except TypeError:
        try:
            return method(snap)
        except TypeError:
            try:
                return method(**kwargs)
            except TypeError:
                return method()


def _read_ocr_text(
    ctx: ActionContext,
    snapshot: Any = None,
    *,
    crop: Sequence[int] | None = None,
    single_line: bool = False,
) -> str:
    ocr = ctx.ocr
    if ocr is None:
        return ""
    snap = snapshot if snapshot is not None else ctx.snapshot()
    read_region = getattr(ocr, "read_region", None)
    if callable(read_region):
        try:
            return str(read_region(snap, crop=crop, single_line=single_line) or "")
        except Exception:
            pass
    get_text = getattr(ocr, "get_text", None) or getattr(ocr, "_get_text", None)
    if callable(get_text):
        try:
            if crop is not None:
                return str(get_text(snap, crop=crop) or "")
            return str(get_text(snap) or "")
        except TypeError:
            try:
                if crop is not None:
                    return str(get_text(crop=crop) or "")
                return str(get_text() or "")
            except Exception:
                pass
    get_full = getattr(ocr, "get_full_text", None)
    if callable(get_full) and crop is None:
        try:
            return str(get_full(snap) or "")
        except Exception:
            pass
    return ""


def _in_home(ctx: ActionContext, snapshot: Any = None) -> bool:
    snap = snapshot if snapshot is not None else ctx.snapshot()
    if _call_ocr_bool(ctx, "in_home", snap, default=False):
        return True
    if ctx.page_fsm is not None:
        page_name = _get_page_name(ctx, snap)
        if page_name in HOME_TABS:
            return True
    return False


def _get_home_section(ctx: ActionContext, snapshot: Any = None) -> str | None:
    snap = snapshot if snapshot is not None else ctx.snapshot()
    section = _call_ocr_value(ctx, "get_home_section", snap, default=None)
    if section:
        return str(section)
    page_name = _get_page_name(ctx, snap)
    if page_name in HOME_TABS:
        return page_name
    return None


# ---------------------------------------------------------------------------
# Home tab reset & navigation (core_actions_common_reset_to_page_1256950.c)
# ---------------------------------------------------------------------------


def reset_to_page(
    target_page: str,
    ctx: ActionContext,
    *,
    direction: str = "right",
) -> bool:
    """Navigate from any menu screen back to the home bar and switch to ``target_page``.

    Matches A9Auto 8.3.21 ``reset_to_page`` (0x1256950):
    1. Back out with ``B`` up to 10 times until ``in_home`` is True (dismissing exit popup).
    2. Cycle home tabs with ``L`` (left) or ``R`` (right) up to 12 times until
       ``get_home_section`` (or ``PageFSM``) matches ``target_page``.
    """
    nav_btn = "L" if str(direction).lower() == "left" else "R"
    logger.info("Start reset to page %s (direction=%s)", target_page, direction)

    for _ in range(10):
        if _is_stopped(ctx):
            return False
        snap = ctx.snapshot()
        if _in_home(ctx, snap):
            break
        if _call_ocr_bool(ctx, "is_quit_game", snap, default=False):
            ctx.press_button("B")
            ctx.sleep(0.5)
            continue
        ctx.press_button("B")
        ctx.sleep(0.5)

    for _ in range(12):
        if _is_stopped(ctx):
            return False
        snap = ctx.snapshot()
        section = _get_home_section(ctx, snap)
        if section == target_page:
            return True
        if _call_ocr_bool(ctx, "is_quit_game", snap, default=False):
            ctx.press_button("B")
            ctx.sleep(0.5)
            continue
        ctx.press_group([nav_btn], 1.0)
        ctx.sleep(0.3)

    return _get_home_section(ctx) == target_page


# ---------------------------------------------------------------------------
# Black screen detection & timeout (0x1251440, 0x1257900)
# ---------------------------------------------------------------------------


def is_black_screen(snapshot_or_ctx: Any, *, threshold: int = 30, ratio: float = 0.98) -> bool:
    """Return True when >=98% of central (8%..92%) pixels have luminance <=30."""
    if isinstance(snapshot_or_ctx, ActionContext):
        ctx = snapshot_or_ctx
        snap = ctx.snapshot()
        if ctx.ocr is not None and callable(getattr(ctx.ocr, "is_black_screen", None)):
            return _call_ocr_bool(ctx, "is_black_screen", snap, default=False)
    else:
        snap = snapshot_or_ctx

    if snap is None:
        return False

    try:
        import numpy as np

        img = getattr(snap, "image", snap)
        if isinstance(img, np.ndarray):
            if img.size == 0:
                return False
            h, w = img.shape[:2]
            x1, y1 = int(w * 0.08), int(h * 0.08)
            x2, y2 = max(x1 + 1, int(w * 0.92)), max(y1 + 1, int(h * 0.92))
            cropped = img[y1:y2, x1:x2]
            if cropped.ndim == 3 and cropped.shape[2] >= 3:
                color_order = getattr(snap, "color_order", "BGR")
                arr = cropped[:, :, :3].astype(np.float32)
                if color_order == "RGB":
                    gray = 0.299 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.114 * arr[:, :, 2]
                else:
                    gray = 0.114 * arr[:, :, 0] + 0.587 * arr[:, :, 1] + 0.299 * arr[:, :, 2]
            else:
                gray = cropped.astype(np.float32)
            # Downsample to approximate 80x45 check
            step_y = max(1, gray.shape[0] // 45)
            step_x = max(1, gray.shape[1] // 80)
            sampled = gray[::step_y, ::step_x]
            if sampled.size == 0:
                return False
            black_ratio = float(np.count_nonzero(sampled <= float(threshold))) / float(sampled.size)
            return black_ratio >= float(ratio)

        # PIL Image path (exact 8.3.21 logic)
        if hasattr(img, "size") and hasattr(img, "crop"):
            w, h = img.size
            if w <= 0 or h <= 0:
                return False
            box = (int(w * 0.08), int(h * 0.08), int(w * 0.92), int(h * 0.92))
            small = img.crop(box).resize((80, 45)).convert("L")
            hist = small.histogram()
            total = sum(hist)
            if total <= 0:
                return False
            black_pixels = sum(hist[: int(threshold) + 1])
            return (black_pixels / total) >= float(ratio)
    except Exception:
        logger.debug("is_black_screen check failed", exc_info=True)
    return False


def check_black_screen_timeout(
    black_screen_started_at: float | None,
    ctx: ActionContext,
    *,
    now: float | None = None,
    snapshot: Any = None,
) -> tuple[float | None, bool]:
    """Track black-screen duration and trigger ``pc_restart`` on timeout (0x1257900).

    Returns ``(updated_started_at, restarted)``.
    """
    current_time = float(now) if now is not None else float(ctx.clock())
    snap = snapshot if snapshot is not None else ctx.snapshot()

    if not is_black_screen(ctx if snapshot is None else snap):
        if black_screen_started_at is not None:
            logger.info("黑屏已恢复，取消重启计时")
        return None, False

    if black_screen_started_at is None:
        logger.info("检测到黑屏，开始计时")
        return current_time, False

    duration = current_time - black_screen_started_at
    timeout_s = get_black_screen_timeout(ctx.config)
    if duration >= timeout_s:
        logger.info("检测到黑屏持续 %.0fs，达到超时 %.0fs，重启游戏", duration, timeout_s)
        restarted = restart_game(ctx, reason="black_screen_timeout", reset_data=True)
        return None, restarted
    return black_screen_started_at, False


def restart_if_black_screen_timeout(
    black_screen_started_at: float | None,
    *,
    now: float,
    ctx: ActionContext,
) -> bool:
    """Trigger a game restart if ``now - black_screen_started_at`` exceeds timeout."""
    if black_screen_started_at is None:
        return False
    timeout_s = get_black_screen_timeout(ctx.config)
    if (float(now) - float(black_screen_started_at)) > timeout_s:
        restart_game(ctx, reason="black_screen_timeout", reset_data=True)
        return True
    return False


# ---------------------------------------------------------------------------
# Ad countdown tracking & recovery (0x122d720, 0x12357a0, 0x126a5f0)
# ---------------------------------------------------------------------------


class AdCountdownTracker:
    """Track normal ad countdown completion and stuck OCR countdowns (0x12357a0)."""

    SAME_COUNTDOWN_LIMIT = 30
    NO_COUNTDOWN_LIMIT = 10
    MAX_AD_SECONDS = 40.0

    def __init__(self) -> None:
        self.countdown_started: bool = False
        self.no_countdown_count: int = 0
        self.last_countdown: int | None = None
        self.same_countdown_count: int = 0

    def update(
        self,
        countdown: int | None,
        start_time: float,
        *,
        now: float | None = None,
        ctx: ActionContext | None = None,
    ) -> bool:
        """Return True when the ad should be treated as finished."""
        cur = float(now) if now is not None else (float(ctx.clock()) if ctx is not None else 0.0)
        elapsed = cur - float(start_time)

        if elapsed > self.MAX_AD_SECONDS and ctx is not None:
            if _call_ocr_bool(ctx, "is_ad_page", default=False):
                logger.info("广告播放超过40秒且页面仍有广告，返回车辆界面")
                return True

        valid = countdown is not None and int(countdown) >= 0
        if not valid:
            self.last_countdown = None
            self.same_countdown_count = 0
            if self.countdown_started:
                self.no_countdown_count += 1
                return self.no_countdown_count >= self.NO_COUNTDOWN_LIMIT
            return False

        value = int(countdown)
        self.countdown_started = True
        self.no_countdown_count = 0
        if value == self.last_countdown:
            self.same_countdown_count += 1
        else:
            self.last_countdown = value
            self.same_countdown_count = 1
        return self.same_countdown_count >= self.SAME_COUNTDOWN_LIMIT


def leave_ad_page_or_restart(
    ctx: ActionContext,
    *,
    message: str = "检测到广告倒计时结束，返回车辆界面",
    max_b_presses: int = 3,
) -> bool:
    """Press ``B`` up to ``max_b_presses`` times to exit an ad; restart if stuck (0x126a5f0).

    Returns True if a game restart was triggered, False if the ad exited cleanly.
    """
    logger.info(message)
    for _ in range(max(1, int(max_b_presses))):
        if _is_stopped(ctx):
            return False
        if not _call_ocr_bool(ctx, "is_ad_page", default=False):
            return False
        ctx.press_group(["B"], 1.0)
        ctx.sleep(1.0)

    if _call_ocr_bool(ctx, "is_ad_page", default=False):
        logger.info("广告倒计时结束后仍停留在广告页面，重启游戏")
        restart_game(ctx, reason="ad_page_stuck", reset_data=True)
        return True
    return False


def watch_ad_and_return(
    ctx: ActionContext,
    *,
    mode: str = "ticket",
    max_polls: int = 90,
    poll_interval_s: float = 1.0,
    done_pages: Sequence[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Wait through an in-game video ad with countdown & black-screen recovery."""
    tracker = AdCountdownTracker()
    start_time = float(ctx.clock())
    black_screen_started_at: float | None = None
    target_pages = frozenset(done_pages) if done_pages is not None else REWARD_EXIT_PAGES

    for _ in range(max(1, int(max_polls))):
        if _is_stopped(ctx):
            return {"finished": False, "restarted": False, "aborted": True}

        snap = ctx.snapshot()
        if mode == "ticket":
            if _call_ocr_bool(ctx, "is_ticket_page", snap, default=False):
                ctx.sleep(1.0)
                return {"finished": True, "restarted": False, "returned_to": "tickets"}
            if _call_ocr_bool(ctx, "ticket_is_full", snap, default=False):
                ctx.press_group(["B"], 1.0)
                return {"finished": True, "restarted": False, "returned_to": "ticket_full"}
        elif mode == "gas":
            if _call_ocr_bool(ctx, "is_fill_gas", snap, default=False):
                ctx.sleep(1.0)
                return {"finished": True, "restarted": False, "returned_to": "fill_gas"}
            if _call_ocr_bool(ctx, "is_car_info", snap, default=False):
                return {"finished": True, "restarted": False, "returned_to": "car_info"}
        elif mode == "reward":
            page_name = _get_page_name(ctx, snap)
            if page_name in target_pages:
                return {"finished": True, "restarted": False, "returned_to": page_name}

        countdown = _call_ocr_value(ctx, "ad_countdown", snap, default=None)
        if tracker.update(countdown, start_time, now=ctx.clock(), ctx=ctx):
            msg = (
                "检测到补票倒计时结束，返回车辆界面"
                if mode == "ticket"
                else "检测到补油倒计时结束，返回车辆界面"
                if mode == "gas"
                else "检测到广告倒计时结束，返回车辆界面"
            )
            restarted = leave_ad_page_or_restart(ctx, message=msg)
            return {"finished": True, "restarted": restarted}

        black_screen_started_at, restarted = check_black_screen_timeout(
            black_screen_started_at, ctx, snapshot=snap
        )
        if restarted:
            return {"finished": False, "restarted": True}

        ctx.sleep(poll_interval_s)

    restarted = leave_ad_page_or_restart(ctx, message="广告等待超时，尝试退出广告页面")
    return {"finished": True, "restarted": restarted, "timed_out": True}


# ---------------------------------------------------------------------------
# Pre-race & mode/stage actions
# ---------------------------------------------------------------------------


def enter_race(ctx: ActionContext) -> dict[str, Any]:
    """Start race from ``car_info`` (0x12615d0) with play/disabled/gas checks.

    Checks ``is_fill_gas`` -> triggers ``process_gas_page(ctx)``;
    checks ``is_play_disabled`` -> rejects safely without blind confirm;
    checks ``has_play`` (when available) -> moves cursor down*2, right*4, presses ``A``.
    """
    snap = ctx.snapshot()

    if _call_ocr_bool(ctx, "is_fill_gas", snap, default=False):
        logger.info("car_info 检测到油量已耗尽，进入补油流程")
        gas_outcome = process_gas_page(ctx)
        return {"action": "process_gas", "started": bool(gas_outcome.get("success")), "detail": gas_outcome}

    if _call_ocr_bool(ctx, "is_play_disabled", snap, default=False):
        logger.info("car_info 检测到开始按钮受限/未满足条件，按 B 返回")
        ctx.press_button("B")
        return {"action": "play_disabled", "started": False}

    # Check has_play when OCR explicitly exposes it
    if ctx.ocr is not None and callable(getattr(ctx.ocr, "has_play", None)):
        if not _call_ocr_bool(ctx, "has_play", snap, default=True):
            # If gas is actually empty, handle refill; otherwise still check car_info
            if _call_ocr_bool(ctx, "is_fill_gas", snap, default=False):
                gas_outcome = process_gas_page(ctx)
                return {
                    "action": "process_gas",
                    "started": bool(gas_outcome.get("success")),
                    "detail": gas_outcome,
                }
            logger.info("car_info 未检测到可点击的开始按钮，等待或返回")
            return {"action": "no_play_button", "started": False}

    # Exact A9Auto 8.3.21 enter_race sequence (0x12615d0)
    ctx.press_group(["DPAD_DOWN"] * 2, 0.1)
    ctx.press_group(["DPAD_RIGHT"] * 4, 0.1)
    ctx.press_button("A")
    return {"action": "enter_race", "started": True}


def validate_world_series(ctx: ActionContext) -> bool:
    """Validate that we are supposed to be in MP1 (0x124e8e0); press ``A`` if so."""
    mode = _get_current_mode(ctx)
    if mode == MODE_MP1:
        snap = ctx.snapshot()
        rating = _call_ocr_value(ctx, "get_rating", snap, default=None)
        if isinstance(rating, int) and rating >= 0:
            _get_state(ctx)["mp1_rating"] = rating
            logger.info("Current MP1 rating = %d", rating)
        ctx.press_group(["A"], 1.0)
        return True

    logger.info("当前处于 world_series，但活跃任务为 %s，重新排队当前任务", mode)
    ctx.enqueue_task(mode)
    return False


def carhunt_page_action(ctx: ActionContext) -> bool:
    """Navigate from Car Hunt event landing screen to car selection (0x12959f0)."""
    ctx.press_group(["DPAD_UP"], 0.1)
    ctx.press_group(["DPAD_DOWN"] * 10, 0.1)
    ctx.press_button("A")
    return True


def select_special_hunt_stage(ctx: ActionContext, *, stage: int | None = None) -> int:
    """Select configured Special Hunt stage (1-based) via left-reset + right steps (0x12505d0)."""
    if stage is None:
        sec = _config_section(ctx.config, "special_hunt", MODE_SPECIAL_HUNT)
        raw_stage = sec.get("stage", sec.get("STAGE", 6))
        target = max(1, _as_int(raw_stage, 6))
    else:
        target = max(1, int(stage))

    ctx.press_group(["DPAD_LEFT"] * 25, 0.05)
    if target > 1:
        ctx.press_group(["DPAD_RIGHT"] * (target - 1), 0.25)
    ctx.press_button("A")
    _get_state(ctx)["special_hunt_stage"] = target
    return target


select_special_stage = select_special_hunt_stage


def get_custom_showroom_stage(ctx: ActionContext) -> int:
    """Return locked Showroom stage from ``extra.showroom_stage_lock`` (0 = unlocked)."""
    extra = _get_extra_config(ctx)
    raw_lock = extra.get("showroom_stage_lock", extra.get("SHOWROOM阶段", 0))
    lock_val = _as_int(raw_lock, 0)
    if lock_val > 0:
        return lock_val
    return 0


def select_showroom_stage(ctx: ActionContext, *, stage: int | None = None) -> int:
    """Select Showroom stage respecting ``extra.showroom_stage_lock`` (0x12535d0)."""
    if stage is not None:
        target = max(1, int(stage))
    else:
        locked = get_custom_showroom_stage(ctx)
        if locked > 0:
            target = locked
        else:
            sec = _config_section(ctx.config, "showroom", MODE_SHOWROOM)
            target = max(1, _as_int(sec.get("stage", sec.get("STAGE", 1)), 1))

    _get_state(ctx)["showroom_current_stage"] = target
    ctx.press_group(["DPAD_LEFT"] * 25, 0.05)
    if target > 1:
        ctx.press_group(["DPAD_RIGHT"] * (target - 1), 0.25)
    ctx.press_button("A")
    return target


def check_next_showroom_stage(ctx: ActionContext) -> bool:
    """Advance Showroom stage counter unless locked by ``showroom_stage_lock`` (0x1253e00)."""
    locked = get_custom_showroom_stage(ctx)
    if locked > 0:
        logger.info("SHOWROOM 阶段已锁定在 %d，不再自动切换阶段", locked)
        return False

    state = _get_state(ctx)
    cur = max(1, _as_int(state.get("showroom_current_stage"), 1))
    next_stage = cur + 1
    state["showroom_current_stage"] = next_stage
    logger.info("SHOWROOM 准备切换到阶段 %d", next_stage)
    return True


def next_showroom_stage(ctx: ActionContext) -> bool:
    """Switch to the next Showroom stage if unlocked (0x1254af0)."""
    if not check_next_showroom_stage(ctx):
        _mark_task_done(ctx)
        reset_to_page("daily_events", ctx, direction="left")
        return False
    stage = _get_state(ctx).get("showroom_current_stage", 1)
    logger.info("SHOWROOM切换到阶段 %s", stage)
    ctx.press_group(["DPAD_RIGHT"], 1.0)
    ctx.press_button("A")
    return True


def play_next_stage(ctx: ActionContext) -> bool:
    """Handle ``completed_condition`` popup (0x1255120)."""
    mode = _get_current_mode(ctx)
    if mode in (MODE_CAR_HUNT, MODE_SPOTLIGHT) or get_custom_showroom_stage(ctx) > 0:
        ctx.press_group(["DPAD_LEFT", "A"], 2.0)
        return True

    ctx.press_button("A")
    if _call_ocr_bool(ctx, "is_showroom", default=False):
        if check_next_showroom_stage(ctx):
            ctx.press_group(["DPAD_RIGHT"], 1.0)
            ctx.press_button("A")
            return True
    return True


def enter_showroom_race(ctx: ActionContext) -> dict[str, Any]:
    """Handle ``showroom_start`` screen (0x12a3930): check completion/lock/star-up then race."""
    snap = ctx.snapshot()
    if _call_ocr_bool(ctx, "is_stage_finished", snap, default=False):
        logger.info("检测到本阶段已完成，进行下一阶段")
        ctx.press_group(["B"], 2.0)
        moved = next_showroom_stage(ctx)
        return {"action": "next_stage", "moved": moved}

    ctx.press_group(["A"], 2.0)
    snap2 = ctx.snapshot()

    if _call_ocr_bool(ctx, "is_star_up", snap2, default=False):
        logger.info("检测到车辆需要升星，完成本次 SHOWROOM 任务")
        _mark_task_done(ctx)
        reset_to_page("daily_events", ctx, direction="left")
        return {"action": "star_up_done", "started": False}

    if _call_ocr_bool(ctx, "is_showroom_unlock", snap2, default=False):
        logger.info("检测到赛事未解锁，完成本次 SHOWROOM 任务")
        _mark_task_done(ctx)
        reset_to_page("daily_events", ctx, direction="left")
        return {"action": "unlock_required_done", "started": False}

    if _call_ocr_bool(ctx, "is_play_disabled", snap2, default=False):
        logger.info("检测到 SHOWROOM 车辆受限，尝试切换阶段")
        ctx.press_group(["B"] * 2, 1.0)
        moved = next_showroom_stage(ctx)
        return {"action": "play_disabled_next_stage", "moved": moved}

    return enter_race(ctx)


def select_spotlight_stage(ctx: ActionContext, *, stage: int | None = None) -> int:
    """Select Spotlight stage (1-based) and confirm (0x1250cc0)."""
    if stage is None:
        sec = _config_section(ctx.config, "spotlight", MODE_SPOTLIGHT)
        target = max(1, _as_int(sec.get("stage", sec.get("STAGE", 1)), 1))
    else:
        target = max(1, int(stage))

    if target > 1:
        ctx.press_group(["DPAD_LEFT"] * 25, 0.05)
        ctx.press_group(["DPAD_RIGHT"] * (target - 1), 0.25)
    ctx.press_button("A")
    _get_state(ctx)["spotlight_stage"] = target
    return target


def process_spotlight_page(ctx: ActionContext, *, page_text: str | None = None) -> bool:
    """Handle Spotlight landing/stage screen (0x1252320)."""
    text = page_text if page_text is not None else _get_page_text(ctx)
    if "阶段" in text or "STAGE" in text.upper():
        select_spotlight_stage(ctx)
        return True
    ctx.press_group(["A"], 2.0)
    return True


def select_gauntlet_opponent(ctx: ActionContext) -> int:
    """Inspect 3 Gauntlet opponents, pick minimum defence score, and start challenge (0x1290e70)."""
    opponents: list[dict[str, int]] = []

    ctx.press_group(["DPAD_UP"], 0.5)
    for idx in range(3):
        if idx > 0:
            ctx.press_group(["DPAD_RIGHT"], 1.0)
        ctx.press_group(["A"], 1.0)
        raw_score = _call_ocr_value(ctx, "get_defence_score", default=0)
        score = _as_int(raw_score, 0)
        opponents.append({"index": idx, "score": score})
        ctx.press_group(["B"], 1.0)

    ctx.press_group(["DPAD_DOWN"], 0.5)
    ctx.press_group(["DPAD_LEFT"] * 3, 0.5)

    best = min(opponents, key=lambda item: item["score"])
    min_index = best["index"]
    logger.info("选择最小分数对手，最小分数对手序号为 %d (score=%d)", min_index, best["score"])

    if min_index > 0:
        ctx.press_group(["DPAD_RIGHT"] * min_index, 0.5)
    logger.info("开始挑战")
    ctx.press_group(["A"], 2.0)
    return min_index


# ---------------------------------------------------------------------------
# Ticket & Gas refill flows (0x1261b20, 0x1262250, 0x1266d30)
# ---------------------------------------------------------------------------


def leave_ticket_page_if_needed(ctx: ActionContext) -> bool:
    """Back out of ticket popup if still visible or ticket is full (0x1261b20)."""
    snap = ctx.snapshot()
    if _call_ocr_bool(ctx, "ticket_is_full", snap, default=False):
        logger.info("检测到票券已满，按B返回车辆界面")
        ctx.press_group(["B"], 1.0)
        return True
    if _call_ocr_bool(ctx, "is_ticket_page", snap, default=False):
        logger.info("检测到仍在补票页面，按B返回车辆界面")
        ctx.press_group(["B"], 1.0)
        return True
    if not _call_ocr_bool(ctx, "is_car_info", snap, default=False):
        text = _read_ocr_text(ctx, snap)
        if "补充票券" in text:
            logger.info("检测到仍在补票页面，按B返回车辆界面")
            ctx.press_group(["B"], 1.0)
            return True
    return False


def _is_free_ticket_enabled(ctx: ActionContext) -> bool:
    sec = _get_mode_section(ctx)
    cfg = _as_mapping(ctx.config)
    for source in (sec, cfg):
        for key in ("免费补票", "free_ticket_refill", "free_ticket"):
            if key in source:
                return _as_bool(source[key], default=False)
    return True


def _is_blue_token_enabled(ctx: ActionContext) -> bool:
    sec = _get_mode_section(ctx)
    cfg = _as_mapping(ctx.config)
    for source in (sec, cfg):
        for key in ("蓝币寻车", "use_blue_tokens", "blue_coin_refill"):
            if key in source:
                return _as_bool(source[key], default=False)
    return False


def _is_free_refuel_enabled(ctx: ActionContext) -> bool:
    sec = _get_mode_section(ctx)
    cfg = _as_mapping(ctx.config)
    for source in (sec, cfg):
        for key in ("免费补油", "free_refuel", "free_gas"):
            if key in source:
                return _as_bool(source[key], default=False)
    return False


def _has_extra_ticket(ctx: ActionContext, snapshot: Any = None) -> bool:
    snap = snapshot if snapshot is not None else ctx.snapshot()
    if _call_ocr_bool(ctx, "has_left_ticket", snap, default=False):
        return True
    for method_name in ("get_left_ticket", "left_ticket"):
        val = _call_ocr_value(ctx, method_name, snap, default=None)
        if val is not None and _as_int(val, 0) > 0:
            return True
    return False


def _get_left_gas_count(ctx: ActionContext, snapshot: Any = None) -> int:
    snap = snapshot if snapshot is not None else ctx.snapshot()
    for method_name in ("get_left_gas", "left_gas"):
        val = _call_ocr_value(ctx, method_name, snap, default=None)
        if val is not None:
            return max(0, _as_int(val, 0))
    return 0


def process_ticket_page(ctx: ActionContext) -> dict[str, Any]:
    """Process ticket refill popup with strict SpendGuard gating (0x1262250).

    Priority order:
    1. ``ticket_is_full`` -> leave (``B``).
    2. Free refill enabled & ``has_free_ticket`` -> claim free ticket & enter race.
    3. Free refill enabled & ``has_left_ticket``/``left_ticket > 0`` -> use extra ticket & enter race.
    4. Free refill enabled & ``is_watch_ad`` (and not ``is_ticket_no_ad``) -> watch ad loop.
    5. ``蓝币寻车`` / ``use_blue_tokens`` -> ONLY if ``ctx.spend_guard.authorize_spend(...)``
       explicitly approves; otherwise hard-reject (``B*2``) and end task!
    6. ``is_ticket_no_ad`` with ad-reset enabled -> ``pc_restart(reset_data=True)``.
    7. No ticket available -> leave, mark task done, reset to ``daily_events``.
    """
    mode = _get_current_mode(ctx)
    snap = ctx.snapshot()

    if _call_ocr_bool(ctx, "ticket_is_full", snap, default=False):
        logger.info("检测到票券已满，按B返回车辆界面")
        ctx.press_group(["B"], 1.0)
        return {"action": "leave", "reason": "ticket_full", "success": True}

    free_enabled = _is_free_ticket_enabled(ctx)
    blue_enabled = _is_blue_token_enabled(ctx)
    ad_reset_enabled = _is_ad_reset_enabled(ctx)

    has_free = _call_ocr_bool(ctx, "has_free_ticket", snap, default=False)
    has_extra = _has_extra_ticket(ctx, snap)
    watch_ad = _call_ocr_bool(ctx, "is_watch_ad", snap, default=False)
    no_ad = _call_ocr_bool(ctx, "is_ticket_no_ad", snap, default=False)

    logger.info(
        "补票检查 mode=%s free_enabled=%s has_free=%s has_extra=%s watch_ad=%s no_ad=%s blue=%s",
        mode,
        free_enabled,
        has_free,
        has_extra,
        watch_ad,
        no_ad,
        blue_enabled,
    )

    # 1. Free ticket
    if free_enabled and has_free:
        logger.info("补票 使用免费补票")
        ctx.press_group(["DPAD_LEFT", "DPAD_LEFT", "A", "B"], 1.0)
        enter_race(ctx)
        return {"action": "free_ticket", "success": True}

    # 2. Extra ticket (pass / stored ticket)
    if free_enabled and has_extra:
        logger.info("补票 使用额外票")
        for _ in range(15):
            if _is_stopped(ctx):
                break
            if not _has_extra_ticket(ctx):
                break
            ctx.press_group(["A"], 1.5)
        ctx.press_group(["B"], 2.0)
        enter_race(ctx)
        return {"action": "extra_ticket", "success": True}

    # 3. Watch ad for tickets
    if free_enabled and watch_ad and not no_ad:
        logger.info("补票 使用观看广告补票")
        ad_refill_count = 0
        for attempt in range(1, 21):
            if _is_stopped(ctx):
                break
            if not _call_ocr_bool(ctx, "is_watch_ad", default=False):
                break
            entered_ad = False
            for _ in range(3):
                ctx.press_group(["DPAD_RIGHT", "DPAD_RIGHT", "A"], 2.0)
                ctx.sleep(2.0)
                if not _call_ocr_bool(ctx, "is_ticket_page", default=False):
                    entered_ad = True
                    break
            if not entered_ad:
                logger.info("尝试进入广告页面失败，补票失败")
                break
            logger.info("观看广告补票 第 %d 次 共20次", attempt)
            res = watch_ad_and_return(ctx, mode="ticket")
            if res.get("restarted"):
                return {"action": "watch_ad_restarted", "restarted": True, "success": False}
            ad_refill_count += 1
            if _call_ocr_bool(ctx, "ticket_is_full", default=False):
                break

        leave_ticket_page_if_needed(ctx)
        current_ticket = _call_ocr_value(ctx, "get_current_ticket", default=None, page_name="car_info")
        if current_ticket is not None and _as_int(current_ticket, 0) < 2 and ad_refill_count == 0 and ad_reset_enabled:
            logger.info("当前票数不足：%s，有可能是补票失败，重置广告", current_ticket)
            restart_game(ctx, reason="ticket_ad_failed", reset_data=True)
            return {"action": "ad_reset_restart", "restarted": True, "success": False}

        enter_race(ctx)
        return {"action": "watch_ad", "ad_count": ad_refill_count, "success": True}

    # 4. Paid blue-coin ticket refill — STRICT SpendGuard gate!
    if blue_enabled:
        authorized = False
        if ctx.spend_guard is not None:
            authorize_fn = getattr(ctx.spend_guard, "authorize_spend", None)
            if callable(authorize_fn):
                authorized = bool(
                    authorize_fn(reason="blue_coin_ticket_refill", cost=50, metadata={"mode": mode})
                )
        if authorized:
            logger.info("补票 使用蓝币补票 (SpendGuard 已明确授权)")
            ctx.press_group(["DPAD_LEFT", "DPAD_LEFT", "A", "B"], 1.0)
            enter_race(ctx)
            return {"action": "blue_coin_refill", "authorized": True, "success": True}

        logger.warning("SpendGuard 拦截蓝币补票 (mode=%s)，硬拒绝并结束当前任务", mode)
        ctx.press_group(["B"] * 2, 0.3)
        _mark_task_done(ctx)
        reset_to_page("daily_events", ctx, direction="left")
        return {
            "action": "blocked_by_spend_guard",
            "authorized": False,
            "reason": "premium_spend_blocked",
            "success": False,
        }

    # 5. No-ad reset option
    if no_ad and ad_reset_enabled:
        logger.info("检测到补票页面提示无广告，启用广告重置")
        restart_game(ctx, reason="ticket_no_ad", reset_data=True)
        return {"action": "ad_reset_restart", "restarted": True, "success": False}

    # 6. Exhausted -> back out & end task
    leave_ticket_page_if_needed(ctx)
    logger.info("任务 %s 无票 设置为完成", mode)
    _mark_task_done(ctx)
    reset_to_page("daily_events", ctx, direction="left")
    return {"action": "end_task", "reason": "no_ticket", "success": False}


def process_gas_page(ctx: ActionContext) -> dict[str, Any]:
    """Process fuel/gas refill screen (0x1266d30)."""
    mode = _get_current_mode(ctx)
    snap = ctx.snapshot()
    free_refuel = _is_free_refuel_enabled(ctx)
    ad_reset_enabled = _is_ad_reset_enabled(ctx)

    watch_ad = _call_ocr_bool(ctx, "is_gas_watch_ad", snap, default=False)
    no_ad = _call_ocr_bool(ctx, "is_gas_no_ad", snap, default=False)
    left_gas = _get_left_gas_count(ctx, snap)

    logger.info(
        "补油检查 mode=%s free_refuel=%s watch_ad=%s no_ad=%s left_gas=%d",
        mode,
        free_refuel,
        watch_ad,
        no_ad,
        left_gas,
    )

    if watch_ad and not no_ad:
        ad_count = 0
        for attempt in range(1, 21):
            if _is_stopped(ctx):
                break
            if not _call_ocr_bool(ctx, "is_gas_watch_ad", default=False):
                break
            ctx.press_group(["DPAD_RIGHT", "DPAD_RIGHT", "A"], 2.0)
            ctx.sleep(2.0)
            logger.info("观看广告补油 第 %d 次 共20次", attempt)
            res = watch_ad_and_return(ctx, mode="gas")
            if res.get("restarted"):
                return {"action": "watch_ad_restarted", "restarted": True, "success": False}
            ad_count += 1
            if _call_ocr_bool(ctx, "has_play", default=False):
                break

        if _call_ocr_bool(ctx, "is_fill_gas", default=False):
            ctx.press_group(["B"], 1.0)
        if _call_ocr_bool(ctx, "has_play", default=False):
            ctx.press_group(["DPAD_RIGHT"] * 4, 0.5)
            ctx.press_button("A")
        return {"action": "watch_ad", "ad_count": ad_count, "success": True}

    if no_ad and ad_reset_enabled:
        logger.info("检测到补油页面提示无广告，启用广告重置")
        restart_game(ctx, reason="gas_no_ad", reset_data=True)
        return {"action": "ad_reset_restart", "restarted": True, "success": False}

    if left_gas > 0:
        logger.info("额外补油 识别匹配：%d", left_gas)
        ctx.press_group(["A"], 2.0)
        ctx.press_group(["DPAD_RIGHT"] * 5, 0.1)
        ctx.press_button("A")
        return {"action": "extra_gas", "left_gas": left_gas, "success": True}

    ctx.press_group(["B"], 1.0)
    if not free_refuel:
        return {"action": "end_task", "reason": "free_refuel_disabled", "success": False}
    return {"action": "end_task", "reason": "no_gas", "success": False}


# ---------------------------------------------------------------------------
# Post-race reward multiplier & settlement (0x125b810, 0x1258f30, 0x1295f10)
# ---------------------------------------------------------------------------


def _get_credit_claim_threshold(ctx: ActionContext, *, now: datetime | None = None) -> int:
    extra = _get_extra_config(ctx)
    custom = extra.get("credit_claim_threshold", extra.get("金币领取门槛", 0))
    if isinstance(custom, str):
        m = re.findall(r"(\d+)", custom)
        val = int(m[0]) if m else 0
    else:
        val = _as_int(custom, 0)
    if val > 0:
        return val

    # Exact A9Auto 8.3.21 time-of-day default thresholds (0x125b810)
    current = now or datetime.now()
    hour = current.hour
    mode = _get_current_mode(ctx)
    if mode == MODE_CAREER:
        return 58000 if 8 <= hour < 21 else 45600
    if 8 <= hour < 21:
        return 76000
    if hour >= 21 or hour < 4:
        return 60000
    return 45600


def process_reward_page(ctx: ActionContext, *, page_text: str | None = None) -> dict[str, Any]:
    """Process post-race ``race_reward`` screen with credit-multiplier ad check (0x125b810)."""
    snap = ctx.snapshot()
    text = page_text if page_text is not None else _read_ocr_text(ctx, snap)

    if "补充倒计时" in text:
        ctx.press_group(["DPAD_DOWN"] * 2, 0.2)
        ctx.press_group(["A"], 2.0)
        return {"action": "skip_countdown"}

    single_credit = _as_int(_call_ocr_value(ctx, "get_single_credit", snap, default=0), 0)
    multiple = max(1, _as_int(_call_ocr_value(ctx, "get_reward_multiple", snap, default=1), 1))
    left_count = _as_int(_call_ocr_value(ctx, "get_left", snap, default=-1), -1)

    has_ad_offer = ("广告" in text or "AD" in text.upper()) and left_count != 0
    if not has_ad_offer or single_credit <= 0 or single_credit > 10000:
        ctx.press_button("A")
        return {"action": "advance", "credits": single_credit, "multiple": multiple}

    total_credits = single_credit * multiple
    threshold = _get_credit_claim_threshold(ctx)
    logger.info(
        "金币加倍识别 剩余次数：%s 奖励倍数：%d 奖励积分：%d 领取门槛：%d",
        left_count,
        multiple,
        total_credits,
        threshold,
    )

    ctx.press_group(["DPAD_RIGHT"] * 3, 0.2)
    if total_credits >= threshold:
        logger.info("金币加倍识别 金币超过门槛，本次领取")
        ctx.press_group(["DPAD_UP"] * 2, 0.2)
        ctx.press_group(["A"] * 2, 2.0)
        ad_res = watch_ad_and_return(ctx, mode="reward", done_pages=REWARD_EXIT_PAGES)
        return {
            "action": "claim_multiplier_ad",
            "credits": total_credits,
            "threshold": threshold,
            "ad": ad_res,
        }

    logger.info("金币加倍识别 金币未超过门槛，本次不领取 金币：%d 门槛：%d", total_credits, threshold)
    ctx.press_group(["DPAD_DOWN"] * 2, 0.2)
    ctx.press_group(["A"], 2.0)
    return {"action": "skip_multiplier_ad", "credits": total_credits, "threshold": threshold}


def nextbutton_page_action(ctx: ActionContext) -> bool:
    """Handle ``next_button_page`` (0x1295f10)."""
    mode = _get_current_mode(ctx)
    if mode == MODE_SHOWROOM and _call_ocr_bool(ctx, "is_stage_finished", default=False):
        enter_showroom_race(ctx)
        return True
    process_reward_page(ctx)
    return True


def handle_promoted(ctx: ActionContext) -> bool:
    """Handle MP1 ``promoted`` popup (0x12484a0)."""
    _get_state(ctx)["mp1_reset_index"] = True
    ctx.press_group(["A"], 1.0)
    return True


def handle_demoted(ctx: ActionContext) -> bool:
    """Handle MP1 ``demoted`` popup (0x1248110)."""
    _get_state(ctx)["mp1_reset_index"] = True
    ctx.press_group(["B"], 1.0)
    return True


def handle_settlement_or_next(
    page_name: str,
    ctx: ActionContext,
    *,
    page_text: str | None = None,
) -> bool:
    """Advance all reward, milestone, club, vip, claim, season, card_pack, star_up, and next screens."""
    if page_name == "race_reward":
        process_reward_page(ctx, page_text=page_text)
        return True
    if page_name == "next_button_page":
        nextbutton_page_action(ctx)
        return True
    if page_name == "promoted":
        return handle_promoted(ctx)
    if page_name == "demoted":
        return handle_demoted(ctx)
    if page_name == "completed_condition":
        return play_next_stage(ctx)
    if page_name == "daily_goals":
        ctx.press_group(["DPAD_RIGHT", "DPAD_RIGHT", "DPAD_UP", "DPAD_UP", "A", "A", "B"], 0.5)
        return True
    if page_name == "card_pack":
        ctx.press_group(["B", "B"], 1.0)
        return True
    if page_name in ("race_results", "race_score", "club_reward", "vip_reward", "club", "friends", "no_opponents"):
        ctx.press_group(["B"], 1.0)
        return True
    if page_name in (
        "continue_page",
        "milestone_reward",
        "claim_reward",
        "season_reward",
        "gauntlet_race_result",
        "star_up",
        "assemble",
        "select_user",
    ):
        ctx.press_group(["A"], 1.0)
        return True
    return False


# ---------------------------------------------------------------------------
# SpendGuard purchase rejection & error / reconnect handlers
# ---------------------------------------------------------------------------


def handle_confirm_buy(
    ctx: ActionContext,
    *,
    reason: str = "confirm_buy_popup",
    cost: int = 0,
    allow_confirm_if_authorized: bool = False,
) -> dict[str, Any]:
    """Handle ``confirm_buy`` popup while strictly enforcing SpendGuard (0x124f3a0).

    Always hard-rejects via ``["B"] * 3`` unless ``allow_confirm_if_authorized=True``
    AND ``ctx.spend_guard.authorize_spend(...)`` explicitly returns True.
    """
    authorized = False
    if allow_confirm_if_authorized and ctx.spend_guard is not None:
        authorize_fn = getattr(ctx.spend_guard, "authorize_spend", None)
        if callable(authorize_fn):
            authorized = bool(authorize_fn(reason=reason, cost=cost))

    if authorized:
        ctx.press_group(["A"], 1.0)
        return {"action": "confirmed", "authorized": True, "reason": reason}

    logger.warning("SpendGuard blocked confirm_buy (%s, cost=%s); sending B*3", reason, cost)
    ctx.press_group(["B"] * 3, 0.3)
    mode = _get_current_mode(ctx)
    enqueued = ctx.enqueue_task(mode)
    return {
        "action": "rejected",
        "authorized": False,
        "reason": reason,
        "enqueued_task": enqueued,
    }


def handle_connect_error(ctx: ActionContext, *, max_retries: int = 3) -> dict[str, Any]:
    """Handle ``connect_error`` by retrying ``A`` or restarting when persistent."""
    state = _get_state(ctx)
    count = int(state.get("connect_error_count", 0)) + 1
    state["connect_error_count"] = count

    if count >= max(1, int(max_retries)):
        logger.warning("连接错误连续出现 %d 次，执行 PC 重启", count)
        state["connect_error_count"] = 0
        restarted = restart_game(ctx, reason="connect_error_persistent")
        return {"action": "restarted", "count": count, "restarted": restarted}

    logger.info("处理连接错误 (第 %d/%d 次)，尝试确认重试", count, max_retries)
    ctx.press_group(["A"], 1.0)
    ctx.sleep(1.0)
    return {"action": "retry", "count": count, "restarted": False}


def handle_disconnected(
    ctx: ActionContext,
    *,
    page_name: str = "disconnected",
    max_retries: int = 5,
) -> dict[str, Any]:
    """Handle ``disconnected`` / ``no_connection`` / ``server_error`` / ``error_code`` / ``offline_mode``."""
    state = _get_state(ctx)
    count = int(state.get("disconnect_error_count", 0)) + 1
    state["disconnect_error_count"] = count

    if count >= max(1, int(max_retries)):
        logger.warning("断线/服务错误 (%s) 连续 %d 次，执行 PC 重启", page_name, count)
        state["disconnect_error_count"] = 0
        restarted = restart_game(ctx, reason=f"{page_name}_persistent")
        return {"action": "restarted", "page_name": page_name, "count": count, "restarted": restarted}

    if page_name == "offline_mode":
        ctx.press_group(["DPAD_LEFT", "B"], 0.3)
    elif page_name == "error_code":
        ctx.press_group(["A"], 1.0)
    elif page_name == "system_error":
        ctx.press_group(["A"] * 3, 1.0)
        _mark_task_done(ctx)
    else:
        ctx.press_group(["B"], 1.0)

    return {"action": "dismissed", "page_name": page_name, "count": count, "restarted": False}


def handle_concurrent_error(ctx: ActionContext) -> dict[str, Any]:
    """Handle ``concurrent_error`` (account kicked), respecting ``kicked_pause_min`` (0x1223000)."""
    extra = _get_extra_config(ctx)
    raw = extra.get("kicked_pause_min", extra.get("顶号暂停", 0))
    pause_minutes = max(0, _as_int(raw, 0))

    if pause_minutes <= 0:
        logger.info("检测到并行存取行为，顶号暂停配置为0，不暂停")
        ctx.press_group(["B"] * 3, 0.5)
        return {"action": "dismissed_no_pause", "pause_minutes": 0, "aborted": False}

    logger.info("检测到并行存取行为，暂停 %d 分钟", pause_minutes)
    aborted = False
    for remaining in range(pause_minutes, 0, -1):
        logger.info("顶号暂停中，%d 分后重新启动", remaining)
        for _ in range(60):
            if _is_stopped(ctx):
                aborted = True
                break
            ctx.sleep(1.0)
        if aborted:
            break

    if not aborted:
        ctx.press_group(["B"] * 3, 0.5)

    return {
        "action": "kicked_pause",
        "pause_minutes": pause_minutes,
        "aborted": aborted,
    }


def handle_empty_page(
    ctx: ActionContext,
    *,
    black_screen_started_at: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Handle unrecognized ``empty`` page: check black-screen timeout -> restart, else press ``B``."""
    state = _get_state(ctx)
    started_at = (
        black_screen_started_at
        if black_screen_started_at is not None
        else state.get("black_screen_started_at")
    )
    snap = ctx.snapshot()
    new_started_at, restarted = check_black_screen_timeout(
        started_at, ctx, now=now, snapshot=snap
    )
    state["black_screen_started_at"] = new_started_at

    if restarted:
        return {
            "action": "restarted",
            "black_screen_started_at": None,
            "restarted": True,
        }

    if new_started_at is not None:
        return {
            "action": "black_screen_wait",
            "black_screen_started_at": new_started_at,
            "restarted": False,
        }

    ctx.press_button("B")
    return {
        "action": "press_b",
        "black_screen_started_at": None,
        "restarted": False,
    }


def handle_game_home(ctx: ActionContext) -> bool:
    """Clear current home overlay and mark stale task done when stranded on ``game_home`` (0x1248d20)."""
    ctx.press_group(["ZR"], 1.0)
    _mark_task_done(ctx)
    return True


def handle_system_error(ctx: ActionContext) -> bool:
    """Handle ``system_error`` popup (0x1248830)."""
    ctx.press_group(["A"] * 3, 1.0)
    _mark_task_done(ctx)
    return True


# ---------------------------------------------------------------------------
# Windows PC process termination, discovery & relaunch (0x123ad30)
# ---------------------------------------------------------------------------


def _get_custom_launch_path(ctx: ActionContext) -> str:
    window = _get_window_config(ctx)
    extra = _get_extra_config(ctx)
    val = (
        window.get("custom_launch_path")
        or extra.get("自定义启动路径")
        or extra.get("custom_launch_path")
        or ""
    )
    return str(val).strip()


def _find_asphalt_pc_executable(game_root: Path) -> Path | None:
    for name in (
        "AsphaltLegendsUnite.exe",
        "Asphalt9.exe",
        "Asphalt9_gdk_x64_rtl.exe",
        "Asphalt9_Steam_x64_rtl.exe",
        "Asphalt9_Epic_x64_rtl.exe",
    ):
        candidate = game_root / name
        if candidate.is_file():
            return candidate
    return None


def _get_steam_install_dir() -> Path | None:
    if sys.platform != "win32":
        return None
    try:
        import winreg
    except ImportError:
        return None

    queries = (
        (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", ("SteamPath",)),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", ("InstallPath",)),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", ("InstallPath",)),
    )
    for hive, subkey, value_names in queries:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                for val_name in value_names:
                    try:
                        val, _ = winreg.QueryValueEx(key, val_name)
                    except OSError:
                        continue
                    cleaned = str(val).strip().strip('"').rstrip("/\\")
                    if cleaned:
                        p = Path(cleaned)
                        if p.is_dir():
                            return p
        except OSError:
            continue
    return None


def _discover_steam_asphalt_game_dir() -> Path | None:
    steam_dir = _get_steam_install_dir()
    if steam_dir is None:
        return None
    roots: list[Path] = [steam_dir]
    vdf = steam_dir / "config" / "libraryfolders.vdf"
    if vdf.is_file():
        try:
            text = vdf.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r'"path"\s+"([^"]+)"', text):
                raw = m.group(1).replace("\\\\", "\\").replace("/", "\\")
                p = Path(raw)
                if p.is_dir() and p not in roots:
                    roots.append(p)
        except OSError:
            pass
    for root in roots:
        candidate = root.joinpath(*STEAM_ASPHALT9_COMMON_DIR)
        if candidate.is_dir():
            return candidate
    return None


def _discover_epic_asphalt_game_dir() -> Path | None:
    if sys.platform != "win32":
        return None
    program_data = Path(os.environ.get("ProgramData", r"C:\ProgramData"))
    manifest_dir = program_data / "Epic" / "EpicGamesLauncher" / "Data" / "Manifests"
    if manifest_dir.is_dir():
        import json

        for item in sorted(manifest_dir.glob("*.item")):
            try:
                obj = json.loads(item.read_text(encoding="utf-8", errors="ignore"))
            except Exception:
                continue
            if not isinstance(obj, dict):
                continue
            disp = str(obj.get("DisplayName", "")).replace(" ", "").lower()
            loc = str(obj.get("InstallLocation", "")).strip()
            if ("asphalt" in disp or "asphaltlegendsunite" in disp) and loc:
                p = Path(loc)
                if p.is_dir():
                    return p

    for env_key in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        base = os.environ.get(env_key)
        if base:
            candidate = Path(base) / "Epic Games" / EPIC_ASPHALT_FOLDER_NAME
            if candidate.is_dir():
                return candidate
    return None


def _find_asphalt_app_user_model_id(
    *,
    subprocess_run: Callable[..., Any] = subprocess.run,
) -> str:
    if sys.platform != "win32":
        return DEFAULT_XBOX_AUMID
    ps = shutil.which("powershell.exe") or shutil.which("powershell") or shutil.which("pwsh.exe")
    if not ps:
        return DEFAULT_XBOX_AUMID

    commands = (
        "Get-StartApps | Where-Object {$_.Name -match 'Asphalt'} | Select-Object -First 1 -ExpandProperty AppID",
        "Get-StartApps | Where-Object {$_.AppID -match 'Asphalt'} | Select-Object -First 1 -ExpandProperty AppID",
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for cmd in commands:
        try:
            res = subprocess_run(
                [ps, "-NoProfile", "-Command", cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="ignore",
                creationflags=creationflags,
            )
            if getattr(res, "returncode", 1) == 0:
                app_id = str(getattr(res, "stdout", "") or "").strip()
                if app_id:
                    logger.info("扫描到 AppUserModelId: %s", app_id)
                    return app_id
        except Exception as exc:
            logger.info("扫描 AppUserModelId 失败: %s", exc)
    logger.info("未扫描到 AppUserModelId，回退默认值: %s", DEFAULT_XBOX_AUMID)
    return DEFAULT_XBOX_AUMID


def _launch_custom_start_path(
    start_path: str,
    *,
    subprocess_popen: Callable[..., Any] = subprocess.Popen,
) -> bool:
    cleaned = start_path.strip().strip('"')
    if not cleaned:
        return False
    lower = cleaned.lower()
    if lower.startswith(("shell:", "steam://", "com.epicgames.launcher://")):
        subprocess_popen(
            ["explorer.exe", cleaned],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True

    path = Path(cleaned)
    if path.is_dir():
        exe = _find_asphalt_pc_executable(path)
        if exe is None:
            logger.warning("未在 %s 找到 Asphalt 可执行文件", path)
            return False
        subprocess_popen(
            [str(exe)],
            cwd=str(exe.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True

    if path.is_file():
        subprocess_popen(
            [str(path)],
            cwd=str(path.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True

    if "!" in cleaned and "\\" not in cleaned and "/" not in cleaned:
        subprocess_popen(
            ["explorer.exe", f"shell:AppsFolder\\{cleaned}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True

    logger.warning("自定义启动路径不存在或不支持: %s", cleaned)
    return False


def _clear_xbox_popup_cache() -> None:
    """Safely remove ad popup cache directory ``popup_lib_wd`` if present."""
    if sys.platform != "win32":
        return
    packages_dir = Path.home() / "AppData" / "Local" / "Packages"
    if not packages_dir.is_dir():
        return
    try:
        for pkg in packages_dir.iterdir():
            if pkg.is_dir() and "asphalt" in pkg.name.lower():
                cache_dir = pkg / "LocalCache" / "Local" / "Cache" / "popup_lib_wd"
                if cache_dir.is_dir():
                    shutil.rmtree(cache_dir, ignore_errors=True)
                    logger.info("已清理弹窗缓存目录: %s", cache_dir)
    except OSError:
        pass


def pc_restart(
    ctx: ActionContext,
    *,
    reset_data: bool = False,
    reason: str = "pc_restart",
    wait_for_home: bool = False,
    subprocess_run: Callable[..., Any] | None = None,
    subprocess_popen: Callable[..., Any] | None = None,
) -> bool:
    """Cleanly terminate Windows PC Asphalt processes, wait, and relaunch (0x123ad30).

    Strictly a NO-OP when ``ctx.dry_run=True`` (never kills or launches processes).
    """
    if ctx.dry_run:
        logger.info("[DRY-RUN] pc_restart skipped (reason=%s, reset_data=%s)", reason, reset_data)
        return False

    run_fn = subprocess_run or subprocess.run
    popen_fn = subprocess_popen or subprocess.Popen
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    if ctx.backend is not None:
        release_all = getattr(ctx.backend, "release_all", None)
        if callable(release_all):
            release_all()

    logger.info("PC端重启游戏：关闭 Asphalt 进程并重新启动 (reason=%s)", reason)
    killed_any = False
    for proc_name in ASPHALT_PROCESS_NAMES:
        try:
            res = run_fn(
                ["taskkill", "/F", "/IM", proc_name],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="ignore",
                creationflags=creationflags,
            )
            if getattr(res, "returncode", 1) == 0:
                killed_any = True
                logger.info("已关闭进程: %s", proc_name)
        except Exception as exc:
            logger.info("关闭进程失败 %s: %s", proc_name, exc)

    if not killed_any and sys.platform == "win32":
        try:
            run_fn(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-Process | Where-Object {$_.MainWindowTitle -like '*Asphalt*'} | Stop-Process -Force",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="ignore",
                creationflags=creationflags,
            )
        except Exception as exc:
            logger.info("按窗口标题兜底关闭失败: %s", exc)

    wait_s = get_restart_wait_seconds(ctx.config)
    if wait_s > 0:
        ctx.sleep(wait_s)

    if reset_data:
        _clear_xbox_popup_cache()

    launched = False
    custom_path = _get_custom_launch_path(ctx)
    if custom_path:
        try:
            launched = _launch_custom_start_path(custom_path, subprocess_popen=popen_fn)
            if launched:
                logger.info("已使用自定义启动路径启动 Asphalt: %s", custom_path)
        except Exception as exc:
            logger.warning("自定义启动路径启动失败: %s", exc)

    if not launched:
        # Try Steam executable / -applaunch, then Epic, then Xbox UWP AUMID
        steam_game = _discover_steam_asphalt_game_dir()
        if steam_game is not None:
            exe = _find_asphalt_pc_executable(steam_game)
            if exe is not None:
                try:
                    popen_fn(
                        [str(exe)],
                        cwd=str(exe.parent),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    launched = True
                    logger.info("已通过 Steam 安装目录启动 Asphalt: %s", exe)
                except Exception as exc:
                    logger.warning("Steam exe 启动失败: %s", exc)

    if not launched:
        steam_dir = _get_steam_install_dir()
        if steam_dir is not None and (steam_dir / "steam.exe").is_file():
            try:
                popen_fn(
                    [str(steam_dir / "steam.exe"), "-applaunch", STEAM_ASPHALT9_APP_ID],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                launched = True
                logger.info("已使用 steam.exe -applaunch %s 启动 Asphalt", STEAM_ASPHALT9_APP_ID)
            except Exception as exc:
                logger.warning("steam.exe -applaunch 启动失败: %s", exc)

    if not launched:
        epic_game = _discover_epic_asphalt_game_dir()
        if epic_game is not None:
            exe = _find_asphalt_pc_executable(epic_game)
            if exe is not None:
                try:
                    popen_fn(
                        [str(exe)],
                        cwd=str(exe.parent),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    launched = True
                    logger.info("已通过 Epic 安装目录启动 Asphalt: %s", exe)
                except Exception as exc:
                    logger.warning("Epic exe 启动失败: %s", exc)

    if not launched:
        aumid = _find_asphalt_app_user_model_id(subprocess_run=run_fn)
        try:
            popen_fn(
                ["explorer.exe", f"shell:AppsFolder\\{aumid}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            launched = True
            logger.info("已通过 Xbox AppUserModelId 启动 Asphalt: %s", aumid)
        except Exception as exc:
            logger.warning("启动 Asphalt 失败: %s", exc)

    if ctx.stats_store is not None:
        record_restart = getattr(ctx.stats_store, "record_restart", None)
        if callable(record_restart):
            record_restart(reason=reason, mode=_get_current_mode(ctx))

    if launched and wait_for_home:
        for _ in range(60):
            if _is_stopped(ctx):
                break
            if _in_home(ctx):
                logger.info("重启后已回到主页")
                break
            ctx.sleep(3.0)

    return launched


def restart_game(
    ctx: ActionContext,
    *,
    reason: str = "manual",
    page_name: str | None = None,
    reset_data: bool = False,
) -> bool:
    """Invoke ``ctx.on_restart_game`` hook if configured, else execute ``pc_restart``."""
    if ctx.dry_run:
        logger.info("[DRY-RUN] restart_game skipped (reason=%s)", reason)
        return False

    wait_s = get_restart_wait_seconds(ctx.config)
    if callable(ctx.on_restart_game):
        if ctx.backend is not None:
            release_all = getattr(ctx.backend, "release_all", None)
            if callable(release_all):
                release_all()
        if ctx.stats_store is not None:
            record_restart = getattr(ctx.stats_store, "record_restart", None)
            if callable(record_restart):
                record_restart(reason=reason, mode=_get_current_mode(ctx))
        try:
            return bool(
                ctx.on_restart_game(
                    reason=reason,
                    page_name=page_name,
                    wait_seconds=wait_s,
                    reset_data=reset_data,
                )
            )
        except TypeError:
            return bool(
                ctx.on_restart_game(
                    reason=reason,
                    page_name=page_name,
                    wait_seconds=wait_s,
                )
            )

    return pc_restart(ctx, reset_data=reset_data, reason=reason)


__all__ = [
    "ASPHALT_PROCESS_NAMES",
    "DEFAULT_XBOX_AUMID",
    "EPIC_ASPHALT_FOLDER_NAME",
    "EXTENDED_SETTLEMENT_PAGES",
    "HOME_TABS",
    "REWARD_EXIT_PAGES",
    "STEAM_ASPHALT9_APP_ID",
    "AdCountdownTracker",
    "carhunt_page_action",
    "check_black_screen_timeout",
    "check_next_showroom_stage",
    "enter_race",
    "enter_showroom_race",
    "get_custom_showroom_stage",
    "handle_concurrent_error",
    "handle_confirm_buy",
    "handle_connect_error",
    "handle_demoted",
    "handle_disconnected",
    "handle_empty_page",
    "handle_game_home",
    "handle_promoted",
    "handle_settlement_or_next",
    "handle_system_error",
    "is_black_screen",
    "leave_ad_page_or_restart",
    "leave_ticket_page_if_needed",
    "next_showroom_stage",
    "nextbutton_page_action",
    "pc_restart",
    "play_next_stage",
    "process_gas_page",
    "process_reward_page",
    "process_spotlight_page",
    "process_ticket_page",
    "reset_to_page",
    "restart_game",
    "restart_if_black_screen_timeout",
    "select_gauntlet_opponent",
    "select_showroom_stage",
    "select_special_hunt_stage",
    "select_special_stage",
    "select_spotlight_stage",
    "validate_world_series",
    "watch_ad_and_return",
]
