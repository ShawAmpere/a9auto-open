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
        "a9auto",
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

    def is_window_visible(self) -> bool:
        """Return True if the bound HWND exists and has WS_VISIBLE (True even when occluded)."""
        if not self.hwnd or not self.is_window_alive():
            return False
        backend = self._win32()
        if backend is None:
            return False
        if hasattr(backend, "IsWindowVisible"):
            try:
                return bool(backend.IsWindowVisible(self.hwnd))
            except Exception:
                return False
        return True

    def clear_dead_hwnd(self) -> None:
        """Clear stale HWND if the game window has closed."""
        if self.hwnd and not self.is_window_alive():
            logger.info("Game window closed; clearing stale hwnd=%s", self.hwnd)
            self.hwnd = None
            self.matched_title = ""

    def is_minimized(self) -> bool:
        """Return True if the bound window is currently minimized (iconic)."""
        if not self.hwnd or not self.is_window_alive():
            return False
        backend = self._win32()
        if backend is not None and hasattr(backend, "IsIconic"):
            try:
                return bool(backend.IsIconic(self.hwnd))
            except Exception:
                return False
        if self._backend is not None or sys.platform != "win32":
            return False
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            user32.IsIconic.argtypes = [wintypes.HWND]
            user32.IsIconic.restype = wintypes.BOOL
            return bool(user32.IsIconic(wintypes.HWND(self.hwnd)))
        except Exception:
            return False

    def get_current_title(self) -> str:
        """Query the live Win32 title of the bound HWND (empty string if unavailable)."""
        if not self.hwnd or not self.is_window_alive():
            return ""
        backend = self._win32()
        if backend is None or not hasattr(backend, "GetWindowText"):
            return self.matched_title
        try:
            title = str(backend.GetWindowText(self.hwnd) or "")
            if title:
                self.matched_title = title
            return title
        except Exception:
            return self.matched_title

    def _candidate_score(self, backend: Any, hwnd: int) -> tuple[int, int]:
        """Score a candidate window: prefer non-minimized, then largest client area."""
        minimized = False
        if hasattr(backend, "IsIconic"):
            try:
                minimized = bool(backend.IsIconic(hwnd))
            except Exception:
                minimized = False
        elif self._backend is None and sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes

                user32 = ctypes.windll.user32
                user32.IsIconic.argtypes = [wintypes.HWND]
                user32.IsIconic.restype = wintypes.BOOL
                minimized = bool(user32.IsIconic(wintypes.HWND(hwnd)))
            except Exception:
                minimized = False

        area = 0
        if hasattr(backend, "GetClientRect"):
            try:
                cl, ct, cr, cb = backend.GetClientRect(hwnd)
                area = max(0, int(cr) - int(cl)) * max(0, int(cb) - int(ct))
            except Exception:
                area = 0
        if area <= 0 and hasattr(backend, "GetWindowRect"):
            try:
                wl, wt, wr, wb = backend.GetWindowRect(hwnd)
                area = max(0, int(wr) - int(wl)) * max(0, int(wb) - int(wt))
            except Exception:
                area = 0
        return (0 if minimized else 1, area)

    def find_best_candidate(self) -> tuple[int, str, int] | None:
        """Return the best matching `(hwnd, title, client_area)` without mutating self.hwnd."""
        backend = self._win32()
        if backend is None:
            return None

        needles = tuple(k.lower() for k in self.title_keywords if k)
        candidates: list[tuple[int, str]] = []

        def enum_callback(hwnd: int, _: Any) -> bool:
            if backend.IsWindowVisible(hwnd):
                title = backend.GetWindowText(hwnd)
                title_lower = title.lower() if title else ""
                if title and any(n in title_lower for n in needles) and not self._is_excluded(title):
                    candidates.append((int(hwnd), str(title)))
            return True

        backend.EnumWindows(enum_callback, None)
        if not candidates:
            return None

        scored = [
            (self._candidate_score(backend, hwnd), idx, hwnd, title)
            for idx, (hwnd, title) in enumerate(candidates)
        ]
        # Prefer non-minimized first, then largest client area, preserving enum order on ties.
        scored.sort(key=lambda item: (-item[0][0], -item[0][1], item[1]))
        (_, area), _, best_hwnd, best_title = scored[0]
        return (best_hwnd, best_title, area)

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
            self.hwnd, self.matched_title = results[index]
        else:
            scored = [
                (self._candidate_score(backend, hwnd), idx, hwnd, title)
                for idx, (hwnd, title) in enumerate(results)
            ]
            scored.sort(key=lambda item: (-item[0][0], -item[0][1], item[1]))
            _, _, self.hwnd, self.matched_title = scored[0]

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

    def get_dwm_frame_bounds(self) -> tuple[int, int, int, int] | None:
        """Return DWM extended frame bounds `(left, top, right, bottom)` in physical screen pixels.

        DWMWA_EXTENDED_FRAME_BOUNDS (9) excludes invisible Windows 10/11 drop-shadow
        borders and matches the exact outer pixel dimensions captured by WGC.
        Falls back to `get_window_rect()` when DWM is unavailable or mocked.
        """
        if not self.hwnd or not self.is_window_alive():
            return None

        if self._backend is not None:
            for attr in ("get_dwm_frame_bounds", "DwmGetWindowAttribute"):
                fn = getattr(self._backend, attr, None)
                if callable(fn):
                    try:
                        res = fn(self.hwnd, 9) if attr == "DwmGetWindowAttribute" else fn(self.hwnd)
                        if res is not None and len(res) == 4:
                            return int(res[0]), int(res[1]), int(res[2]), int(res[3])
                    except Exception:
                        pass
            return self.get_window_rect()

        if sys.platform == "win32":
            try:
                import ctypes
                from ctypes import wintypes

                dwmapi = ctypes.windll.dwmapi
                dwmapi.DwmGetWindowAttribute.argtypes = [
                    wintypes.HWND,
                    wintypes.DWORD,
                    ctypes.c_void_p,
                    wintypes.DWORD,
                ]
                dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
                rect = wintypes.RECT()
                hr = dwmapi.DwmGetWindowAttribute(
                    wintypes.HWND(self.hwnd),
                    wintypes.DWORD(9),  # DWMWA_EXTENDED_FRAME_BOUNDS
                    ctypes.byref(rect),
                    wintypes.DWORD(ctypes.sizeof(rect)),
                )
                if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
                    return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
            except Exception:
                pass

        return self.get_window_rect()

    def get_client_offset(
        self,
        frame_size: tuple[int, int] | None = None,
    ) -> tuple[int, int, int, int]:
        """Return `(left_offset, top_offset, right_offset, bottom_offset)` of client area
        relative to the outer window frame captured by WGC (DWM bounds) or PrintWindow.

        When `frame_size=(fw, fh)` is supplied:
        - Selects DWM extended frame bounds vs `GetWindowRect` according to which
          matches `(fw, fh)` (WGC matches DWM bounds; PrintWindow matches `GetWindowRect`).
        - Verifies and clamps offsets so `fw - left - right == client_w` and
          `fh - top - bottom == client_h` whenever possible.

        Returns `(0, 0, 0, 0)` if the window is borderless or offsets cannot be queried.
        """
        client_rect = self.get_client_rect()
        if client_rect is None:
            return (0, 0, 0, 0)

        c_left, c_top, c_right, c_bottom = client_rect
        client_w = max(0, c_right - c_left)
        client_h = max(0, c_bottom - c_top)

        dwm_rect = self.get_dwm_frame_bounds()
        win_rect = self.get_window_rect()

        outer_rect = dwm_rect if dwm_rect is not None else win_rect
        if frame_size is not None:
            fw, fh = int(frame_size[0]), int(frame_size[1])
            if fw <= 0 or fh <= 0:
                return (0, 0, 0, 0)
            if client_w > 0 and client_h > 0 and fw == client_w and fh == client_h:
                return (0, 0, 0, 0)
            if dwm_rect is not None and win_rect is not None:
                dwm_w = dwm_rect[2] - dwm_rect[0]
                dwm_h = dwm_rect[3] - dwm_rect[1]
                win_w = win_rect[2] - win_rect[0]
                win_h = win_rect[3] - win_rect[1]
                dwm_err = abs(fw - dwm_w) + abs(fh - dwm_h)
                win_err = abs(fw - win_w) + abs(fh - win_h)
                outer_rect = win_rect if win_err < dwm_err else dwm_rect

        if outer_rect is None:
            return (0, 0, 0, 0)

        o_left, o_top, o_right, o_bottom = outer_rect
        left_offset = max(0, c_left - o_left)
        top_offset = max(0, c_top - o_top)
        right_offset = max(0, o_right - c_right)
        bottom_offset = max(0, o_bottom - c_bottom)

        if frame_size is not None:
            fw, fh = int(frame_size[0]), int(frame_size[1])
            if client_w > 0 and fw >= client_w and (fw - left_offset - right_offset) != client_w:
                extra_w = fw - client_w
                left_offset = min(left_offset, extra_w)
                right_offset = max(0, extra_w - left_offset)
            if client_h > 0 and fh >= client_h and (fh - top_offset - bottom_offset) != client_h:
                extra_h = fh - client_h
                top_offset = min(top_offset, extra_h)
                bottom_offset = max(0, extra_h - top_offset)
            if left_offset + right_offset >= fw or top_offset + bottom_offset >= fh:
                return (0, 0, 0, 0)

        return (int(left_offset), int(top_offset), int(right_offset), int(bottom_offset))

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
        win_rect = self.get_window_rect()
        frame_hint = (
            (win_rect[2] - win_rect[0], win_rect[3] - win_rect[1])
            if win_rect is not None
            else None
        )
        left_off, top_off, right_off, bottom_off = self.get_client_offset(frame_size=frame_hint)
        outer_w = client_w + left_off + right_off
        outer_h = client_h + top_off + bottom_off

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
