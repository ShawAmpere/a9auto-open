"""ForegroundWindowGuard: strict focus-aware circuit breaker around any InputBackend.

Safety invariants:
1. BEFORE every press, release, press_group, and dispatch_action call, checks
   `window.is_foreground()`.
2. A background focus watcher polls `window.is_foreground()` at a short interval.
3. The instant the game loses foreground focus, all outgoing inputs are blocked,
   `inner.release_all()` is called immediately (zero stuck keys / zero stray XInput
   leaking into browsers, Steam Desktop, UWP apps, or editors), and the
   `on_focus_change(False)` callback is emitted.
4. When focus returns, resumes cleanly and emits `on_focus_change(True)` — NEVER
   steals focus or calls `SetForegroundWindow`.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, Sequence

from .base import DEFAULT_GAP_S, DEFAULT_HOLD_S, InputBackend, resolve_pc_action

logger = logging.getLogger(__name__)


class ForegroundWindowGuard(InputBackend):
    """Wraps any InputBackend to block all input whenever the game window is unfocused."""

    def __init__(
        self,
        inner: InputBackend,
        window: Any,
        *,
        poll_interval_s: float = 0.05,
        on_focus_change: Callable[[bool], None] | None = None,
        start_watcher: bool = True,
    ) -> None:
        self.inner = inner
        self.window = window
        self.poll_interval_s = max(0.005, float(poll_interval_s))
        self._on_focus_change = on_focus_change

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._focus_lost_event = threading.Event()
        self._watcher_thread: threading.Thread | None = None

        self._focused: bool = self._query_foreground()
        if not self._focused:
            self._focus_lost_event.set()
        self.blocked_count: int = 0
        self.focus_loss_count: int = 0
        self._closed = False

        if start_watcher:
            self.start()

    @property
    def is_focused(self) -> bool:
        with self._lock:
            return self._focused

    @property
    def is_paused(self) -> bool:
        """True whenever input is currently paused due to lost foreground focus."""
        with self._lock:
            return not self._focused

    def _query_foreground(self) -> bool:
        try:
            return bool(self.window.is_foreground())
        except Exception as exc:
            logger.warning("window.is_foreground() raised error; treating as unfocused: %s", exc)
            return False

    def _handle_focus_state(self, now_focused: bool, *, force_release_when_unfocused: bool = False) -> bool:
        callback_arg: bool | None = None
        should_release = False

        with self._lock:
            prev = self._focused
            if not now_focused:
                self._focus_lost_event.set()
                if prev:
                    self._focused = False
                    self.focus_loss_count += 1
                    should_release = True
                    callback_arg = False
                elif force_release_when_unfocused:
                    should_release = True
            else:
                self._focus_lost_event.clear()
                if not prev:
                    self._focused = True
                    callback_arg = True

        if should_release:
            logger.info("Game window lost foreground focus; releasing all virtual gamepad inputs")
            try:
                self.inner.release_all()
            except Exception as exc:
                logger.warning("inner.release_all() failed on focus loss: %s", exc)

        if callback_arg is not None and self._on_focus_change is not None:
            try:
                self._on_focus_change(callback_arg)
            except Exception as exc:
                logger.warning("on_focus_change(%s) callback error: %s", callback_arg, exc)

        return now_focused

    def _ensure_foreground(self) -> bool:
        now_focused = self._query_foreground()
        if not now_focused:
            with self._lock:
                self.blocked_count += 1
            self._handle_focus_state(False, force_release_when_unfocused=True)
            return False
        self._handle_focus_state(True)
        return True

    def start(self) -> None:
        """Start the background foreground-focus watcher daemon thread."""
        with self._lock:
            if self._watcher_thread is not None and self._watcher_thread.is_alive():
                return
            self._stop_event.clear()
            self._watcher_thread = threading.Thread(
                target=self._watch_loop,
                name="a9auto-focus-guard",
                daemon=True,
            )
            self._watcher_thread.start()

    def stop(self) -> None:
        """Stop the background watcher thread (does not close `inner`)."""
        self._stop_event.set()
        thread = self._watcher_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(1.0, self.poll_interval_s * 5))
        self._watcher_thread = None

    def _watch_loop(self) -> None:
        while not self._stop_event.is_set():
            now_focused = self._query_foreground()
            self._handle_focus_state(now_focused)
            self._stop_event.wait(timeout=self.poll_interval_s)

    def press(self, button: str) -> None:
        if not self._ensure_foreground():
            return
        self.inner.press(button)

    def release(self, button: str) -> None:
        if not self._ensure_foreground():
            return
        self.inner.release(button)

    def press_group(
        self,
        buttons: Sequence[str],
        hold_s: float = DEFAULT_HOLD_S,
        gap_s: float = DEFAULT_GAP_S,
    ) -> None:
        if not self._ensure_foreground():
            return
        btn_list = list(buttons)
        if not btn_list:
            return
        # If hold/gap are zero or inner is a dry-run recorder, check focus once and delegate
        # when timing is negligible; otherwise guard every button step & hold interval.
        if hold_s <= 0 and gap_s <= 0:
            self.inner.press_group(btn_list, hold_s=hold_s, gap_s=gap_s)
            return

        for idx, btn in enumerate(btn_list):
            if not self._ensure_foreground():
                return
            self.inner.press(btn)
            if not self._wait_while_focused(hold_s):
                return
            if not self._ensure_foreground():
                return
            self.inner.release(btn)
            if idx + 1 < len(btn_list) and gap_s > 0:
                if not self._wait_while_focused(gap_s):
                    return

    def _wait_while_focused(self, duration_s: float) -> bool:
        """Sleep up to `duration_s` in short slices, aborting & releasing immediately if focus drops."""
        deadline = time.monotonic() + float(duration_s)
        while True:
            if not self._ensure_foreground():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            step = min(remaining, self.poll_interval_s)
            if self._focus_lost_event.wait(timeout=step):
                self._handle_focus_state(False, force_release_when_unfocused=True)
                return False

    def dispatch_action(self, action: str, duration: float | None = None) -> None:
        if not self._ensure_foreground():
            return
        spec = resolve_pc_action(action, duration)
        if spec is None:
            return
        self.press_group(spec.buttons, hold_s=spec.hold_s, gap_s=spec.gap_s)

    def release_all(self) -> None:
        """Always forward `release_all()` regardless of foreground focus state."""
        self.inner.release_all()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        self.stop()
        try:
            self.inner.release_all()
        finally:
            self.inner.close()
