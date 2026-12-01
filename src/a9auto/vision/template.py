"""OpenCV grayscale template matcher and Spotlight sign detector."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Sequence

from a9auto.capture.wgc import FrameSnapshot
from a9auto.vision.ocr import edge_density

logger = logging.getLogger(__name__)

DEFAULT_SIGN_CROP: tuple[int, int, int, int] = (788, 132, 1113, 248)
DEFAULT_SIGN_EDGE_THRESHOLD: float = 0.05
DEFAULT_SIGN_TEMPLATE: str = "logo.jpg"
DEFAULT_SIGN_SPLIT_X: int = 100
DEFAULT_MATCH_THRESHOLD: float = 0.55


def _discover_templates_dir() -> Path:
    candidates = [
        Path.cwd() / "data" / "templates",
        Path(__file__).resolve().parents[3] / "data" / "templates",
    ]
    for path in candidates:
        if path.is_dir():
            return path
    return candidates[0]


class TemplateMatcher:
    """Loads and caches grayscale JPEG templates from `data/templates/` for OpenCV matching."""

    def __init__(
        self,
        templates_dir: Path | str | None = None,
        *,
        default_threshold: float = DEFAULT_MATCH_THRESHOLD,
    ) -> None:
        self.templates_dir = Path(templates_dir) if templates_dir is not None else _discover_templates_dir()
        self.default_threshold = float(default_threshold)
        self._lock = threading.Lock()
        self._cache: dict[str, Any] = {}

    def list_templates(self) -> list[str]:
        if not self.templates_dir.is_dir():
            return []
        return sorted(p.name for p in self.templates_dir.glob("*.jpg"))

    def load_template(self, template_name: str) -> Any:
        """Load a template as a cached 2D uint8 grayscale numpy array."""
        with self._lock:
            if template_name in self._cache:
                return self._cache[template_name]

        path = self.templates_dir / template_name
        if not path.is_file():
            logger.warning("Template image not found: %s", path)
            return None

        template = self._read_grayscale(path)
        if template is not None:
            with self._lock:
                self._cache[template_name] = template
        return template

    @staticmethod
    def _read_grayscale(path: Path) -> Any:
        try:
            import cv2
            import numpy as np

            # Use imdecode(fromfile) so non-ASCII Windows paths work reliably.
            raw = np.fromfile(str(path), dtype=np.uint8)
            img = cv2.imdecode(raw, cv2.IMREAD_GRAYSCALE)
            if img is not None:
                return img
        except ImportError:
            pass
        from PIL import Image
        import numpy as np

        return np.asarray(Image.open(path).convert("L"), dtype=np.uint8)

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def match_with_score(
        self,
        target: Any,
        template_name: str,
        *,
        threshold: float | None = None,
    ) -> tuple[tuple[int, int], float] | None:
        """Run normalized cross-correlation (`TM_CCOEFF_NORMED`) and return `((x, y), score)`."""
        import cv2
        import numpy as np

        template = self.load_template(template_name)
        if template is None:
            return None

        target_arr = np.asarray(target, dtype=np.uint8)
        if target_arr.ndim == 3:
            target_arr = cv2.cvtColor(target_arr, cv2.COLOR_BGR2GRAY)

        if target_arr.shape[0] < template.shape[0] or target_arr.shape[1] < template.shape[1]:
            logger.debug(
                "Target ROI %s smaller than template %s (%s)",
                target_arr.shape,
                template_name,
                template.shape,
            )
            return None

        eff_threshold = self.default_threshold if threshold is None else float(threshold)
        res = cv2.matchTemplate(target_arr, template, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        if float(max_val) < eff_threshold:
            return None
        return (int(max_loc[0]), int(max_loc[1])), float(max_val)

    def match(
        self,
        target: Any,
        template_name: str,
        *,
        threshold: float | None = None,
    ) -> tuple[int, int] | None:
        """Return `(x, y)` of the best template match above threshold, or `None`."""
        hit = self.match_with_score(target, template_name, threshold=threshold)
        return hit[0] if hit is not None else None

    def match_sign(
        self,
        snapshot: FrameSnapshot,
        *,
        crop: Sequence[int] = DEFAULT_SIGN_CROP,
        edge_threshold: float = DEFAULT_SIGN_EDGE_THRESHOLD,
        template_name: str = DEFAULT_SIGN_TEMPLATE,
        split_x: int = DEFAULT_SIGN_SPLIT_X,
        threshold: float | None = None,
    ) -> tuple[str | None, bool]:
        """Detect Spotlight sign direction (`logo.jpg` inside `(788, 132, 1113, 248)`).

        Automatically normalizes non-1080p crops back to the 1080p ROI size so
        `logo.jpg` template scale and `x < 100` threshold remain accurate across
        720p, 900p, and 1080p client resolutions.

        Returns:
            `("L", True)` if matched `x < split_x`, `("R", True)` if `x >= split_x`,
            or `(None, False)` if no sign is present.
        """
        crop_tuple = (int(crop[0]), int(crop[1]), int(crop[2]), int(crop[3]))
        roi = snapshot.crop_1080p(crop_tuple)
        if roi.size == 0:
            return None, False

        expected_w = crop_tuple[2] - crop_tuple[0]
        expected_h = crop_tuple[3] - crop_tuple[1]

        import cv2

        gray = (
            cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
            if snapshot.color_order == "BGR"
            else cv2.cvtColor(roi, cv2.COLOR_RGB2GRAY)
        )
        if gray.shape[1] != expected_w or gray.shape[0] != expected_h:
            gray = cv2.resize(gray, (expected_w, expected_h), interpolation=cv2.INTER_LINEAR)

        if edge_density(gray) < float(edge_threshold):
            return None, False

        position = self.match(gray, template_name, threshold=threshold)
        if position is None:
            return None, False

        x, _ = position
        return ("L" if x < int(split_x) else "R"), True
