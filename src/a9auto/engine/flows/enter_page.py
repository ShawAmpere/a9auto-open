"""1-to-1 Windows PC mode entry, home-tab navigation, carousel, pack, and periodic flows.

Pure Windows PC implementation reconstructed from A9Auto 8.3.21 ``core_actions_enter_page_*``
pseudocode (zero console/serial, zero auth/DRM).
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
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
from a9auto.engine.actions import ActionContext, DAILY_ENTRY_CODES
from a9auto.engine.flows.common_flows import (
    HOME_TABS,
    _as_int,
    _call_ocr_bool,
    _call_ocr_value,
    _config_section,
    _get_extra_config,
    _get_page_name,
    _get_page_text,
    _get_state,
    _in_home,
    _is_stopped,
    _mark_task_done,
    _normalize_mode_zh,
    _read_ocr_text,
    carhunt_page_action,
    nextbutton_page_action,
    reset_to_page,
    select_gauntlet_opponent,
    select_showroom_stage,
    select_special_hunt_stage,
    select_spotlight_stage,
)

logger = logging.getLogger(__name__)

_SERIES_OFFSET: dict[str, int] = {
    MODE_MP1: 0,
    MODE_MP2: 1,
    MODE_MP3: 2,
}

_SERIES_VERIFY_RULES: dict[str, str] = {
    MODE_MP1: "is_mp1",
    MODE_MP2: "is_mp2",
    MODE_MP3: "is_mp3",
}

_DAILY_MODE_SPECS: dict[int, tuple[str, str, str, str]] = {
    # code -> (page_name, config_key, verify_rule, default_event_type)
    0: ("carhunt", MODE_CAR_HUNT, "is_car_hunt", "daily"),
    1: ("legendary_hunt", MODE_LEGENDARY_HUNT, "is_legendary_hunt", "daily"),
    2: ("custom_event", MODE_CUSTOM_EVENT, "is_custom_event", "daily"),
    3: ("special_hunt", MODE_SPECIAL_HUNT, "is_special_hunt", "special"),
    4: ("showroom", MODE_SHOWROOM, "is_showroom", "special"),
    5: ("spotlight_event", MODE_SPOTLIGHT, "is_special_hunt", "special"),
    6: ("drive_syndicate", MODE_BOUNTY_RACING, "is_special_hunt", "special"),
}


def _do_reset_to_page(
    target_page: str,
    ctx: ActionContext,
    *,
    direction: str = "right",
) -> bool:
    """Call registered ``ctx.on_reset_to_page`` hook if present, else real ``reset_to_page``."""
    if callable(ctx.on_reset_to_page):
        try:
            res = ctx.on_reset_to_page(target_page)
            return True if res is None else bool(res)
        except TypeError:
            pass
    return reset_to_page(target_page, ctx, direction=direction)


def _do_back_to_home(ctx: ActionContext) -> bool:
    """Call registered ``ctx.on_back_to_home`` hook if present, else real ``back_to_home``."""
    if callable(ctx.on_back_to_home):
        res = ctx.on_back_to_home()
        return True if res is None else bool(res)
    return back_to_home(ctx)


def _verify_page_name(ctx: ActionContext, page_name: str) -> bool:
    """Verify whether the current screen matches ``page_name`` via PageFSM or OCR."""
    snap = ctx.snapshot()
    if ctx.page_fsm is not None:
        registry = getattr(ctx.page_fsm, "registry", None)
        verify_fn = getattr(ctx.page_fsm, "verify_page", None)
        if registry is not None and callable(verify_fn):
            spec = registry.get(page_name)
            if spec is not None and spec.hot_page:
                if bool(verify_fn(spec, snapshot=snap)):
                    return True
        if _get_page_name(ctx, snap) == page_name:
            return True
    return False


# ---------------------------------------------------------------------------
# Home navigation (0x1296e40)
# ---------------------------------------------------------------------------


def back_to_home(ctx: ActionContext) -> bool:
    """Return to Windows PC home navigation bar by pressing ``B`` up to 5 times (0x1296e40).

    Dismisses the PC ``退出游戏`` confirmation popup with ``B`` so the game never quits.
    """
    for _ in range(5):
        if _is_stopped(ctx):
            return False
        ctx.press_group(["B"], 1.0)
        snap = ctx.snapshot()
        if _in_home(ctx, snap):
            return True
        if _call_ocr_bool(ctx, "is_quit_game", snap, default=False):
            ctx.press_group(["B"], 1.0)
    return _in_home(ctx)


# ---------------------------------------------------------------------------
# Multiplayer series entry: MP1 / MP2 / MP3 (0x1297b20, 0x1296720)
# ---------------------------------------------------------------------------


def series_key_groups(mode: str, *, retry: bool = False) -> list[tuple[list[str], float]]:
    """Return exact PC directional key groups for MP1 / MP2 / MP3 entry (0x1297b20)."""
    norm = _normalize_mode_zh(mode, MODE_MP1)
    offset = _SERIES_OFFSET[norm]
    groups: list[tuple[list[str], float]] = [
        (["DPAD_LEFT"] * (5 if retry else 7), 0.3),
    ]
    if offset:
        groups.append((["DPAD_RIGHT"] * offset, 0.5))
    groups.append((["A"], 1.0 if retry else 2.0))
    return groups


def verify_series(mode: str, *, ocr: Any, snapshot: Any = None) -> bool:
    """Verify active multiplayer series page via OCR predicate (0x1296720)."""
    norm = _normalize_mode_zh(mode, MODE_MP1)
    rule = _SERIES_VERIFY_RULES[norm]
    if ocr is None:
        return False
    eval_fn = getattr(ocr, "evaluate_rule", None) or getattr(ocr, "check_rule", None)
    if callable(eval_fn):
        try:
            return bool(eval_fn(rule, snapshot))
        except KeyError:
            pass
    method = getattr(ocr, rule, None)
    if callable(method):
        try:
            return bool(method(snapshot))
        except TypeError:
            return bool(method())
    return False


def _enter_series(mode: str, ctx: ActionContext) -> bool:
    """Enter MP1, MP2, or MP3 on Windows PC with ``continue_page`` handling & retry (0x1297b20)."""
    norm = _normalize_mode_zh(mode, MODE_MP1)
    try:
        _do_reset_to_page("multi_player", ctx)
        groups = series_key_groups(norm, retry=False)
        for keys, interval in groups[:-1]:
            ctx.press_group(keys, interval)
        ctx.sleep(2.0)
        ctx.press_group(*groups[-1])

        if _get_page_name(ctx) == "continue_page":
            ctx.press_group(["A"] * 3, 3.0)
        if verify_series(norm, ocr=ctx.ocr, snapshot=ctx.snapshot()):
            return True

        # Clean retry from home bar
        _do_back_to_home(ctx)
        _do_reset_to_page("multi_player", ctx)
        for keys, interval in series_key_groups(norm, retry=True):
            ctx.press_group(keys, interval)
        if _get_page_name(ctx) == "continue_page":
            ctx.press_group(["A"] * 3, 3.0)
        ok = verify_series(norm, ocr=ctx.ocr, snapshot=ctx.snapshot())
        if not ok:
            logger.warning("Failed to access %s", norm)
        return ok
    except Exception as exc:
        logger.error("Exception in enter series (%s): %s", norm, exc, exc_info=True)
        return False


def enter_series(mode: str, ctx: ActionContext) -> bool:
    return _enter_series(mode, ctx)


def enter_mp1(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Enter Multiplayer 1 (World Series)."""
    _ = page, attempts
    logger.info("进入多人赛事 (多人一)")
    return _enter_series(MODE_MP1, ctx)


def enter_mp2(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Enter Multiplayer 2 (Season Series)."""
    _ = page, attempts
    logger.info("进入多人2")
    return _enter_series(MODE_MP2, ctx)


def enter_mp3(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Enter Multiplayer 3 (Co-op Series) and reset MP3 free-gas tracking."""
    _ = page, attempts
    logger.info("进入多人3")
    _get_state(ctx)["mp3_free_gas"] = []
    if callable(ctx.on_reset_mp3_free_gas):
        ctx.on_reset_mp3_free_gas()
    return _enter_series(MODE_MP3, ctx)


# ---------------------------------------------------------------------------
# Career entry: chapters 1, 2, 4, 6 (0x127f550, 0x1273b30, 0x1289160)
# ---------------------------------------------------------------------------


def enter_career_1(ctx: ActionContext, *, attempts: int = 0) -> bool:
    """Enter Career Chapter 1 using exact PC directional key groups (0x127f550)."""
    _ = attempts
    logger.info("进入生涯第一章")
    ctx.press_group(["B"] * 5, 2.0)
    ctx.press_group(["DPAD_DOWN"] * 4, 0.1)
    ctx.press_group(["DPAD_RIGHT"] * 7, 0.1)
    for _ in range(2):
        if _get_page_name(ctx) == "career":
            ctx.press_group(["A"], 2.0)
            return True
    logger.warning("Failed to enter career, current page = %s", _get_page_name(ctx))
    return False


def reset_to_career(ctx: ActionContext) -> bool:
    """Reset back to Career landing page (0x1289160)."""
    logger.info("重置到生涯")
    if _get_page_name(ctx) == "career":
        return enter_career_1(ctx)
    ctx.press_group(["B"], 3.0)
    return _get_page_name(ctx) == "career"


def _get_career_position(ctx: ActionContext) -> int:
    sec = _config_section(ctx.config, "career", MODE_CAREER)
    raw = sec.get("chapter_position", sec.get("位置", 6))
    pos = _as_int(raw, 6)
    if pos in (1, 2, 4, 6):
        return pos
    return 6


def enter_career(
    ctx: ActionContext,
    *,
    chapter_position: int | None = None,
    page: Any = None,
    attempts: int = 0,
) -> bool:
    """Enter Career mode supporting configured chapter positions 1, 2, 4, 6 (0x1273b30)."""
    _ = page, attempts
    pos = int(chapter_position) if chapter_position is not None else _get_career_position(ctx)
    logger.info("进入生涯 (章节位置=%d)", pos)

    if pos == 1:
        return enter_career_1(ctx)

    _do_reset_to_page("daily_events", ctx)
    ctx.press_group(["R"] * 2, 0.3)
    ctx.press_button("A")

    if pos == 2:
        ctx.press_button("A")
        if _verify_page_name(ctx, "career_start_2"):
            return True
        ctx.press_button("B")
        for _ in range(12):
            if _is_stopped(ctx):
                return False
            ctx.press_group(["ZR"], 1.0)
            text = _get_page_text(ctx)
            if "DRIVE" in text.upper() or "胜利之路" in text:
                ctx.press_button("DPAD_UP")
                ctx.press_button("A")
                if _verify_page_name(ctx, "career_start_2"):
                    return True
                return True
        logger.warning("Failed to access career_start_2")
        return False

    if pos == 4:
        ctx.press_button("A")
        if _verify_page_name(ctx, "career_start_4"):
            return True
        ctx.press_button("B")
        for _ in range(12):
            if _is_stopped(ctx):
                return False
            ctx.press_group(["ZR"], 1.0)
            text = _get_page_text(ctx)
            if "CHAPTER 4" in text.upper() or "第四章" in text or "4" in text:
                ctx.press_group(["DPAD_RIGHT"], 1.0)
                ctx.press_button("A")
                return True
        logger.warning("Failed to access career_start_4")
        return False

    # Default: chapter 6 (career_start_6 / REBORN / 重生)
    ctx.press_button("A")
    if _verify_page_name(ctx, "career_start_6"):
        return True
    ctx.press_button("B")
    for _ in range(12):
        if _is_stopped(ctx):
            return False
        ctx.press_group(["ZR"], 1.0)
        text = _get_page_text(ctx)
        if "REBORN" in text.upper() or "重生" in text:
            ctx.press_group(["DPAD_RIGHT"], 1.0)
            ctx.press_button("A")
            if _verify_page_name(ctx, "career_start_6"):
                return True
            return True
    logger.warning("Failed to access career_start_6")
    return False


# ---------------------------------------------------------------------------
# Special event carousel & claim skip (0x1285f20, 0x1278050, 0x1276230)
# ---------------------------------------------------------------------------


def select_special_event(
    feature: str,
    ctx: ActionContext,
    *,
    reset: str = "up",
) -> bool:
    """Locate a Special Event tile matching regex/substring ``feature`` (0x1285f20)."""
    _do_reset_to_page("daily_events", ctx)
    ctx.press_group(["L", "DPAD_LEFT", "DPAD_LEFT"], 1.0)

    if str(reset).lower() == "down":
        ctx.press_group(["DPAD_DOWN"] * 10, 0.2)
        step_btn, step_gap = "DPAD_UP", 1.0
    else:
        ctx.press_group(["DPAD_UP"] * 10, 0.2)
        step_btn, step_gap = "DPAD_DOWN", 0.5

    pattern = str(feature or "").strip()
    for _ in range(20):
        if _is_stopped(ctx):
            return False
        event_text = str(_call_ocr_value(ctx, "get_special_event", default="") or "")
        if pattern:
            try:
                matched = bool(re.findall(pattern, event_text, flags=re.IGNORECASE))
            except re.error:
                matched = pattern.lower() in event_text.lower()
            if matched:
                return True
        ctx.press_group([step_btn], step_gap)

    logger.warning("Failed to select special event: feature=%r", feature)
    return False


def skip_claim(ctx: ActionContext) -> bool:
    """Dismiss any ``可领取`` popup before scanning daily events (0x1278050)."""
    has_claim = False
    for _ in range(5):
        if _is_stopped(ctx):
            break
        snap = ctx.snapshot()
        text = _get_page_text(ctx, snap)
        if "可领取" in text or "READY TO CLAIM" in text.upper():
            ctx.press_group(["B"], 2.0)
            has_claim = True
            continue
        if _get_page_name(ctx, snap) == "daily_events":
            ctx.press_group(["A"], 2.0)
        break

    if has_claim:
        logger.info("跳过领取")
        ctx.press_group(["DPAD_LEFT"] * 20, 0.1)
    else:
        logger.debug("未检测到可领取提示,无需跳过")
    return has_claim


def _auto_claim(ctx: ActionContext) -> int:
    """Scan daily-event tabs rightwards and claim available rewards (0x1276230)."""
    last_event = ""
    claimed = 0
    for _ in range(20):
        if _is_stopped(ctx):
            break
        event = str(_call_ocr_value(ctx, "get_daily_event", default="") or "").strip()
        if event and event == last_event:
            break
        last_event = event
        ctx.press_button("A")
        if _call_ocr_bool(ctx, "has_event_claim", default=False):
            ctx.press_group(["A", "B"], 2.0)
            ctx.sleep(1.0)
            ctx.press_group(["B"], 2.0)
            claimed += 1
        else:
            ctx.press_button("B")
        ctx.press_group(["DPAD_RIGHT"], 0.5)
    return claimed


def auto_claim_task(ctx: ActionContext) -> int:
    """Enter daily events from home and auto-claim task rewards (0x1277370)."""
    logger.info("开始自动领取")
    _do_reset_to_page("daily_events", ctx)
    ctx.press_button("A")
    claimed = _auto_claim(ctx)
    _do_reset_to_page("daily_events", ctx)
    return claimed


def auto_claim_daily(ctx: ActionContext) -> int:
    """Claim daily-event rewards including initial ``可领取`` banner (0x1277880)."""
    logger.info("开始自动领取每日活动奖励")
    _do_reset_to_page("daily_events", ctx)
    ctx.press_button("A")
    text = _get_page_text(ctx)
    if "可领取" in text:
        ctx.press_group(["A"], 3.0)
        ctx.press_group(["DPAD_LEFT"], 1.0)
    claimed = _auto_claim(ctx)
    _do_reset_to_page("daily_events", ctx)
    return claimed


def enter_daily_claim(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Periodic task entry point for daily reward auto-claim."""
    _ = page, attempts
    auto_claim_daily(ctx)
    return True


# ---------------------------------------------------------------------------
# Daily & Special Event Carousel (0x1278d00) + 7 mode wrappers
# ---------------------------------------------------------------------------


def _resolve_daily_mode_code(mode: int | str) -> int:
    if isinstance(mode, int):
        if mode not in _DAILY_MODE_SPECS:
            raise ValueError(f"Unsupported daily/special event code: {mode!r}")
        return mode
    norm = _normalize_mode_zh(mode, str(mode))
    code = DAILY_ENTRY_CODES.get(norm)
    if code is None:
        raise ValueError(f"Unsupported daily/special event mode: {mode!r}")
    return code


def _matches_daily_tile(ctx: ActionContext, code: int, verify_rule: str, feature: str) -> bool:
    snap = ctx.snapshot()
    if _call_ocr_bool(ctx, verify_rule, snap, default=False, feature=feature or None, config=ctx.config):
        return True
    if feature:
        tile_text = str(_call_ocr_value(ctx, "get_daily_event", snap, default="") or "")
        if tile_text:
            try:
                if re.findall(feature, tile_text, flags=re.IGNORECASE):
                    return True
            except re.error:
                if feature.lower() in tile_text.lower():
                    return True
    return False


def _enter_daily_events(
    page: Any,
    mode: int | str,
    attempts: int = 0,
    *,
    ctx: ActionContext,
) -> bool:
    """Full Windows PC Daily & Special Event carousel navigation (0x1278d00).

    Mode codes:
      0 = 寻车 (carhunt)
      1 = 传奇寻车 (legendary_hunt)
      2 = 自定义 (custom_event)
      3 = 特殊寻车 (special_hunt)
      4 = SHOWROOM (showroom)
      5 = 聚光灯 (spotlight_event)
      6 = 赏金竞速 (drive_syndicate)
    """
    _ = page, attempts
    code = _resolve_daily_mode_code(mode)
    page_name, config_key, verify_rule, event_type = _DAILY_MODE_SPECS[code]
    state = _get_state(ctx)
    state["free_gas_used"] = False

    # Custom event allows choosing daily vs special in config
    if code == 2:
        custom_sec = _config_section(ctx.config, "custom", MODE_CUSTOM_EVENT)
        raw_ev_type = str(custom_sec.get("event_type", custom_sec.get("活动", "daily"))).strip().lower()
        event_type = "special" if raw_ev_type in ("special", "特殊") else "daily"

    logger.info("进入活动 carousel: mode=%s (code=%d, type=%s)", config_key, code, event_type)

    # ---------------- Special Events branch (codes 3, 4, 5, 6, or custom-special) ----------------
    if event_type == "special":
        # Code 6: Bounty Racing / Drive Syndicate
        if code == 6:
            if not select_special_event("AEON|SYN|下一奖励|1000000", ctx, reset="up"):
                return False
            ctx.press_button("A")
            snap = ctx.snapshot()
            text = _get_page_text(ctx, snap)
            if _get_page_name(ctx, snap) == "drive_syndicate" or "下一奖励" in text or "1000000" in text:
                ctx.press_group(["DPAD_RIGHT"] * 3, 0.2)
                ctx.press_button("A")
                return True
            logger.warning("Failed to access %s", config_key)
            return False

        # Code 5: Spotlight Event (includes stage selection)
        if code == 5:
            sl_sec = _config_section(ctx.config, "spotlight", MODE_SPOTLIGHT)
            feature = str(sl_sec.get("page_feature", sl_sec.get("feature", "")) or "聚光灯")
            if not select_special_event(feature, ctx, reset="down"):
                return False
            ctx.press_button("A")
            ctx.press_group(["DPAD_RIGHT"], 1.0)
            ctx.press_button("A")
            select_spotlight_stage(ctx)
            return True

        # Code 4: Showroom (includes expired check, car mapping, stage selection & lock)
        if code == 4:
            if not select_special_event("条件|CONDITION", ctx, reset="down"):
                return False
            event_text = str(_call_ocr_value(ctx, "get_special_event", default="") or "")
            if "TIME EXPIRED" in event_text.upper() or "时间结束" in event_text:
                logger.info("SHOWROOM活动已过期,请更新活动")
                _mark_task_done(ctx)
                _do_reset_to_page("daily_events", ctx, direction="left")
                return False

            cleaned_text = event_text.replace(".", "")
            matched_key: str | None = None
            for feat_key, car_label in SHOWROOM_FEATURE_CAR_MAPPING.items():
                if feat_key.lower() in cleaned_text.lower():
                    matched_key = feat_key
                    state["showroom_feature"] = feat_key
                    logger.info("识别到SHOWROOM %s", car_label)
                    break

            if event_text and matched_key is None:
                logger.info("SHOWROOM 此车暂不支持: %s", event_text[:80])
                _mark_task_done(ctx)
                _do_reset_to_page("daily_events", ctx, direction="left")
                return False

            ctx.press_group(["A"], 3.0)
            select_showroom_stage(ctx)
            return True

        # Code 3: Special Hunt (includes stage selection)
        if code == 3:
            sh_sec = _config_section(ctx.config, "special_hunt", MODE_SPECIAL_HUNT)
            feature = str(sh_sec.get("page_feature", sh_sec.get("feature", "")) or "").strip()
            if feature:
                if not select_special_event(feature, ctx, reset="up"):
                    return False
            else:
                pos = max(1, _as_int(sh_sec.get("position", sh_sec.get("位置", 1)), 1))
                _do_reset_to_page("multi_player", ctx)
                ctx.press_group(["L", "DPAD_LEFT"], 1.0)
                ctx.press_group(["DPAD_UP"] * 10, 0.2)
                if pos > 1:
                    ctx.press_group(["DPAD_DOWN"] * (pos - 1), 0.5)

            ctx.press_button("A")
            select_special_hunt_stage(ctx)
            if _get_page_name(ctx) == "special_hunt_start":
                ctx.press_group(["A"], 3.0)
            return True

        # Code 2: Custom Event (special tab)
        custom_sec = _config_section(ctx.config, "custom", MODE_CUSTOM_EVENT)
        feature = str(custom_sec.get("page_feature", custom_sec.get("feature", "")) or "").strip()
        if feature:
            if not select_special_event(feature, ctx, reset="up"):
                return False
        else:
            pos = max(1, _as_int(custom_sec.get("position", custom_sec.get("位置", 1)), 1))
            _do_reset_to_page("multi_player", ctx)
            ctx.press_group(["L", "DPAD_LEFT"], 1.0)
            ctx.press_group(["DPAD_UP"] * 10, 0.2)
            if pos > 1:
                ctx.press_group(["DPAD_DOWN"] * (pos - 1), 0.5)
        ctx.press_group(["A"], 3.0)
        return True

    # ---------------- Daily Events branch (codes 0, 1, or custom-daily) ----------------
    if code == 0:
        sec = _config_section(ctx.config, "carhunt", MODE_CAR_HUNT)
    elif code == 1:
        sec = _config_section(ctx.config, "carhunt", MODE_LEGENDARY_HUNT, MODE_CAR_HUNT)
    else:
        sec = _config_section(ctx.config, "custom", MODE_CUSTOM_EVENT)
    feature = str(sec.get("page_feature", sec.get("feature", "")) or "").strip()

    _do_reset_to_page("daily_events", ctx)
    ctx.press_group(["A"], 3.0)
    skip_claim(ctx)

    # Try cached carousel position first
    event_positions: dict[int, int] = state.setdefault("event_positions", {})
    cached_pos = event_positions.get(code)
    if cached_pos is not None and cached_pos >= 0:
        if cached_pos > 0:
            ctx.press_group(["DPAD_RIGHT"] * cached_pos, 0.5)
        ctx.sleep(0.5)
        if _matches_daily_tile(ctx, code, verify_rule, feature):
            ctx.press_button("A")
            return True

    # Reset carousel to leftmost slot and scan right up to 20 tiles
    ctx.press_group(["DPAD_LEFT"] * 20, 0.1)
    for idx in range(20):
        if _is_stopped(ctx):
            return False
        if _matches_daily_tile(ctx, code, verify_rule, feature):
            event_positions[code] = idx
            ctx.press_button("A")
            return True
        ctx.press_group(["DPAD_RIGHT"], 0.8)

    logger.warning("Failed to access daily event %s (%s)", config_key, page_name)
    return False


def enter_carhunt(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Enter Car Hunt (寻车) from Daily Events carousel."""
    logger.info("进入寻车")
    return _enter_daily_events(page, DAILY_ENTRY_CODES[MODE_CAR_HUNT], attempts, ctx=ctx)


def enter_legend_carhunt(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Enter Legendary Hunt (传奇寻车) from Daily Events carousel."""
    logger.info("进入传奇寻车")
    return _enter_daily_events(page, DAILY_ENTRY_CODES[MODE_LEGENDARY_HUNT], attempts, ctx=ctx)


def enter_custom_event(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Enter Custom Event (自定义) from Daily or Special Events carousel."""
    logger.info("进入自定义任务")
    return _enter_daily_events(page, DAILY_ENTRY_CODES[MODE_CUSTOM_EVENT], attempts, ctx=ctx)


def enter_special_hunt(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Enter Special Hunt (特殊寻车) and select configured stage."""
    logger.info("进入特殊寻车")
    return _enter_daily_events(page, DAILY_ENTRY_CODES[MODE_SPECIAL_HUNT], attempts, ctx=ctx)


def enter_showroom(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Enter Showroom (SHOWROOM) and select stage respecting ``showroom_stage_lock``."""
    logger.info("进入SHOWROOM")
    return _enter_daily_events(page, DAILY_ENTRY_CODES[MODE_SHOWROOM], attempts, ctx=ctx)


def enter_spotlight_event(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Enter Spotlight Event (聚光灯) and select stage."""
    logger.info("进入聚光灯")
    return _enter_daily_events(page, DAILY_ENTRY_CODES[MODE_SPOTLIGHT], attempts, ctx=ctx)


def enter_bounty_racing(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Enter Bounty Racing / Drive Syndicate (赏金竞速)."""
    logger.info("进入赏金竞速/车联")
    return _enter_daily_events(page, DAILY_ENTRY_CODES[MODE_BOUNTY_RACING], attempts, ctx=ctx)


enter_drive_syndicate = enter_bounty_racing


# ---------------------------------------------------------------------------
# Pack & periodic tasks (0x1280f20, 0x1281d30, 0x1287730, 0x1284940, 0x128d200, 0x1290e70)
# ---------------------------------------------------------------------------


def enter_free_pack(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Claim Free Classic Pack from Shop (0x1280f20)."""
    _ = page, attempts
    logger.info("开始领取经典包")
    _do_reset_to_page("daily_events", ctx)
    ctx.press_group(["R"] * 2, 0.5)
    ctx.press_group(["DPAD_UP"], 0.5)
    ctx.press_button("A")

    pack_name = str(_call_ocr_value(ctx, "get_pack_name", default="") or "")
    if "CLASSIC PACK" not in pack_name.upper() and "经典包" not in pack_name:
        logger.warning("Failed to access free pack (pack_name=%r)", pack_name)
        _do_reset_to_page("daily_events", ctx)
        return False

    ctx.press_group(["A"], 3.0)
    ctx.press_group(["B"] * 2, 2.0)
    _do_reset_to_page("daily_events", ctx)
    return True


free_pack = enter_free_pack


def enter_bonus_pack(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Claim Bonus Pack from Card Packs (0x1281d30)."""
    _ = page, attempts
    logger.info("开始领取额外包")
    _do_reset_to_page("daily_events", ctx)
    ctx.press_group(["X"], 2.0)
    ctx.press_group(["DPAD_RIGHT"], 0.5)
    ctx.press_button("A")

    if not _call_ocr_bool(ctx, "is_card_pack", default=False):
        logger.warning("Failed to access bonus pack card-pack menu")
        _do_reset_to_page("daily_events", ctx)
        return False

    ctx.press_group(["DPAD_LEFT"] * 5, 0.3)
    ctx.press_group(["DPAD_RIGHT"], 0.3)
    ctx.press_group(["A"], 1.0)
    pack_name = str(_call_ocr_value(ctx, "get_pack_name", default="") or "")
    if "BONUS PACK" not in pack_name.upper() and "奖励包" not in pack_name:
        logger.warning("Failed to access bonus pack (pack_name=%r)", pack_name)
        _do_reset_to_page("daily_events", ctx)
        return False

    ctx.press_group(["DPAD_RIGHT", "DPAD_DOWN", "DPAD_DOWN"], 0.3)
    ctx.press_group(["A"] * 5, 1.0)
    ctx.press_group(["B"], 2.0)
    _do_reset_to_page("daily_events", ctx)
    return True


bonus_pack = enter_bonus_pack


def enter_gp_pack(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Claim Grand Prix Pack from Special Events (0x1287730)."""
    _ = page, attempts
    logger.info("开始领取大奖赛包")
    claimed = False
    if select_special_event("决赛|FINALS ROUND", ctx, reset="up"):
        ctx.press_group(["A"], 3.0)
        if _get_page_name(ctx) == "grand_prix":
            btn_text = _read_ocr_text(ctx, crop=(700, 900, 930, 1000), single_line=True)
            if "领取" in btn_text or "CLAIM" in btn_text.upper():
                ctx.press_group(["DPAD_RIGHT", "DPAD_RIGHT", "DPAD_DOWN", "DPAD_DOWN"], 0.2)
                ctx.press_group(["DPAD_LEFT"] * 2, 0.2)
                ctx.press_group(["A"], 3.0)
                congrats_text = _read_ocr_text(ctx, crop=(840, 30, 1048, 120), single_line=True)
                if "恭喜" in congrats_text or "CONGRAT" in congrats_text.upper():
                    ctx.press_group(["DPAD_RIGHT"] * 4, 0.1)
                    ctx.press_group(["DPAD_DOWN"], 0.1)
                    ctx.press_group(["A"], 3.0)
                    logger.info("大奖赛包领取成功")
                    claimed = True
                else:
                    logger.info("大奖赛包领取失败，未识别到恭喜按钮")
            else:
                logger.info("大奖赛包领取失败，未识别到领取按钮, 可能未到领取时间")
        else:
            logger.info("大奖赛包领取失败，未识别到大奖赛包页面")

    _do_reset_to_page("daily_events", ctx, direction="left")
    return claimed


prix_pack = enter_gp_pack


def enter_sponsor_pack(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Claim Sponsorships Pack (0x1284940)."""
    _ = page, attempts
    logger.info("开始领取赞助商包")
    _do_reset_to_page("daily_events", ctx)
    ctx.press_group(["RCLICK"], 1.0)
    ctx.press_group(["DPAD_UP"] * 2, 0.2)
    ctx.press_group(["DPAD_LEFT"] * 10, 0.1)
    ctx.press_group(["DPAD_RIGHT"] * 2, 0.5)
    ctx.press_group(["A"], 4.0)
    ctx.press_group(["L"] * 2, 0.5)
    ctx.press_group(["A"], 1.0)

    pack_name = str(_call_ocr_value(ctx, "get_pack_name", default="") or "")
    if "SPONSORSHIPS PACK" not in pack_name.upper() and "赞助商包" not in pack_name:
        logger.warning("Failed to access sponsor pack (pack_name=%r)", pack_name)
        _do_reset_to_page("daily_events", ctx)
        return False

    ctx.press_group(["A"], 3.0)
    ctx.press_group(["DPAD_DOWN"] * 3, 0.5)
    _do_reset_to_page("daily_events", ctx)
    return True


sponsor_pack = enter_sponsor_pack


def enter_vip_pack(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Claim VIP Pack (0x128d200)."""
    _ = page, attempts
    logger.info("开始领取vip包")
    _do_reset_to_page("daily_events", ctx)
    ctx.press_group(["RCLICK"], 1.0)
    ctx.press_group(["DPAD_UP"] * 3, 0.1)
    ctx.press_group(["DPAD_LEFT"] * 10, 0.1)
    ctx.press_group(["DPAD_RIGHT"], 0.1)
    ctx.press_group(["A"], 3.0)

    claimed = False
    for _ in range(8):
        if _is_stopped(ctx):
            break
        ctx.press_group(["L"], 0.5)
        text = _get_page_text(ctx)
        if "特权" in text or "VIP" in text.upper():
            ctx.press_group(["A"] * 5, 1.0)
            ctx.press_group(["B"], 2.0)
            claimed = True
            break

    if not claimed:
        logger.warning("Failed to access VIP pack")
    _do_reset_to_page("daily_events", ctx)
    return claimed


vip_pack = enter_vip_pack


def enter_gauntlet(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    """Enter Gauntlet event, pick weakest opponent, and initiate challenge (0x1290e70)."""
    _ = page, attempts
    logger.info("开始执行擂台任务")
    try:
        if not select_special_event("GAUNTLET|擂台", ctx, reset="down"):
            return False
        ctx.press_button("A")

        for _ in range(10):
            if _is_stopped(ctx):
                break
            snap = ctx.snapshot()
            page_name = _get_page_name(ctx, snap)
            text = _get_page_text(ctx, snap)

            if "补充票券" in text:
                logger.info("识别到需要 补充票券 任务完成")
                _mark_task_done(ctx)
                break
            if page_name == "gauntlet_home":
                ctx.press_button("A")
                continue
            if page_name == "gauntlet_select_opponent":
                select_gauntlet_opponent(ctx)
                if "补充票券" in _get_page_text(ctx):
                    logger.info("识别到需要 补充票券 任务完成")
                    _mark_task_done(ctx)
                    break
                continue
            if page_name == "select_car":
                logger.info("擂台自动选择车辆并移动光标到开始按钮")
                ctx.press_group(["A"], 1.0)
                ctx.press_group(["DPAD_DOWN", "DPAD_RIGHT", "DPAD_RIGHT"], 0.5)
                ctx.press_group(["A"], 0.5)
                return True
            if page_name == "gauntlet_race_result":
                logger.info("擂台比赛结果")
                ctx.press_group(["A"], 0.5)
                return True
            if "对手信息" in text:
                ctx.press_group(["DPAD_DOWN", "DPAD_DOWN", "DPAD_RIGHT"], 0.5)
                ctx.press_button("A")
                continue
            break
    except Exception as exc:
        logger.error("Exception in gauntlet: %s", exc, exc_info=True)
    finally:
        if _get_page_name(ctx) not in ("select_car", "loading_race", "racing", "gauntlet_race_result"):
            _do_reset_to_page("daily_events", ctx, direction="left")
    return True


gauntlet = enter_gauntlet


def enter_trick_gauntlet(ctx: ActionContext, *, now: datetime | None = None) -> bool:
    """Enter Gauntlet time-submission countdown flow (0x128e900)."""
    logger.info("开始执行卡擂台任务")
    try:
        if not select_special_event("GAUNTLET|擂台", ctx, reset="down"):
            return False
        ctx.press_button("A")
        text = _get_page_text(ctx)
        if "确认用时" not in text:
            logger.info("未识别到 确认用时 页面")
            return False

        logger.info("识别到 确认用时 页面")
        extra = _get_extra_config(ctx)
        submit_sec = max(1, _as_int(extra.get("擂台提交", extra.get("gauntlet_submit_sec", 10)), 10))
        cur = now or datetime.now()
        trigger_time = datetime(cur.year, cur.month, cur.day, 17, 59, 59)
        remaining = int((trigger_time - cur).total_seconds())

        while remaining > submit_sec and not _is_stopped(ctx):
            ctx.sleep(0.9)
            cur = datetime.now()
            remaining = int((trigger_time - cur).total_seconds())
            if remaining % 60 == 0 and remaining > 10:
                ctx.press_group(["DPAD_LEFT", "DPAD_RIGHT", "DPAD_RIGHT"], 0.1)
            if not _call_ocr_bool(ctx, "is_confirm_time", default=True):
                logger.info("页面已变化 未识别到 确认用时")
                return False
            logger.info("擂台成绩提交倒计时 %d 秒", remaining)

        if not _is_stopped(ctx):
            logger.info("提交成绩 跳出倒计时")
            ctx.press_group(["A"] * 3, 1.0)
            return True
    except Exception as exc:
        logger.error("Exception in trick_gauntlet: %s", exc, exc_info=True)
    finally:
        _do_reset_to_page("daily_events", ctx, direction="left")
    return False


trick_gauntlet = enter_trick_gauntlet


__all__ = [
    "DAILY_ENTRY_CODES",
    "HOME_TABS",
    "_auto_claim",
    "_enter_daily_events",
    "_enter_series",
    "auto_claim_daily",
    "auto_claim_task",
    "back_to_home",
    "bonus_pack",
    "carhunt_page_action",
    "enter_bonus_pack",
    "enter_bounty_racing",
    "enter_career",
    "enter_career_1",
    "enter_carhunt",
    "enter_custom_event",
    "enter_daily_claim",
    "enter_drive_syndicate",
    "enter_free_pack",
    "enter_gauntlet",
    "enter_gp_pack",
    "enter_legend_carhunt",
    "enter_mp1",
    "enter_mp2",
    "enter_mp3",
    "enter_series",
    "enter_showroom",
    "enter_special_hunt",
    "enter_sponsor_pack",
    "enter_spotlight_event",
    "enter_trick_gauntlet",
    "enter_vip_pack",
    "free_pack",
    "gauntlet",
    "nextbutton_page_action",
    "prix_pack",
    "reset_to_career",
    "reset_to_page",
    "select_special_event",
    "series_key_groups",
    "skip_claim",
    "sponsor_pack",
    "trick_gauntlet",
    "verify_series",
    "vip_pack",
]
