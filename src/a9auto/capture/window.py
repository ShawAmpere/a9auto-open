"""Windows PC game window discovery, focus inspection, and optional 16:9 sizing.

Design guarantees:
- Pure Windows PC implementation.
- Lazy Win32 imports + injectable `backend` for clean offline unit tests.
- Never runs background activation polling or forcibly steals foreground focus.
- Optional 16:9 client-area resize presets with `lock_resize=False` by default.
"""

from __future__ import annotations

import logging
import sys
from typing import Any, Callable, Sequence

logger = logging.getLogger(__name__)

WINDOW_PRESETS: dict[str, tuple[int, int]] = {
    "720p": (1280, 720),
    "1280x720": (1280, 720),
    "900p": (1600, 900),
    "1600x900": (1600, 900),
    "1080p": (1920, 1080),
    "1920x1080": (1920, 1080),
}


class GameWindow:
    """Manages HWND discovery, foreground checks, client geometry, and optional resize."""

    EXCLUDE_KEYWORDS: tuple[str, ...] = (
        "cursor",
        "visual studio",
        "vscode",
        "code -",
        "notepad",
        "sublime",
        "atom",
        "intellij",
        "pycharm",
        "explorer",
        "chrome",
        "firefox",
        "edge",
        "任务管理器",
        "资源管理器",
    )

    def __init__(
        self,
        window_title: str = "Asphalt",
        *,
        title_keywords: Sequence[str] | None = None,
        lock_resize: bool = False,
        resize_preset: str | tuple[int, int] | None = None,
        backend: Any = None,
        choose: Callable[[tuple[tuple[int, str], ...]], int] | None = None,
    ) -> None:
        if title_keywords:
            self.title_keywords: tuple[str, ...] = tuple(str(k) for k in title_keywords if str(k).strip())
            self.window_title = self.title_keywords[0] if self.title_keywords else window_title
        else:
            self.window_title = window_title
            self.title_keywords = (window_title,)
        self.lock_resize: bool = bool(lock_resize)
        self.resize_preset: str | tuple[int, int] | None = resize_preset
        self.hwnd: int | None = None
        self.matched_title: str = ""
        self._backend = backend
        self._choose = choose
        self._original_style: int | None = None

    def _win32(self) -> Any:
        if self._backend is not None:
            return self._backend
        if sys.platform != "win32":
            return None
        try:
            import win32gui

            return win32gui
        except ImportError:
            logger.warning("pywin32 is not installed; Win32 window queries unavailable")
            return None

    def _is_excluded(self, title: str) -> bool:
        title_lower = title.lower()
        return any(keyword in title_lower for keyword in self.EXCLUDE_KEYWORDS)

    def is_window_alive(self) -> bool:
        """Return True if the bound HWND currently refers to an existing Win32 window."""
        if not self.hwnd:
            return False
        backend = self._win32()
        if backend is None:
            return False
        try:
            return bool(backend.IsWindow(self.hwnd))
        except Exception:
            return False

    def clear_dead_hwnd(self) -> None:
        """Clear stale HWND if the game window has closed."""
        if self.hwnd and not self.is_window_alive():
            logger.info("Game window closed; clearing stale hwnd=%s", self.hwnd)
            self.hwnd = None
            self.matched_title = ""

    def is_foreground(self) -> bool:
        """Return True iff the bound game window is alive and currently foreground."""
        if not self.hwnd:
            return False
        backend = self._win32()
        if backend is None:
            return False
        try:
            if not backend.IsWindow(self.hwnd):
                return False
            fg = backend.GetForegroundWindow()
            return bool(fg and int(fg) == int(self.hwnd))
        except Exception:
            return False

    def list_visible_windows(self) -> list[tuple[int, str]]:
        """Enumerate visible top-level windows with non-empty titles."""
        backend = self._win32()
        if backend is None:
            return []
        windows: list[tuple[int, str]] = []

        def enum_callback(hwnd: int, _: Any) -> bool:
            if backend.IsWindowVisible(hwnd):
                title = backend.GetWindowText(hwnd)
                if title:
                    windows.append((int(hwnd), str(title)))
            return True

        backend.EnumWindows(enum_callback, None)
        return windows

    def find_window(self, interactive: bool = False) -> bool:
        """Find a visible non-excluded window matching `self.window_title` or `self.title_keywords`."""
        backend = self._win32()
        if backend is None:
            return False

        needles = tuple(k.lower() for k in self.title_keywords if k)
        results: list[tuple[int, str]] = []

        def enum_callback(hwnd: int, _: Any) -> bool:
            if backend.IsWindowVisible(hwnd):
                title = backend.GetWindowText(hwnd)
                title_lower = title.lower() if title else ""
                if title and any(n in title_lower for n in needles) and not self._is_excluded(title):
                    results.append((int(hwnd), str(title)))
            return True

        backend.EnumWindows(enum_callback, None)
        if not results:
            logger.info("No visible window matched title %r", self.window_title)
            return False

        if len(results) > 1 and interactive:
            if self._choose is None:
                raise RuntimeError("Multiple windows matched; provide a `choose` callback")
            index = self._choose(tuple(results))
            if not isinstance(index, int) or not 0 <= index < len(results):
                return False
        else:
            index = 0

        self.hwnd, self.matched_title = results[index]
        logger.info("Bound game window: %s (hwnd=%s)", self.matched_title, self.hwnd)
        return True

    def set_window_by_title(self, exact_title: str) -> bool:
        """Bind a window by exact Win32 title."""
        backend = self._win32()
        if backend is None:
            return False
        hwnd = backend.FindWindow(None, exact_title)
        if not hwnd:
            logger.info("Exact window title not found: %r", exact_title)
            return False
        self.hwnd = int(hwnd)
        self.matched_title = exact_title
        logger.info("Bound game window: %s (hwnd=%s)", exact_title, self.hwnd)
        return True

    def get_window_rect(self) -> tuple[int, int, int, int] | None:
        """Return outer window rect (left, top, right, bottom) in screen pixels."""
        if not self.hwnd or not self.is_window_alive():
            return None
        backend = self._win32()
        if backend is None:
            return None
        try:
            left, top, right, bottom = backend.GetWindowRect(self.hwnd)
            return int(left), int(top), int(right), int(bottom)
        except Exception:
            return None

    def get_client_rect(self) -> tuple[int, int, int, int] | None:
        """Return client area rect (left, top, right, bottom) in screen coordinates."""
        if not self.hwnd or not self.is_window_alive():
            return None

        backend = self._win32()
        if backend is not None and hasattr(backend, "GetClientRect") and hasattr(backend, "ClientToScreen"):
            try:
                c_left, c_top, c_right, c_bottom = backend.GetClientRect(self.hwnd)
                sx, sy = backend.ClientToScreen(self.hwnd, (c_left, c_top))
                width = int(c_right) - int(c_left)
                height = int(c_bottom) - int(c_top)
                return int(sx), int(sy), int(sx) + width, int(sy) + height
            except Exception:
                pass

        if sys.platform != "win32":
            return None
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            client_rect = wintypes.RECT()
            if not user32.GetClientRect(self.hwnd, ctypes.byref(client_rect)):
                return None
            point = wintypes.POINT(client_rect.left, client_rect.top)
            if not user32.ClientToScreen(self.hwnd, ctypes.byref(point)):
                return None
            width = client_rect.right - client_rect.left
            height = client_rect.bottom - client_rect.top
            return int(point.x), int(point.y), int(point.x + width), int(point.y + height)
        except Exception:
            return None

    def get_client_offset(self) -> tuple[int, int, int, int]:
        """Return (left_offset, top_offset, right_offset, bottom_offset) of client area
        relative to the outer window frame captured by WGC.

        Returns (0, 0, 0, 0) if the window is borderless or offsets cannot be queried.
        """
        win_rect = self.get_window_rect()
        client_rect = self.get_client_rect()
        if win_rect is None or client_rect is None:
            return (0, 0, 0, 0)

        w_left, w_top, w_right, w_bottom = win_rect
        c_left, c_top, c_right, c_bottom = client_rect
        left_offset = max(0, c_left - w_left)
        top_offset = max(0, c_top - w_top)
        right_offset = max(0, w_right - c_right)
        bottom_offset = max(0, w_bottom - c_bottom)
        return (left_offset, top_offset, right_offset, bottom_offset)

    def set_resize_locked(self, locked: bool) -> bool:
        """Optionally disable or restore user window border resizing/maximize box."""
        if not self.hwnd or not self.is_window_alive():
            return False
        backend = self._win32()
        if backend is None:
            return False
        try:
            gwl_style = -16
            ws_thickframe = 0x00040000
            ws_maximizebox = 0x00010000
            swp_nomove = 0x0002
            swp_nosize = 0x0001
            swp_nozorder = 0x0004
            swp_framechanged = 0x0020

            style = int(backend.GetWindowLong(self.hwnd, gwl_style))
            if self._original_style is None:
                self._original_style = style

            if locked:
                new_style = style & ~(ws_thickframe | ws_maximizebox)
            else:
                new_style = style | (ws_thickframe | ws_maximizebox)

            backend.SetWindowLong(self.hwnd, gwl_style, new_style)
            backend.SetWindowPos(
                self.hwnd,
                0,
                0,
                0,
                0,
                0,
                swp_nomove | swp_nosize | swp_nozorder | swp_framechanged,
            )
            return True
        except Exception as exc:
            logger.warning("Failed to update window resize lock=%s: %s", locked, exc)
            return False

    @staticmethod
    def resolve_preset(preset: str | Sequence[int]) -> tuple[int, int]:
        """Resolve a named 16:9 preset or (width, height) pair."""
        if isinstance(preset, str):
            key = preset.strip().lower()
            if key not in WINDOW_PRESETS:
                valid = ", ".join(sorted(WINDOW_PRESETS))
                raise ValueError(f"Unknown window preset {preset!r}; expected one of: {valid}")
            return WINDOW_PRESETS[key]
        if len(preset) == 2:
            w, h = int(preset[0]), int(preset[1])
            if w <= 0 or h <= 0:
                raise ValueError(f"Invalid window dimensions: {(w, h)}")
            return (w, h)
        raise ValueError(f"Unsupported preset specification: {preset!r}")

    def resize_client_preset(
        self,
        preset: str | tuple[int, int] | None = None,
        *,
        x: int | None = None,
        y: int | None = None,
        lock_resize: bool = False,
    ) -> bool:
        """Optionally resize the game window so its client area matches a 16:9 preset.

        Supported presets: '720p'/'1280x720', '900p'/'1600x900', '1080p'/'1920x1080',
        or an explicit `(width, height)` tuple. When `preset` is None, does nothing
        and returns True. `lock_resize` defaults to False so the window is never
        forcibly locked unless explicitly requested by user config.
        """
        if preset is None:
            return True
        if not self.hwnd or not self.is_window_alive():
            return False

        backend = self._win32()
        if backend is None:
            return False

        client_w, client_h = self.resolve_preset(preset)
        left_off, top_off, right_off, bottom_off = self.get_client_offset()
        outer_w = client_w + left_off + right_off
        outer_h = client_h + top_off + bottom_off

        win_rect = self.get_window_rect()
        cur_x = win_rect[0] if win_rect else 0
        cur_y = win_rect[1] if win_rect else 0
        target_x = cur_x if x is None else int(x)
        target_y = cur_y if y is None else int(y)

        swp_nozorder = 0x0004
        swp_noactivate = 0x0010
        flags = swp_nozorder | swp_noactivate
        if x is None and y is None:
            flags |= 0x0002  # SWP_NOMOVE

        try:
            backend.SetWindowPos(self.hwnd, 0, target_x, target_y, outer_w, outer_h, flags)
            if lock_resize:
                self.set_resize_locked(True)
            logger.info(
                "Resized game window client area to %dx%d (outer=%dx%d, lock_resize=%s)",
                client_w,
                client_h,
                outer_w,
                outer_h,
                lock_resize,
            )
            return True
        except Exception as exc:
            logger.warning("Failed to resize game window: %s", exc)
            return False

    def activate(self) -> bool:
        """Explicitly bring the game window to foreground (only on manual user request)."""
        if not self.hwnd or not self.is_window_alive():
            return False
        backend = self._win32()
        if backend is None:
            return False
        try:
            if hasattr(backend, "IsIconic") and backend.IsIconic(self.hwnd):
                backend.ShowWindow(self.hwnd, 9)  # SW_RESTORE
            backend.SetForegroundWindow(self.hwnd)
            return True
        except Exception as exc:
            logger.warning("Failed to activate window hwnd=%s: %s", self.hwnd, exc)
            return False
