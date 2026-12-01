"""ViGEmBus virtual Xbox 360 gamepad backend and driver setup diagnostics."""

from __future__ import annotations

import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any, Sequence

from .base import DEFAULT_GAP_S, DEFAULT_HOLD_S, InputBackend

logger = logging.getLogger(__name__)

VIGEM_DOWNLOAD_URL = "https://github.com/nefarius/ViGEmBus/releases"

# Canonical button aliases -> XUSB_BUTTON enum attribute name in vgamepad.
_XUSB_BUTTON_ATTRS: dict[str, str] = {
    "A": "XUSB_GAMEPAD_A",
    "B": "XUSB_GAMEPAD_B",
    "X": "XUSB_GAMEPAD_X",
    "Y": "XUSB_GAMEPAD_Y",
    "DPAD_UP": "XUSB_GAMEPAD_DPAD_UP",
    "DPAD_DOWN": "XUSB_GAMEPAD_DPAD_DOWN",
    "DPAD_LEFT": "XUSB_GAMEPAD_DPAD_LEFT",
    "DPAD_RIGHT": "XUSB_GAMEPAD_DPAD_RIGHT",
    "LB": "XUSB_GAMEPAD_LEFT_SHOULDER",
    "L": "XUSB_GAMEPAD_LEFT_SHOULDER",
    "RB": "XUSB_GAMEPAD_RIGHT_SHOULDER",
    "R": "XUSB_GAMEPAD_RIGHT_SHOULDER",
    "START": "XUSB_GAMEPAD_START",
    "PLUS": "XUSB_GAMEPAD_START",
    "BACK": "XUSB_GAMEPAD_BACK",
    "MINUS": "XUSB_GAMEPAD_BACK",
    "LS": "XUSB_GAMEPAD_LEFT_THUMB",
    "LCLICK": "XUSB_GAMEPAD_LEFT_THUMB",
    "RS": "XUSB_GAMEPAD_RIGHT_THUMB",
    "RCLICK": "XUSB_GAMEPAD_RIGHT_THUMB",
    "GUIDE": "XUSB_GAMEPAD_GUIDE",
    "HOME": "XUSB_GAMEPAD_GUIDE",
}

_TRIGGER_BUTTONS = {
    "LT": "left",
    "ZL": "left",
    "RT": "right",
    "ZR": "right",
}

_STICK_BUTTONS: dict[str, tuple[str, float, float]] = {
    "LSTICK_UP": ("left", 0.0, 1.0),
    "LSTICK_DOWN": ("left", 0.0, -1.0),
    "LSTICK_LEFT": ("left", -1.0, 0.0),
    "LSTICK_RIGHT": ("left", 1.0, 0.0),
    "RSTICK_UP": ("right", 0.0, 1.0),
    "RSTICK_DOWN": ("right", 0.0, -1.0),
    "RSTICK_LEFT": ("right", -1.0, 0.0),
    "RSTICK_RIGHT": ("right", 1.0, 0.0),
}


def locate_vigem_installer(search_dirs: Sequence[Path | str] | None = None) -> Path | None:
    """Locate a local ViGEmBus installer executable/MSI if present on disk."""
    candidates: list[Path] = []
    if search_dirs is not None:
        candidates.extend(Path(d) for d in search_dirs)
    else:
        cwd = Path.cwd()
        candidates.extend(
            [
                cwd / "drivers",
                cwd / "installers",
                cwd,
                Path.home() / "Downloads",
            ]
        )
        try:
            import importlib.util

            spec = importlib.util.find_spec("vgamepad")
            if spec and spec.origin:
                candidates.append(Path(spec.origin).resolve().parent)
        except Exception:
            pass

    patterns = ("ViGEmBus*Setup*.exe", "ViGEmBus*.exe", "ViGEmBus*.msi")
    for directory in candidates:
        if not directory.is_dir():
            continue
        for pattern in patterns:
            matches = sorted(directory.glob(pattern))
            if matches:
                return matches[-1]
    return None


def _detect_vigem_driver() -> bool:
    """Return True iff the Windows ViGEmBus kernel driver is present."""
    if sys.platform != "win32":
        return False
    driver_sys = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "drivers" / "ViGEmBus.sys"
    if driver_sys.exists():
        return True
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\ViGEmBus"):
            return True
    except OSError:
        return False


def _detect_vgamepad_package() -> bool:
    """Return True iff the Python `vgamepad` package can be imported."""
    try:
        import vgamepad  # noqa: F401
        return True
    except ImportError:
        return False


def check_vigem_status(*, probe_device: bool = False) -> tuple[bool, str]:
    """Return `(installed, detail_message)` for ViGEmBus driver and `vgamepad`."""
    if sys.platform != "win32":
        return False, "ViGEmBus is only supported on Windows."

    driver_found = _detect_vigem_driver()

    if not driver_found:
        installer = locate_vigem_installer()
        hint = (
            f"Local installer found at: {installer}"
            if installer
            else f"Download ViGEmBus from {VIGEM_DOWNLOAD_URL}"
        )
        return False, f"ViGEmBus kernel driver not detected. {hint}"

    try:
        import vgamepad
    except ImportError:
        return False, "ViGEmBus driver is present, but Python package `vgamepad` is not installed."

    if probe_device:
        try:
            pad = vgamepad.VX360Gamepad()
            pad.reset()
            pad.update()
            del pad
        except Exception as exc:
            return False, f"ViGEmBus device creation failed: {exc}"

    return True, "ViGEmBus driver and vgamepad are ready."


def check_vigem_installed(*, probe_device: bool = False) -> bool:
    """Return True iff the ViGEmBus driver and `vgamepad` are ready on Windows."""
    installed, _ = check_vigem_status(probe_device=probe_device)
    return installed


def get_vigem_setup_guidance() -> dict[str, Any]:
    """Return structured setup diagnostics for the CLI and Web UI."""
    driver_installed = _detect_vigem_driver()
    vgamepad_installed = _detect_vgamepad_package()
    installed, message = check_vigem_status(probe_device=False)
    installer = locate_vigem_installer()
    return {
        "installed": installed,
        "driver_installed": driver_installed,
        "vgamepad_installed": vgamepad_installed,
        "message": message,
        "installer_path": str(installer) if installer else None,
        "download_url": VIGEM_DOWNLOAD_URL,
    }


class ViGEmGamepad(InputBackend):
    """Virtual Xbox 360 gamepad backed by `vgamepad.VX360Gamepad` (ViGEmBus)."""

    def __init__(
        self,
        *,
        gamepad: Any = None,
        button_enum: Any = None,
    ) -> None:
        self._lock = threading.RLock()
        self._abort_event = threading.Event()
        self._gamepad = gamepad
        self._button_enum = button_enum
        self._pressed: set[str] = set()
        self._closed = False

        if self._gamepad is None:
            self._init_vgamepad()

    def _init_vgamepad(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("ViGEmGamepad requires Windows.")
        try:
            import vgamepad
        except ImportError as exc:
            raise RuntimeError(
                "vgamepad is required for ViGEmGamepad: pip install vgamepad"
            ) from exc
        try:
            self._gamepad = vgamepad.VX360Gamepad()
            self._button_enum = vgamepad.XUSB_BUTTON
        except Exception as exc:
            guidance = get_vigem_setup_guidance()
            raise RuntimeError(
                f"Failed to initialize ViGEmBus VX360Gamepad: {exc}. {guidance['message']}"
            ) from exc

    def _resolve_xusb_button(self, button: str) -> Any:
        key = button.upper()
        attr = _XUSB_BUTTON_ATTRS.get(key)
        if attr is None:
            return None
        if self._button_enum is not None and hasattr(self._button_enum, attr):
            return getattr(self._button_enum, attr)
        return attr

    def press(self, button: str) -> None:
        key = button.upper()
        with self._lock:
            if self._closed or self._gamepad is None:
                return
            if key in _TRIGGER_BUTTONS:
                if _TRIGGER_BUTTONS[key] == "left":
                    self._gamepad.left_trigger_float(value_float=1.0)
                else:
                    self._gamepad.right_trigger_float(value_float=1.0)
            elif key in _STICK_BUTTONS:
                side, x_val, y_val = _STICK_BUTTONS[key]
                if side == "left":
                    self._gamepad.left_joystick_float(x_value_float=x_val, y_value_float=y_val)
                else:
                    self._gamepad.right_joystick_float(x_value_float=x_val, y_value_float=y_val)
            else:
                xusb = self._resolve_xusb_button(key)
                if xusb is None:
                    logger.warning("Unknown gamepad button: %r", button)
                    return
                self._gamepad.press_button(button=xusb)
            self._gamepad.update()
            self._pressed.add(key)

    def release(self, button: str) -> None:
        key = button.upper()
        with self._lock:
            if self._closed or self._gamepad is None:
                return
            if key in _TRIGGER_BUTTONS:
                if _TRIGGER_BUTTONS[key] == "left":
                    self._gamepad.left_trigger_float(value_float=0.0)
                else:
                    self._gamepad.right_trigger_float(value_float=0.0)
            elif key in _STICK_BUTTONS:
                side, _, _ = _STICK_BUTTONS[key]
                if side == "left":
                    self._gamepad.left_joystick_float(x_value_float=0.0, y_value_float=0.0)
                else:
                    self._gamepad.right_joystick_float(x_value_float=0.0, y_value_float=0.0)
            else:
                xusb = self._resolve_xusb_button(key)
                if xusb is None:
                    return
                self._gamepad.release_button(button=xusb)
            self._gamepad.update()
            self._pressed.discard(key)

    def press_group(
        self,
        buttons: Sequence[str],
        hold_s: float = DEFAULT_HOLD_S,
        gap_s: float = DEFAULT_GAP_S,
    ) -> None:
        self._abort_event.clear()
        btn_list = list(buttons)
        for idx, btn in enumerate(btn_list):
            if self._abort_event.is_set() or self._closed:
                break
            self.press(btn)
            if hold_s > 0:
                interrupted = self._abort_event.wait(timeout=float(hold_s))
                if interrupted:
                    self.release_all()
                    return
            self.release(btn)
            if idx + 1 < len(btn_list) and gap_s > 0:
                interrupted = self._abort_event.wait(timeout=float(gap_s))
                if interrupted:
                    self.release_all()
                    return

    def release_all(self) -> None:
        self._abort_event.set()
        with self._lock:
            self._pressed.clear()
            if self._gamepad is None:
                return
            try:
                self._gamepad.reset()
                self._gamepad.update()
            except Exception as exc:
                logger.warning("Error during ViGEmGamepad.release_all(): %s", exc)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self.release_all()
            self._closed = True
            self._gamepad = None
