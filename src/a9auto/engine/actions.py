"""PC-only game menu, mode entry, safety guard, and car-selection action executors."""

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
    MODE_LEGENDARY_HUNT,
    MODE_MP1,
    MODE_MP2,
    MODE_MP3,
    MODE_SHOWROOM,
    MODE_SPECIAL_HUNT,
    MODE_SPOTLIGHT,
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
        # Default safe PC navigation fallback: back out to top menu
        self.press_group(["B"] * 3, 0.5)

    def back_to_home(self) -> None:
        if callable(self.on_back_to_home):
            self.on_back_to_home()
            return
        self.press_group(["B"] * 5, 0.5)

    def left_top_reset(self) -> None:
        if callable(self.on_left_top_reset):
            self.on_left_top_reset()
            return
        self.press_group(["DPAD_LEFT"] * 6, 0.1)
        self.press_group(["DPAD_UP"] * 3, 0.1)

    def enqueue_task(self, mode_name: str | None) -> str | None:
        if callable(self.on_enqueue_task) and mode_name:
            self.on_enqueue_task(mode_name)
        elif self.task_scheduler is not None and mode_name:
            self.task_scheduler.current_task = mode_name
        return mode_name


# ---------------------------------------------------------------------------
# Multiplayer & Career entry
# ---------------------------------------------------------------------------


def series_key_groups(mode: str, *, retry: bool = False) -> list[tuple[list[str], float]]:
    """Return verified PC directional key groups for MP1 / MP2 / MP3 entry."""
    offset = _SERIES_OFFSET[mode]
    groups: list[tuple[list[str], float]] = [
        (["DPAD_LEFT"] * (5 if retry else 7), 0.3),
    ]
    if offset:
        groups.append((["DPAD_RIGHT"] * offset, 0.5))
    groups.append((["A"], 1.0 if retry else 2.0))
    return groups


def verify_series(mode: str, *, ocr: Any, snapshot: Any = None) -> bool:
    rule = _SERIES_VERIFY_RULES[mode]
    return _invoke_ocr_rule(ocr, rule, snapshot)


def enter_series(mode: str, *, ctx: ActionContext) -> bool:
    """Enter MP1, MP2, or MP3 on Windows PC with one clean retry."""
    ctx.reset_to_page("multi_player")
    groups = series_key_groups(mode, retry=False)
    for keys, interval in groups[:-1]:
        ctx.press_group(keys, interval)
    ctx.sleep(2.0)
    ctx.press_group(*groups[-1])

    if ctx.get_page_name() == "continue_page":
        ctx.press_group(["A"] * 3, 3.0)
    if verify_series(mode, ocr=ctx.ocr, snapshot=ctx.snapshot()):
        return True

    ctx.back_to_home()
    ctx.reset_to_page("multi_player")
    for keys, interval in series_key_groups(mode, retry=True):
        ctx.press_group(keys, interval)
    return verify_series(mode, ocr=ctx.ocr, snapshot=ctx.snapshot())


def enter_mp1(*, ctx: ActionContext) -> bool:
    return enter_series(MODE_MP1, ctx=ctx)


def enter_mp2(*, ctx: ActionContext) -> bool:
    return enter_series(MODE_MP2, ctx=ctx)


def enter_mp3(*, ctx: ActionContext) -> bool:
    if callable(ctx.on_reset_mp3_free_gas):
        ctx.on_reset_mp3_free_gas()
    return enter_series(MODE_MP3, ctx=ctx)


def enter_career(*, ctx: ActionContext) -> bool:
    """Enter Career mode using verified PC directional key groups."""
    ctx.press_group(["B"] * 5, 2.0)
    ctx.press_group(["DPAD_DOWN"] * 4, 0.1)
    ctx.press_group(["DPAD_RIGHT"] * 7, 0.1)
    for _ in range(2):
        if ctx.get_page_name() == "career":
            ctx.press_group(["A"], 2.0)
            return True
    return False


# ---------------------------------------------------------------------------
# Spend-guarded purchase rejection, settlement/next, and black-screen restart
# ---------------------------------------------------------------------------


def handle_confirm_buy(
    *,
    ctx: ActionContext,
    reason: str = "confirm_buy_popup",
    cost: int = 0,
    allow_confirm_if_authorized: bool = False,
) -> dict[str, Any]:
    """Handle `confirm_buy` popup while strictly enforcing SpendGuard.

    By default (and whenever SpendGuard denies or is absent), rejects the
    purchase via `["B"] * 3` and re-enqueues the configured mode.
    """
    authorized = False
    if allow_confirm_if_authorized and ctx.spend_guard is not None:
        authorize_fn = getattr(ctx.spend_guard, "authorize_spend", None)
        if callable(authorize_fn):
            authorized = bool(authorize_fn(reason=reason, cost=cost))

    if authorized:
        ctx.press_group(["A"], 1.0)
        return {"action": "confirmed", "authorized": True, "reason": reason}

    # Safe default: hard-reject purchase confirmation
    logger.warning("SpendGuard blocked confirm_buy (%s, cost=%s); sending B*3", reason, cost)
    ctx.press_group(["B"] * 3, 0.3)
    mode = ctx.config.get(
        "模式",
        ctx.config.get("task", {}).get("模式", ctx.config.get("task", {}).get("mode", MODE_MP2)),
    )
    enqueued = ctx.enqueue_task(mode)
    return {
        "action": "rejected",
        "authorized": False,
        "reason": reason,
        "enqueued_task": enqueued,
    }


def handle_settlement_or_next(page_name: str, *, ctx: ActionContext) -> bool:
    """Advance settlement / reward / next-button screens cleanly on PC."""
    if page_name in SETTLEMENT_PAGES:
        ctx.press_group(["A"], 1.0)
        return True
    return False


def restart_game(
    *,
    ctx: ActionContext,
    reason: str = "manual",
    page_name: str | None = None,
) -> bool:
    """Invoke clean PC restart hook, release all inputs, and record restart stat."""
    if ctx.backend is not None and not ctx.dry_run:
        release_all = getattr(ctx.backend, "release_all", None)
        if callable(release_all):
            release_all()

    wait_s = get_restart_wait_seconds(ctx.config)
    if ctx.stats_store is not None:
        mode = str(ctx.config.get("模式", ctx.config.get("task", {}).get("mode", "")) or "")
        ctx.stats_store.record_restart(reason=reason, mode=mode)

    if callable(ctx.on_restart_game):
        return bool(ctx.on_restart_game(reason=reason, page_name=page_name, wait_seconds=wait_s))

    logger.info("No on_restart_game hook configured; waiting %.1fs after restart trigger (%s)", wait_s, reason)
    if wait_s > 0:
        ctx.sleep(wait_s)
    return True


def restart_if_black_screen_timeout(
    black_screen_started_at: float | None,
    *,
    now: float,
    ctx: ActionContext,
) -> bool:
    """Trigger a game restart if black screen duration exceeds configured timeout."""
    if black_screen_started_at is None:
        return False
    timeout_s = get_black_screen_timeout(ctx.config)
    if (now - black_screen_started_at) > timeout_s:
        restart_game(ctx=ctx, reason="black_screen_timeout")
        return True
    return False


# ---------------------------------------------------------------------------
# Car selection strategy, garage navigation, and resource decisions
# ---------------------------------------------------------------------------


def split_features(feature: str | Sequence[str] | None) -> list[str]:
    if isinstance(feature, str):
        return [token.strip() for token in feature.replace("!", "").split(",") if token.strip()]
    return [str(x) for x in (feature or ()) if x]


def is_available_car(car_name: str, available_cars: Sequence[str]) -> str | None:
    """Return the first matching feature substring, or None."""
    for feat in available_cars:
        if feat in car_name:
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
    """Select the first car with gas > 0, else prefer longest refill time if allowed."""
    features = split_features(feature)
    eligible: list[tuple[int, tuple[int, int], Mapping[str, Any], str | None]] = []

    for idx, pos in enumerate(positions):
        obs = observations.get(idx)
        if not obs:
            continue
        matched = is_available_car(str(obs.get("name", "")), features) if features else None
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
            idx, pos, _, matched = max(candidates, key=lambda x: int(x[2]["refill_time"]))
            return CarChoice(idx, pos, "free_refill", matched)

    return CarChoice(None, None, "exhausted", None)


def move_to_garage_position(
    positions: Sequence[Any],
    *,
    select_count: int = 0,
    reset: bool = True,
    ctx: ActionContext,
) -> bool:
    """Navigate garage grid to `positions[select_count]` using PC D-pad steps."""
    if not 0 <= select_count < len(positions):
        return False
    if reset:
        ctx.left_top_reset()
    for key, count in position_key_groups(positions[select_count]):
        if count > 0:
            ctx.press_group([key] * count, 0.15)
    ctx.sleep(2.0)
    return True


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


def leave_ticket_page_if_needed(*, ctx: ActionContext) -> bool:
    if _invoke_ocr_rule(ctx.ocr, "is_ticket_page", ctx.snapshot()):
        ctx.press_group(["B"], 0.3)
        return True
    return False


# ---------------------------------------------------------------------------
# Daily / Special-Event carousel extension points
# ---------------------------------------------------------------------------


def enter_daily_event(
    mode_name: str,
    *,
    page: Any = None,
    attempts: int = 0,
    ctx: ActionContext,
) -> bool:
    """Clean extension point for daily/special-event carousels (no guessed keystrokes)."""
    code = DAILY_ENTRY_CODES.get(mode_name)
    if code is None:
        raise ValueError(f"Unsupported daily/special event mode: {mode_name!r}")
    if callable(ctx.on_enter_daily_event):
        return bool(ctx.on_enter_daily_event(page, code, attempts))
    logger.warning(
        "Carousel handler not registered for %s (code=%d); refusing to emit unverified keystrokes",
        mode_name,
        code,
    )
    return False


def enter_carhunt(*, page: Any = None, attempts: int = 0, ctx: ActionContext) -> bool:
    return enter_daily_event(MODE_CAR_HUNT, page=page, attempts=attempts, ctx=ctx)


def enter_legend_carhunt(*, page: Any = None, attempts: int = 0, ctx: ActionContext) -> bool:
    return enter_daily_event(MODE_LEGENDARY_HUNT, page=page, attempts=attempts, ctx=ctx)


def enter_custom_event(*, page: Any = None, attempts: int = 0, ctx: ActionContext) -> bool:
    return enter_daily_event(MODE_CUSTOM_EVENT, page=page, attempts=attempts, ctx=ctx)


def enter_special_hunt(*, page: Any = None, attempts: int = 0, ctx: ActionContext) -> bool:
    return enter_daily_event(MODE_SPECIAL_HUNT, page=page, attempts=attempts, ctx=ctx)


def enter_showroom(*, page: Any = None, attempts: int = 0, ctx: ActionContext) -> bool:
    return enter_daily_event(MODE_SHOWROOM, page=page, attempts=attempts, ctx=ctx)


def enter_spotlight_event(*, page: Any = None, attempts: int = 0, ctx: ActionContext) -> bool:
    return enter_daily_event(MODE_SPOTLIGHT, page=page, attempts=attempts, ctx=ctx)


def enter_bounty_racing(*, page: Any = None, attempts: int = 0, ctx: ActionContext) -> bool:
    return enter_daily_event(MODE_BOUNTY_RACING, page=page, attempts=attempts, ctx=ctx)
