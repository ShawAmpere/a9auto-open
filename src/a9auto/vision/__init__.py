"""Vision package: RapidOCR engine, OpenCV template matching, and Web UI ROI inspector."""

from .inspector import RoiAnnotation, RoiInspector
from .ocr import OcrEngine, OcrRuleClause, edge_density, extract_white_text
from .template import TemplateMatcher

__all__ = [
    "OcrEngine",
    "OcrRuleClause",
    "extract_white_text",
    "edge_density",
    "TemplateMatcher",
    "RoiAnnotation",
    "RoiInspector",
]
