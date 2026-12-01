"""Global emergency-stop KillSwitch hotkey (default F12) and process-exit release hook."""

from __future__ import annotations

import atexit
import logging
import signal
import sys
import threading
from typing import Any, Callable

from .base import InputBackend

logger = logging.getLogger(__name__)

# Common Windows Virtual-Key codes for global kill-switch hotkeys.
VK_CODES: dict[str, int] = {
    "F1": 0x70,
    "F2": 0x71,
    "F3": 0x72,
    "F4": 0x73,
    "F5": 0x74,
    "F6": 0x75,
    "F7": 0x76,
    "F8": 0x77,
    "F9": 0x78,
    "F10": 0x79,
    "F11": 0x7A,
    "F12": 0x7B,
    "PAUSE": 0x13,
    "SCROLL": 0x91,
    "END": 0x23,
    "ESC": 0x1B,
}


def _resolve_vk(hotkey: str | int) -> int:
    if isinstance(hotkey, int):
        return hotkey
    key = hotkey.strip().upper()
    if key in VK_CODES:
        return VK_CODES[key]
    raise ValueError(f"Unsupported kill-switch hotkey {hotkey!r}; valid keys: {', '.join(sorted(VK_CODES))}")


def _default_win32_key_pressed(vk_code: int) -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        state = ctypes.windll.user32.GetAsyncKeyState(int(vk_code))
        return bool(state & 0x8000)
    except Exception:
        return False


class KillSwitch:
    """Global emergency stop hotkey + atexit/signal safety hook that always calls `release_all()`.

    Uses low-overhead edge-triggered Win32 `GetAsyncKeyState` polling by default
    (works even across elevation boundaries and avoids RegisterHotKey conflicts),
    and accepts an injectable `key_state_provider` for deterministic offline tests.
    """

    def __init__(
        self,
        on_trigger: Callable[[], None] | None = None,
        *,
        backend: InputBackend | None = None,
        hotkey: str | int = "F12",
        poll_interval_s: float = 0.05,
        register_atexit: bool = True,
        register_signals: bool = False,
        key_state_provider: Callable[[int], bool] | None = None,
    ) -> None:
        self.hotkey = hotkey
        self.vk_code = _resolve_vk(hotkey)
        self.poll_interval_s = max(0.005, float(poll_interval_s))
        self._backend = backend
        self._on_trigger = on_trigger
        self._key_state_provider = key_state_provider or _default_win32_key_pressed

        self._lock = threading.Lock()
        self._triggered_event = threading.Event()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.trigger_reason: str | None = None
        self._atexit_registered = False
        self._prev_sigint: Any = None
        self._prev_sigterm: Any = None
        self._signals_registered = False

        if register_atexit:
            atexit.register(self._atexit_release)
            self._atexit_registered = True

        if register_signals:
            self._install_signal_handlers()

    @property
    def is_triggered(self) -> bool:
        return self._triggered_event.is_set()

    def set_backend(self, backend: InputBackend | None) -> None:
        with self._lock:
            self._backend = backend

    def _release_backend_safely(self) -> None:
        with self._lock:
            backend = self._backend
        if backend is not None:
            try:
                backend.release_all()
            except Exception as exc:
                logger.warning("KillSwitch release_all() failed: %s", exc)

    def _atexit_release(self) -> None:
        self._release_backend_safely()

    def _install_signal_handlers(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        try:
            self._prev_sigint = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, self._signal_handler)
            if hasattr(signal, "SIGTERM"):
                self._prev_sigterm = signal.getsignal(signal.SIGTERM)
                signal.signal(signal.SIGTERM, self._signal_handler)
            self._signals_registered = True
        except Exception as exc:
            logger.debug("Unable to register KillSwitch signal handlers: %s", exc)

    def _signal_handler(self, signum: int, frame: Any) -> None:
        self.trigger(reason=f"signal:{signum}")
        prev = self._prev_sigint if signum == signal.SIGINT else self._prev_sigterm
        if callable(prev):
            prev(signum, frame)
        elif signum == signal.SIGINT:
            raise KeyboardInterrupt

    def trigger(self, reason: str = "hotkey") -> None:
        """Trigger emergency stop: always release all gamepad inputs and invoke callback."""
        first_trigger = False
        with self._lock:
            if not self._triggered_event.is_set():
                self._triggered_event.set()
                self.trigger_reason = reason
                first_trigger = True

        # Always release all inputs even on repeated triggers for fail-safe guarantees.
        self._release_backend_safely()

        if first_trigger:
            logger.warning("Emergency KillSwitch triggered (reason=%s, hotkey=%s)", reason, self.hotkey)
            if self._on_trigger is not None:
                try:
                    self._on_trigger()
                except Exception as exc:
                    logger.warning("KillSwitch on_trigger callback error: %s", exc)

    def reset(self) -> None:
        """Re-arm the KillSwitch after the operator clears an emergency stop."""
        with self._lock:
            self._triggered_event.clear()
            self.trigger_reason = None

    def start(self) -> None:
        """Start monitoring the global emergency-stop hotkey on a daemon thread."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._poll_loop,
                name="a9auto-kill-switch",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        """Stop hotkey monitoring and unregister exit hooks."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(1.0, self.poll_interval_s * 5))
        self._thread = None
        if self._atexit_registered:
            try:
                atexit.unregister(self._atexit_release)
            except Exception:
                pass
            self._atexit_registered = False
        if self._signals_registered and threading.current_thread() is threading.main_thread():
            try:
                if self._prev_sigint is not None:
                    signal.signal(signal.SIGINT, self._prev_sigint)
                if self._prev_sigterm is not None and hasattr(signal, "SIGTERM"):
                    signal.signal(signal.SIGTERM, self._prev_sigterm)
            except Exception:
                pass
            self._signals_registered = False

    def _poll_loop(self) -> None:
        was_down = False
        while not self._stop_event.is_set():
            try:
                is_down = bool(self._key_state_provider(self.vk_code))
            except Exception:
                is_down = False
            if is_down and not was_down:
                self.trigger(reason=f"hotkey:{self.hotkey}")
            was_down = is_down
            self._stop_event.wait(timeout=self.poll_interval_s)
