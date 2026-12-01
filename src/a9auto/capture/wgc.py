"""Immutable FrameSnapshot and Windows Graphics Capture (WGC) frame provider."""

from __future__ import annotations

import io
import logging
import sys
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Literal, Protocol, Sequence, runtime_checkable

if TYPE_CHECKING:
    import numpy as np
    from PIL import Image

from .dpi import enable_dpi_awareness
from .window import GameWindow

logger = logging.getLogger(__name__)

REF_WIDTH = 1920
REF_HEIGHT = 1080


@dataclass(frozen=True)
class FrameSnapshot:
    """Immutable captured client-area frame with 1080p reference ROI scaling.

    Attributes:
        image: Read-only `(H, W, 3)` uint8 numpy array.
        timestamp: Monotonic capture timestamp in seconds.
        width: Frame width in pixels.
        height: Frame height in pixels.
        color_order: Channel ordering of `image` ("BGR" or "RGB").
        source: Capture source tag (e.g. "wgc", "pil", "static").
        frame_id: Monotonically increasing frame identifier for OCR caching.
    """

    image: Any  # np.ndarray (H, W, 3), uint8
    timestamp: float
    width: int
    height: int
    color_order: Literal["BGR", "RGB"] = "BGR"
    source: str = "wgc"
    frame_id: int = 0

    def __post_init__(self) -> None:
        arr = self.image
        if getattr(arr, "ndim", None) != 3 or arr.shape[2] != 3:
            raise ValueError(f"FrameSnapshot expects an (H, W, 3) array, got shape={getattr(arr, 'shape', None)}")
        # Enforce immutability so shared snapshots cannot be mutated across OCR calls.
        if arr.flags.writeable:
            copy = arr.copy()
            copy.setflags(write=False)
            object.__setattr__(self, "image", copy)
        h, w = int(self.image.shape[0]), int(self.image.shape[1])
        if self.width != w or self.height != h:
            object.__setattr__(self, "width", w)
            object.__setattr__(self, "height", h)

    @classmethod
    def from_bgr(
        cls,
        array: Any,
        *,
        timestamp: float | None = None,
        source: str = "bgr",
        frame_id: int = 0,
    ) -> FrameSnapshot:
        import numpy as np

        arr = np.array(array, dtype=np.uint8, copy=True, order="C")
        if arr.ndim == 2:
            arr = np.stack([arr, arr, arr], axis=-1)
        elif arr.ndim == 3 and arr.shape[2] == 4:
            arr = np.ascontiguousarray(arr[:, :, :3])
        arr.setflags(write=False)
        h, w = int(arr.shape[0]), int(arr.shape[1])
        return cls(
            image=arr,
            timestamp=time.monotonic() if timestamp is None else float(timestamp),
            width=w,
            height=h,
            color_order="BGR",
            source=source,
            frame_id=frame_id,
        )

    @classmethod
    def from_rgb(
        cls,
        array: Any,
        *,
        timestamp: float | None = None,
        source: str = "rgb",
        frame_id: int = 0,
    ) -> FrameSnapshot:
        import numpy as np

        arr = np.array(array, dtype=np.uint8, copy=True, order="C")
        if arr.ndim == 2:
            arr = np.stack([arr, arr, arr], axis=-1)
        elif arr.ndim == 3 and arr.shape[2] == 4:
            arr = np.ascontiguousarray(arr[:, :, :3])
        arr.setflags(write=False)
        h, w = int(arr.shape[0]), int(arr.shape[1])
        return cls(
            image=arr,
            timestamp=time.monotonic() if timestamp is None else float(timestamp),
            width=w,
            height=h,
            color_order="RGB",
            source=source,
            frame_id=frame_id,
        )

    @classmethod
    def from_pil(
        cls,
        pil_image: Image.Image,
        *,
        timestamp: float | None = None,
        source: str = "pil",
        frame_id: int = 0,
    ) -> FrameSnapshot:
        import numpy as np

        rgb = np.asarray(pil_image.convert("RGB"), dtype=np.uint8)
        return cls.from_rgb(rgb, timestamp=timestamp, source=source, frame_id=frame_id)

    def scale_rect_from_1080p(self, rect: Sequence[int]) -> tuple[int, int, int, int]:
        """Scale a 1920x1080 reference `(x1, y1, x2, y2)` rect to this frame's dimensions."""
        x1, y1, x2, y2 = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        if self.width != REF_WIDTH or self.height != REF_HEIGHT:
            x_scale = self.width / REF_WIDTH
            y_scale = self.height / REF_HEIGHT
            x1 = int(x1 * x_scale)
            y1 = int(y1 * y_scale)
            x2 = int(x2 * x_scale)
            y2 = int(y2 * y_scale)

        x1 = max(0, min(self.width, x1))
        y1 = max(0, min(self.height, y1))
        x2 = max(x1, min(self.width, x2))
        y2 = max(y1, min(self.height, y2))
        return (x1, y1, x2, y2)

    def crop_1080p(self, rect: Sequence[int]) -> Any:
        """Crop a 1920x1080 reference `(x1, y1, x2, y2)` region as a numpy array."""
        x1, y1, x2, y2 = self.scale_rect_from_1080p(rect)
        return self.image[y1:y2, x1:x2]

    def to_bgr(self) -> Any:
        """Return a BGR uint8 numpy array."""
        if self.color_order == "BGR":
            return self.image
        return self.image[:, :, ::-1]

    def to_rgb(self) -> Any:
        """Return an RGB uint8 numpy array."""
        if self.color_order == "RGB":
            return self.image
        return self.image[:, :, ::-1]

    def to_grayscale(self) -> Any:
        """Return a single-channel uint8 grayscale numpy array."""
        try:
            import cv2

            code = cv2.COLOR_BGR2GRAY if self.color_order == "BGR" else cv2.COLOR_RGB2GRAY
            return cv2.cvtColor(self.image, code)
        except ImportError:
            import numpy as np

            rgb = self.to_rgb().astype(np.float32)
            gray = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
            return np.clip(gray, 0, 255).astype(np.uint8)

    def to_pil(self) -> Image.Image:
        """Convert the full snapshot into an RGB PIL Image."""
        from PIL import Image

        return Image.fromarray(self.to_rgb(), mode="RGB")

    def crop_1080p_pil(self, rect: Sequence[int]) -> Image.Image:
        """Crop a 1920x1080 reference rect directly into an RGB PIL Image."""
        from PIL import Image

        cropped = self.crop_1080p(rect)
        rgb = cropped if self.color_order == "RGB" else cropped[:, :, ::-1]
        return Image.fromarray(rgb, mode="RGB")

    def encode_jpeg(self, quality: int = 85) -> bytes:
        """Encode the snapshot to JPEG bytes (for Web UI & incident recording)."""
        try:
            import cv2

            ok, buf = cv2.imencode(".jpg", self.to_bgr(), [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
            if ok:
                return buf.tobytes()
        except ImportError:
            pass
        bio = io.BytesIO()
        self.to_pil().save(bio, format="JPEG", quality=int(quality))
        return bio.getvalue()

    def encode_png(self) -> bytes:
        """Encode the snapshot to PNG bytes."""
        try:
            import cv2

            ok, buf = cv2.imencode(".png", self.to_bgr())
            if ok:
                return buf.tobytes()
        except ImportError:
            pass
        bio = io.BytesIO()
        self.to_pil().save(bio, format="PNG")
        return bio.getvalue()

    def save(self, path: str | Any, *, quality: int = 85) -> str:
        """Save the snapshot to disk (format inferred from suffix: .jpg/.jpeg/.png)."""
        from pathlib import Path

        dest = Path(path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        suffix = dest.suffix.lower()
        if suffix in (".jpg", ".jpeg"):
            dest.write_bytes(self.encode_jpeg(quality=quality))
        else:
            dest.write_bytes(self.encode_png())
        return str(dest)


@runtime_checkable
class FrameProvider(Protocol):
    """Protocol implemented by live WGC capture and offline test frame providers."""

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def get_snapshot(self, timeout: float = 1.0) -> FrameSnapshot | None: ...

    def is_running(self) -> bool: ...


class StaticFrameProvider:
    """Offline frame provider returning a fixed or rotating sequence of FrameSnapshots."""

    def __init__(self, snapshots: FrameSnapshot | Sequence[FrameSnapshot]) -> None:
        if isinstance(snapshots, FrameSnapshot):
            self._snapshots = [snapshots]
        else:
            self._snapshots = list(snapshots)
        if not self._snapshots:
            raise ValueError("StaticFrameProvider requires at least one FrameSnapshot")
        self._index = 0
        self._running = False
        self._lock = threading.Lock()
        self.call_count = 0

    def start(self) -> None:
        self._running = True

    def stop(self) -> None:
        self._running = False

    def is_running(self) -> bool:
        return self._running

    def get_snapshot(self, timeout: float = 1.0) -> FrameSnapshot | None:
        with self._lock:
            self.call_count += 1
            snap = self._snapshots[min(self._index, len(self._snapshots) - 1)]
            if self._index + 1 < len(self._snapshots):
                self._index += 1
            return snap


class WgcFrameProvider:
    """Windows Graphics Capture provider wrapping `windows-capture`.

    Maintains a thread-safe latest-frame buffer cropped to the game window's
    client area (removing title bar and borders) without background activation
    polling or forcibly locking window geometry.

    Background / occluded resilience:
    - Binds directly by `window_hwnd` so title mutations never break WGC.
    - Clears stale frames immediately on `on_closed` or dead HWND.
    - Automatically rebinds when a splash window closes or is superseded by
      the real D3D12 game window, or when frames go stale while alive.
    - Provides a zero-focus-stealing `PrintWindow(PW_RENDERFULLCONTENT)`
      offscreen fallback when WGC has not delivered a fresh frame in time.
    """

    def __init__(
        self,
        window: GameWindow,
        *,
        crop_client_area: bool = True,
        draw_border: bool = False,
        cursor_capture: bool = False,
        on_closed: Callable[[], None] | None = None,
        capture_factory: Callable[..., Any] | None = None,
        stale_frame_timeout_s: float = 2.0,
        auto_rebind: bool = True,
        printwindow_fallback: bool = True,
        supervisor_interval_s: float = 1.0,
    ) -> None:
        self.window = window
        self.crop_client_area = crop_client_area
        self.draw_border = draw_border
        self.cursor_capture = cursor_capture
        self._on_closed = on_closed
        self._capture_factory = capture_factory
        self._stale_frame_timeout_s = max(0.2, float(stale_frame_timeout_s))
        self._auto_rebind = bool(auto_rebind)
        self._printwindow_fallback = bool(printwindow_fallback)
        self._supervisor_interval_s = max(0.1, float(supervisor_interval_s))

        self._frame_lock = threading.Lock()
        self._rebind_lock = threading.RLock()
        self._latest_snapshot: FrameSnapshot | None = None
        self._frame_ready = threading.Event()
        self._frame_counter = 0

        self._running = False
        self._stop_requested = False
        self._bound_hwnd: int | None = None
        self._last_frame_ts: float = 0.0
        self._session_started_ts: float = 0.0
        self._last_restart_ts: float = 0.0
        self._last_candidate_check_ts: float = 0.0
        self._session_seq: int = 0

        self._capture_control: Any = None
        self._free_control: Any = None
        self._active_capture: Any = None
        self._capture_thread: threading.Thread | None = None
        self._supervisor_stop = threading.Event()
        self._supervisor_thread: threading.Thread | None = None

    @property
    def bound_hwnd(self) -> int | None:
        return self._bound_hwnd

    def is_running(self) -> bool:
        if not self._running:
            return False
        fc = self._free_control
        if fc is not None:
            is_fin = getattr(fc, "is_finished", None)
            if callable(is_fin):
                try:
                    if is_fin():
                        self._running = False
                        return False
                except Exception:
                    pass
        return True

    def _clear_stale_frame(self) -> None:
        with self._frame_lock:
            self._latest_snapshot = None
            self._last_frame_ts = 0.0
            self._frame_ready.clear()

    def _crop_frame_to_client(self, frame_bgr: Any) -> Any:
        if not self.crop_client_area:
            return frame_bgr
        h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
        try:
            left, top, right, bottom = self.window.get_client_offset(frame_size=(w, h))
        except TypeError:
            left, top, right, bottom = self.window.get_client_offset()
        if left == 0 and top == 0 and right == 0 and bottom == 0:
            return frame_bgr
        y1 = min(top, h)
        x1 = min(left, w)
        y2 = max(y1, h - bottom)
        x2 = max(x1, w - right)
        if y2 <= y1 or x2 <= x1:
            return frame_bgr
        return frame_bgr[y1:y2, x1:x2]

    def _ingest_raw_buffer(self, raw_buffer: Any, *, source: str = "wgc") -> FrameSnapshot:
        """Convert a WGC frame buffer (BGRA or BGR ndarray) into a FrameSnapshot."""
        import numpy as np

        arr = np.asarray(raw_buffer, dtype=np.uint8)
        if arr.ndim == 3 and arr.shape[2] == 4:
            # Copy BGRA -> BGR using pure NumPy instead of cv2.cvtColor inside the
            # WinRT WGC callback thread (OpenCV TLS/threadpool conflicts with
            # windows-capture session restart after on_closed on Windows).
            bgr = np.ascontiguousarray(arr[:, :, :3])
        else:
            bgr = arr.copy()

        bgr = self._crop_frame_to_client(bgr)
        now = time.monotonic()
        with self._frame_lock:
            self._frame_counter += 1
            snap = FrameSnapshot.from_bgr(
                bgr,
                timestamp=now,
                source=source,
                frame_id=self._frame_counter,
            )
            self._latest_snapshot = snap
            self._last_frame_ts = now
            self._frame_ready.set()
            return snap

    def _current_window_client_area(self) -> int:
        rect = None
        if hasattr(self.window, "get_client_rect"):
            try:
                rect = self.window.get_client_rect()
            except Exception:
                rect = None
        if rect is None and hasattr(self.window, "get_window_rect"):
            try:
                rect = self.window.get_window_rect()
            except Exception:
                rect = None
        if rect is None:
            return 0
        return max(0, int(rect[2]) - int(rect[0])) * max(0, int(rect[3]) - int(rect[1]))

    def _is_bound_window_alive(self) -> bool:
        if not self._bound_hwnd or self.window.hwnd != self._bound_hwnd:
            return False
        if hasattr(self.window, "is_window_alive"):
            try:
                if not self.window.is_window_alive():
                    return False
            except Exception:
                return False
        if hasattr(self.window, "is_window_visible"):
            try:
                if not self.window.is_window_visible():
                    return False
            except Exception:
                return False
        return True

    def _is_bound_window_minimized(self) -> bool:
        if hasattr(self.window, "is_minimized"):
            try:
                return bool(self.window.is_minimized())
            except Exception:
                return False
        return False

    def _stop_capture_session(self) -> None:
        self._session_seq += 1
        free_ctrl = self._free_control
        self._free_control = None
        control = self._capture_control
        self._capture_control = None
        if free_ctrl is not None:
            try:
                is_fin = getattr(free_ctrl, "is_finished", None)
                if callable(is_fin) and is_fin():
                    wait_fn = getattr(free_ctrl, "wait", None)
                    if callable(wait_fn):
                        wait_fn()
                else:
                    free_ctrl.stop()
            except Exception as exc:
                logger.debug("Ignoring free_control.stop() error: %s", exc)
        elif control is not None:
            try:
                control.stop()
            except Exception:
                pass
        thread = self._capture_thread
        self._capture_thread = None
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.5)
        # Only release the Python WindowsCapture instance AFTER the native thread is joined.
        self._active_capture = None
        self._running = False

    def _start_capture_session(self) -> None:
        enable_dpi_awareness()

        if self.window.hwnd is not None and hasattr(self.window, "is_window_alive"):
            if not self.window.is_window_alive():
                self.window.clear_dead_hwnd()

        if self.window.hwnd is None and not self.window.find_window(interactive=False):
            raise RuntimeError(f"Game window not found for title {self.window.window_title!r}")

        bound_hwnd = int(self.window.hwnd)
        target_title = self.window.matched_title or self.window.window_title

        if self._capture_factory is not None:
            capture = self._capture_factory(
                cursor_capture=self.cursor_capture,
                draw_border=self.draw_border,
                window_name=target_title,
            )
        else:
            try:
                from windows_capture import WindowsCapture
            except ImportError as exc:
                raise RuntimeError(
                    "windows-capture is required for live WGC capture: pip install windows-capture"
                ) from exc

            capture = WindowsCapture(
                cursor_capture=self.cursor_capture,
                draw_border=self.draw_border,
                window_hwnd=bound_hwnd,
            )

        self._session_seq += 1
        session_id = self._session_seq
        self._bound_hwnd = bound_hwnd
        self._session_started_ts = time.monotonic()
        self._clear_stale_frame()

        @capture.event
        def on_frame_arrived(frame: Any, capture_control: Any) -> None:
            if self._stop_requested or self._session_seq != session_id:
                try:
                    capture_control.stop()
                except Exception:
                    pass
                return
            self._capture_control = capture_control
            try:
                self._ingest_raw_buffer(frame.frame_buffer)
            except Exception as exc:
                logger.debug("Dropped WGC frame due to error: %s", exc)

        @capture.event
        def on_closed() -> None:
            if self._session_seq != session_id:
                return
            self._running = False
            self._capture_control = None
            self._clear_stale_frame()
            logger.info("Windows Graphics Capture session closed (hwnd=%s)", bound_hwnd)
            if self._on_closed is not None:
                try:
                    self._on_closed()
                except Exception as exc:
                    logger.warning("on_closed callback error: %s", exc)

        self._running = True
        self._active_capture = capture
        if self._capture_factory is None and hasattr(capture, "start_free_threaded"):
            try:
                self._free_control = capture.start_free_threaded()
            except Exception:
                self._running = False
                self._active_capture = None
                raise
            self._capture_thread = None
        else:
            def _worker() -> None:
                try:
                    capture.start()
                except Exception as exc:
                    logger.error("WGC capture thread terminated with error: %s", exc)
                finally:
                    if self._session_seq == session_id:
                        self._running = False

            self._capture_thread = threading.Thread(
                target=_worker,
                name="a9auto-wgc-capture",
                daemon=True,
            )
            self._capture_thread.start()
        logger.info("Started WGC frame capture for %r (hwnd=%s)", target_title, bound_hwnd)

    def _ensure_supervisor_started(self) -> None:
        if not self._auto_rebind:
            return
        if self._supervisor_thread is not None and self._supervisor_thread.is_alive():
            return
        self._supervisor_stop.clear()
        self._supervisor_thread = threading.Thread(
            target=self._supervisor_loop,
            name="a9auto-wgc-supervisor",
            daemon=True,
        )
        self._supervisor_thread.start()

    def _supervisor_loop(self) -> None:
        while not self._supervisor_stop.wait(timeout=self._supervisor_interval_s):
            if self._stop_requested:
                break
            try:
                self.ensure_live()
            except Exception as exc:
                logger.debug("WGC supervisor check error: %s", exc)

    def start(self) -> None:
        """Start the background WGC capture session."""
        enable_dpi_awareness()
        with self._rebind_lock:
            if self._running and self._is_bound_window_alive():
                return
            self._stop_requested = False
            self._start_capture_session()
            self._last_restart_ts = time.monotonic()
            self._ensure_supervisor_started()

    def stop(self) -> None:
        """Stop the WGC capture session cleanly."""
        self._stop_requested = True
        self._supervisor_stop.set()
        sup = self._supervisor_thread
        self._supervisor_thread = None
        if sup is not None and sup.is_alive() and sup is not threading.current_thread():
            sup.join(timeout=1.5)
        with self._rebind_lock:
            self._stop_capture_session()
            self._bound_hwnd = None
            self._clear_stale_frame()

    def ensure_live(self, *, force_rebind: bool = False) -> bool:
        """Ensure WGC is bound to the live game HWND; seamlessly rebind if needed.

        Handles:
        - Splash window closing (`on_closed` / dead HWND).
        - Larger live D3D12 game window replacing a smaller splash/helper window.
        - Capture thread stopped unexpectedly.
        - Stale WGC frames (> `stale_frame_timeout_s`) while window is alive & non-minimized.
        """
        with self._rebind_lock:
            if self._stop_requested:
                return False

            now = time.monotonic()
            self._last_candidate_check_ts = now
            alive = self._is_bound_window_alive()
            if not alive:
                self._clear_stale_frame()
                if hasattr(self.window, "clear_dead_hwnd"):
                    self.window.clear_dead_hwnd()

            better_candidate: tuple[int, str] | None = None
            if self._auto_rebind and hasattr(self.window, "find_best_candidate"):
                try:
                    best = self.window.find_best_candidate()
                except Exception:
                    best = None
                if best is not None:
                    cand_hwnd, cand_title, cand_area = best
                    if not alive:
                        better_candidate = (cand_hwnd, cand_title)
                    elif cand_hwnd != self._bound_hwnd:
                        cur_area = self._current_window_client_area()
                        cur_min = self._is_bound_window_minimized()
                        if cur_min or cur_area <= 0 or cand_area > int(cur_area * 1.1):
                            better_candidate = (cand_hwnd, cand_title)

            cur_minimized = self._is_bound_window_minimized() if alive else False
            ref_ts = self._last_frame_ts if self._last_frame_ts > 0.0 else self._session_started_ts
            is_stale = bool(
                alive
                and not cur_minimized
                and self._running
                and ref_ts > 0.0
                and (now - ref_ts) > self._stale_frame_timeout_s
            )
            stale_restart_due = is_stale and (now - self._last_restart_ts) >= self._stale_frame_timeout_s

            needs_restart = bool(
                force_rebind
                or not alive
                or better_candidate is not None
                or not self._running
                or stale_restart_due
            )
            if not needs_restart:
                return True

            self._stop_capture_session()
            self._clear_stale_frame()

            if better_candidate is not None:
                self.window.hwnd, self.window.matched_title = better_candidate
                logger.info(
                    "Rebinding WGC capture to live window: %r (hwnd=%s)",
                    self.window.matched_title,
                    self.window.hwnd,
                )
            elif not alive:
                if not self.window.find_window(interactive=False):
                    self._bound_hwnd = None
                    return False

            try:
                self._start_capture_session()
                self._last_restart_ts = time.monotonic()
                self._ensure_supervisor_started()
                return True
            except Exception as exc:
                logger.warning("WGC rebind/start failed: %s", exc)
                self._bound_hwnd = None
                return False

    def capture_printwindow_snapshot(self) -> FrameSnapshot | None:
        """Non-intrusive offscreen PrintWindow(PW_RENDERFULLCONTENT) fallback.

        Captures the live DWM-composed window bitmap even when completely occluded
        without stealing foreground focus or sending any window messages that
        activate the game.
        """
        if sys.platform != "win32":
            return None
        if not self.window.hwnd or not self.window.is_window_alive():
            return None
        if self._is_bound_window_minimized():
            return None

        enable_dpi_awareness()
        win_rect = self.window.get_window_rect()
        if win_rect is None:
            return None
        w = int(win_rect[2]) - int(win_rect[0])
        h = int(win_rect[3]) - int(win_rect[1])
        if w <= 0 or h <= 0:
            return None

        try:
            import ctypes
            from ctypes import wintypes
            import numpy as np

            class _BITMAPINFOHEADER(ctypes.Structure):
                _fields_ = [
                    ("biSize", wintypes.DWORD),
                    ("biWidth", wintypes.LONG),
                    ("biHeight", wintypes.LONG),
                    ("biPlanes", wintypes.WORD),
                    ("biBitCount", wintypes.WORD),
                    ("biCompression", wintypes.DWORD),
                    ("biSizeImage", wintypes.DWORD),
                    ("biXPelsPerMeter", wintypes.LONG),
                    ("biYPelsPerMeter", wintypes.LONG),
                    ("biClrUsed", wintypes.DWORD),
                    ("biClrImportant", wintypes.DWORD),
                ]

            user32 = ctypes.windll.user32
            gdi32 = ctypes.windll.gdi32

            user32.GetDC.argtypes = [wintypes.HWND]
            user32.GetDC.restype = wintypes.HDC
            user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
            user32.ReleaseDC.restype = ctypes.c_int
            user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
            user32.PrintWindow.restype = wintypes.BOOL

            gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
            gdi32.CreateCompatibleDC.restype = wintypes.HDC
            gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
            gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
            gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
            gdi32.SelectObject.restype = wintypes.HGDIOBJ
            gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
            gdi32.DeleteObject.restype = wintypes.BOOL
            gdi32.DeleteDC.argtypes = [wintypes.HDC]
            gdi32.DeleteDC.restype = wintypes.BOOL
            gdi32.GetDIBits.argtypes = [
                wintypes.HDC,
                wintypes.HBITMAP,
                wintypes.UINT,
                wintypes.UINT,
                ctypes.c_void_p,
                ctypes.c_void_p,
                wintypes.UINT,
            ]
            gdi32.GetDIBits.restype = ctypes.c_int

            hdc_screen = user32.GetDC(0)
            if not hdc_screen:
                return None
            hdc_mem = None
            hbmp = None
            old_obj = None
            try:
                hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
                if not hdc_mem:
                    return None
                hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
                if not hbmp:
                    return None
                old_obj = gdi32.SelectObject(hdc_mem, hbmp)

                # PW_RENDERFULLCONTENT = 2 captures D3D/DWM offscreen surface without focus.
                ok = bool(user32.PrintWindow(wintypes.HWND(int(self.window.hwnd)), hdc_mem, 2))
                if not ok:
                    return None

                bmi = _BITMAPINFOHEADER()
                bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
                bmi.biWidth = w
                bmi.biHeight = -h  # top-down DIB
                bmi.biPlanes = 1
                bmi.biBitCount = 32
                bmi.biCompression = 0  # BI_RGB

                buf = np.empty((h, w, 4), dtype=np.uint8)
                lines = gdi32.GetDIBits(
                    hdc_mem,
                    hbmp,
                    0,
                    h,
                    buf.ctypes.data,
                    ctypes.byref(bmi),
                    0,
                )
                if lines <= 0:
                    return None
            finally:
                if hdc_mem and old_obj:
                    gdi32.SelectObject(hdc_mem, old_obj)
                if hbmp:
                    gdi32.DeleteObject(hbmp)
                if hdc_mem:
                    gdi32.DeleteDC(hdc_mem)
                user32.ReleaseDC(0, hdc_screen)

            return self._ingest_raw_buffer(buf, source="printwindow")
        except Exception as exc:
            logger.debug("PrintWindow fallback failed: %s", exc)
            return None

    def get_snapshot(self, timeout: float = 1.0) -> FrameSnapshot | None:
        """Return the latest immutable FrameSnapshot, auto-rebinding if needed
        and falling back to PrintWindow(PW_RENDERFULLCONTENT) when WGC has not
        delivered a fresh frame within `timeout`."""
        if self._stop_requested:
            return None

        now = time.monotonic()
        needs_check = (
            not self._running
            or not self._is_bound_window_alive()
            or (
                self._auto_rebind
                and (now - self._last_candidate_check_ts) >= 0.5
            )
            or (
                self._last_frame_ts > 0.0
                and (now - self._last_frame_ts) > self._stale_frame_timeout_s
            )
        )
        if needs_check:
            self.ensure_live()

        if not self._frame_ready.is_set() and timeout > 0:
            self._frame_ready.wait(timeout=timeout)

        if not self._is_bound_window_alive():
            self._clear_stale_frame()
            return None

        with self._frame_lock:
            snap = self._latest_snapshot
            last_ts = self._last_frame_ts

        is_stale = snap is not None and last_ts > 0.0 and (time.monotonic() - last_ts) > self._stale_frame_timeout_s
        if (snap is None or is_stale) and self._printwindow_fallback and self._capture_factory is None:
            pw_snap = self.capture_printwindow_snapshot()
            if pw_snap is not None:
                return pw_snap

        return snap
