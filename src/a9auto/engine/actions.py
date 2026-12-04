"""PC-only game menu, mode entry, safety guard, car-selection, and 71-page action router.

Provides:
  - Core ``ActionContext`` dependency injection container and configuration helpers.
  - Backwards-compatible re-exports of all Windows PC flows from
    ``a9auto.engine.flows.{enter_page, common_flows, select_car}``.
  - Complete ``dispatch_page_action(match, mode, *, ctx)`` dispatch table mapping
    all 71 pages in ``data/rules/pages.yaml`` to their exact Windows PC actions.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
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
    MODE_RESTART,
    MODE_SHOWROOM,
    MODE_SPECIAL_HUNT,
    MODE_SPOTLIGHT,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Shared constants & config helpers (defined before flows.* imports to avoid cycles)
# ---------------------------------------------------------------------------

DAILY_ENTRY_CODES: dict[str, int] = {
    MODE_CAR_HUNT: 0,
    MODE_LEGENDARY_HUNT: 1,
    MODE_CUSTOM_EVENT: 2,
    MODE_SPECIAL_HUNT: 3,
    MODE_SHOWROOM: 4,
    MODE_SPOTLIGHT: 5,
    MODE_BOUNTY_RACING: 6,
}

MP3_REFILL_SLOTS: frozenset[tuple[int, int]] = frozenset({(1, 3), (2, 3)})

SETTLEMENT_PAGES: frozenset[str] = frozenset(
    (
        "continue_page",
        "race_results",
        "race_score",
        "race_reward",
        "milestone_reward",
        "club_reward",
        "vip_reward",
        "claim_reward",
        "season_reward",
        "next_button_page",
        "gauntlet_race_result",
        "promoted",
        "demoted",
        "star_up",
    )
)

HOME_DISPATCH_PAGES: frozenset[str] = frozenset(
    (
        "game_home",
        "daily_events",
        "special_events",
        "multi_player",
        "career",
        "legend_pass",
    )
)

ERROR_RECOVERY_PAGES: frozenset[str] = frozenset(
    (
        "connect_error",
        "disconnected",
        "no_connection",
        "server_error",
        "system_error",
        "error_code",
        "offline_mode",
        "concurrent_error",
    )
)

_TASK_FREE_PACK = "免费抽卡"
_TASK_GP_PACK = "大奖赛抽卡"
_TASK_SPONSOR_PACK = "赞助商包"
_TASK_VIP_PACK = "VIP包"
_TASK_BONUS_PACK = "奖励包"
_TASK_DAILY_CLAIM = "每日领取"

_AUTO_DONE_DISPATCH_MODES: frozenset[str] = frozenset(
    (
        _TASK_FREE_PACK,
        _TASK_GP_PACK,
        _TASK_SPONSOR_PACK,
        _TASK_VIP_PACK,
        _TASK_BONUS_PACK,
        _TASK_DAILY_CLAIM,
        MODE_RESTART,
    )
)

_MODE_ALIASES: dict[str, str] = {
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
    "free_pack": _TASK_FREE_PACK,
    _TASK_FREE_PACK: _TASK_FREE_PACK,
    "gp_pack": _TASK_GP_PACK,
    "prix_pack": _TASK_GP_PACK,
    _TASK_GP_PACK: _TASK_GP_PACK,
    "sponsor_pack": _TASK_SPONSOR_PACK,
    "sponsor": _TASK_SPONSOR_PACK,
    _TASK_SPONSOR_PACK: _TASK_SPONSOR_PACK,
    "vip_pack": _TASK_VIP_PACK,
    _TASK_VIP_PACK: _TASK_VIP_PACK,
    "bonus_pack": _TASK_BONUS_PACK,
    _TASK_BONUS_PACK: _TASK_BONUS_PACK,
    "daily_claim": _TASK_DAILY_CLAIM,
    "auto_claim": _TASK_DAILY_CLAIM,
    _TASK_DAILY_CLAIM: _TASK_DAILY_CLAIM,
    "gauntlet": MODE_GAUNTLET,
    "clash": MODE_GAUNTLET,
    MODE_GAUNTLET: MODE_GAUNTLET,
    "restart": MODE_RESTART,
    MODE_RESTART: MODE_RESTART,
}


def _normalize_mode_name(mode: Any, default: str = MODE_MP2) -> str:
    raw = str(mode or "").strip()
    if not raw:
        return default
    return _MODE_ALIASES.get(raw.lower(), _MODE_ALIASES.get(raw, raw))


def _finite_number(value: Any, default: float, *, positive: bool = False) -> float:
    try:
        num = float(value)
        if not math.isfinite(num) or num < 0 or (positive and num == 0):
            return default
        return num
    except (ValueError, TypeError, OverflowError):
        return default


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


def _extra_section(config: Any) -> Mapping[str, Any]:
    cfg = _as_mapping(config)
    return _as_mapping(cfg.get("高级配置", cfg.get("extra", {})))


def _window_section(config: Any) -> Mapping[str, Any]:
    cfg = _as_mapping(config)
    return _as_mapping(cfg.get("window", cfg.get("窗口", {})))


def get_black_screen_timeout(config: Any = None) -> float:
    """Return configured black-screen timeout in seconds (invalid/zero -> 30s)."""
    window = _window_section(config)
    extra = _extra_section(config)
    val = extra.get("黑屏超时")
    if val is None:
        val = extra.get("black_screen_timeout_s")
    if val is None:
        val = window.get("black_screen_timeout_s")
    return _finite_number(val, 30.0, positive=True)


def get_restart_wait_seconds(config: Any = None) -> float:
    """Return configured post-restart wait time in seconds (default 10s; 0 allowed)."""
    window = _window_section(config)
    extra = _extra_section(config)
    val = extra.get("重启等待时间")
    if val is None:
        val = extra.get("restart_wait_s")
    if val is None:
        val = window.get("restart_wait_s")
    return _finite_number(val, 10.0, positive=False)


def _invoke_press_group(
    backend: Any,
    buttons: Sequence[str],
    interval_s: float = 0.1,
    hold_s: float = 0.13,
) -> None:
    """Call InputBackend.press_group cleanly across both keyword & positional signatures."""
    if backend is None:
        return
    press_group = getattr(backend, "press_group", None)
    if callable(press_group):
        try:
            press_group(list(buttons), hold_s=hold_s, gap_s=interval_s)
            return
        except TypeError:
            try:
                press_group(list(buttons), interval_s)
                return
            except TypeError:
                press_group(list(buttons))
                return
    press = getattr(backend, "press", None)
    release = getattr(backend, "release", None)
    if callable(press):
        for btn in buttons:
            press(btn)
            if callable(release):
                release(btn)


def _invoke_ocr_rule(ocr: Any, rule_name: str, snapshot: Any = None) -> bool:
    if ocr is None:
        return False
    eval_fn = getattr(ocr, "evaluate_rule", None) or getattr(ocr, "check_rule", None)
    if callable(eval_fn):
        try:
            return bool(eval_fn(rule_name, snapshot))
        except KeyError:
            pass
    method = getattr(ocr, rule_name, None)
    if callable(method):
        try:
            return bool(method(snapshot))
        except TypeError:
            return bool(method())
    return False


@dataclass
class ActionContext:
    """Dependency injection container for PC menu & navigation action executors."""

    backend: Any = None
    ocr: Any = None
    page_fsm: Any = None
    frame_provider: Any = None
    task_scheduler: Any = None
    spend_guard: Any = None
    stats_store: Any = None
    config: dict[str, Any] = field(default_factory=dict)
    sleep_fn: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    dry_run: bool = False
    # Clean extension hooks
    on_reset_to_page: Callable[[str], Any] | None = None
    on_back_to_home: Callable[[], Any] | None = None
    on_reset_mp3_free_gas: Callable[[], Any] | None = None
    on_restart_game: Callable[..., Any] | None = None
    on_enter_daily_event: Callable[[Any, int, int], bool] | None = None
    on_left_top_reset: Callable[[], Any] | None = None
    on_enqueue_task: Callable[[str], Any] | None = None
    # Runtime integration fields (optional, backwards-compatible defaults)
    on_run_race: Callable[..., Any] | None = None
    track_repository: Any = None
    stop_event: Any = None
    state: dict[str, Any] = field(default_factory=dict)

    def snapshot(self) -> Any:
        if self.frame_provider is None:
            return None
        getter = getattr(self.frame_provider, "get_snapshot", None)
        if callable(getter):
            return getter()
        if callable(self.frame_provider):
            return self.frame_provider()
        return None

    def press_group(
        self,
        buttons: Sequence[str],
        interval_s: float = 0.1,
        *,
        hold_s: float = 0.13,
    ) -> None:
        if self.dry_run:
            logger.info("[DRY-RUN] press_group buttons=%s gap=%.2f", list(buttons), interval_s)
            return
        _invoke_press_group(self.backend, buttons, interval_s=interval_s, hold_s=hold_s)

    def press_button(self, button: str, *, hold_s: float = 0.13, gap_s: float = 0.1) -> None:
        self.press_group([button], interval_s=gap_s, hold_s=hold_s)

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.sleep_fn(seconds)

    def get_page_name(self) -> str:
        if self.page_fsm is None:
            return "empty"
        match = self.page_fsm.identify(snapshot=self.snapshot())
        return match.name

    def reset_to_page(self, target_page: str) -> None:
        if callable(self.on_reset_to_page):
            self.on_reset_to_page(target_page)
            return
        reset_to_page(target_page, self)

    def back_to_home(self) -> None:
        if callable(self.on_back_to_home):
            self.on_back_to_home()
            return
        back_to_home(self)

    def left_top_reset(self) -> None:
        if callable(self.on_left_top_reset):
            self.on_left_top_reset()
            return
        left_top_reset(self)

    def enqueue_task(self, mode_name: str | None) -> str | None:
        if callable(self.on_enqueue_task) and mode_name:
            self.on_enqueue_task(mode_name)
        elif self.task_scheduler is not None and mode_name:
            enqueue_fn = getattr(self.task_scheduler, "enqueue_task", None)
            if callable(enqueue_fn):
                enqueue_fn(mode_name, now=self.clock())
            else:
                self.task_scheduler.current_task = mode_name
        return mode_name


# ---------------------------------------------------------------------------
# Pure decision helpers preserved for backwards compatibility
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ResourceDecision:
    action: str
    reason: str


def ticket_decision(
    *,
    full: bool = False,
    free_ticket: bool = False,
    watch_ad: bool = False,
    no_ad: bool = False,
    left_ticket: int = 0,
    config: Mapping[str, Any] | None = None,
    spend_guard: Any = None,
) -> ResourceDecision:
    """Determine ticket-refill action while gating blue-coin refill behind SpendGuard."""
    cfg = _as_mapping(config)
    if full:
        return ResourceDecision("leave", "ticket_full")
    free_enabled = bool(
        cfg.get("免费补票", cfg.get("free_ticket_refill", cfg.get("free_ticket", False)))
    )
    if free_enabled and free_ticket:
        return ResourceDecision("free_ticket", "free_ticket_available")
    if free_enabled and watch_ad and not no_ad:
        return ResourceDecision("watch_ad", "ad_available")
    if free_enabled and left_ticket > 0:
        return ResourceDecision("extra_ticket", "extra_ticket_available")

    if cfg.get("蓝币寻车", cfg.get("use_blue_tokens", cfg.get("blue_coin_refill", False))):
        if spend_guard is not None:
            authorize = getattr(spend_guard, "authorize_spend", None)
            if callable(authorize) and authorize(reason="blue_coin_ticket_refill", cost=50):
                return ResourceDecision("blue_coin_refill", "spend_guard_authorized")
        return ResourceDecision("blocked_by_spend_guard", "premium_spend_blocked")

    return ResourceDecision("end_task", "no_ticket")


def gas_decision(
    *,
    has_gas: bool = False,
    watch_ad: bool = False,
    no_ad: bool = False,
    left_gas: int = 0,
    config: Mapping[str, Any] | None = None,
) -> ResourceDecision:
    cfg = _as_mapping(config)
    if has_gas:
        return ResourceDecision("race", "gas_available")
    if cfg.get("免费补油", cfg.get("free_refuel", cfg.get("free_gas", False))):
        if watch_ad and not no_ad:
            return ResourceDecision("watch_ad", "ad_available")
        if left_gas > 0:
            return ResourceDecision("extra_gas", "extra_refill_available")
    return ResourceDecision("end_task", "no_gas")


# ---------------------------------------------------------------------------
# Re-export all PC flow functions from a9auto.engine.flows.*
# (Imported after ActionContext & core constants so flows.* can import them safely.)
# ---------------------------------------------------------------------------

from a9auto.engine.flows.common_flows import (  # noqa: E402
    ASPHALT_PROCESS_NAMES,
    DEFAULT_XBOX_AUMID,
    EPIC_ASPHALT_FOLDER_NAME,
    EXTENDED_SETTLEMENT_PAGES,
    HOME_TABS,
    REWARD_EXIT_PAGES,
    STEAM_ASPHALT9_APP_ID,
    AdCountdownTracker,
    carhunt_page_action,
    check_black_screen_timeout,
    check_next_showroom_stage,
    enter_race,
    enter_showroom_race,
    get_custom_showroom_stage,
    handle_concurrent_error,
    handle_confirm_buy,
    handle_connect_error,
    handle_demoted,
    handle_disconnected,
    handle_empty_page,
    handle_game_home,
    handle_promoted,
    handle_settlement_or_next,
    handle_system_error,
    is_black_screen,
    leave_ad_page_or_restart,
    leave_ticket_page_if_needed,
    next_showroom_stage,
    nextbutton_page_action,
    pc_restart,
    play_next_stage,
    process_gas_page,
    process_reward_page,
    process_spotlight_page,
    process_ticket_page,
    reset_to_page,
    restart_game,
    restart_if_black_screen_timeout,
    select_gauntlet_opponent,
    select_showroom_stage,
    select_special_hunt_stage,
    select_special_stage,
    select_spotlight_stage,
    validate_world_series,
    watch_ad_and_return,
)
from a9auto.engine.flows.enter_page import (  # noqa: E402
    _auto_claim,
    _enter_daily_events,
    _enter_series,
    auto_claim_daily,
    auto_claim_task,
    back_to_home,
    bonus_pack,
    enter_bonus_pack,
    enter_career,
    enter_career_1,
    enter_daily_claim,
    enter_free_pack,
    enter_gauntlet,
    enter_gp_pack,
    enter_mp1,
    enter_mp2,
    enter_mp3,
    enter_series,
    enter_sponsor_pack,
    enter_trick_gauntlet,
    enter_vip_pack,
    free_pack,
    gauntlet,
    prix_pack,
    reset_to_career,
    select_special_event,
    series_key_groups,
    skip_claim,
    sponsor_pack,
    trick_gauntlet,
    verify_series,
    vip_pack,
)
from a9auto.engine.flows.select_car import (  # noqa: E402
    DIVISION_DEMOTE,
    DIVISION_RIGHT_COUNT,
    DIVISION_UPGRADE,
    FEATURE_SELECTION_MODES,
    POSITION_SELECTION_MODES,
    CarChoice,
    choose_car,
    get_demoted_division,
    get_division,
    get_mp3_free_gas_indexes,
    get_race_config,
    get_upgrade_division,
    is_available_car,
    left_top_reset,
    move_to_garage_position,
    move_to_position_v2,
    other_series_reset,
    position_key_groups,
    select_car,
    select_mp1_car,
    split_features,
    world_series_reset,
)


# ---------------------------------------------------------------------------
# Daily / Special-Event carousel wrappers (respect ctx.on_enter_daily_event hook)
# ---------------------------------------------------------------------------


def enter_daily_event(
    mode_name: str,
    *,
    page: Any = None,
    attempts: int = 0,
    ctx: ActionContext,
) -> bool:
    """Enter a Daily or Special Event via registered hook or PC carousel flow."""
    norm = _normalize_mode_name(mode_name, mode_name)
    code = DAILY_ENTRY_CODES.get(norm)
    if code is None:
        raise ValueError(f"Unsupported daily/special event mode: {mode_name!r}")
    if callable(ctx.on_enter_daily_event):
        return bool(ctx.on_enter_daily_event(page, code, attempts))
    return _enter_daily_events(page, code, attempts, ctx=ctx)


def enter_carhunt(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    return enter_daily_event(MODE_CAR_HUNT, page=page, attempts=attempts, ctx=ctx)


def enter_legend_carhunt(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    return enter_daily_event(MODE_LEGENDARY_HUNT, page=page, attempts=attempts, ctx=ctx)


def enter_custom_event(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    return enter_daily_event(MODE_CUSTOM_EVENT, page=page, attempts=attempts, ctx=ctx)


def enter_special_hunt(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    return enter_daily_event(MODE_SPECIAL_HUNT, page=page, attempts=attempts, ctx=ctx)


def enter_showroom(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    return enter_daily_event(MODE_SHOWROOM, page=page, attempts=attempts, ctx=ctx)


def enter_spotlight_event(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    return enter_daily_event(MODE_SPOTLIGHT, page=page, attempts=attempts, ctx=ctx)


def enter_bounty_racing(ctx: ActionContext, *, page: Any = None, attempts: int = 0) -> bool:
    return enter_daily_event(MODE_BOUNTY_RACING, page=page, attempts=attempts, ctx=ctx)


enter_drive_syndicate = enter_bounty_racing


# ---------------------------------------------------------------------------
# Mode dispatch & complete 71-page PC routing table
# ---------------------------------------------------------------------------


def _mark_scheduler_task_done(ctx: ActionContext, task_name: str) -> None:
    sched = ctx.task_scheduler
    if sched is None:
        return
    now = ctx.clock()
    mark_fn = getattr(sched, "mark_task_done", None)
    if callable(mark_fn):
        try:
            mark_fn(task_name, now=now)
            return
        except TypeError:
            pass
    set_done = getattr(sched, "set_done", None)
    if callable(set_done):
        try:
            set_done(now)
        except TypeError:
            set_done()


def dispatch_mode_entry(
    mode: str | None,
    *,
    ctx: ActionContext,
    page: str = "game_home",
) -> dict[str, Any]:
    """Dispatch the active task/mode from any home-bar tab or hub screen."""
    norm = _normalize_mode_name(mode, MODE_MP2)

    entry_table: dict[str, tuple[str, Callable[[], Any], str]] = {
        MODE_MP1: ("enter_mp1", lambda: enter_mp1(ctx), "进入多人一 (全球联赛)"),
        MODE_MP2: ("enter_mp2", lambda: enter_mp2(ctx), "进入多人二 (赛季系列赛)"),
        MODE_MP3: ("enter_mp3", lambda: enter_mp3(ctx), "进入多人三 (合作系列赛)"),
        MODE_CAREER: ("enter_career", lambda: enter_career(ctx), "进入生涯模式"),
        MODE_CAR_HUNT: ("enter_carhunt", lambda: enter_carhunt(ctx, page=page), "进入寻车活动"),
        MODE_LEGENDARY_HUNT: (
            "enter_legend_carhunt",
            lambda: enter_legend_carhunt(ctx, page=page),
            "进入传奇寻车活动",
        ),
        MODE_SPECIAL_HUNT: (
            "enter_special_hunt",
            lambda: enter_special_hunt(ctx, page=page),
            "进入特殊寻车活动",
        ),
        MODE_SHOWROOM: ("enter_showroom", lambda: enter_showroom(ctx, page=page), "进入 SHOWROOM"),
        MODE_SPOTLIGHT: (
            "enter_spotlight_event",
            lambda: enter_spotlight_event(ctx, page=page),
            "进入聚光灯活动",
        ),
        MODE_BOUNTY_RACING: (
            "enter_bounty_racing",
            lambda: enter_bounty_racing(ctx, page=page),
            "进入赏金竞速/车联",
        ),
        MODE_CUSTOM_EVENT: (
            "enter_custom_event",
            lambda: enter_custom_event(ctx, page=page),
            "进入自定义活动",
        ),
        _TASK_FREE_PACK: ("enter_free_pack", lambda: enter_free_pack(ctx), "领取免费经典包"),
        _TASK_GP_PACK: ("enter_gp_pack", lambda: enter_gp_pack(ctx), "领取大奖赛免费包"),
        _TASK_SPONSOR_PACK: ("enter_sponsor_pack", lambda: enter_sponsor_pack(ctx), "领取赞助商包"),
        _TASK_VIP_PACK: ("enter_vip_pack", lambda: enter_vip_pack(ctx), "领取 VIP 免费包"),
        _TASK_BONUS_PACK: ("enter_bonus_pack", lambda: enter_bonus_pack(ctx), "领取奖励包"),
        _TASK_DAILY_CLAIM: ("enter_daily_claim", lambda: enter_daily_claim(ctx), "自动领取每日奖励"),
        MODE_GAUNTLET: ("enter_gauntlet", lambda: enter_gauntlet(ctx), "进入擂台模式"),
        MODE_RESTART: (
            "pc_restart",
            lambda: restart_game(ctx, reason="scheduled_restart", page_name=page),
            "执行定时 PC 重启",
        ),
    }

    spec = entry_table.get(norm)
    if spec is None:
        res = handle_game_home(ctx)
        return {
            "page": page,
            "mode": norm,
            "action": "handle_game_home",
            "handled": True,
            "result": res,
            "description": f"未知任务模式 {norm}，清理主页覆盖层",
        }

    action_name, fn, desc = spec
    result = fn()
    if norm in _AUTO_DONE_DISPATCH_MODES:
        _mark_scheduler_task_done(ctx, norm)
    return {
        "page": page,
        "mode": norm,
        "action": action_name,
        "handled": True,
        "result": result,
        "description": desc,
    }


def _extract_track_metadata_rows(ctx: ActionContext) -> list[dict[str, Any]] | None:
    repo = ctx.track_repository
    if repo is None:
        return None
    meta = getattr(repo, "metadata", None)
    if not meta:
        return None
    return [
        {
            "tracken": m.tracken,
            "trackcn": m.trackcn,
            "location": m.location,
            "track_lite": m.track_lite,
        }
        for m in meta
    ]


def _handle_loading_race_page(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
) -> dict[str, Any]:
    """Capture track identity from ``loading_race`` before the banner fades."""
    _ = page_text, action_args
    snap = ctx.snapshot()
    track_info: dict[str, Any] | None = None
    if snap is not None and ctx.ocr is not None and callable(getattr(ctx.ocr, "get_track", None)):
        tracks = _extract_track_metadata_rows(ctx)
        try:
            if tracks is not None:
                track_info = ctx.ocr.get_track(snap, mode=mode, tracks=tracks)
            else:
                track_info = ctx.ocr.get_track(snap, mode=mode)
        except TypeError:
            try:
                track_info = ctx.ocr.get_track(snap, mode=mode)
            except TypeError:
                try:
                    track_info = ctx.ocr.get_track(snap)
                except Exception:
                    logger.debug("loading_race track OCR failed", exc_info=True)
        except Exception:
            logger.debug("loading_race track OCR failed", exc_info=True)

    if isinstance(track_info, Mapping) and (
        track_info.get("tracken") or track_info.get("trackcn")
    ):
        cached = dict(track_info)
        ctx.state["pre_race_track"] = cached
        track_label = str(cached.get("trackcn") or cached.get("tracken") or "")
        desc = f"比赛加载中，预识别赛道: {track_label}"
    else:
        cached = None
        desc = "比赛加载中，等待赛道识别与进入赛道"

    return {
        "page": page_name,
        "mode": mode,
        "action": "loading_race_track_ocr",
        "handled": True,
        "track": cached,
        "result": cached,
        "description": desc,
    }


def _handle_racing_page(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
) -> dict[str, Any]:
    _ = page_text, action_args
    pre_track = ctx.state.pop("pre_race_track", None)
    race_result: Any = None
    if callable(ctx.on_run_race):
        try:
            race_result = ctx.on_run_race(mode, pre_recognized_track=pre_track)
        except TypeError:
            race_result = ctx.on_run_race(mode)
    return {
        "page": page_name,
        "mode": mode,
        "action": "run_race",
        "handled": True,
        "pre_recognized_track": pre_track,
        "result": race_result,
        "description": f"执行比赛驾驶 ({mode})",
    }


def _handle_press_a_stage(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
    *,
    action_label: str,
    description: str,
    interval_s: float = 1.0,
) -> dict[str, Any]:
    _ = page_text, action_args
    ctx.press_group(["A"], interval_s)
    return {
        "page": page_name,
        "mode": mode,
        "action": action_label,
        "handled": True,
        "result": True,
        "description": description,
    }


def _handle_press_b_dismiss(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
    *,
    action_label: str,
    description: str,
    count: int = 1,
    interval_s: float = 0.5,
) -> dict[str, Any]:
    _ = page_text, action_args
    ctx.press_group(["B"] * max(1, count), interval_s)
    return {
        "page": page_name,
        "mode": mode,
        "action": action_label,
        "handled": True,
        "result": True,
        "description": description,
    }


def _handle_wait_page(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
    *,
    action_label: str,
    description: str,
) -> dict[str, Any]:
    _ = page_text, action_args, ctx
    return {
        "page": page_name,
        "mode": mode,
        "action": action_label,
        "handled": True,
        "result": True,
        "description": description,
    }


def _handle_settlement_page(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
) -> dict[str, Any]:
    _ = action_args
    res = handle_settlement_or_next(page_name, ctx, page_text=page_text or None)
    return {
        "page": page_name,
        "mode": mode,
        "action": f"settlement:{page_name}",
        "handled": True,
        "result": res,
        "description": f"处理结算/奖励页面 ({page_name})",
    }


def _handle_error_page(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
) -> dict[str, Any]:
    _ = page_text, action_args
    if page_name == "connect_error":
        res = handle_connect_error(ctx)
        desc = f"处理连接错误 ({res.get('action')})"
        act = "handle_connect_error"
    elif page_name == "concurrent_error":
        res = handle_concurrent_error(ctx)
        desc = f"处理并行存取/顶号 ({res.get('action')})"
        act = "handle_concurrent_error"
    else:
        res = handle_disconnected(ctx, page_name=page_name)
        desc = f"处理网络/系统异常 ({page_name} -> {res.get('action')})"
        act = f"handle_{page_name}"
    return {
        "page": page_name,
        "mode": mode,
        "action": act,
        "handled": True,
        "result": res,
        "description": desc,
    }


def _handle_grand_prix_page(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
) -> dict[str, Any]:
    _ = page_text, action_args
    if mode == _TASK_GP_PACK:
        res = enter_gp_pack(ctx)
        _mark_scheduler_task_done(ctx, _TASK_GP_PACK)
        return {
            "page": page_name,
            "mode": mode,
            "action": "enter_gp_pack",
            "handled": True,
            "result": res,
            "description": "在大奖赛页面尝试领取免费包",
        }
    ctx.press_group(["B"], 1.0)
    return {
        "page": page_name,
        "mode": mode,
        "action": "leave_grand_prix",
        "handled": True,
        "result": True,
        "description": "当前非大奖赛任务，按 B 退出大奖赛页面",
    }


def _handle_drive_syndicate_page(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
) -> dict[str, Any]:
    _ = page_text, action_args
    if mode == MODE_BOUNTY_RACING:
        ctx.press_group(["DPAD_RIGHT"] * 3, 0.2)
        ctx.press_button("A")
        return {
            "page": page_name,
            "mode": mode,
            "action": "drive_syndicate_enter",
            "handled": True,
            "result": True,
            "description": "赏金竞速/车联页面进入赛事",
        }
    return dispatch_mode_entry(mode, ctx=ctx, page=page_name)


def _handle_select_car_page(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
) -> dict[str, Any]:
    _ = page_text, action_args
    res = select_car(mode, ctx=ctx)
    car_name = res.get("car_name") or ""
    status = res.get("status", "unknown")
    return {
        "page": page_name,
        "mode": mode,
        "action": f"select_car:{status}",
        "handled": True,
        "result": res,
        "description": f"选车流程 ({mode}): {status}" + (f" [{car_name}]" if car_name else ""),
    }


def _handle_car_info_page(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
) -> dict[str, Any]:
    _ = page_text, action_args
    res = enter_race(ctx)
    return {
        "page": page_name,
        "mode": mode,
        "action": str(res.get("action") or "enter_race"),
        "handled": True,
        "result": res,
        "description": f"车辆详情页执行发车检查 ({res.get('action')})",
    }


def _handle_tickets_page(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
) -> dict[str, Any]:
    _ = page_text, action_args
    res = process_ticket_page(ctx)
    return {
        "page": page_name,
        "mode": mode,
        "action": f"tickets:{res.get('action')}",
        "handled": True,
        "result": res,
        "description": f"处理补票弹窗 ({res.get('action')})",
    }


def _handle_confirm_buy_page(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
) -> dict[str, Any]:
    _ = page_text, action_args
    res = handle_confirm_buy(ctx, reason="confirm_buy_page")
    return {
        "page": page_name,
        "mode": mode,
        "action": f"confirm_buy:{res.get('action')}",
        "handled": True,
        "result": res,
        "description": f"SpendGuard 拦截付费确认弹窗 ({res.get('action')})",
    }


def _handle_empty_dispatch(
    page_name: str,
    mode: str,
    page_text: str,
    action_args: tuple[Any, ...],
    ctx: ActionContext,
) -> dict[str, Any]:
    _ = page_text, action_args
    res = handle_empty_page(ctx)
    act = str(res.get("action") or "press_b")
    desc = (
        "检测到黑屏超时，已触发 PC 重启"
        if act == "restarted"
        else "检测到黑屏，持续计时等待恢复"
        if act == "black_screen_wait"
        else "未识别页面，按 B 尝试返回"
    )
    return {
        "page": page_name,
        "mode": mode,
        "action": f"empty:{act}",
        "handled": True,
        "result": res,
        "description": desc,
    }


# Explicit 1-to-1 handler map covering ALL 71 pages in data/rules/pages.yaml (+ star_up)
PAGE_ACTION_HANDLERS: dict[
    str,
    Callable[[str, str, str, tuple[Any, ...], ActionContext], dict[str, Any]],
] = {
    # --- Home & Task Dispatch (6 pages) ---
    "game_home": lambda p, m, t, a, c: dispatch_mode_entry(m, ctx=c, page=p),
    "daily_events": lambda p, m, t, a, c: dispatch_mode_entry(m, ctx=c, page=p),
    "special_events": lambda p, m, t, a, c: dispatch_mode_entry(m, ctx=c, page=p),
    "multi_player": lambda p, m, t, a, c: dispatch_mode_entry(m, ctx=c, page=p),
    "career": lambda p, m, t, a, c: dispatch_mode_entry(m, ctx=c, page=p),
    "legend_pass": lambda p, m, t, a, c: dispatch_mode_entry(m, ctx=c, page=p),
    # --- Mode & Stage Pages (17 pages) ---
    "world_series": lambda p, m, t, a, c: {
        "page": p,
        "mode": m,
        "action": "validate_world_series",
        "handled": True,
        "result": validate_world_series(c),
        "description": "校验多人一 (世界系列赛) 并进入选车",
    },
    "season_series": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="enter_season_series", description="多人二 (赛季系列赛) 按 A 进入选车"
    ),
    "coop_series": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="enter_coop_series", description="多人三 (合作系列赛) 按 A 进入选车"
    ),
    "carhunt": lambda p, m, t, a, c: {
        "page": p,
        "mode": m,
        "action": "carhunt_page_action",
        "handled": True,
        "result": carhunt_page_action(c),
        "description": "寻车页面定位并进入选车",
    },
    "special_hunt": lambda p, m, t, a, c: {
        "page": p,
        "mode": m,
        "action": "select_special_hunt_stage",
        "handled": True,
        "result": select_special_hunt_stage(c),
        "description": "特殊寻车选择配置阶段",
    },
    "special_hunt_start": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="special_hunt_start", description="特殊寻车开始页按 A 进入选车"
    ),
    "showroom": lambda p, m, t, a, c: {
        "page": p,
        "mode": m,
        "action": "select_showroom_stage",
        "handled": True,
        "result": select_showroom_stage(c),
        "description": "SHOWROOM 选择阶段",
    },
    "showroom_start": lambda p, m, t, a, c: {
        "page": p,
        "mode": m,
        "action": "enter_showroom_race",
        "handled": True,
        "result": enter_showroom_race(c),
        "description": "SHOWROOM 开始页检查完成/解锁状态并进入比赛",
    },
    "spotlight_event": lambda p, m, t, a, c: {
        "page": p,
        "mode": m,
        "action": "process_spotlight_page",
        "handled": True,
        "result": process_spotlight_page(c, page_text=t or None),
        "description": "聚光灯主页选择阶段",
    },
    "spotlight_event_start": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="spotlight_event_start", description="聚光灯开始页按 A 进入选车"
    ),
    "career_start_2": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="career_start_2", description="生涯第二章按 A 进入选车"
    ),
    "career_start_6": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="career_start_6", description="生涯第六章按 A 进入选车"
    ),
    "custom_event": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="custom_event_start", description="自定义活动页按 A 进入选车"
    ),
    "drive_syndicate": _handle_drive_syndicate_page,
    "gauntlet_home": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="gauntlet_home_enter", description="擂台主页按 A 进入对手选择"
    ),
    "gauntlet_select_opponent": lambda p, m, t, a, c: {
        "page": p,
        "mode": m,
        "action": "select_gauntlet_opponent",
        "handled": True,
        "result": select_gauntlet_opponent(c),
        "description": "擂台评估 3 名对手防守分并挑战最低分对手",
    },
    "start_race": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="start_race", description="开始比赛页面按 A 发车"
    ),
    # --- Car Selection & Pre-Race (3 pages) ---
    "select_car": _handle_select_car_page,
    "car_info": _handle_car_info_page,
    "tickets": _handle_tickets_page,
    # --- Loading, Searching & Racing (6 pages) ---
    "loading_race": _handle_loading_race_page,
    "racing": _handle_racing_page,
    "searching": lambda p, m, t, a, c: (
        c.press_group(["Y"], 1.0)
        or {
            "page": p,
            "mode": m,
            "action": "searching_keepalive",
            "handled": True,
            "result": True,
            "description": "匹配对手中，发送 Y 保持活跃",
        }
    ),
    "loading_game": lambda p, m, t, a, c: _handle_wait_page(
        p, m, t, a, c, action_label="loading_game_wait", description="游戏启动加载中，等待进入主页"
    ),
    "legendary_hunt_loading": lambda p, m, t, a, c: _handle_wait_page(
        p, m, t, a, c, action_label="legendary_hunt_loading_wait", description="通行证寻车加载中"
    ),
    "scene_loading": lambda p, m, t, a, c: _handle_wait_page(
        p, m, t, a, c, action_label="scene_loading_wait", description="游戏场景加载中"
    ),
    # --- Settlement, Rewards & Menus (23 pages + unregistered star_up) ---
    "continue_page": _handle_settlement_page,
    "race_results": _handle_settlement_page,
    "race_score": _handle_settlement_page,
    "race_reward": _handle_settlement_page,
    "milestone_reward": _handle_settlement_page,
    "club_reward": _handle_settlement_page,
    "vip_reward": _handle_settlement_page,
    "claim_reward": _handle_settlement_page,
    "season_reward": _handle_settlement_page,
    "next_button_page": _handle_settlement_page,
    "gauntlet_race_result": _handle_settlement_page,
    "promoted": _handle_settlement_page,
    "demoted": _handle_settlement_page,
    "star_up": _handle_settlement_page,
    "card_pack": _handle_settlement_page,
    "daily_goals": _handle_settlement_page,
    "completed_condition": _handle_settlement_page,
    "assemble": _handle_settlement_page,
    "club": _handle_settlement_page,
    "friends": _handle_settlement_page,
    "no_opponents": _handle_settlement_page,
    "select_user": _handle_settlement_page,
    "credits_shop": lambda p, m, t, a, c: _handle_press_b_dismiss(
        p,
        m,
        t,
        a,
        c,
        action_label="leave_credits_shop",
        description="检测到金币商店页面，安全按 B*2 退出（禁止确认购买）",
        count=2,
        interval_s=0.5,
    ),
    "grand_prix": _handle_grand_prix_page,
    # --- Errors, Popups & System Screens (16 pages) ---
    "confirm_buy": _handle_confirm_buy_page,
    "connect_error": _handle_error_page,
    "disconnected": _handle_error_page,
    "no_connection": _handle_error_page,
    "server_error": _handle_error_page,
    "system_error": _handle_error_page,
    "error_code": _handle_error_page,
    "offline_mode": _handle_error_page,
    "concurrent_error": _handle_error_page,
    "no_mp": lambda p, m, t, a, c: {
        "page": p,
        "mode": m,
        "action": "restart_no_mp",
        "handled": True,
        "result": restart_game(c, reason="no_mp", page_name=p),
        "description": "检测到无多人赛事页面，触发 PC 重启恢复网络",
    },
    "split_screen": lambda p, m, t, a, c: _handle_press_b_dismiss(
        p, m, t, a, c, action_label="leave_split_screen", description="退出分屏模式页面"
    ),
    "connect_controller": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="dismiss_connect_controller", description="确认手柄连接提示"
    ),
    "connected_controller": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="dismiss_connected_controller", description="关闭手柄已连接提示"
    ),
    "switch_home": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="dismiss_home_overlay", description="确认返回游戏窗口"
    ),
    "sleep_mode": lambda p, m, t, a, c: _handle_press_a_stage(
        p, m, t, a, c, action_label="wake_sleep_mode", description="唤醒休眠提示页面"
    ),
    "empty": _handle_empty_dispatch,
}


def _extract_press_args(args: Sequence[Any]) -> tuple[list[str], float]:
    """Parse YAML ``press_button`` / ``press_group`` args into ``(buttons, interval_s)``."""
    if not args:
        return [], 0.3
    first = args[0]
    interval = 0.3
    if len(args) >= 2 and isinstance(args[1], (int, float)) and not isinstance(args[1], bool):
        interval = max(0.05, float(args[1]))
    if isinstance(first, (list, tuple)):
        buttons = [str(b) for b in first if isinstance(b, str) and b]
        return buttons, interval
    buttons = [str(a) for a in args if isinstance(a, str) and a]
    return buttons, interval


def dispatch_page_action(
    match: Any,
    mode: str | None = None,
    *,
    ctx: ActionContext,
) -> dict[str, Any]:
    """Dispatch ANY recognized page (all 71 pages in ``pages.yaml``) to its exact PC action.

    Accepts a ``PageMatch`` / ``ResolvedPageMatch``, ``PageSpec``, or string page name.
    Strictly enforces ``SpendGuard`` on ``confirm_buy`` (never auto-confirming in fallback).
    """
    if isinstance(match, str):
        page_name = match
        page_text = ""
        action_name = ""
        action_args: tuple[Any, ...] = ()
    else:
        page_name = str(getattr(match, "name", "") or "empty")
        page_text = str(getattr(match, "text", "") or "")
        spec = getattr(match, "spec", None)
        action_name = str(
            getattr(match, "action", "") or (getattr(spec, "action", "") if spec is not None else "") or ""
        )
        raw_args = (
            getattr(match, "args", None)
            or (getattr(spec, "args", None) if spec is not None else None)
            or ()
        )
        action_args = tuple(raw_args) if isinstance(raw_args, (list, tuple)) else (raw_args,)

    norm_mode = _normalize_mode_name(
        mode
        or (getattr(ctx.task_scheduler, "current_task", None) if ctx.task_scheduler else None)
        or _as_mapping(ctx.config).get("task", {}).get("mode", MODE_MP2),
        MODE_MP2,
    )

    # Hard SpendGuard invariant: confirm_buy must NEVER reach generic press_button fallback
    if page_name == "confirm_buy":
        return _handle_confirm_buy_page(page_name, norm_mode, page_text, action_args, ctx)

    handler = PAGE_ACTION_HANDLERS.get(page_name)
    if handler is not None:
        return handler(page_name, norm_mode, page_text, action_args, ctx)

    # Safe default fallback for any custom YAML page with press_button / press_group
    if action_name in ("press_button", "press_group") and action_args:
        buttons, interval = _extract_press_args(action_args)
        if buttons:
            ctx.press_group(buttons, interval)
            return {
                "page": page_name,
                "mode": norm_mode,
                "action": f"fallback:{action_name}",
                "handled": True,
                "result": buttons,
                "description": f"执行 YAML 默认按键动作 ({page_name}: {buttons})",
            }

    return {
        "page": page_name,
        "mode": norm_mode,
        "action": "noop",
        "handled": False,
        "result": None,
        "description": f"页面 {page_name} 无注册动作，跳过",
    }


__all__ = [
    # Core constants & container
    "ASPHALT_PROCESS_NAMES",
    "DAILY_ENTRY_CODES",
    "DEFAULT_XBOX_AUMID",
    "DIVISION_DEMOTE",
    "DIVISION_RIGHT_COUNT",
    "DIVISION_UPGRADE",
    "EPIC_ASPHALT_FOLDER_NAME",
    "ERROR_RECOVERY_PAGES",
    "EXTENDED_SETTLEMENT_PAGES",
    "FEATURE_SELECTION_MODES",
    "HOME_DISPATCH_PAGES",
    "HOME_TABS",
    "MP3_REFILL_SLOTS",
    "PAGE_ACTION_HANDLERS",
    "POSITION_SELECTION_MODES",
    "REWARD_EXIT_PAGES",
    "SETTLEMENT_PAGES",
    "STEAM_ASPHALT9_APP_ID",
    "ActionContext",
    "AdCountdownTracker",
    "CarChoice",
    "ResourceDecision",
    # Dispatchers
    "dispatch_mode_entry",
    "dispatch_page_action",
    # Config & decision helpers
    "gas_decision",
    "get_black_screen_timeout",
    "get_restart_wait_seconds",
    "ticket_decision",
    # Flows: enter_page
    "_auto_claim",
    "_enter_daily_events",
    "_enter_series",
    "auto_claim_daily",
    "auto_claim_task",
    "back_to_home",
    "bonus_pack",
    "enter_bonus_pack",
    "enter_bounty_racing",
    "enter_career",
    "enter_career_1",
    "enter_carhunt",
    "enter_custom_event",
    "enter_daily_claim",
    "enter_daily_event",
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
    # Flows: common_flows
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
    "restart_game",
    "restart_if_black_screen_timeout",
    "select_gauntlet_opponent",
    "select_showroom_stage",
    "select_special_hunt_stage",
    "select_special_stage",
    "select_spotlight_stage",
    "validate_world_series",
    "watch_ad_and_return",
    # Flows: select_car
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
