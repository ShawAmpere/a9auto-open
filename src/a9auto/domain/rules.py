"""Domain rules: route expansion, YY-2 improvement, progress & distance parsing."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from .models import ActionEvent

logger = logging.getLogger(__name__)

ACTION_ORDER: tuple[str, ...] = (
    "L",
    "R",
    "X",
    "Y",
    "LL",
    "RR",
    "B",
    "BB",
    "YY-1",
    "YY-2",
    "YY-3",
)
VALID_ACTIONS: frozenset[str] = frozenset(ACTION_ORDER)
TRIGGER_YY2_ACTIONS: frozenset[str] = frozenset(("R", "L", "RR", "LL", "BB"))

# Fixed regex: match full integer token after "路程" (supports 100%, rejects >100 or negative).
PROGRESS_PATTERN = re.compile(r"路程.*?(-?\d+)")
DISTANCE_PATTERN = re.compile(r"(\d+)")

# Exact page membership constants preserved from core gameplay loop.
RACE_END_PAGES: tuple[str, ...] = (
    "continue_page",
    "race_score",
    "race_results",
    "race_reward",
    "system_error",
    "connect_error",
    "no_connection",
    "multi_player",
    "error_code",
    "server_error",
    "concurrent_error",
    "friends",
    "game_home",
    "loading_game",
    "gauntlet_race_result",
)
COUNT_RACE_PAGES: tuple[str, ...] = (
    "continue_page",
    "race_score",
    "race_results",
    "race_reward",
    "gauntlet_race_result",
)
FALLBACK_ROUTE: tuple[ActionEvent, ...] = (ActionEvent(1, "X", 0.0, 0.0),)

# Mode names (Chinese canonical labels used across config & task rules).
MODE_CAR_HUNT = "寻车"
MODE_MP1 = "多人一"
MODE_MP2 = "多人二"
MODE_MP3 = "多人三"
MODE_CAREER = "生涯"
MODE_MP = "多人"
MODE_LEGENDARY_HUNT = "传奇寻车"
MODE_SPECIAL_HUNT = "特殊寻车"
MODE_SPOTLIGHT = "聚光灯"
MODE_SHOWROOM = "SHOWROOM"
MODE_BOUNTY_RACING = "赏金竞速"
MODE_GAUNTLET = "擂台"
MODE_CUSTOM_EVENT = "自定义"
MODE_RESTART = "重启"

SHOWROOM_FEATURE_CAR_MAPPING: dict[str, str] = {
    "ASTON": "Aston Martin V12",
    "BMW": "BMW i8",
    "VOLKS": "Volkswagen W12",
    "FKP": "Sian FKP 37",
    "DEZ": "Renault Dezir",
    "Tre": "Renault TreZor",
    "CIV": "Honda Civic Type-R",
    "PROJECT": "Infiniti Project Black",
    "SAL": "SALEEN S1",
    "RS": "Renault RS.01",
    "EM": "LOTUS EMIRA",
    "MONZA": "Ferrari Monza SP1",
    "EP9": "EP9",
    "NAGA": "BOLWELL MK X NAGARI500",
    "CON": "Lamborghini Miura Concept",
}


def parse_action_token(action: str, value: Any) -> ActionEvent | None:
    """Parse and strictly validate a single raw action token into an ActionEvent.

    Accepted token forms:
      - int / float >= 0: e.g. 24 or 24.5 -> progress=24, delay=0.5, duration=0.0
      - str "<progress>-<duration>": e.g. "24.5-1.16" -> progress=24, delay=0.5, duration=1.16
      - str "<progress>": numeric string without duration -> duration=0.0

    Invalid tokens (negative progress, negative duration, non-finite numbers,
    malformed hyphen tokens such as "-1-0.109", or unknown action names) return None.
    """
    if action not in VALID_ACTIONS:
        logger.warning("Unknown action type %r; skipping token %r", action, value)
        return None

    if isinstance(value, bool):
        logger.warning("Invalid boolean action token for %s: %r", action, value)
        return None

    duration: float = 0.0
    progress_raw: str

    if isinstance(value, str):
        text = value.strip()
        if not text:
            logger.warning("Empty action token for %s", action)
            return None
        if "-" in text:
            parts = text.split("-")
            if len(parts) != 2 or not parts[0] or not parts[1]:
                logger.warning("Invalid duration token for %s: %r", action, value)
                return None
            progress_raw, duration_raw = parts[0].strip(), parts[1].strip()
            try:
                duration = float(duration_raw)
            except ValueError:
                logger.warning("Non-numeric duration for %s: %r", action, value)
                return None
        else:
            progress_raw = text
    elif isinstance(value, (int, float)):
        if not math.isfinite(float(value)):
            logger.warning("Non-finite action token for %s: %r", action, value)
            return None
        progress_raw = str(value)
    else:
        logger.warning("Unsupported token type for %s: %r", action, value)
        return None

    try:
        numeric_progress = float(progress_raw)
    except ValueError:
        logger.warning("Non-numeric progress token for %s: %r", action, value)
        return None

    if not math.isfinite(numeric_progress) or numeric_progress < 0:
        logger.warning("Negative or non-finite progress for %s: %r", action, value)
        return None
    if not math.isfinite(duration) or duration < 0:
        logger.warning("Negative or non-finite duration for %s: %r", action, value)
        return None

    if "." in progress_raw:
        int_part = progress_raw.split(".", 1)[0]
        progress = int(int_part) if int_part else 0
        delay = round(numeric_progress - progress, 3)
    else:
        progress = int(numeric_progress)
        delay = 0.0

    return ActionEvent(
        progress=progress,
        action=action,
        duration=round(duration, 4),
        delay=delay,
    )


def expand_route_actions(
    raw_record: Mapping[str, Any] | Sequence[ActionEvent | Sequence[Any]],
) -> list[ActionEvent]:
    """Expand a route action mapping (or existing event sequence) into sorted ActionEvents.

    Processes keys in canonical ACTION_ORDER and skips/logs invalid tokens cleanly.
    """
    if isinstance(raw_record, Mapping):
        events: list[ActionEvent] = []
        # Warn about unknown non-metadata keys
        for key in raw_record:
            if key not in VALID_ACTIONS and not str(key).startswith("_"):
                logger.warning("Ignoring unknown action key %r in route record", key)
        for action in ACTION_ORDER:
            tokens = raw_record.get(action)
            if not tokens:
                continue
            if not isinstance(tokens, (list, tuple)):
                logger.warning(
                    "Expected list/tuple for action %s, got %r", action, type(tokens).__name__
                )
                continue
            for token in tokens:
                event = parse_action_token(action, token)
                if event is not None:
                    events.append(event)
        return sorted(events, key=lambda item: (item.progress, item.delay))

    # Already a sequence of ActionEvent or 4-tuples
    events = []
    for item in raw_record:
        if isinstance(item, ActionEvent):
            if item.action in VALID_ACTIONS and item.progress >= 0 and item.duration >= 0 and item.delay >= 0:
                events.append(item)
            else:
                logger.warning("Skipping invalid ActionEvent: %r", item)
        elif isinstance(item, (list, tuple)) and len(item) == 4:
            try:
                ev = ActionEvent.from_tuple(item)
            except (TypeError, ValueError):
                logger.warning("Skipping malformed action tuple: %r", item)
                continue
            if ev.action in VALID_ACTIONS and ev.progress >= 0 and ev.duration >= 0 and ev.delay >= 0:
                events.append(ev)
            else:
                logger.warning("Skipping invalid action tuple: %r", item)
        else:
            logger.warning("Skipping unsupported action entry: %r", item)
    return sorted(events, key=lambda item: (item.progress, item.delay))


def insert_yy2_rules(
    actions: Sequence[ActionEvent | Sequence[Any]],
) -> list[ActionEvent]:
    """Apply YY-2 nitro-recovery insertion rules with fixed deduplication.

    Fixes the legacy 2-tuple vs 4-tuple membership check bug so that:
      - Existing `(progress, action)` pairs (both from input and previously inserted
        offset `progress + 2` entries) are checked properly.
      - No duplicate `(100, "YY-2")` (or duplicate `(p, "YY-2")` at any `p % 4 == 0`)
        is produced when an `R/L/RR/LL/BB` action at `p - 2` collides with the periodic
        `progress % 4 == 0` rule.
      - Strong `B` (`duration > 0.5`, strict inequality) creates inclusive exclusion
        intervals `[p, p + 5]` suppressing periodic `YY-2` insertions.
    """
    normalized: list[ActionEvent] = [
        item if isinstance(item, ActionEvent) else ActionEvent.from_tuple(item)
        for item in actions
    ]
    b_ranges = [
        (ev.progress, ev.progress + 5)
        for ev in normalized
        if ev.action == "B" and ev.duration > 0.5
    ]

    by_progress: dict[int, list[ActionEvent]] = {}
    extra_events: list[ActionEvent] = []
    for ev in normalized:
        if 0 <= ev.progress <= 100:
            by_progress.setdefault(ev.progress, []).append(ev)
        else:
            extra_events.append(ev)

    seen_pairs: set[tuple[int, str]] = {(ev.progress, ev.action) for ev in normalized}
    result: list[ActionEvent] = []

    for progress in range(101):
        items = by_progress.get(progress)
        if items:
            for item in items:
                result.append(item)
                next_progress = progress + 2
                if (
                    item.action in TRIGGER_YY2_ACTIONS
                    and next_progress <= 100
                    and (next_progress, "YY-2") not in seen_pairs
                ):
                    result.append(ActionEvent(next_progress, "YY-2", 0.0, 0.0))
                    seen_pairs.add((next_progress, "YY-2"))
        elif (
            not any(start <= progress <= end for start, end in b_ranges)
            and progress % 4 == 0
            and (progress, "YY-2") not in seen_pairs
        ):
            result.append(ActionEvent(progress, "YY-2", 0.0, 0.0))
            seen_pairs.add((progress, "YY-2"))

    result.extend(extra_events)
    return sorted(result, key=lambda item: (item.progress, item.delay))


def get_actions_for_progress(
    progress: int,
    navigation: Sequence[ActionEvent | Sequence[Any]] | None,
) -> list[ActionEvent]:
    """Return all ActionEvents matching `progress`, ordered by `delay`."""
    if not navigation:
        return []
    matched: list[ActionEvent] = []
    for item in navigation:
        ev = item if isinstance(item, ActionEvent) else ActionEvent.from_tuple(item)
        if ev.progress == progress:
            matched.append(ev)
    return sorted(matched, key=lambda item: item.delay)


def parse_progress_text(text: str) -> int:
    """Parse race progress percentage from OCR text (0..100), or -1 if invalid.

    Fixes the legacy `路程.*?(\\d{1,2})` truncation bug so `"路程 100%"` returns `100`
    rather than `10`, while rejecting out-of-range values like `105` or `-5`.
    """
    if not text:
        return -1
    match = PROGRESS_PATTERN.search(text)
    if not match:
        return -1
    try:
        value = int(match.group(1))
    except ValueError:
        return -1
    if 0 <= value <= 100:
        return value
    return -1


def parse_distance_text(text: str) -> int:
    """Parse distance in meters from OCR text (requires uppercase 'M'), or -1."""
    if not text:
        return -1
    cleaned = text.replace(" ", "")
    if "M" not in cleaned:
        return -1
    match = DISTANCE_PATTERN.search(cleaned)
    if not match:
        return -1
    try:
        return int(match.group(1))
    except ValueError:
        return -1


def normalize_distance_progress(distance: int, previous: int) -> tuple[int, int]:
    """Normalize raw OCR distance (meters) into `(progress, corrected_distance)`.

    Preserves verified correction semantics:
      - `distance < 0` or `distance > 100_000` -> `(-1, -1)`
      - if `previous != -1` and `distance - previous > 100`, strip the leading OCR ghost digit
      - `progress = int(distance / 10)` when valid, else `-1`
    """
    if distance < 0 or distance > 100_000:
        distance = -1
    if distance != -1 and previous != -1 and distance - previous > 100:
        stripped = str(distance)[1:]
        distance = int(stripped) if stripped else -1
        if distance > 100_000:
            distance = -1
    progress = int(distance / 10) if distance != -1 else -1
    return progress, distance
