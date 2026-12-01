"""Windows capture package: DPI awareness, window management, and WGC frames."""

from .dpi import enable_dpi_awareness, get_window_dpi
from .wgc import FrameProvider, FrameSnapshot, StaticFrameProvider, WgcFrameProvider
from .window import WINDOW_PRESETS, GameWindow

__all__ = [
    "DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2",
    "enable_dpi_awareness",
    "get_window_dpi",
    "WINDOW_PRESETS",
    "GameWindow",
    "FrameSnapshot",
    "FrameProvider",
    "StaticFrameProvider",
    "WgcFrameProvider",
]

from .dpi import DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
