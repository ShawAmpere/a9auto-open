"""Non-blocking monotonic priority-queue action scheduler."""

from __future__ import annotations

import heapq
import logging
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from a9auto.domain.models import ActionEvent

logger = logging.getLogger(__name__)


def _invoke_backend_action(backend: Any, action: str, duration: float) -> None:
    """Invoke InputBackend using `dispatch_action` or legacy `dispatch`."""
    dispatch_action = getattr(backend, "dispatch_action", None)
    if callable(dispatch_action):
        dispatch_action(action, duration)
        return
    dispatch = getattr(backend, "dispatch", None)
    if callable(dispatch):
        dispatch(action, duration)
        return
    raise TypeError(
        f"Backend {type(backend).__name__} implements neither dispatch_action nor dispatch"
    )


@dataclass(order=True)
class ScheduledAction:
    """Item queued inside AsyncActionScheduler's min-heap."""

    due_at: float
    seq: int
    event: ActionEvent = field(compare=False)
    tag: str = field(default="", compare=False)


class AsyncActionScheduler:
    """Non-blocking `time.monotonic()` priority-queue action scheduler.

    Replaces the legacy 3-second synchronous blocking `race_worker` loop:
      - Supports arbitrary delays (`delay >= 3.0s` or any non-negative delay).
      - Instant `clear()` drops all pending actions safely.
      - `pause()` / `resume()` freezes pending deadlines during focus loss or pause
        so actions do not burst upon resume.
      - Supports deterministic fake-clock injection (`clock=...`) and synchronous
        `step()` / `run_pending()` execution for fast unit tests.
    """

    def __init__(
        self,
        backend: Any = None,
        *,
        dispatch_fn: Callable[[ActionEvent], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
        dry_run: bool = False,
        start_thread: bool = True,
        poll_interval_s: float = 0.005,
        on_dispatch: Callable[[ActionEvent, float], Any] | None = None,
    ) -> None:
        self._backend = backend
        self._dispatch_fn = dispatch_fn
        self._clock = clock
        self._dry_run = dry_run
        self._poll_interval_s = max(0.001, float(poll_interval_s))
        self._on_dispatch = on_dispatch

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._heap: list[ScheduledAction] = []
        self._seq = 0
        self._paused = False
        self._paused_at: float | None = None
        self._closed = False
        self._dispatched: list[tuple[float, ActionEvent]] = []
        self._thread: threading.Thread | None = None

        if start_thread:
            self.start()

    @property
    def dry_run(self) -> bool:
        return self._dry_run

    @dry_run.setter
    def dry_run(self, value: bool) -> None:
        with self._lock:
            self._dry_run = bool(value)

    @property
    def is_paused(self) -> bool:
        with self._lock:
            return self._paused

    @property
    def pending_count(self) -> int:
        with self._lock:
            return len(self._heap)

    @property
    def dispatched_history(self) -> list[tuple[float, ActionEvent]]:
        with self._lock:
            return list(self._dispatched)

    def start(self) -> None:
        """Start the background scheduler thread if not already running."""
        with self._lock:
            if self._closed:
                raise RuntimeError("Cannot start a closed AsyncActionScheduler")
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run_loop,
                name="a9auto-action-scheduler",
                daemon=True,
            )
            self._thread.start()

    def schedule(
        self,
        event: ActionEvent,
        *,
        delay: float | None = None,
        base_time: float | None = None,
        tag: str = "",
    ) -> ScheduledAction:
        """Enqueue a single ActionEvent without blocking."""
        eff_delay = max(0.0, float(event.delay if delay is None else delay))
        with self._cond:
            if self._closed:
                raise RuntimeError("AsyncActionScheduler is closed")
            now = self._clock() if base_time is None else float(base_time)
            # If currently paused, anchor due_at relative to pause start so resume shifts uniformly
            anchor = self._paused_at if (self._paused and self._paused_at is not None and base_time is None) else now
            self._seq += 1
            item = ScheduledAction(
                due_at=anchor + eff_delay,
                seq=self._seq,
                event=event,
                tag=tag,
            )
            heapq.heappush(self._heap, item)
            self._cond.notify_all()
            return item

    def schedule_many(
        self,
        events: Sequence[ActionEvent],
        *,
        base_time: float | None = None,
        tag: str = "",
    ) -> list[ScheduledAction]:
        """Enqueue multiple ActionEvents sharing the same base timestamp."""
        if not events:
            return []
        with self._cond:
            if self._closed:
                raise RuntimeError("AsyncActionScheduler is closed")
            now = self._clock() if base_time is None else float(base_time)
            anchor = self._paused_at if (self._paused and self._paused_at is not None and base_time is None) else now
            scheduled: list[ScheduledAction] = []
            for event in events:
                eff_delay = max(0.0, float(event.delay))
                self._seq += 1
                item = ScheduledAction(
                    due_at=anchor + eff_delay,
                    seq=self._seq,
                    event=event,
                    tag=tag,
                )
                heapq.heappush(self._heap, item)
                scheduled.append(item)
            self._cond.notify_all()
            return scheduled

    def clear(self) -> int:
        """Immediately cancel all pending actions; returns count removed."""
        with self._cond:
            count = len(self._heap)
            self._heap.clear()
            self._cond.notify_all()
            return count

    def pause(self) -> None:
        """Pause dispatching and freeze pending action deadlines."""
        with self._cond:
            if not self._paused:
                self._paused = True
                self._paused_at = self._clock()
                self._cond.notify_all()

    def resume(self) -> None:
        """Resume dispatching, shifting pending deadlines by elapsed pause duration."""
        with self._cond:
            if self._paused:
                now = self._clock()
                paused_duration = max(0.0, now - (self._paused_at or now))
                if paused_duration > 0.0 and self._heap:
                    for item in self._heap:
                        item.due_at += paused_duration
                    heapq.heapify(self._heap)
                self._paused = False
                self._paused_at = None
                self._cond.notify_all()

    def step(self, now: float | None = None) -> list[ActionEvent]:
        """Synchronously dispatch all currently due actions (ideal for fake-clock tests)."""
        due_items: list[ScheduledAction] = []
        with self._lock:
            if self._paused or self._closed:
                return []
            current = self._clock() if now is None else float(now)
            while self._heap and self._heap[0].due_at <= current + 1e-9:
                due_items.append(heapq.heappop(self._heap))

        dispatched_events: list[ActionEvent] = []
        for item in due_items:
            ts = self._clock() if now is None else float(now)
            self._execute_event(item.event, ts)
            dispatched_events.append(item.event)
        return dispatched_events

    def run_pending(self, now: float | None = None) -> list[ActionEvent]:
        """Alias for `step(now)`."""
        return self.step(now=now)

    def _execute_event(self, event: ActionEvent, timestamp: float) -> None:
        with self._lock:
            self._dispatched.append((timestamp, event))
        try:
            if self._dry_run:
                logger.info(
                    "[DRY-RUN] dispatch progress=%d action=%s duration=%.3f delay=%.3f",
                    event.progress,
                    event.action,
                    event.duration,
                    event.delay,
                )
            elif self._dispatch_fn is not None:
                self._dispatch_fn(event)
            elif self._backend is not None:
                _invoke_backend_action(self._backend, event.action, event.duration)
            if self._on_dispatch is not None:
                self._on_dispatch(event, timestamp)
        except Exception:
            logger.exception("Error dispatching scheduled action %r", event)

    def _run_loop(self) -> None:
        is_monotonic = self._clock is time.monotonic
        while True:
            due_item: ScheduledAction | None = None
            with self._cond:
                if self._closed:
                    return
                if self._paused or not self._heap:
                    self._cond.wait(timeout=0.05)
                    continue
                now = self._clock()
                next_due = self._heap[0].due_at
                remaining = next_due - now
                if remaining <= 1e-6:
                    due_item = heapq.heappop(self._heap)
                else:
                    wait_s = remaining if is_monotonic else min(remaining, self._poll_interval_s)
                    self._cond.wait(timeout=max(0.001, wait_s))
                    continue

            if due_item is not None:
                self._execute_event(due_item.event, self._clock())

    def close(self, *, clear_pending: bool = True, join_timeout: float = 1.0) -> None:
        """Stop the background worker thread and optionally clear pending actions."""
        with self._cond:
            self._closed = True
            if clear_pending:
                self._heap.clear()
            self._cond.notify_all()
            thread = self._thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=join_timeout)

    def __enter__(self) -> AsyncActionScheduler:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()
