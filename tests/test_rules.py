"""Offline tests for domain rules: route expansion, YY-2 dedup fix, progress/distance parsing."""

from __future__ import annotations

import math

import pytest

from a9auto.domain.models import ActionEvent
from a9auto.domain.rules import (
    ACTION_ORDER,
    expand_route_actions,
    get_actions_for_progress,
    insert_yy2_rules,
    normalize_distance_progress,
    parse_action_token,
    parse_distance_text,
    parse_progress_text,
)


def test_parse_action_token_valid_and_invalid_forms() -> None:
    assert parse_action_token("L", 24) == ActionEvent(24, "L", 0.0, 0.0)
    assert parse_action_token("L", 24.5) == ActionEvent(24, "L", 0.0, 0.5)
    assert parse_action_token("B", "24.5-1.16") == ActionEvent(24, "B", 1.16, 0.5)
    assert parse_action_token("BB", "9-1") == ActionEvent(9, "BB", 1.0, 0.0)
    assert parse_action_token("YY-1", "33") == ActionEvent(33, "YY-1", 0.0, 0.0)

    # Invalid tokens cleanly return None
    assert parse_action_token("B", "-1-0.109") is None
    assert parse_action_token("L", -5) is None
    assert parse_action_token("B", "10--2") is None
    assert parse_action_token("B", "10-abc") is None
    assert parse_action_token("L", True) is None
    assert parse_action_token("L", math.nan) is None
    assert parse_action_token("L", math.inf) is None
    assert parse_action_token("L", "") is None
    assert parse_action_token("UNKNOWN", 10) is None


def test_expand_route_actions_orders_and_skips_invalid() -> None:
    raw = {
        "YY-2": [20],
        "L": [20.5, -1, 10],
        "B": ["-1-0.109", "10-1.25"],
        "R": [10.1],
        "_source": "test",
    }
    events = expand_route_actions(raw)
    assert events == [
        ActionEvent(10, "L", 0.0, 0.0),
        ActionEvent(10, "B", 1.25, 0.0),
        ActionEvent(10, "R", 0.0, 0.1),
        ActionEvent(20, "YY-2", 0.0, 0.0),
        ActionEvent(20, "L", 0.0, 0.5),
    ]
    assert len(ACTION_ORDER) == 11


def test_insert_yy2_rules_fixes_dedup_at_progress_100_and_periodic_collisions() -> None:
    # Legacy bug: an R/L/RR/LL/BB at progress 98 inserts (100, "YY-2", 0, 0),
    # and then progress=100 (% 4 == 0) failed 2-tuple vs 4-tuple dedup and inserted a second YY-2!
    actions = [
        ActionEvent(10, "L", 0.0, 0.0),   # triggers YY-2 at 12 (which is also 12 % 4 == 0)
        ActionEvent(14, "RR", 0.0, 0.0),  # triggers YY-2 at 16 (already has YY-2 below)
        ActionEvent(16, "YY-2", 0.0, 0.0),
        ActionEvent(98, "R", 0.0, 0.0),   # triggers YY-2 at 100 (also 100 % 4 == 0)
    ]
    out = insert_yy2_rules(actions)

    for target_p in (12, 16, 100):
        yy2_at_p = [e for e in out if e.progress == target_p and e.action == "YY-2"]
        assert len(yy2_at_p) == 1, f"Expected exactly 1 YY-2 at progress {target_p}, got {yy2_at_p}"

    # Verify zero duplicate (progress, "YY-2") pairs across entire 0..100 range
    yy2_progresses = [e.progress for e in out if e.action == "YY-2"]
    assert len(yy2_progresses) == len(set(yy2_progresses))


def test_insert_yy2_rules_strong_b_exclusion_window() -> None:
    # Strong B (duration > 0.5, strict) at progress 20 excludes periodic YY-2 in [20, 25]
    # Weak B (duration == 0.5) at progress 40 does NOT exclude periodic YY-2 at 44!
    actions = [
        ActionEvent(20, "B", 0.51, 0.0),
        ActionEvent(40, "B", 0.5, 0.0),
    ]
    out = insert_yy2_rules(actions)
    yy2_set = {e.progress for e in out if e.action == "YY-2"}

    # 20..25 excluded -> 24 must NOT have periodic YY-2; 28 MUST have periodic YY-2
    assert 24 not in yy2_set
    assert 28 in yy2_set
    assert 16 in yy2_set

    # duration == 0.5 is NOT > 0.5 -> 44 MUST have periodic YY-2
    assert 44 in yy2_set


def test_insert_yy2_rules_does_not_overflow_past_100() -> None:
    out = insert_yy2_rules([ActionEvent(99, "L", 0.0, 0.0), ActionEvent(100, "R", 0.0, 0.0)])
    assert all(e.progress <= 100 for e in out)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("路程 100%", 100),
        ("路程100%", 100),
        ("路程: 100", 100),
        ("路程 0%", 0),
        ("路程 7%", 7),
        ("路程 99%", 99),
        ("路程 101%", -1),
        ("路程 105%", -1),
        ("路程 -1%", -1),
        ("排名 1/8", -1),
        ("", -1),
    ],
)
def test_parse_progress_text_fixes_100_percent_truncation(text: str, expected: int) -> None:
    assert parse_progress_text(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1234 M", 1234),
        ("560M", 560),
        ("距离 80 M", 80),
        ("1234 m", -1),  # uppercase M required
        ("1234", -1),
        ("", -1),
    ],
)
def test_parse_distance_text(text: str, expected: int) -> None:
    assert parse_distance_text(text) == expected


def test_normalize_distance_progress_correction() -> None:
    # Normal progression
    assert normalize_distance_progress(250, -1) == (25, 250)
    assert normalize_distance_progress(285, 250) == (28, 285)

    # Ghost leading digit: previous=250, OCR reads 1270 (delta=1020 > 100) -> strip '1' -> 270 -> progress 27
    assert normalize_distance_progress(1270, 250) == (27, 270)

    # Out-of-bounds > 100_000 or negative -> (-1, -1)
    assert normalize_distance_progress(100_001, 250) == (-1, -1)
    assert normalize_distance_progress(-5, 250) == (-1, -1)


def test_get_actions_for_progress_sorts_by_delay() -> None:
    nav = [
        ActionEvent(10, "R", 0.0, 0.5),
        ActionEvent(10, "L", 0.0, 0.1),
        ActionEvent(11, "B", 1.0, 0.0),
    ]
    matched = get_actions_for_progress(10, nav)
    assert matched == [ActionEvent(10, "L", 0.0, 0.1), ActionEvent(10, "R", 0.0, 0.5)]
    assert get_actions_for_progress(99, nav) == []
    assert get_actions_for_progress(10, None) == []
