"""Visual ROI Inspector overlay renderer for the Web UI and debugging."""

from __future__ import annotations

import io
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence

from a9auto.capture.wgc import FrameSnapshot
from a9auto.vision.ocr import OcrEngine

logger = logging.getLogger(__name__)

# Default BGR colors for overlay rendering.
_COLOR_MATCHED = (60, 210, 80)     # Green
_COLOR_UNMATCHED = (60, 90, 230)   # Red-orange
_COLOR_NEUTRAL = (230, 180, 50)    # Cyan-blue
_COLOR_CORE = (50, 210, 240)       # Amber-yellow


@dataclass(frozen=True)
class RoiAnnotation:
    """Single ROI box and optional recognized text to draw on a FrameSnapshot."""

    name: str
    rect_1080p: tuple[int, int, int, int]
    text: str = ""
    matched: bool | None = None
    color: tuple[int, int, int] | None = None  # BGR
    category: str = "rule"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "rect_1080p": list(self.rect_1080p),
            "text": self.text,
            "matched": self.matched,
            "category": self.category,
        }


def _find_cjk_font(size: int = 16) -> Any:
    """Attempt to load a Windows CJK TrueType font for crisp Chinese label rendering."""
    from PIL import ImageFont

    candidates = (
        Path(r"C:\Windows\Fonts\msyh.ttc"),
        Path(r"C:\Windows\Fonts\msyhbd.ttc"),
        Path(r"C:\Windows\Fonts\simhei.ttf"),
        Path(r"C:\Windows\Fonts\arial.ttf"),
    )
    for font_path in candidates:
        if font_path.is_file():
            try:
                return ImageFont.truetype(str(font_path), size=size)
            except Exception:
                continue
    return ImageFont.load_default()


class RoiInspector:
    """Draws configured/active OCR crop boxes and recognized text onto a FrameSnapshot."""

    def __init__(self, *, font_size: int = 16) -> None:
        self.font_size = int(font_size)
        self._font: Any = None

    def _resolve_color_bgr(self, ann: RoiAnnotation) -> tuple[int, int, int]:
        if ann.color is not None:
            return ann.color
        if ann.matched is True:
            return _COLOR_MATCHED
        if ann.matched is False:
            return _COLOR_UNMATCHED
        if ann.category == "core":
            return _COLOR_CORE
        return _COLOR_NEUTRAL

    def collect_configured_rois(
        self,
        ocr: OcrEngine,
        *,
        include_rules: bool = True,
        include_core: bool = True,
        rule_filter: Sequence[str] | None = None,
    ) -> list[RoiAnnotation]:
        """Collect configured ROI rectangles from an OcrEngine (without running OCR)."""
        annotations: list[RoiAnnotation] = []
        if include_core:
            for key, crop in ocr.progress_crops.items():
                annotations.append(
                    RoiAnnotation(name=f"progress:{key}", rect_1080p=crop, category="core")
                )
            annotations.append(
                RoiAnnotation(name="distance", rect_1080p=ocr.distance_crop, category="core")
            )
            sign_cfg = ocr.raw_config.get("sign") or {}
            if "crop" in sign_cfg:
                c = sign_cfg["crop"]
                annotations.append(
                    RoiAnnotation(
                        name="sign",
                        rect_1080p=(int(c[0]), int(c[1]), int(c[2]), int(c[3])),
                        category="core",
                    )
                )

        if include_rules:
            selected = list(rule_filter) if rule_filter is not None else ocr.list_rules()
            for rule_name in selected:
                clauses = ocr.get_rule_clauses(rule_name)
                for idx, clause in enumerate(clauses):
                    label = rule_name if len(clauses) == 1 else f"{rule_name}[{idx}]"
                    annotations.append(
                        RoiAnnotation(name=label, rect_1080p=clause.crop, category="rule")
                    )
        return annotations

    def inspect_snapshot(
        self,
        snapshot: FrameSnapshot,
        ocr: OcrEngine,
        *,
        rule_names: Sequence[str] | None = None,
        include_core: bool = True,
    ) -> list[RoiAnnotation]:
        """Evaluate selected OCR rules & core regions on a single FrameSnapshot and return annotations."""
        annotations: list[RoiAnnotation] = []
        if include_core:
            for key, crop in ocr.progress_crops.items():
                text = ocr.read_region(snapshot, crop, single_line=True, grayscale=True)
                annotations.append(
                    RoiAnnotation(
                        name=f"progress:{key}",
                        rect_1080p=crop,
                        text=text,
                        matched=bool(text.strip()),
                        category="core",
                    )
                )
            dist_text = ocr.read_region(snapshot, ocr.distance_crop, single_line=True, grayscale=True)
            annotations.append(
                RoiAnnotation(
                    name="distance",
                    rect_1080p=ocr.distance_crop,
                    text=dist_text,
                    matched=("M" in dist_text),
                    category="core",
                )
            )

        selected = list(rule_names) if rule_names is not None else []
        for rule_name in selected:
            clauses = ocr.get_rule_clauses(rule_name)
            for idx, clause in enumerate(clauses):
                text = ocr.read_region(
                    snapshot=snapshot,
                    crop=clause.crop,
                    single_line=clause.single_line,
                    grayscale=clause.grayscale,
                    keep_white=clause.keep_white,
                    invert=clause.invert,
                    edge_check=clause.edge_check,
                    edge_threshold=clause.edge_threshold,
                    replace_newlines=clause.replace_newlines,
                )
                matched = any(tok in text for tok in clause.tokens)
                label = rule_name if len(clauses) == 1 else f"{rule_name}[{idx}]"
                annotations.append(
                    RoiAnnotation(
                        name=label,
                        rect_1080p=clause.crop,
                        text=text,
                        matched=matched,
                        category="rule",
                    )
                )
        return annotations

    def annotations_from_observations(
        self,
        ocr: OcrEngine,
        *,
        frame_id: int | None = None,
    ) -> list[RoiAnnotation]:
        """Convert recent live OCR observations into deduplicated RoiAnnotations."""
        latest: dict[tuple[str, tuple[int, int, int, int]], RoiAnnotation] = {}
        for obs in ocr.get_recent_observations(frame_id=frame_id):
            if obs.crop is None:
                continue
            latest[(obs.name, obs.crop)] = RoiAnnotation(
                name=obs.name,
                rect_1080p=obs.crop,
                text=obs.text,
                matched=obs.matched,
                category="active",
            )
        return list(latest.values())

    def render_overlay(
        self,
        snapshot: FrameSnapshot,
        annotations: Sequence[RoiAnnotation],
        *,
        show_labels: bool = True,
        thickness: int = 2,
    ) -> Any:
        """Render ROI rectangles and labels onto a BGR copy of `snapshot`."""
        import numpy as np

        try:
            from PIL import Image, ImageDraw

            rgb = snapshot.to_rgb().copy()
            pil_img = Image.fromarray(rgb, mode="RGB")
            draw = ImageDraw.Draw(pil_img)
            if show_labels and self._font is None:
                self._font = _find_cjk_font(self.font_size)

            for ann in annotations:
                x1, y1, x2, y2 = snapshot.scale_rect_from_1080p(ann.rect_1080p)
                bgr = self._resolve_color_bgr(ann)
                rgb_color = (bgr[2], bgr[1], bgr[0])
                draw.rectangle([x1, y1, x2, y2], outline=rgb_color, width=max(1, int(thickness)))
                if show_labels:
                    label = f"{ann.name}: {ann.text}" if ann.text else ann.name
                    text_y = max(0, y1 - self.font_size - 4)
                    bbox = draw.textbbox((x1, text_y), label, font=self._font)
                    draw.rectangle(
                        [bbox[0] - 2, bbox[1] - 1, bbox[2] + 2, bbox[3] + 1],
                        fill=rgb_color,
                    )
                    draw.text((x1, text_y), label, fill=(10, 10, 10), font=self._font)

            out_rgb = np.asarray(pil_img, dtype=np.uint8)
            return out_rgb[:, :, ::-1].copy()
        except ImportError:
            import cv2

            canvas = snapshot.to_bgr().copy()
            for ann in annotations:
                x1, y1, x2, y2 = snapshot.scale_rect_from_1080p(ann.rect_1080p)
                color = self._resolve_color_bgr(ann)
                cv2.rectangle(canvas, (x1, y1), (x2, y2), color, max(1, int(thickness)))
                if show_labels:
                    label = f"{ann.name}: {ann.text}" if ann.text else ann.name
                    ascii_label = label.encode("ascii", errors="replace").decode("ascii")
                    cv2.putText(
                        canvas,
                        ascii_label,
                        (x1, max(14, y1 - 4)),
                        cv2.FONT_HERSHEY_SIMPLEX,
                        0.45,
                        color,
                        1,
                        cv2.LINE_AA,
                    )
            return canvas

    def render_bytes(
        self,
        snapshot: FrameSnapshot,
        annotations: Sequence[RoiAnnotation],
        *,
        fmt: Literal["jpeg", "png"] = "jpeg",
        quality: int = 85,
        show_labels: bool = True,
        thickness: int = 2,
    ) -> bytes:
        """Render the ROI debug overlay and encode directly to JPEG or PNG bytes."""
        overlay_bgr = self.render_overlay(
            snapshot,
            annotations,
            show_labels=show_labels,
            thickness=thickness,
        )
        fmt_lower = fmt.lower()
        try:
            import cv2

            if fmt_lower in ("jpg", "jpeg"):
                ok, buf = cv2.imencode(".jpg", overlay_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
            elif fmt_lower == "png":
                ok, buf = cv2.imencode(".png", overlay_bgr)
            else:
                raise ValueError(f"Unsupported image format: {fmt!r}")
            if ok:
                return buf.tobytes()
        except ImportError:
            pass

        from PIL import Image

        pil_img = Image.fromarray(overlay_bgr[:, :, ::-1], mode="RGB")
        bio = io.BytesIO()
        if fmt_lower in ("jpg", "jpeg"):
            pil_img.save(bio, format="JPEG", quality=int(quality))
        elif fmt_lower == "png":
            pil_img.save(bio, format="PNG")
        else:
            raise ValueError(f"Unsupported image format: {fmt!r}")
        return bio.getvalue()
