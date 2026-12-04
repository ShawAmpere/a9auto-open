"""FastAPI + WebSocket local console server for a9auto-open.

Pure local loopback web server with zero cloud/auth dependencies and zero
frontend build toolchain (vanilla HTML/CSS/JS bundled cleanly by PyInstaller).
Works seamlessly with both a live ``AutomationRuntime`` and an offline
dry-run-safe ``OfflineRuntimeAdapter`` for testing and route editing.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import asdict
import json
import logging
from pathlib import Path
import re
import sys
import threading
import time
import tomllib
from typing import Any
import webbrowser

from fastapi import Body, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from a9auto.config import (
    WINDOW_PRESETS,
    AppConfig,
    _deep_merge,
    _load_yaml_dict,
    migrate_legacy_toml_dict,
    normalize_mode,
    parse_legacy_toml,
    resolve_project_root,
    save_config,
)
from a9auto.domain.models import TrackRoute
from a9auto.domain.repository import TrackRepository
from a9auto.domain.rules import ACTION_ORDER, expand_route_actions
from a9auto.engine.page_fsm import IncidentRecorder
from a9auto.engine.stats import LocalStatsStore
from a9auto.input.vigem import get_vigem_setup_guidance
from a9auto.vision.inspector import RoiAnnotation, RoiInspector
from a9auto.vision.ocr import OcrEngine

logger = logging.getLogger(__name__)

_SAFE_INCIDENT_ID_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


def resolve_static_dir() -> Path:
    """Resolve the bundled ``static/`` directory in source and PyInstaller frozen layouts."""
    here = Path(__file__).resolve().parent / "static"
    if here.is_dir():
        return here
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        for rel in (("a9auto", "web", "static"), ("web", "static"), ("static",)):
            candidate = Path(meipass).joinpath(*rel)
            if candidate.is_dir():
                return candidate
    return here


def _load_isolated_config(
    project_root: Path,
    config_path: Path,
) -> AppConfig:
    """Load config from ``config_path`` merged over ``project_root/data/config.default.yaml``."""
    base_dict: dict[str, Any] = {}
    default_yaml = project_root / "data" / "config.default.yaml"
    if default_yaml.is_file():
        try:
            base_dict = _load_yaml_dict(default_yaml)
        except Exception as exc:
            logger.warning("Failed to load default config %s: %s", default_yaml, exc)
            base_dict = AppConfig().to_dict()
    else:
        base_dict = AppConfig().to_dict()

    override_dict: dict[str, Any] = {}
    if config_path.is_file():
        override_dict = _load_yaml_dict(config_path)

    return AppConfig.from_dict(_deep_merge(base_dict, override_dict))


def _make_test_frame(width: int = 1280, height: int = 720) -> Any:
    """Build an offline synthetic FrameSnapshot for ROI layout inspection."""
    import numpy as np
    from a9auto.capture.wgc import FrameSnapshot

    canvas = np.full((height, width, 3), (24, 28, 36), dtype=np.uint8)
    # Subtle 16:9 reference grid lines (BGR)
    canvas[::90, :, :] = (38, 44, 56)
    canvas[:, ::160, :] = (38, 44, 56)
    # Simulated top progress bar region highlight
    canvas[20:110, 100:310, :] = (42, 52, 68)
    return FrameSnapshot.from_bgr(canvas, timestamp=time.monotonic(), source="test_frame", frame_id=1)


class OfflineRuntimeAdapter:
    """Dry-run-safe runtime used when ``create_app(runtime=None)`` runs offline or in tests."""

    def __init__(
        self,
        *,
        project_root: Path | None = None,
        config: AppConfig | None = None,
        config_path: Path | None = None,
        dry_run: bool = True,
    ) -> None:
        self.project_root = (project_root or resolve_project_root()).resolve()
        self.config_path = (
            Path(config_path).resolve()
            if config_path is not None
            else (self.project_root / "data" / "config.yaml").resolve()
        )
        self.config = config if config is not None else _load_isolated_config(self.project_root, self.config_path)
        self.data_dir = self.config.resolve_data_dir(self.project_root)
        self.logs_dir = self.config.resolve_logs_dir(self.project_root)

        self.track_repository = TrackRepository(self.data_dir / "tracks")
        self.stats_store = LocalStatsStore(self.logs_dir / "stats.jsonl")
        self.incident_recorder = IncidentRecorder(self.logs_dir / "incidents")
        rules_path = self.data_dir / "rules" / "ocr.yaml"
        self.ocr = OcrEngine(rules_path=rules_path if rules_path.is_file() else None)
        self.roi_inspector = RoiInspector()

        self._lock = threading.RLock()
        self._state: str = "IDLE"
        self._dry_run: bool = bool(dry_run)
        self._mode: str = self.config.task.mode
        self._track: str | None = None
        self._track_cn: str | None = None
        self._progress: int = -1
        self._current_page: str = "idle"
        self._started_at: float | None = None
        self._logs: deque[dict[str, Any]] = deque(maxlen=500)
        self._subscribers: list[Callable[[dict[str, Any]], None]] = []

        self._record_log("INFO", "Offline dry-run runtime initialized.", source="runtime")

    def _record_log(self, level: str, message: str, *, source: str = "runtime") -> dict[str, Any]:
        entry = {
            "type": "log",
            "timestamp": time.time(),
            "level": level.upper(),
            "source": source,
            "message": message,
        }
        with self._lock:
            self._logs.append(entry)
        self._publish(entry)
        return entry

    def _publish(self, event: dict[str, Any]) -> None:
        with self._lock:
            callbacks = list(self._subscribers)
        for cb in callbacks:
            try:
                cb(event)
            except Exception as exc:
                logger.debug("Event subscriber error: %s", exc)

    def subscribe_events(self, callback: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)

        def _unsubscribe() -> None:
            self.unsubscribe_events(callback)

        return _unsubscribe

    def unsubscribe_events(self, callback: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            try:
                self._subscribers.remove(callback)
            except ValueError:
                pass

    def recent_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._logs)
        return items[-limit:] if limit > 0 else items

    def start(self, dry_run: bool | None = None) -> dict[str, Any]:
        with self._lock:
            if dry_run is not None:
                self._dry_run = bool(dry_run)
            self._state = "RUNNING"
            self._started_at = time.time()
            self._current_page = "running_offline"
        self._record_log("INFO", f"Runtime started (dry_run={self._dry_run}, mode={self._mode}).")
        status = self.get_status()
        self._publish({"type": "status", "data": status})
        return status

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._state = "STOPPED"
            self._current_page = "stopped"
        self._record_log("INFO", "Runtime stopped.")
        status = self.get_status()
        self._publish({"type": "status", "data": status})
        return status

    def pause(self) -> dict[str, Any]:
        with self._lock:
            if self._state == "RUNNING":
                self._state = "PAUSED_UNFOCUSED"
        self._record_log("INFO", f"Runtime paused (state={self._state}).")
        status = self.get_status()
        self._publish({"type": "status", "data": status})
        return status

    def resume(self) -> dict[str, Any]:
        with self._lock:
            if self._state in ("PAUSED", "PAUSED_UNFOCUSED"):
                self._state = "RUNNING"
        self._record_log("INFO", f"Runtime resumed (state={self._state}).")
        status = self.get_status()
        self._publish({"type": "status", "data": status})
        return status

    def emergency_kill(self) -> dict[str, Any]:
        with self._lock:
            self._state = "STOPPED"
            self._current_page = "killed"
        self._record_log("WARNING", "EMERGENCY KILL triggered: release_all() + stop().", source="kill_switch")
        status = self.get_status()
        self._publish({"type": "status", "data": status})
        return status

    def set_dry_run(self, enabled: bool) -> dict[str, Any]:
        with self._lock:
            self._dry_run = bool(enabled)
            self.config.runtime.dry_run = self._dry_run
        self._record_log("INFO", f"Dry-Run mode set to {self._dry_run}.")
        status = self.get_status()
        self._publish({"type": "status", "data": status})
        return status

    def reload_config(self) -> AppConfig:
        with self._lock:
            self.config = _load_isolated_config(self.project_root, self.config_path)
            self._mode = self.config.task.mode
            self.data_dir = self.config.resolve_data_dir(self.project_root)
            self.logs_dir = self.config.resolve_logs_dir(self.project_root)
        self._record_log("INFO", f"Configuration reloaded from {self.config_path}.")
        self._publish({"type": "status", "data": self.get_status()})
        return self.config

    def list_incidents(self) -> list[Path]:
        return self.incident_recorder.list_incidents()

    def capture_roi_debug(self, snapshot: Any = None) -> tuple[bytes | None, dict[str, Any]]:
        if snapshot is None:
            return None, {"available": False, "mode": "unavailable", "annotations": []}
        anns = self.roi_inspector.collect_configured_rois(self.ocr, include_rules=False, include_core=True)
        jpg = self.roi_inspector.render_bytes(snapshot, anns, fmt="jpeg")
        return jpg, {
            "available": True,
            "mode": "live",
            "frame": {"width": snapshot.width, "height": snapshot.height, "source": snapshot.source},
            "annotations": [a.to_dict() for a in anns],
        }

    def get_status(self) -> dict[str, Any]:
        vigem = get_vigem_setup_guidance()
        with self._lock:
            uptime_s = round(time.time() - self._started_at, 1) if self._started_at and self._state == "RUNNING" else 0.0
            return {
                "state": self._state,
                "dry_run": self._dry_run,
                "mode": self._mode,
                "track": self._track,
                "track_cn": self._track_cn,
                "progress": self._progress,
                "current_page": self._current_page,
                "focus_ok": False,
                "focus": {
                    "focused": False,
                    "guard_enabled": bool(self.config.window.focus_guard),
                    "window_found": False,
                },
                "spend_guard_enabled": bool(self.config.safety.spend_guard_enabled),
                "spend_guard": {
                    "enabled": bool(self.config.safety.spend_guard_enabled),
                    "allow_premium_spend": bool(self.config.safety.allow_premium_spend),
                    "max_session_spends": int(self.config.safety.max_premium_spends_per_session),
                    "blocked_count": 0,
                },
                "vigem": vigem,
                "vigem_installed": bool(vigem.get("installed", False)),
                "vigem_installer_path": vigem.get("installer_path"),
                "kill_switch_hotkey": self.config.runtime.kill_switch_hotkey,
                "uptime_s": uptime_s,
                "offline_adapter": True,
                "timestamp": time.time(),
            }


def _resolve_runtime_attr(runtime: Any, *names: str) -> Any:
    for name in names:
        val = getattr(runtime, name, None)
        if val is not None:
            return val
    return None


def _normalize_status_payload(raw_status: Mapping[str, Any], cfg: AppConfig) -> dict[str, Any]:
    """Ensure ``GET /api/status`` always exposes the complete documented field set."""
    status = dict(raw_status)
    vigem = status.get("vigem")
    if not isinstance(vigem, Mapping):
        vigem = get_vigem_setup_guidance()
        status["vigem"] = vigem
    else:
        vigem = dict(vigem)
        status["vigem"] = vigem

    status.setdefault("vigem_installed", bool(vigem.get("installed", False)))
    status.setdefault("vigem_installer_path", vigem.get("installer_path"))
    status.setdefault("state", "IDLE")
    status.setdefault("dry_run", bool(cfg.runtime.dry_run))
    status.setdefault("mode", cfg.task.mode)
    status.setdefault("track", None)
    status.setdefault("track_cn", None)
    status.setdefault("progress", -1)

    page_val = status.get("current_page") or status.get("page") or ""
    status["current_page"] = page_val
    status.setdefault("page", page_val)

    focus_info = status.get("focus")
    if not isinstance(focus_info, Mapping):
        focused = bool(status.get("focus_ok", status.get("focused", False)))
        guard_enabled = bool(status.get("focus_guard_enabled", cfg.window.focus_guard))
        focus_info = {
            "focused": focused,
            "guard_enabled": guard_enabled,
            "window_found": bool(status.get("window_found", focused)),
        }
        status["focus"] = focus_info
    status.setdefault("focus_ok", bool(focus_info.get("focused", False)))
    status.setdefault("focused", bool(focus_info.get("focused", False)))
    status.setdefault("focus_guard_enabled", bool(focus_info.get("guard_enabled", cfg.window.focus_guard)))

    spend_info = status.get("spend_guard")
    if not isinstance(spend_info, Mapping):
        spend_info = {
            "enabled": bool(status.get("spend_guard_enabled", cfg.safety.spend_guard_enabled)),
            "allow_premium_spend": bool(cfg.safety.allow_premium_spend),
            "max_session_spends": int(cfg.safety.max_premium_spends_per_session),
            "blocked_count": 0,
        }
        status["spend_guard"] = spend_info
    else:
        spend_info = dict(spend_info)
        spend_info.setdefault("enabled", bool(status.get("spend_guard_enabled", cfg.safety.spend_guard_enabled)))
        status["spend_guard"] = spend_info
    status.setdefault("spend_guard_enabled", bool(spend_info.get("enabled", cfg.safety.spend_guard_enabled)))
    status.setdefault("kill_switch_hotkey", cfg.runtime.kill_switch_hotkey)
    status.setdefault("timestamp", time.time())
    return status


def _is_custom_route(route: TrackRoute) -> bool:
    return str(route.source or "").startswith("custom:")


def _serialize_track_summary(route: TrackRoute) -> dict[str, Any]:
    meta = route.metadata
    return {
        "key": route.key,
        "trackcn": route.trackcn or (meta.trackcn if meta else ""),
        "location": meta.location if meta else "",
        "track_lite": meta.track_lite if meta else "",
        "length": meta.length if meta else 0,
        "source": route.source,
        "is_custom": _is_custom_route(route),
        "need_improve": bool(route.need_improve),
        "progress_unit": route.progress_unit,
        "action_count": len(route.actions),
        "effective_action_count": len(route.effective_actions()),
    }


def _serialize_track_detail(route: TrackRoute) -> dict[str, Any]:
    summary = _serialize_track_summary(route)
    raw_full = {action: list(route.raw_actions.get(action, [])) for action in ACTION_ORDER}
    events = [
        {
            "progress": ev.progress,
            "action": ev.action,
            "duration": ev.duration,
            "delay": ev.delay,
        }
        for ev in route.actions
    ]
    effective = [
        {
            "progress": ev.progress,
            "action": ev.action,
            "duration": ev.duration,
            "delay": ev.delay,
        }
        for ev in route.effective_actions()
    ]
    summary.update(
        {
            "raw_actions": raw_full,
            "events": events,
            "effective_events": effective,
            "action_order": list(ACTION_ORDER),
            "metadata": asdict(route.metadata) if route.metadata is not None else None,
        }
    )
    return summary


def _extract_actions_payload(body: Any) -> tuple[dict[str, Any], bool, str | None]:
    if not isinstance(body, Mapping):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object.")
    need_improve = bool(body.get("need_improve", False))
    filename = body.get("filename")
    if filename is not None:
        filename = str(filename).strip() or None
    if isinstance(body.get("actions"), Mapping):
        actions_map = dict(body["actions"])
    else:
        actions_map = {
            k: v
            for k, v in body.items()
            if k not in {"need_improve", "filename", "key", "source", "_source"}
        }
    if not isinstance(actions_map, dict):
        raise HTTPException(status_code=400, detail="Actions payload must be a JSON object.")
    return actions_map, need_improve, filename


def create_app(
    runtime: Any = None,
    *,
    project_root: str | Path | None = None,
    config_path: str | Path | None = None,
) -> FastAPI:
    """Create the FastAPI Web UI application.

    Accepts:
      - ``runtime``: an ``AutomationRuntime`` (or test double), an ``AppConfig``, or ``None``.
      - ``project_root``: optional repository / app root directory (useful for isolated tests).
      - ``config_path``: optional override path for ``GET/PUT /api/config`` persistence.
    """
    resolved_root = Path(project_root).resolve() if project_root is not None else resolve_project_root()

    initial_config: AppConfig | None = None
    if isinstance(runtime, AppConfig):
        initial_config = runtime
        runtime = None

    if runtime is None:
        effective_cfg_path = (
            Path(config_path).resolve()
            if config_path is not None
            else (resolved_root / "data" / "config.yaml").resolve()
        )
        effective_dry_run = True if initial_config is None else bool(initial_config.runtime.dry_run)
        try:
            from a9auto.engine.runtime import AutomationRuntime

            rt = AutomationRuntime(
                config=initial_config,
                config_path=effective_cfg_path,
                project_root=resolved_root,
                dry_run=effective_dry_run,
                enable_kill_switch=False,
            )
        except ImportError:
            rt = OfflineRuntimeAdapter(
                project_root=resolved_root,
                config=initial_config,
                config_path=effective_cfg_path,
                dry_run=effective_dry_run,
            )
    else:
        rt = runtime

    def _get_config() -> AppConfig:
        cfg = _resolve_runtime_attr(rt, "config", "app_config")
        if isinstance(cfg, AppConfig):
            return cfg
        return _load_isolated_config(resolved_root, _get_config_path())

    def _get_config_path() -> Path:
        if config_path is not None:
            return Path(config_path).resolve()
        rt_cfg_path = _resolve_runtime_attr(rt, "config_path")
        if rt_cfg_path is not None:
            return Path(rt_cfg_path).resolve()
        return (resolved_root / "data" / "config.yaml").resolve()

    def _get_repo() -> TrackRepository:
        repo = _resolve_runtime_attr(rt, "repository", "track_repository", "track_repo", "repo")
        if repo is not None:
            return repo
        nonlocal _fallback_repo
        if _fallback_repo is None:
            cfg = _get_config()
            _fallback_repo = TrackRepository(cfg.resolve_data_dir(resolved_root) / "tracks")
        return _fallback_repo

    def _get_stats() -> LocalStatsStore:
        store = _resolve_runtime_attr(rt, "stats_store", "stats")
        if store is not None:
            return store
        nonlocal _fallback_stats
        if _fallback_stats is None:
            cfg = _get_config()
            _fallback_stats = LocalStatsStore(cfg.resolve_logs_dir(resolved_root) / "stats.jsonl")
        return _fallback_stats

    def _get_incident_recorder() -> IncidentRecorder:
        rec = _resolve_runtime_attr(rt, "incident_recorder", "incidents")
        if rec is not None:
            return rec
        nonlocal _fallback_incidents
        if _fallback_incidents is None:
            cfg = _get_config()
            _fallback_incidents = IncidentRecorder(cfg.resolve_logs_dir(resolved_root) / "incidents")
        return _fallback_incidents

    def _get_ocr() -> OcrEngine:
        ocr = _resolve_runtime_attr(rt, "ocr", "ocr_engine")
        if ocr is not None:
            return ocr
        nonlocal _fallback_ocr
        if _fallback_ocr is None:
            cfg = _get_config()
            rules_path = cfg.resolve_data_dir(resolved_root) / "rules" / "ocr.yaml"
            _fallback_ocr = OcrEngine(rules_path=rules_path if rules_path.is_file() else None)
        return _fallback_ocr

    _fallback_repo: TrackRepository | None = None
    _fallback_stats: LocalStatsStore | None = None
    _fallback_incidents: IncidentRecorder | None = None
    _fallback_ocr: OcrEngine | None = None
    _roi_inspector = _resolve_runtime_attr(rt, "roi_inspector") or RoiInspector()

    app = FastAPI(
        title="a9auto-open Local Console",
        description="Pure local Windows PC automation console for Asphalt 9 / ALU",
        version="0.1.0",
    )
    app.state.runtime = rt
    app.state.project_root = resolved_root

    static_dir = resolve_static_dir()
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # ---- Frontend entry ----

    @app.get("/", include_in_schema=False)
    def serve_index() -> Response:
        index_file = static_dir / "index.html"
        if not index_file.is_file():
            raise HTTPException(status_code=500, detail="Web UI static/index.html not found.")
        return FileResponse(index_file, media_type="text/html; charset=utf-8")

    # ---- Status & logs ----

    @app.get("/api/status")
    def api_status() -> dict[str, Any]:
        get_status_fn = getattr(rt, "get_status", None)
        raw = get_status_fn() if callable(get_status_fn) else {}
        if not isinstance(raw, Mapping):
            raw = {}
        return _normalize_status_payload(raw, _get_config())

    @app.get("/api/logs")
    def api_logs(limit: int = Query(default=100, ge=1, le=1000)) -> dict[str, Any]:
        recent_fn = getattr(rt, "recent_logs", None)
        logs = recent_fn(limit=limit) if callable(recent_fn) else []
        return {"logs": list(logs)}

    # ---- Lifecycle controls ----

    @app.post("/api/control/start")
    def api_control_start(body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        payload = body or {}
        dry_run = payload.get("dry_run")
        mode = payload.get("mode")
        if mode is not None:
            cfg = _get_config()
            cfg.task.mode = normalize_mode(str(mode), cfg.task.mode)
            if hasattr(rt, "_mode"):
                try:
                    setattr(rt, "_mode", cfg.task.mode)
                except Exception:
                    pass
        start_fn = getattr(rt, "start", None)
        if not callable(start_fn):
            raise HTTPException(status_code=501, detail="Runtime does not support start().")
        try:
            if dry_run is None:
                start_fn()
            else:
                start_fn(dry_run=bool(dry_run))
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True, "status": api_status()}

    @app.post("/api/control/stop")
    def api_control_stop() -> dict[str, Any]:
        stop_fn = getattr(rt, "stop", None)
        if not callable(stop_fn):
            raise HTTPException(status_code=501, detail="Runtime does not support stop().")
        stop_fn()
        return {"ok": True, "status": api_status()}

    @app.post("/api/control/pause")
    def api_control_pause() -> dict[str, Any]:
        pause_fn = getattr(rt, "pause", None)
        if not callable(pause_fn):
            raise HTTPException(status_code=501, detail="Runtime does not support pause().")
        pause_fn()
        return {"ok": True, "status": api_status()}

    @app.post("/api/control/resume")
    def api_control_resume() -> dict[str, Any]:
        resume_fn = getattr(rt, "resume", None)
        if not callable(resume_fn):
            raise HTTPException(status_code=501, detail="Runtime does not support resume().")
        resume_fn()
        return {"ok": True, "status": api_status()}

    @app.post("/api/control/kill")
    def api_control_kill() -> dict[str, Any]:
        kill_fn = getattr(rt, "emergency_kill", None)
        if callable(kill_fn):
            kill_fn()
        else:
            backend = getattr(rt, "backend", None)
            if backend is not None and callable(getattr(backend, "release_all", None)):
                backend.release_all()
            stop_fn = getattr(rt, "stop", None)
            if callable(stop_fn):
                stop_fn()
        return {"ok": True, "killed": True, "status": api_status()}

    @app.post("/api/control/dry-run")
    def api_control_dry_run(body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        if "enabled" not in body or not isinstance(body["enabled"], bool):
            raise HTTPException(status_code=422, detail="Payload must contain boolean field 'enabled'.")
        enabled = bool(body["enabled"])
        set_fn = getattr(rt, "set_dry_run", None)
        if not callable(set_fn):
            raise HTTPException(status_code=501, detail="Runtime does not support set_dry_run().")
        set_fn(enabled)
        return {"ok": True, "dry_run": enabled, "status": api_status()}

    # ---- Config management ----

    def _reload_runtime_config(candidate_cfg: AppConfig, *, explicit_flag: bool = False) -> None:
        reload_fn = getattr(rt, "reload_config", None)
        if callable(reload_fn):
            try:
                try:
                    reload_fn(candidate_cfg, explicit_spend_override=explicit_flag)
                except TypeError:
                    try:
                        reload_fn(candidate_cfg)
                    except TypeError:
                        reload_fn()
            except Exception as exc:
                logger.warning("Runtime reload_config() failed: %s", exc)
        elif hasattr(rt, "config"):
            try:
                setattr(rt, "config", candidate_cfg)
            except Exception:
                pass

    @app.get("/api/config")
    def api_get_config() -> dict[str, Any]:
        cfg_path = _get_config_path()
        cfg = _load_isolated_config(resolved_root, cfg_path) if cfg_path.is_file() else _get_config()
        default_toml = (resolved_root / "config.toml").resolve()
        return {
            "config": cfg.to_dict(),
            "config_path": str(cfg_path),
            "default_toml_path": str(default_toml),
            "toml_exists": default_toml.is_file(),
            "window_presets": list(WINDOW_PRESETS.keys()),
        }

    @app.put("/api/config")
    def api_put_config(
        body: dict[str, Any] = Body(...),
        confirm_disable_spend_guard: bool = Query(default=False),
    ) -> dict[str, Any]:
        if not isinstance(body, Mapping):
            raise HTTPException(status_code=400, detail="Config payload must be a JSON object.")

        explicit_flag = bool(
            confirm_disable_spend_guard
            or body.get("confirm_disable_spend_guard") is True
            or body.get("_confirm_disable_spend_guard") is True
            or body.get("explicit_spend_guard_override") is True
        )
        raw_update = body["config"] if isinstance(body.get("config"), Mapping) else body
        cleaned_update = {
            k: v
            for k, v in raw_update.items()
            if k not in {"confirm_disable_spend_guard", "_confirm_disable_spend_guard", "explicit_spend_guard_override"}
        }

        cfg_path = _get_config_path()
        current_cfg = _load_isolated_config(resolved_root, cfg_path) if cfg_path.is_file() else _get_config()
        merged_dict = _deep_merge(current_cfg.to_dict(), cleaned_update)

        try:
            candidate_cfg = AppConfig.from_dict(merged_dict)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid configuration values: {exc}") from exc

        # Hard Spend Guard protection: never silently disable Spend Guard or enable premium spend.
        disabling_guard = not candidate_cfg.safety.spend_guard_enabled and (
            current_cfg.safety.spend_guard_enabled or "safety" in cleaned_update
        )
        enabling_spend = candidate_cfg.safety.allow_premium_spend and (
            not current_cfg.safety.allow_premium_spend or "safety" in cleaned_update
        )
        if (disabling_guard or enabling_spend) and not explicit_flag:
            raise HTTPException(
                status_code=400,
                detail=(
                    "Spend Guard cannot be disabled or premium spending enabled without explicit "
                    "confirmation ('confirm_disable_spend_guard': true)."
                ),
            )

        save_config(candidate_cfg, cfg_path)
        _reload_runtime_config(candidate_cfg, explicit_flag=explicit_flag)

        return {
            "ok": True,
            "config": candidate_cfg.to_dict(),
            "config_path": str(cfg_path),
        }

    @app.post("/api/config/import-toml")
    def api_import_toml(
        body: dict[str, Any] = Body(...),
        confirm_disable_spend_guard: bool = Query(default=False),
    ) -> dict[str, Any]:
        if not isinstance(body, Mapping):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object.")

        explicit_flag = bool(
            confirm_disable_spend_guard
            or body.get("confirm_disable_spend_guard") is True
            or body.get("_confirm_disable_spend_guard") is True
            or body.get("explicit_spend_guard_override") is True
        )
        should_save = bool(body.get("save", True))
        raw_text = body.get("toml_text")
        raw_path = body.get("path")

        source_label = "toml_text"
        if isinstance(raw_text, str) and raw_text.strip():
            toml_content = raw_text
        elif isinstance(raw_path, str) and raw_path.strip():
            p = Path(raw_path.strip()).expanduser()
            candidate = p if p.is_absolute() else (resolved_root / p)
            if not candidate.is_file() and not p.is_absolute():
                candidate = p.resolve()
            if not candidate.is_file():
                raise HTTPException(status_code=404, detail=f"TOML file not found: {raw_path}")
            try:
                toml_content = candidate.read_text(encoding="utf-8-sig")
            except OSError as exc:
                raise HTTPException(status_code=400, detail=f"Failed to read TOML file: {exc}") from exc
            source_label = str(candidate.resolve())
        else:
            raise HTTPException(
                status_code=400,
                detail="Provide either non-empty 'toml_text' or 'path' to a config.toml file.",
            )

        try:
            parsed_toml = parse_legacy_toml(toml_content)
        except (tomllib.TOMLDecodeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid config.toml syntax: {exc}") from exc

        if not isinstance(parsed_toml, Mapping):
            raise HTTPException(status_code=422, detail="Parsed TOML root must be a table/mapping.")

        migrated = migrate_legacy_toml_dict(dict(parsed_toml))

        cfg_path = _get_config_path()
        current_cfg = _load_isolated_config(resolved_root, cfg_path) if cfg_path.is_file() else _get_config()
        merged_dict = _deep_merge(current_cfg.to_dict(), migrated)

        # Always preserve Spend Guard protection on legacy TOML import unless explicitly confirmed.
        if not explicit_flag:
            merged_dict["safety"] = {
                "spend_guard_enabled": True,
                "allow_premium_spend": False,
                "max_premium_spends_per_session": 0,
            }

        try:
            candidate_cfg = AppConfig.from_dict(merged_dict)
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid migrated configuration: {exc}") from exc

        if should_save:
            save_config(candidate_cfg, cfg_path)
        _reload_runtime_config(candidate_cfg, explicit_flag=explicit_flag)

        return {
            "ok": True,
            "saved": should_save,
            "source": source_label,
            "config": candidate_cfg.to_dict(),
            "config_path": str(cfg_path),
        }

    @app.post("/api/config/reset-defaults")
    def api_reset_config_defaults() -> dict[str, Any]:
        default_yaml = resolved_root / "data" / "config.default.yaml"
        if default_yaml.is_file():
            base_dict = _load_yaml_dict(default_yaml)
        else:
            base_dict = AppConfig().to_dict()

        candidate_cfg = AppConfig.from_dict(base_dict)
        cfg_path = _get_config_path()
        save_config(candidate_cfg, cfg_path)
        _reload_runtime_config(candidate_cfg, explicit_flag=False)

        return {
            "ok": True,
            "config": candidate_cfg.to_dict(),
            "config_path": str(cfg_path),
        }

    # ---- Tracks & custom route editor ----

    @app.get("/api/tracks")
    def api_list_tracks(
        q: str = Query(default="", description="Search filter across key, trackcn, location, and source"),
        custom_only: bool = Query(default=False),
        source: str = Query(default=""),
    ) -> dict[str, Any]:
        repo = _get_repo()
        all_routes = repo.list_routes()
        total = len(all_routes)
        custom_count = sum(1 for r in all_routes if _is_custom_route(r))

        needle = q.strip().lower()
        src_filter = source.strip().lower()
        items: list[dict[str, Any]] = []
        for route in all_routes:
            if custom_only and not _is_custom_route(route):
                continue
            if src_filter and src_filter not in str(route.source or "").lower():
                continue
            summary = _serialize_track_summary(route)
            if needle:
                haystack = " ".join(
                    [
                        summary["key"],
                        summary["trackcn"],
                        summary["location"],
                        summary["track_lite"],
                        summary["source"],
                    ]
                ).lower()
                if needle not in haystack:
                    continue
            items.append(summary)

        return {
            "total": total,
            "filtered": len(items),
            "custom_count": custom_count,
            "tracks": items,
        }

    @app.get("/api/tracks/{key}")
    def api_get_track(key: str) -> dict[str, Any]:
        repo = _get_repo()
        route = repo.get_route(key)
        if route is None:
            raise HTTPException(status_code=404, detail=f"Track not found: {key!r}")
        return _serialize_track_detail(route)

    @app.post("/api/tracks/{key}/validate")
    def api_validate_track(
        key: str,
        body: dict[str, Any] | None = Body(default=None),
    ) -> dict[str, Any]:
        repo = _get_repo()
        if body is None:
            route = repo.get_route(key)
            if route is None:
                raise HTTPException(status_code=404, detail=f"Track not found: {key!r}")
            actions_map: Mapping[str, Any] = route.raw_actions
        else:
            actions_map, _, _ = _extract_actions_payload(body)

        errors = repo.validate_raw_record(key, actions_map)
        events = expand_route_actions(actions_map) if not errors else []
        return {
            "valid": len(errors) == 0,
            "key": key,
            "errors": errors,
            "event_count": len(events),
            "events": [
                {
                    "progress": ev.progress,
                    "action": ev.action,
                    "duration": ev.duration,
                    "delay": ev.delay,
                }
                for ev in events
            ],
        }

    @app.put("/api/tracks/{key}/custom")
    def api_save_custom_track(
        key: str,
        body: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        repo = _get_repo()
        actions_map, need_improve, filename = _extract_actions_payload(body)
        errors = repo.validate_raw_record(key, actions_map)
        if errors:
            raise HTTPException(
                status_code=400,
                detail={"message": f"Invalid custom route for {key!r}", "errors": errors},
            )
        try:
            saved_path = repo.save_custom_route(
                key,
                actions_map,
                need_improve=need_improve,
                filename=filename,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        updated = repo.get_route(key)
        return {
            "ok": True,
            "saved_path": str(saved_path),
            "track": _serialize_track_detail(updated) if updated is not None else None,
        }

    # ---- Stats ----

    @app.get("/api/stats")
    def api_stats(recent_limit: int = Query(default=20, ge=1, le=200)) -> dict[str, Any]:
        store = _get_stats()
        return store.summary(recent_limit=recent_limit)

    # ---- Incidents (with path traversal protection) ----

    def _incidents_dir() -> Path:
        recorder = _get_incident_recorder()
        return recorder.directory.resolve()

    def _find_incident_image(base_dir: Path, incident_id: str) -> tuple[Path, str] | None:
        if not _SAFE_INCIDENT_ID_RE.fullmatch(incident_id):
            raise HTTPException(status_code=400, detail="Invalid incident_id.")
        for ext, media_type in ((".png", "image/png"), (".jpg", "image/jpeg"), (".jpeg", "image/jpeg")):
            candidate = (base_dir / f"{incident_id}{ext}").resolve()
            if not candidate.is_relative_to(base_dir):
                raise HTTPException(status_code=400, detail="Invalid incident path.")
            if candidate.is_file():
                return candidate, media_type
        return None

    @app.get("/api/incidents")
    def api_list_incidents() -> dict[str, Any]:
        base_dir = _incidents_dir()
        list_fn = getattr(rt, "list_incidents", None)
        raw_items = list_fn() if callable(list_fn) else _get_incident_recorder().list_incidents()

        incidents: list[dict[str, Any]] = []
        for item in raw_items:
            if isinstance(item, Mapping):
                entry = dict(item)
                inc_id = str(entry.get("id") or "")
                if not inc_id and entry.get("json_path"):
                    inc_id = Path(str(entry["json_path"])).stem
                if not inc_id or not _SAFE_INCIDENT_ID_RE.fullmatch(inc_id):
                    continue
                entry["id"] = inc_id
                found = _find_incident_image(base_dir, inc_id)
                entry["has_image"] = found is not None
                entry["image_url"] = f"/api/incidents/{inc_id}/image" if found is not None else None
                incidents.append(entry)
            else:
                path = Path(item)
                inc_id = path.stem
                if not _SAFE_INCIDENT_ID_RE.fullmatch(inc_id):
                    continue
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        data = {}
                except Exception:
                    data = {}
                found = _find_incident_image(base_dir, inc_id)
                data["id"] = inc_id
                data["has_image"] = found is not None
                data["image_url"] = f"/api/incidents/{inc_id}/image" if found is not None else None
                incidents.append(data)

        incidents.sort(key=lambda x: float(x.get("timestamp", 0.0)), reverse=True)
        return {"count": len(incidents), "incidents": incidents}

    @app.get("/api/incidents/{incident_id}/image")
    def api_incident_image(incident_id: str) -> Response:
        if not _SAFE_INCIDENT_ID_RE.fullmatch(incident_id):
            raise HTTPException(status_code=400, detail="Invalid incident_id.")
        base_dir = _incidents_dir()
        found = _find_incident_image(base_dir, incident_id)
        if found is None:
            raise HTTPException(status_code=404, detail=f"Incident image not found: {incident_id!r}")
        img_path, media_type = found
        return Response(content=img_path.read_bytes(), media_type=media_type)

    # ---- OCR / ROI Debug Inspector ----

    @app.get("/api/debug/roi")
    def api_debug_roi(
        request: Request,
        format: str = Query(default="jpeg", pattern="^(jpeg|jpg|png|json)$"),
        test_frame: bool = Query(default=False),
        rules: str = Query(default="", description="Comma-separated OCR rule names to draw"),
        include_core: bool = Query(default=True),
        include_rules: bool = Query(default=False),
    ) -> Response:
        ocr = _get_ocr()
        available_rules = ocr.list_rules() if hasattr(ocr, "list_rules") else []
        selected_rules = [r.strip() for r in rules.split(",") if r.strip()] if rules else None
        wants_json = format == "json" or (
            "application/json" in request.headers.get("accept", "")
            and "image/" not in request.headers.get("accept", "")
            and "format" not in request.query_params
        )

        # 1. Try live frame from runtime unless explicitly requesting synthetic test_frame.
        if not test_frame:
            cap_fn = getattr(rt, "capture_roi_debug", None)
            if callable(cap_fn):
                out_fmt = "png" if format == "png" else "jpeg"
                try:
                    img_bytes, meta = cap_fn(
                        snapshot=None,
                        rule_names=selected_rules,
                        include_core=include_core,
                        fmt=out_fmt,
                        synthetic_fallback=False,
                    )
                except TypeError:
                    try:
                        img_bytes, meta = cap_fn(snapshot=None)
                    except TypeError:
                        img_bytes, meta = cap_fn()
                except Exception as exc:
                    logger.warning("capture_roi_debug failed: %s", exc)
                    img_bytes, meta = None, {"available": False, "error": str(exc)}

                if img_bytes is not None:
                    meta_dict = dict(meta) if isinstance(meta, Mapping) else {}
                    meta_dict.setdefault("available", True)
                    meta_dict.setdefault("mode", "live")
                    meta_dict.setdefault("available_rules", available_rules)
                    if wants_json:
                        return JSONResponse(content=meta_dict)
                    media_type = "image/png" if out_fmt == "png" else "image/jpeg"
                    return Response(
                        content=img_bytes,
                        media_type=media_type,
                        headers={
                            "X-A9Auto-Roi-Mode": str(meta_dict.get("mode", "live")),
                            "X-A9Auto-Roi-Count": str(len(meta_dict.get("annotations", []))),
                        },
                    )

        # 2. Offline test_frame preview rendering using real RoiInspector + configured OCR rules.
        if test_frame:
            snap = _make_test_frame()
            annotations: list[RoiAnnotation] = []
            annotations.extend(
                _roi_inspector.collect_configured_rois(
                    ocr,
                    include_core=include_core,
                    include_rules=include_rules or bool(selected_rules),
                    rule_filter=selected_rules,
                )
            )
            recent_obs = _roi_inspector.annotations_from_observations(ocr)
            if recent_obs:
                annotations.extend(recent_obs)
            meta_payload = {
                "available": True,
                "mode": "test_frame",
                "frame": {"width": snap.width, "height": snap.height, "source": snap.source},
                "annotations": [a.to_dict() for a in annotations],
                "available_rules": available_rules,
            }
            if wants_json:
                return JSONResponse(content=meta_payload)
            out_fmt = "png" if format == "png" else "jpeg"
            media_type = "image/png" if out_fmt == "png" else "image/jpeg"
            img_bytes = _roi_inspector.render_bytes(snap, annotations, fmt=out_fmt)
            return Response(
                content=img_bytes,
                media_type=media_type,
                headers={
                    "X-A9Auto-Roi-Mode": "test_frame",
                    "X-A9Auto-Roi-Count": str(len(annotations)),
                },
            )

        # 3. Clean unavailable response when no live capture frame exists.
        configured = _roi_inspector.collect_configured_rois(
            ocr,
            include_core=include_core,
            include_rules=bool(selected_rules) or include_rules,
            rule_filter=selected_rules,
        )
        recent_obs = _roi_inspector.annotations_from_observations(ocr)
        payload = {
            "available": False,
            "mode": "unavailable",
            "detail": "No live capture frame available. Pass ?test_frame=true for offline ROI preview.",
            "annotations": [a.to_dict() for a in (recent_obs or configured)],
            "available_rules": available_rules,
        }
        if wants_json:
            return JSONResponse(status_code=200, content=payload)
        return JSONResponse(status_code=404, content=payload)

    # ---- WebSocket live event stream ----

    @app.websocket("/ws/events")
    async def ws_events(websocket: WebSocket) -> None:
        await websocket.accept()
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)

        def _on_event(event: dict[str, Any]) -> None:
            def _enqueue() -> None:
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    queue.put_nowait(event)
                except asyncio.QueueFull:
                    pass

            try:
                loop.call_soon_threadsafe(_enqueue)
            except RuntimeError:
                pass

        unsubscribe: Callable[[], None] | None = None
        sub_fn = getattr(rt, "subscribe_events", None)
        if callable(sub_fn):
            res = sub_fn(_on_event)
            if callable(res):
                unsubscribe = res

        try:
            recent_fn = getattr(rt, "recent_logs", None)
            initial_logs = recent_fn(limit=80) if callable(recent_fn) else []
            await websocket.send_json(
                {
                    "type": "init",
                    "status": api_status(),
                    "logs": list(initial_logs),
                }
            )

            async def _reader() -> None:
                while True:
                    raw_msg = await websocket.receive_text()
                    try:
                        msg = json.loads(raw_msg)
                    except json.JSONDecodeError:
                        msg = {"type": raw_msg.strip().lower()}
                    mtype = str(msg.get("type", "")).lower() if isinstance(msg, dict) else ""
                    if mtype == "ping":
                        await websocket.send_json({"type": "pong", "timestamp": time.time()})
                    elif mtype == "status":
                        await websocket.send_json({"type": "status", "data": api_status()})

            async def _writer() -> None:
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=1.0)
                        if isinstance(event, Mapping) and event.get("type") == "status":
                            raw_st = event.get("status") or event.get("data") or {}
                            if isinstance(raw_st, Mapping):
                                normalized = _normalize_status_payload(raw_st, _get_config())
                                event = {
                                    "type": "status",
                                    "event": event.get("event", "status_changed"),
                                    "status": normalized,
                                    "data": normalized,
                                }
                        await websocket.send_json(event)
                    except asyncio.TimeoutError:
                        cur = api_status()
                        await websocket.send_json({"type": "status", "status": cur, "data": cur})

            reader_task = asyncio.create_task(_reader())
            writer_task = asyncio.create_task(_writer())
            done, pending = await asyncio.wait(
                {reader_task, writer_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                exc = task.exception()
                if exc is not None and not isinstance(exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    logger.debug("WebSocket task closed with %s: %s", type(exc).__name__, exc)
        except (WebSocketDisconnect, asyncio.CancelledError):
            pass
        finally:
            if unsubscribe is not None:
                try:
                    unsubscribe()
                except Exception:
                    pass
            else:
                unsub_fn = getattr(rt, "unsubscribe_events", None)
                if callable(unsub_fn):
                    try:
                        unsub_fn(_on_event)
                    except Exception:
                        pass

    return app


def run_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    runtime: Any = None,
    *,
    project_root: str | Path | None = None,
    config_path: str | Path | None = None,
) -> None:
    """Start the local Uvicorn server and optionally open the browser."""
    import uvicorn

    app = create_app(runtime=runtime, project_root=project_root, config_path=config_path)
    url = f"http://{host}:{port}"
    if open_browser:
        def _open() -> None:
            time.sleep(0.8)
            try:
                webbrowser.open(url)
            except Exception:
                pass

        threading.Thread(target=_open, name="a9auto-open-browser", daemon=True).start()

    logger.info("Starting a9auto-open Web UI at %s", url)
    uvicorn.run(app, host=host, port=int(port), log_level="info")
