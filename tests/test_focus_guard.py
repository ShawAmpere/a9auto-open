"""Offline safety tests: ForegroundWindowGuard, SpendGuard, DryRunBackend, KillSwitch."""

from __future__ import annotations

import threading
import time

import pytest

from a9auto.engine.actions import ActionContext, handle_confirm_buy, ticket_decision
from a9auto.input.base import (
    BB_HOLD_S,
    DEFAULT_GAP_S,
    DEFAULT_HOLD_S,
    PC_ACTION_MAP,
    YY1_GAP_S,
    DryRunBackend,
    resolve_pc_action,
)
from a9auto.input.guard import ForegroundWindowGuard
from a9auto.input.hotkey import KillSwitch
from a9auto.input.spend_guard import SpendBlockedError, SpendGuard

from conftest import FakeGameWindow, RecordingBackend


def test_foreground_window_guard_blocks_input_and_releases_all_on_focus_loss() -> None:
    window = FakeGameWindow(focused=True)
    inner = RecordingBackend()
    focus_events: list[bool] = []

    guard = ForegroundWindowGuard(
        inner,
        window,
        poll_interval_s=0.01,
        on_focus_change=focus_events.append,
        start_watcher=False,
    )

    # Focused -> presses pass through
    guard.press("A")
    guard.release("A")
    assert inner.calls == [("press", "A"), ("release", "A")]
    assert guard.is_focused is True
    assert guard.blocked_count == 0

    # Lose focus -> immediately blocks outgoing input and calls inner.release_all()
    window.focused = False
    guard.press("X")
    guard.dispatch_action("L")
    guard.press_group(["A", "B"], hold_s=0.01, gap_s=0.01)

    assert guard.is_focused is False
    assert guard.is_paused is True
    assert guard.blocked_count == 3
    assert inner.release_all_count >= 1
    assert all(kind != "press" or arg != "X" for kind, arg in inner.calls)
    assert focus_events == [False]
    assert window.activate_calls == 0, "Focus guard must NEVER steal foreground focus"

    # Focus returns -> resumes cleanly without stealing focus
    window.focused = True
    guard.press("B")
    assert guard.is_focused is True
    assert focus_events == [False, True]
    assert inner.calls[-1] == ("press", "B")
    assert window.activate_calls == 0
    guard.close()


def test_foreground_window_guard_watcher_releases_all_when_focus_lost_while_idle() -> None:
    window = FakeGameWindow(focused=True)
    inner = RecordingBackend()
    focus_changed = threading.Event()
    transitions: list[bool] = []

    def on_change(focused: bool) -> None:
        transitions.append(focused)
        focus_changed.set()

    guard = ForegroundWindowGuard(
        inner,
        window,
        poll_interval_s=0.01,
        on_focus_change=on_change,
        start_watcher=True,
    )
    try:
        guard.press("X")
        assert "X" in inner.held

        # User alt-tabs away while button is held -> background watcher must call release_all()!
        window.focused = False
        assert focus_changed.wait(timeout=0.5), "Background focus watcher did not detect focus loss"
        assert transitions[0] is False
        assert inner.release_all_count >= 1
        assert inner.held == set()
        assert window.activate_calls == 0
    finally:
        guard.close()


def test_foreground_window_guard_aborts_long_hold_mid_action() -> None:
    window = FakeGameWindow(focused=True)
    inner = RecordingBackend()
    guard = ForegroundWindowGuard(inner, window, poll_interval_s=0.01, start_watcher=True)
    try:
        def drop_focus_soon() -> None:
            time.sleep(0.03)
            window.focused = False

        t = threading.Thread(target=drop_focus_soon, daemon=True)
        t.start()
        t0 = time.monotonic()
        guard.dispatch_action("B", duration=2.0)  # long drift hold
        elapsed = time.monotonic() - t0
        t.join(timeout=1.0)

        assert elapsed < 0.5, f"Expected mid-hold abort on focus loss, took {elapsed:.3f}s"
        assert inner.release_all_count >= 1
        assert inner.held == set()
    finally:
        guard.close()


def test_spend_guard_blocks_blue_coin_by_default_and_enforces_cap() -> None:
    blocked_log = []
    guard = SpendGuard(on_block=blocked_log.append)
    assert guard.allow_premium_spend is False
    assert guard.authorize_spend("confirm_buy_blue_coin", cost=50) is False
    assert len(blocked_log) == 1
    assert blocked_log[0].block_cause == "allow_premium_spend_disabled"

    with pytest.raises(SpendBlockedError):
        guard.require_spend_allowed("buy_ticket", cost=50)

    # Integration with engine.actions.handle_confirm_buy & ticket_decision
    backend = RecordingBackend()
    ctx = ActionContext(backend=backend, spend_guard=guard, sleep_fn=lambda _: None)
    outcome = handle_confirm_buy(ctx=ctx, reason="confirm_buy_popup", cost=50, allow_confirm_if_authorized=True)
    assert outcome["action"] == "rejected" and outcome["authorized"] is False
    assert backend.calls[-1][0] == "press_group"
    assert backend.calls[-1][1][0] == ("B", "B", "B")

    t_dec = ticket_decision(config={"蓝币寻车": True}, spend_guard=guard)
    assert t_dec.action == "blocked_by_spend_guard"

    # Explicit opt-in with session cap
    opt_in = SpendGuard(allow_premium_spend=True, max_session_spends=2)
    assert opt_in.authorize_spend("buy_ticket", cost=50) is True
    assert opt_in.authorize_spend("buy_ticket", cost=50) is True
    assert opt_in.authorize_spend("buy_ticket", cost=50) is False  # cap hit!
    assert opt_in.summary()["remaining_session_spends"] == 0
    assert opt_in.summary()["total_cost"] == 100


def test_dry_run_backend_records_actions_without_hardware_emission() -> None:
    dry = DryRunBackend()
    dry.press("A")
    dry.release("A")
    dry.press_group(["DPAD_LEFT", "DPAD_RIGHT"], hold_s=0.1, gap_s=0.05)
    dry.dispatch_action("B", duration=1.75)
    dry.dispatch_action("BB")
    dry.dispatch_action("YY-1")
    dry.dispatch_action("L")
    dry.dispatch_action("RR")
    dry.close()

    assert dry.closed is True
    assert dry.pressed_buttons == set()

    dispatched = {e.action: e for e in dry.events if e.kind == "dispatch_action"}
    assert dispatched["B"].buttons == ("X",) and dispatched["B"].hold_s == 1.75
    assert dispatched["BB"].buttons == ("X", "X") and dispatched["BB"].hold_s == BB_HOLD_S
    assert dispatched["YY-1"].buttons == ("A", "A") and dispatched["YY-1"].gap_s == YY1_GAP_S
    assert dispatched["L"].buttons == ("DPAD_LEFT",) and dispatched["L"].hold_s == DEFAULT_HOLD_S
    assert dispatched["RR"].buttons == ("DPAD_RIGHT", "DPAD_RIGHT") and dispatched["RR"].gap_s == DEFAULT_GAP_S

    # Verify full PC_ACTION_MAP resolution
    for act in PC_ACTION_MAP:
        spec = resolve_pc_action(act, duration=0.9 if act == "B" else None)
        assert spec is not None and spec.buttons == PC_ACTION_MAP[act]


def test_kill_switch_triggers_release_all_via_hotkey_and_atexit() -> None:
    backend = RecordingBackend()
    backend.press("X")
    triggered = threading.Event()
    key_down = {"state": False}

    ks = KillSwitch(
        on_trigger=triggered.set,
        backend=backend,
        hotkey="F12",
        poll_interval_s=0.01,
        register_atexit=False,
        register_signals=False,
        key_state_provider=lambda _vk: key_down["state"],
    )
    ks.start()
    try:
        assert ks.is_triggered is False
        key_down["state"] = True
        assert triggered.wait(timeout=0.5), "KillSwitch did not trigger on F12 press"
        assert ks.is_triggered is True
        assert backend.release_all_count >= 1
        assert backend.held == set()

        # Reset & verify atexit hook also guarantees release_all()
        ks.reset()
        assert ks.is_triggered is False
        backend.press("A")
        ks._atexit_release()
        assert backend.held == set()
        assert backend.release_all_count >= 2
    finally:
        ks.stop()


def test_vigem_setup_guidance_granular_driver_and_vgamepad_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins
    import sys
    from a9auto.input import vigem

    monkeypatch.setattr(vigem.sys, "platform", "win32")

    # Case 1: Driver present, vgamepad missing
    monkeypatch.setattr(vigem, "_detect_vigem_driver", lambda: True)
    monkeypatch.setitem(sys.modules, "vgamepad", None)
    real_import = builtins.__import__

    def _block_vgamepad(name, *args, **kwargs):
        if name == "vgamepad":
            raise ImportError("vgamepad missing")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_vgamepad)
    g_missing_pkg = vigem.get_vigem_setup_guidance()
    assert g_missing_pkg["installed"] is False
    assert g_missing_pkg["driver_installed"] is True
    assert g_missing_pkg["vgamepad_installed"] is False
    assert "vgamepad" in g_missing_pkg["message"]
    assert "download_url" in g_missing_pkg
    assert "installer_path" in g_missing_pkg

    # Case 2: Both driver and vgamepad present
    monkeypatch.setattr(builtins, "__import__", real_import)
    monkeypatch.setitem(sys.modules, "vgamepad", object())
    g_ready = vigem.get_vigem_setup_guidance()
    assert g_ready["installed"] is True
    assert g_ready["driver_installed"] is True
    assert g_ready["vgamepad_installed"] is True

    # Case 3: Driver missing, vgamepad present
    monkeypatch.setattr(vigem, "_detect_vigem_driver", lambda: False)
    g_no_driver = vigem.get_vigem_setup_guidance()
    assert g_no_driver["installed"] is False
    assert g_no_driver["driver_installed"] is False
    assert g_no_driver["vgamepad_installed"] is True
