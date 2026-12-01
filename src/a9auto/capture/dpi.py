"""Safe Windows Per-Monitor V2 DPI Awareness helpers."""

from __future__ import annotations

import logging
import sys

logger = logging.getLogger(__name__)

# Win32 DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 ((DPI_AWARENESS_CONTEXT)-4)
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
_PROCESS_PER_MONITOR_DPI_AWARE = 2
_E_ACCESSDENIED = 0x80070005

_dpi_initialized = False


def enable_dpi_awareness() -> bool:
    """Enable Per-Monitor V2 DPI Awareness safely on Windows.

    Safe to call multiple times and safe to call on non-Windows platforms
    or restricted environments (never raises).

    Returns:
        True if DPI awareness was enabled or was already active, False otherwise.
    """
    global _dpi_initialized
    if _dpi_initialized:
        return True
    if sys.platform != "win32":
        return False

    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        if hasattr(user32, "SetProcessDpiAwarenessContext"):
            user32.SetProcessDpiAwarenessContext.argtypes = [wintypes.HANDLE]
            user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
            ok = bool(
                user32.SetProcessDpiAwarenessContext(
                    ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
                )
            )
            if ok:
                _dpi_initialized = True
                logger.debug("Enabled Per-Monitor V2 DPI awareness")
                return True
            # ERROR_ACCESS_DENIED (5) means DPI awareness was already set by manifest/host.
            last_err = ctypes.get_last_error()
            if last_err == 5:
                _dpi_initialized = True
                logger.debug("DPI awareness already set by process/manifest")
                return True

        try:
            shcore = ctypes.windll.shcore
            if hasattr(shcore, "SetProcessDpiAwareness"):
                hr = shcore.SetProcessDpiAwareness(_PROCESS_PER_MONITOR_DPI_AWARE)
                if hr == 0 or (hr & 0xFFFFFFFF) == _E_ACCESSDENIED:
                    _dpi_initialized = True
                    logger.debug("Enabled Per-Monitor DPI awareness via shcore")
                    return True
        except (AttributeError, OSError):
            pass

        if hasattr(user32, "SetProcessDPIAware"):
            if user32.SetProcessDPIAware():
                _dpi_initialized = True
                logger.debug("Enabled system DPI awareness via SetProcessDPIAware")
                return True
    except Exception as exc:
        logger.warning("Failed to enable DPI awareness: %s", exc)

    return False


def get_window_dpi(hwnd: int | None) -> int:
    """Return the DPI for a given window handle, defaulting to 96."""
    if not hwnd or sys.platform != "win32":
        return 96
    try:
        import ctypes

        user32 = ctypes.windll.user32
        if hasattr(user32, "GetDpiForWindow"):
            dpi = int(user32.GetDpiForWindow(hwnd))
            if dpi > 0:
                return dpi
    except Exception:
        pass
    return 96
