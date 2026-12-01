"""Immutable FrameSnapshot and Windows Graphics Capture (WGC) frame provider."""

from __future__ import annotations

import io
import logging
import threading
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Literal, Protocol, Sequence, runtime_checkable

if TYPE_CHECKING:
    import numpy as np
    from PIL import Image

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
    ) -> None:
        self.window = window
        self.crop_client_area = crop_client_area
        self.draw_border = draw_border
        self.cursor_capture = cursor_capture
        self._on_closed = on_closed
        self._capture_factory = capture_factory

        self._frame_lock = threading.Lock()
        self._latest_snapshot: FrameSnapshot | None = None
        self._frame_ready = threading.Event()
        self._frame_counter = 0

        self._running = False
        self._stop_requested = False
        self._capture_control: Any = None
        self._capture_thread: threading.Thread | None = None

    def is_running(self) -> bool:
        return self._running

    def _crop_frame_to_client(self, frame_bgr: Any) -> Any:
        if not self.crop_client_area:
            return frame_bgr
        left, top, right, bottom = self.window.get_client_offset()
        if left == 0 and top == 0 and right == 0 and bottom == 0:
            return frame_bgr
        h, w = int(frame_bgr.shape[0]), int(frame_bgr.shape[1])
        y1 = min(top, h)
        x1 = min(left, w)
        y2 = max(y1, h - bottom)
        x2 = max(x1, w - right)
        if y2 <= y1 or x2 <= x1:
            return frame_bgr
        return frame_bgr[y1:y2, x1:x2]

    def _ingest_raw_buffer(self, raw_buffer: Any) -> FrameSnapshot:
        """Convert a WGC frame buffer (BGRA or BGR ndarray) into a FrameSnapshot."""
        import numpy as np

        arr = np.asarray(raw_buffer, dtype=np.uint8)
        if arr.ndim == 3 and arr.shape[2] == 4:
            try:
                import cv2

                bgr = cv2.cvtColor(arr, cv2.COLOR_BGRA2BGR)
            except ImportError:
                bgr = arr[:, :, :3].copy()
        else:
            bgr = arr.copy()

        bgr = self._crop_frame_to_client(bgr)
        with self._frame_lock:
            self._frame_counter += 1
            snap = FrameSnapshot.from_bgr(
                bgr,
                timestamp=time.monotonic(),
                source="wgc",
                frame_id=self._frame_counter,
            )
            self._latest_snapshot = snap
            self._frame_ready.set()
            return snap

    def start(self) -> None:
        """Start the background WGC capture session."""
        if self._running:
            return

        if self.window.hwnd is None and not self.window.find_window(interactive=False):
            raise RuntimeError(f"Game window not found for title {self.window.window_title!r}")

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
                window_name=target_title,
            )

        self._stop_requested = False
        self._frame_ready.clear()

        @capture.event
        def on_frame_arrived(frame: Any, capture_control: Any) -> None:
            self._capture_control = capture_control
            if self._stop_requested:
                capture_control.stop()
                return
            try:
                self._ingest_raw_buffer(frame.frame_buffer)
            except Exception as exc:
                logger.debug("Dropped WGC frame due to error: %s", exc)

        @capture.event
        def on_closed() -> None:
            self._running = False
            self._capture_control = None
            logger.info("Windows Graphics Capture session closed")
            if self._on_closed is not None:
                try:
                    self._on_closed()
                except Exception as exc:
                    logger.warning("on_closed callback error: %s", exc)

        def _worker() -> None:
            try:
                capture.start()
            except Exception as exc:
                logger.error("WGC capture thread terminated with error: %s", exc)
            finally:
                self._running = False

        self._running = True
        self._capture_thread = threading.Thread(
            target=_worker,
            name="a9auto-wgc-capture",
            daemon=True,
        )
        self._capture_thread.start()
        logger.info("Started WGC frame capture for %r", target_title)

    def stop(self) -> None:
        """Stop the WGC capture session cleanly."""
        self._stop_requested = True
        control = self._capture_control
        if control is not None:
            try:
                control.stop()
            except Exception:
                pass
        thread = self._capture_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        self._capture_thread = None
        self._capture_control = None
        self._running = False

    def get_snapshot(self, timeout: float = 1.0) -> FrameSnapshot | None:
        """Return the latest immutable FrameSnapshot, waiting up to `timeout` seconds
        for the first frame if capture just started."""
        if not self._frame_ready.is_set() and timeout > 0:
            self._frame_ready.wait(timeout=timeout)
        with self._frame_lock:
            return self._latest_snapshot
