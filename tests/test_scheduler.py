"""Offline tests for AsyncActionScheduler: non-blocking delays >= 3s, pause/resume, clear, dry-run."""

from __future__ import annotations

import time

from a9auto.domain.models import ActionEvent
from a9auto.engine.scheduler import AsyncActionScheduler

from conftest import FakeClock, RecordingBackend


def test_scheduler_non_blocking_arbitrary_delays_over_3s() -> None:
    clock = FakeClock(100.0)
    backend = RecordingBackend()
    sched = AsyncActionScheduler(backend=backend, clock=clock, start_thread=False)

    t0 = time.perf_counter()
    sched.schedule(ActionEvent(10, "YY-2", 0.0, 5.5))
    sched.schedule(ActionEvent(10, "L", 0.0, 0.2))
    sched.schedule(ActionEvent(10, "B", 1.5, 3.25))
    elapsed_real = time.perf_counter() - t0
    assert elapsed_real < 0.1, "schedule() must never block"
    assert sched.pending_count == 3

    # Before 0.2s: nothing due
    clock.advance(0.1)
    assert sched.step() == []
    assert backend.calls == []

    # At +0.2s: L fires
    clock.advance(0.1)
    fired = sched.step()
    assert [e.action for e in fired] == ["L"]
    assert backend.calls == [("dispatch_action", ("L", 0.0))]

    # At +3.25s: B fires (proving delay >= 3.0s works without legacy 3s block/drop)
    clock.advance(3.05)
    fired = sched.step()
    assert [e.action for e in fired] == ["B"]
    assert backend.calls[-1] == ("dispatch_action", ("B", 1.5))

    # At +5.5s: YY-2 fires
    clock.advance(2.25)
    fired = sched.step()
    assert [e.action for e in fired] == ["YY-2"]
    assert sched.pending_count == 0
    sched.close()


def test_scheduler_pause_resume_shifts_deadlines_and_prevents_burst() -> None:
    clock = FakeClock(50.0)
    backend = RecordingBackend()
    sched = AsyncActionScheduler(backend=backend, clock=clock, start_thread=False)

    sched.schedule(ActionEvent(20, "L", 0.0, 1.0))  # originally due at 51.0
    clock.advance(0.4)  # now 50.4 (0.6s remaining)
    assert sched.step() == []

    sched.pause()
    assert sched.is_paused is True
    # Advance 10 seconds while paused -> nothing fires!
    clock.advance(10.0)  # now 60.4
    assert sched.step() == []
    assert backend.calls == []

    # Resume at 60.4 -> deadline shifted by +10.0s to 61.0 (0.6s still remaining!)
    sched.resume()
    assert sched.is_paused is False
    assert sched.step() == []  # must NOT burst immediately on resume

    clock.advance(0.5)  # 60.9
    assert sched.step() == []

    clock.advance(0.15)  # 61.05
    fired = sched.step()
    assert [e.action for e in fired] == ["L"]
    sched.close()


def test_scheduler_clear_cancels_all_pending_actions() -> None:
    clock = FakeClock(0.0)
    backend = RecordingBackend()
    sched = AsyncActionScheduler(backend=backend, clock=clock, start_thread=False)

    sched.schedule_many(
        [
            ActionEvent(10, "L", 0.0, 1.0),
            ActionEvent(10, "R", 0.0, 2.0),
            ActionEvent(10, "B", 1.0, 4.0),
        ]
    )
    assert sched.pending_count == 3
    removed = sched.clear()
    assert removed == 3
    assert sched.pending_count == 0

    clock.advance(10.0)
    assert sched.step() == []
    assert backend.calls == []
    sched.close()


def test_scheduler_dry_run_never_invokes_backend() -> None:
    clock = FakeClock(10.0)
    backend = RecordingBackend()
    logged: list[ActionEvent] = []
    sched = AsyncActionScheduler(
        backend=backend,
        clock=clock,
        dry_run=True,
        start_thread=False,
        on_dispatch=lambda ev, ts: logged.append(ev),
    )

    sched.schedule(ActionEvent(5, "B", 2.0, 0.5))
    clock.advance(0.5)
    fired = sched.step()
    assert len(fired) == 1
    assert len(logged) == 1
    assert backend.calls == [], "Dry-run scheduler must never call backend"
    sched.close()


def test_scheduler_background_thread_dispatches_in_order() -> None:
    backend = RecordingBackend()
    with AsyncActionScheduler(backend=backend, start_thread=True, poll_interval_s=0.005) as sched:
        sched.schedule(ActionEvent(1, "R", 0.0, 0.05))
        sched.schedule(ActionEvent(1, "L", 0.0, 0.01))
        deadline = time.monotonic() + 1.0
        while len(backend.calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)

    assert [c[1][0] for c in backend.calls] == ["L", "R"]
