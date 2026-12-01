"""Shared offline test fixtures and deterministic fakes for a9auto-open."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Sequence

import pytest


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
TRACKS_DIR = DATA_DIR / "tracks"
RULES_DIR = DATA_DIR / "rules"
TEMPLATES_DIR = DATA_DIR / "templates"


class FakeClock:
    """Deterministic monotonic clock for scheduler, tracker, and race tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now: float = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.now += float(seconds)


class FakeGameWindow:
    """Minimal controllable window stub for ForegroundWindowGuard tests."""

    def __init__(self, focused: bool = True) -> None:
        self._focused = focused
        self.foreground_checks = 0
        self.activate_calls = 0

    @property
    def focused(self) -> bool:
        return self._focused

    @focused.setter
    def focused(self, value: bool) -> None:
        self._focused = bool(value)

    def is_foreground(self) -> bool:
        self.foreground_checks += 1
        return self._focused

    def activate(self) -> bool:
        self.activate_calls += 1
        return True


class RecordingBackend:
    """Simple synchronous InputBackend test double recording every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.held: set[str] = set()
        self.release_all_count: int = 0
        self.closed: bool = False

    def press(self, button: str) -> None:
        self.held.add(button)
        self.calls.append(("press", button))

    def release(self, button: str) -> None:
        self.held.discard(button)
        self.calls.append(("release", button))

    def press_group(
        self,
        buttons: Sequence[str],
        hold_s: float = 0.13,
        gap_s: float = 0.1,
    ) -> None:
        self.calls.append(("press_group", (tuple(buttons), hold_s, gap_s)))

    def dispatch_action(self, action: str, duration: float | None = None) -> None:
        self.calls.append(("dispatch_action", (action, duration)))

    def release_all(self) -> None:
        self.held.clear()
        self.release_all_count += 1
        self.calls.append(("release_all", None))

    def close(self) -> None:
        self.closed = True
        self.calls.append(("close", None))


@pytest.fixture
def project_root() -> Path:
    return PROJECT_ROOT


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock(1000.0)
