"""InputBackend protocol/ABC, PC Xbox button action mapping, and DryRunBackend."""

from __future__ import annotations

import logging
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

logger = logging.getLogger(__name__)

DEFAULT_HOLD_S: float = 0.13
DEFAULT_GAP_S: float = 0.1
BB_HOLD_S: float = 0.08
YY1_GAP_S: float = 0.7

# Pure Windows PC Xbox 360 (XInput) action mapping derived from verified PC race chain.
PC_ACTION_MAP: dict[str, tuple[str, ...]] = {
    "B": ("X",),
    "BB": ("X", "X"),
    "X": ("A",),
    "Y": ("A",),
    "YY-1": ("A", "A"),
    "YY-2": ("A", "A"),
    "YY-3": ("A", "A"),
    "L": ("DPAD_LEFT",),
    "LL": ("DPAD_LEFT", "DPAD_LEFT"),
    "R": ("DPAD_RIGHT",),
    "RR": ("DPAD_RIGHT", "DPAD_RIGHT"),
}


@dataclass(frozen=True)
class ActionSpec:
    """Resolved button sequence and hold/gap timing for a PC race action."""

    action: str
    buttons: tuple[str, ...]
    hold_s: float
    gap_s: float


def resolve_pc_action(action: str, duration: float | None = None) -> ActionSpec | None:
    """Translate a route action token into PC Xbox 360 buttons and hold/gap durations.

    Mapping rules:
      - B / BB -> X / (X, X)
      - X / Y / YY-1 / YY-2 / YY-3 -> A / (A, A)
      - L / LL -> DPAD_LEFT / (DPAD_LEFT, DPAD_LEFT)
      - R / RR -> DPAD_RIGHT / (DPAD_RIGHT, DPAD_RIGHT)
      - Hold: `B` -> `duration` (or `DEFAULT_HOLD_S` if None), `BB` -> `0.08`, default -> `0.13`
      - Gap: `YY-1` -> `0.7`, default -> `0.1`
    """
    buttons = PC_ACTION_MAP.get(action)
    if buttons is None:
        return None
    if action == "B":
        hold_s = float(duration) if duration is not None else DEFAULT_HOLD_S
    elif action == "BB":
        hold_s = BB_HOLD_S
    else:
        hold_s = DEFAULT_HOLD_S
    gap_s = YY1_GAP_S if action == "YY-1" else DEFAULT_GAP_S
    return ActionSpec(action=action, buttons=buttons, hold_s=hold_s, gap_s=gap_s)


@runtime_checkable
class InputBackendProtocol(Protocol):
    """Structural protocol for all input backends and safety wrappers."""

    def press(self, button: str) -> None: ...

    def release(self, button: str) -> None: ...

    def press_group(
        self,
        buttons: Sequence[str],
        hold_s: float = DEFAULT_HOLD_S,
        gap_s: float = DEFAULT_GAP_S,
    ) -> None: ...

    def dispatch_action(self, action: str, duration: float | None = None) -> None: ...

    def release_all(self) -> None: ...

    def close(self) -> None: ...


class InputBackend(ABC):
    """Abstract base class for Windows PC virtual gamepad backends and wrappers."""

    @abstractmethod
    def press(self, button: str) -> None:
        """Press and hold a single button."""

    @abstractmethod
    def release(self, button: str) -> None:
        """Release a single button."""

    @abstractmethod
    def press_group(
        self,
        buttons: Sequence[str],
        hold_s: float = DEFAULT_HOLD_S,
        gap_s: float = DEFAULT_GAP_S,
    ) -> None:
        """Press a sequence of buttons, holding each for `hold_s` with `gap_s` between them."""

    def dispatch_action(self, action: str, duration: float | None = None) -> None:
        """Resolve a high-level race action token and emit its button sequence."""
        spec = resolve_pc_action(action, duration)
        if spec is None:
            logger.debug("Ignoring unknown action token: %r", action)
            return
        self.press_group(spec.buttons, hold_s=spec.hold_s, gap_s=spec.gap_s)

    def dispatch(self, action: str, duration: float | None = None) -> None:
        """Alias for `dispatch_action`."""
        self.dispatch_action(action, duration)

    @abstractmethod
    def release_all(self) -> None:
        """Immediately release all held buttons/axes."""

    @abstractmethod
    def close(self) -> None:
        """Release all inputs and tear down backend resources."""

    def __enter__(self) -> InputBackend:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


@dataclass(frozen=True)
class RecordedInputEvent:
    """Single dry-run recorded input event."""

    timestamp: float
    kind: str  # "press", "release", "press_group", "dispatch_action", "release_all", "close"
    buttons: tuple[str, ...] = ()
    action: str | None = None
    hold_s: float | None = None
    gap_s: float | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class DryRunBackend(InputBackend):
    """No-op input backend that logs and records every intended action without touching any driver."""

    def __init__(
        self,
        *,
        on_event: Callable[[RecordedInputEvent], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        simulate_timing: bool = False,
        max_events: int = 5000,
    ) -> None:
        self._on_event = on_event
        self._clock = clock
        self._simulate_timing = simulate_timing
        self._max_events = max_events
        self._lock = threading.Lock()
        self.events: list[RecordedInputEvent] = []
        self.pressed_buttons: set[str] = set()
        self.closed: bool = False

    def _record(self, event: RecordedInputEvent) -> None:
        with self._lock:
            self.events.append(event)
            if self._max_events > 0 and len(self.events) > self._max_events:
                del self.events[: len(self.events) - self._max_events]
        logger.info(
            "[DRY-RUN] %s action=%s buttons=%s hold=%s gap=%s",
            event.kind,
            event.action,
            event.buttons,
            event.hold_s,
            event.gap_s,
        )
        if self._on_event is not None:
            self._on_event(event)

    def press(self, button: str) -> None:
        with self._lock:
            self.pressed_buttons.add(button)
        self._record(RecordedInputEvent(timestamp=self._clock(), kind="press", buttons=(button,)))

    def release(self, button: str) -> None:
        with self._lock:
            self.pressed_buttons.discard(button)
        self._record(RecordedInputEvent(timestamp=self._clock(), kind="release", buttons=(button,)))

    def press_group(
        self,
        buttons: Sequence[str],
        hold_s: float = DEFAULT_HOLD_S,
        gap_s: float = DEFAULT_GAP_S,
    ) -> None:
        btn_tuple = tuple(buttons)
        self._record(
            RecordedInputEvent(
                timestamp=self._clock(),
                kind="press_group",
                buttons=btn_tuple,
                hold_s=float(hold_s),
                gap_s=float(gap_s),
            )
        )
        if self._simulate_timing:
            for idx, _ in enumerate(btn_tuple):
                if hold_s > 0:
                    time.sleep(hold_s)
                if idx + 1 < len(btn_tuple) and gap_s > 0:
                    time.sleep(gap_s)

    def dispatch_action(self, action: str, duration: float | None = None) -> None:
        spec = resolve_pc_action(action, duration)
        if spec is None:
            logger.debug("[DRY-RUN] ignoring unknown action=%r", action)
            return
        self._record(
            RecordedInputEvent(
                timestamp=self._clock(),
                kind="dispatch_action",
                action=spec.action,
                buttons=spec.buttons,
                hold_s=spec.hold_s,
                gap_s=spec.gap_s,
            )
        )

    def release_all(self) -> None:
        with self._lock:
            self.pressed_buttons.clear()
        self._record(RecordedInputEvent(timestamp=self._clock(), kind="release_all"))

    def close(self) -> None:
        self.release_all()
        self.closed = True
        self._record(RecordedInputEvent(timestamp=self._clock(), kind="close"))

    def clear_events(self) -> None:
        with self._lock:
            self.events.clear()
