"""Lightweight local FastAPI + WebSocket Web UI for a9auto-open."""

from __future__ import annotations

from .server import OfflineRuntimeAdapter, create_app, resolve_static_dir, run_server

__all__ = [
    "OfflineRuntimeAdapter",
    "create_app",
    "resolve_static_dir",
    "run_server",
]
