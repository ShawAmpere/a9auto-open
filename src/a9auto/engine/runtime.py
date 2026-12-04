"""Thread-safe AutomationRuntime wiring all a9auto-open subsystems together."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from a9auto.config import AppConfig, load_config, resolve_project_root, save_config
from a9auto.domain.models import IncidentSnapshot, RaceConfig, RaceResult
from a9auto.domain.repository import TrackRepository
from a9auto.domain.rules import MODE_MP2
from a9auto.engine.actions import (
    ActionContext,
    ERROR_RECOVERY_PAGES,
    SETTLEMENT_PAGES,
    _enter_daily_events,
    back_to_home,
    dispatch_page_action,
    handle_confirm_buy,
    handle_settlement_or_next,
    left_top_reset,
    pc_restart,
    reset_to_page,
)
from a9auto.engine.page_fsm import IncidentRecorder, PageFSM, PageRegistry
from a9auto.engine.race_runner import RaceRunner, resolve_race_route
from a9auto.engine.stats import LocalStatsStore
from a9auto.engine.tasks import TaskScheduler
from a9auto.input.base import DryRunBackend
from a9auto.input.guard import ForegroundWindowGuard
from a9auto.input.hotkey import KillSwitch
from a9auto.input.spend_guard import SpendGuard
from a9auto.input.vigem import get_vigem_setup_guidance
from a9auto.vision.inspector import RoiInspector
from a9auto.vision.ocr import OcrEngine
from a9auto.vision.template import TemplateMatcher

logger = logging.getLogger(__name__)

STATE_IDLE = "IDLE"
STATE_RUNNING = "RUNNING"
STATE_PAUSED = "PAUSED"
STATE_PAUSED_UNFOCUSED = "PAUSED_UNFOCUSED"
STATE_STOPPED = "STOPPED"

_SAFE_INCIDENT_ID_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


def _deep_merge_dict(base: dict[str, Any], override: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, val in override.items():
        if isinstance(val, Mapping) and isinstance(merged.get(key), Mapping):
            merged[key] = _deep_merge_dict(dict(merged[key]), val)
        else:
            merged[key] = val
    return merged


class AutomationRuntime:
    """Central thread-safe orchestrator for capture, vision, input guards, engine, and Web UI.

    Offline/test safe: constructing `AutomationRuntime` performs zero Win32 window
    binding, zero ViGEmBus device creation, and zero background capture until `start()`.
    """

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        config_path: str | Path | None = None,
        project_root: str | Path | None = None,
        repository: TrackRepository | None = None,
        window: Any = None,
        frame_provider: Any = None,
        ocr: Any = None,
        template_matcher: Any = None,
        roi_inspector: RoiInspector | None = None,
        backend: Any = None,
        spend_guard: SpendGuard | None = None,
        kill_switch: KillSwitch | None = None,
        page_fsm: PageFSM | None = None,
        task_scheduler: TaskScheduler | None = None,
        stats_store: LocalStatsStore | None = None,
        incident_recorder: IncidentRecorder | None = None,
        dry_run: bool | None = None,
        enable_kill_switch: bool = False,
        enable_focus_guard: bool = True,
        loop_interval_s: float = 0.25,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._loop_interval_s = max(0.01, float(loop_interval_s))
        self._enable_kill_switch = bool(enable_kill_switch)
        self._enable_focus_guard = bool(enable_focus_guard)

        self.project_root = (
            Path(project_root).resolve()
            if project_root is not None
            else resolve_project_root()
        )
        default_cfg_path = self.project_root / "data" / "config.default.yaml"
        if config_path is not None:
            self.config_path = Path(config_path).resolve()
        else:
            user_yaml = self.project_root / "config.yaml"
            self.config_path = user_yaml if user_yaml.exists() else (self.project_root / "data" / "config.yaml")

        if config is not None:
            self.config = config
        else:
            load_target = self.config_path if self.config_path.exists() else None
            self.config = load_config(
                path=load_target,
                default_path=default_cfg_path if default_cfg_path.exists() else None,
            )

        if dry_run is not None:
            self.config.runtime.dry_run = bool(dry_run)

        self.data_dir = self._resolve_dir(self.config.runtime.data_dir)
        self.logs_dir = self._resolve_dir(self.config.runtime.logs_dir)

        self.repository = (
            repository
            if repository is not None
            else TrackRepository(self.data_dir / "tracks")
        )
        self.track_repository = self.repository
        self.stats_store = (
            stats_store
            if stats_store is not None
            else LocalStatsStore(self.logs_dir / "stats.jsonl")
        )
        self.incident_recorder = (
            incident_recorder
            if incident_recorder is not None
            else IncidentRecorder(self.logs_dir / "incidents", max_incidents=20)
        )

        self.ocr = (
            ocr
            if ocr is not None
            else OcrEngine(
                rules_path=self.data_dir / "rules" / "ocr.yaml",
                models_dir=self.project_root / "models",
            )
        )
        self.template_matcher = (
            template_matcher
            if template_matcher is not None
            else TemplateMatcher(self.data_dir / "templates")
        )
        self.roi_inspector = roi_inspector if roi_inspector is not None else RoiInspector()

        if page_fsm is not None:
            self.page_fsm = page_fsm
        else:
            registry = PageRegistry.from_yaml(self.data_dir / "rules" / "pages.yaml")
            self.page_fsm = PageFSM(
                registry,
                ocr=self.ocr,
                incident_recorder=self.incident_recorder,
            )

        self.task_scheduler = (
            task_scheduler
            if task_scheduler is not None
            else TaskScheduler(self.config, now=self._clock())
        )
        self.spend_guard = (
            spend_guard if spend_guard is not None else self._build_spend_guard(self.config)
        )

        self._injected_window = window
        self._injected_frame_provider = frame_provider
        self._injected_backend = backend
        self._injected_kill_switch = kill_switch

        self.window: Any = window
        self.frame_provider: Any = frame_provider
        self.backend: Any = backend if backend is not None else DryRunBackend()
        self.kill_switch: KillSwitch | None = kill_switch
        self._focus_guard: ForegroundWindowGuard | None = (
            backend if isinstance(backend, ForegroundWindowGuard) else None
        )
        self._owns_backend = False
        self._owns_frame_provider = False
        self._owns_kill_switch = False

        # Runtime state tracking
        self._state: str = STATE_IDLE
        self._started_at: float | None = None
        self._paused: bool = False
        self._focused: bool | None = None
        self._active_mode: str = self.config.task.mode
        self._active_task: str = self.config.task.mode
        self._active_track: str = ""
        self._active_progress: int = -1
        self._active_page: str = "empty"
        self._last_action: str = ""
        self._last_action_desc: str = ""
        self._last_page_action_ts: float = 0.0
        self._black_screen_since: float | None = None
        self._pre_race_track: dict[str, Any] | None = None
        self._next_page_hint: str | None = None
        self._flow_state: dict[str, Any] = {}
        self._last_logged_key: tuple[str, str] | None = None
        self._last_logged_ts: float = 0.0
        self._last_snapshot: Any = None
        self._last_capture_probe_ts: float = 0.0
        self.active_runner: RaceRunner | None = None

        self._stop_event = threading.Event()
        self._worker_thread: threading.Thread | None = None

        # Event pub/sub & structured log ring buffer
        self._log_buffer: deque[dict[str, Any]] = deque(maxlen=500)
        self._subscribers: list[Callable[[dict[str, Any]], Any]] = []

    def _resolve_dir(self, raw_path: str) -> Path:
        p = Path(raw_path)
        return p if p.is_absolute() else (self.project_root / p).resolve()

    @staticmethod
    def _build_spend_guard(cfg: AppConfig) -> SpendGuard:
        allow = bool(
            cfg.safety.allow_premium_spend
            and (
                not cfg.safety.spend_guard_enabled
                or cfg.safety.max_premium_spends_per_session > 0
            )
        )
        return SpendGuard(
            allow_premium_spend=allow,
            max_session_spends=cfg.safety.max_premium_spends_per_session,
        )

    # ------------------------------------------------------------------
    # Event & log pub/sub
    # ------------------------------------------------------------------

    def _emit_log(
        self,
        level: str,
        event: str,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry = {
            "type": "log",
            "timestamp": time.time(),
            "level": level.upper(),
            "event": event,
            "message": message,
            "data": dict(data or {}),
        }
        with self._lock:
            self._log_buffer.append(entry)
            subscribers = list(self._subscribers)
        self._notify_subscribers(subscribers, entry)
        return entry

    def _emit_status_event(self, event: str = "status_changed") -> None:
        payload = {
            "type": "status",
            "event": event,
            "timestamp": time.time(),
            "status": self.get_status(),
        }
        with self._lock:
            subscribers = list(self._subscribers)
        self._notify_subscribers(subscribers, payload)

    @staticmethod
    def _notify_subscribers(
        subscribers: Sequence[Callable[[dict[str, Any]], Any]],
        payload: dict[str, Any],
    ) -> None:
        for cb in subscribers:
            try:
                cb(payload)
            except Exception:
                logger.debug("Event subscriber callback failed", exc_info=True)

    def subscribe_events(
        self, callback: Callable[[dict[str, Any]], Any]
    ) -> Callable[[], None]:
        """Register a listener for status & log events; returns an unsubscribe callable."""
        with self._lock:
            if callback not in self._subscribers:
                self._subscribers.append(callback)

        def _unsubscribe() -> None:
            self.unsubscribe_events(callback)

        return _unsubscribe

    def unsubscribe_events(self, callback: Callable[[dict[str, Any]], Any]) -> None:
        with self._lock:
            try:
                self._subscribers.remove(callback)
            except ValueError:
                pass

    def recent_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._log_buffer)
        if limit <= 0:
            return []
        return items[-limit:]

    # ------------------------------------------------------------------
    # Hardware/guard wiring helpers
    # ------------------------------------------------------------------

    def _on_focus_change(self, focused: bool) -> None:
        with self._lock:
            self._focused = bool(focused)
            if not focused:
                if self._state == STATE_RUNNING:
                    self._state = STATE_PAUSED_UNFOCUSED
                if self.active_runner is not None:
                    self.active_runner.scheduler.pause()
                event_name = "focus_lost"
                msg = "游戏窗口失去焦点，已阻断输入并释放全部按键 (PAUSED_UNFOCUSED)"
            else:
                if self._state == STATE_PAUSED_UNFOCUSED and not self._paused:
                    self._state = STATE_RUNNING
                    if self.active_runner is not None:
                        self.active_runner.scheduler.resume()
                event_name = "focus_restored"
                msg = "游戏窗口恢复前台焦点，继续运行"
        self._emit_log("WARNING" if not focused else "INFO", event_name, msg)
        self._emit_status_event(event_name)

    @staticmethod
    def _enable_dpi_safely() -> None:
        import sys

        if sys.platform != "win32":
            return
        try:
            from a9auto.capture.dpi import enable_dpi_awareness

            enable_dpi_awareness()
        except Exception:
            pass

    def _window_has_live_hwnd(self) -> bool:
        win = self.window
        if win is None:
            return False
        hwnd = getattr(win, "hwnd", None)
        if not hwnd:
            return False
        is_alive = getattr(win, "is_window_alive", None)
        if callable(is_alive):
            try:
                return bool(is_alive())
            except Exception:
                return False
        return True

    def _ensure_window_and_capture(
        self,
        *,
        start_capture: bool = True,
        force_probe: bool = False,
    ) -> bool:
        """Lazily enable DPI awareness, bind/rebind GameWindow, and ensure live WGC capture.

        Never raises if no game window is currently open (allowing offline tests
        and pre-game startup to succeed and rebind automatically once the game launches).
        """
        self._enable_dpi_safely()

        if self._injected_window is not None:
            self.window = self._injected_window
        elif self.window is None:
            from a9auto.capture.window import GameWindow

            self.window = GameWindow(
                title_keywords=self.config.window.title_keywords,
                lock_resize=self.config.window.lock_resize,
                resize_preset=self.config.window.resize_preset,
            )

        if self._injected_frame_provider is not None:
            self.frame_provider = self._injected_frame_provider
            self._owns_frame_provider = False
            if start_capture:
                start_fn = getattr(self.frame_provider, "start", None)
                is_running_fn = getattr(self.frame_provider, "is_running", None)
                if callable(start_fn) and not (callable(is_running_fn) and is_running_fn()):
                    start_fn()
            return True

        win = self.window
        if win is None:
            self._last_snapshot = None
            return False

        if getattr(win, "hwnd", None) and not self._window_has_live_hwnd():
            clear_fn = getattr(win, "clear_dead_hwnd", None)
            if callable(clear_fn):
                clear_fn()
            else:
                try:
                    win.hwnd = None
                except Exception:
                    pass
            self._last_snapshot = None

        if self.frame_provider is not None:
            if not start_capture:
                return self._window_has_live_hwnd()
            ensure_fn = getattr(self.frame_provider, "ensure_live", None)
            if callable(ensure_fn):
                ok = bool(ensure_fn())
                if not ok:
                    self._last_snapshot = None
                return ok
            start_fn = getattr(self.frame_provider, "start", None)
            is_running_fn = getattr(self.frame_provider, "is_running", None)
            if callable(start_fn) and not (callable(is_running_fn) and is_running_fn()):
                try:
                    start_fn()
                except Exception as exc:
                    logger.debug("Frame provider restart deferred: %s", exc)
                    return False
            return True

        # No frame provider yet: bind window (throttled during background polling)
        if not self._window_has_live_hwnd():
            now = self._clock()
            if not force_probe and (now - self._last_capture_probe_ts) < 1.5:
                return False
            self._last_capture_probe_ts = now
            find_fn = getattr(win, "find_window", None)
            if not (callable(find_fn) and find_fn(interactive=False)):
                self._last_snapshot = None
                return False

        if not start_capture:
            return self._window_has_live_hwnd()

        from a9auto.capture.wgc import WgcFrameProvider

        provider = WgcFrameProvider(win)
        try:
            provider.start()
        except Exception as exc:
            logger.info("Game capture not attached yet (will auto-rebind when available): %s", exc)
            self._last_snapshot = None
            return False

        self.frame_provider = provider
        self._owns_frame_provider = True
        return True

    def _prepare_backend_and_window(self) -> None:
        self._enable_dpi_safely()
        dry_run = bool(self.config.runtime.dry_run)

        if self._injected_backend is not None:
            base_backend = self._injected_backend
            self._owns_backend = False
        elif dry_run:
            base_backend = DryRunBackend()
            self._owns_backend = True
        else:
            from a9auto.input.vigem import ViGEmGamepad, check_vigem_status

            installed, detail = check_vigem_status(probe_device=False)
            if not installed:
                raise RuntimeError(
                    f"Cannot start live input without ViGEmBus driver: {detail}"
                )
            base_backend = ViGEmGamepad()
            self._owns_backend = True

        if self._injected_window is not None:
            self.window = self._injected_window
        elif self.window is None:
            from a9auto.capture.window import GameWindow

            self.window = GameWindow(
                title_keywords=self.config.window.title_keywords,
                lock_resize=self.config.window.lock_resize,
                resize_preset=self.config.window.resize_preset,
            )

        use_guard = (
            self._enable_focus_guard
            and self.config.window.focus_guard
            and self.window is not None
            and not isinstance(base_backend, ForegroundWindowGuard)
        )
        if use_guard:
            self._focus_guard = ForegroundWindowGuard(
                base_backend,
                self.window,
                on_focus_change=self._on_focus_change,
                start_watcher=True,
            )
            self.backend = self._focus_guard
            self._focused = self._focus_guard.is_focused
        else:
            self._focus_guard = (
                base_backend if isinstance(base_backend, ForegroundWindowGuard) else None
            )
            self.backend = base_backend
            if self.window is not None and hasattr(self.window, "is_foreground"):
                try:
                    self._focused = bool(self.window.is_foreground())
                except Exception:
                    self._focused = False
            else:
                self._focused = True if dry_run else None

    def _prepare_frame_provider(self) -> None:
        if self._injected_frame_provider is not None:
            self.frame_provider = self._injected_frame_provider
            self._owns_frame_provider = False
            start_fn = getattr(self.frame_provider, "start", None)
            is_running_fn = getattr(self.frame_provider, "is_running", None)
            if callable(start_fn) and not (callable(is_running_fn) and is_running_fn()):
                start_fn()
            return

        attached = self._ensure_window_and_capture(start_capture=True, force_probe=True)
        if not attached:
            logger.info(
                "No live game window matched %r at startup; continuing with lazy auto-rebind.",
                self.config.window.title_keywords,
            )

    def _prepare_kill_switch(self) -> None:
        if self._injected_kill_switch is not None:
            self.kill_switch = self._injected_kill_switch
            self._owns_kill_switch = False
            self.kill_switch.start()
            return
        if not self._enable_kill_switch:
            return
        ks = KillSwitch(
            on_trigger=lambda: self.emergency_kill(reason="kill_switch_hotkey"),
            backend=self.backend,
            hotkey=self.config.runtime.kill_switch_hotkey,
            register_atexit=True,
            register_signals=False,
        )
        ks.start()
        self.kill_switch = ks
        self._owns_kill_switch = True

    # ------------------------------------------------------------------
    # Lifecycle API
    # ------------------------------------------------------------------

    def start(self, dry_run: bool | None = None) -> dict[str, Any]:
        """Start the automation runtime loop cleanly."""
        with self._lock:
            if dry_run is not None:
                self.config.runtime.dry_run = bool(dry_run)
            if self._state in (STATE_RUNNING, STATE_PAUSED, STATE_PAUSED_UNFOCUSED):
                return self.get_status()

            self._stop_event.clear()
            self._paused = False
            self._prepare_backend_and_window()
            self._prepare_frame_provider()
            self._prepare_kill_switch()

            self._started_at = self._clock()
            if self._focus_guard is not None and not self._focus_guard.is_focused:
                self._state = STATE_PAUSED_UNFOCUSED
            else:
                self._state = STATE_RUNNING

            self._worker_thread = threading.Thread(
                target=self._worker_loop,
                name="a9auto-runtime-loop",
                daemon=True,
            )
            self._worker_thread.start()

        self._emit_log(
            "INFO",
            "runtime_started",
            f"运行引擎已启动 (dry_run={self.config.runtime.dry_run}, state={self._state})",
        )
        self._emit_status_event("runtime_started")
        return self.get_status()

    def stop(self, *, reason: str = "user_stop") -> dict[str, Any]:
        """Stop the automation loop cleanly and release all inputs."""
        with self._lock:
            self._stop_event.set()
            self._paused = False
            runner = self.active_runner
            worker = self._worker_thread
            self._worker_thread = None

        if runner is not None:
            runner.cleanup()

        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=2.0)

        self._release_inputs_safely()
        self._teardown_owned_resources()

        with self._lock:
            self.active_runner = None
            self._last_snapshot = None
            self._black_screen_since = None
            self._pre_race_track = None
            self._next_page_hint = None
            self._state = STATE_STOPPED

        self._emit_log("INFO", "runtime_stopped", f"运行引擎已停止 (reason={reason})")
        self._emit_status_event("runtime_stopped")
        return self.get_status()

    def pause(self) -> dict[str, Any]:
        """Pause scheduling and release inputs without tearing down the session."""
        with self._lock:
            if self._state not in (STATE_RUNNING, STATE_PAUSED_UNFOCUSED):
                return self.get_status()
            self._paused = True
            self._state = STATE_PAUSED
            runner = self.active_runner
        if runner is not None:
            runner.scheduler.pause()
        self._release_inputs_safely()
        self._emit_log("INFO", "runtime_paused", "运行引擎已暂停")
        self._emit_status_event("runtime_paused")
        return self.get_status()

    def resume(self) -> dict[str, Any]:
        """Resume from user pause (or wait for focus if window is unfocused)."""
        with self._lock:
            if self._state != STATE_PAUSED:
                return self.get_status()
            self._paused = False
            if self._focus_guard is not None and not self._focus_guard.is_focused:
                self._state = STATE_PAUSED_UNFOCUSED
            else:
                self._state = STATE_RUNNING
                if self.active_runner is not None:
                    self.active_runner.scheduler.resume()
        self._emit_log("INFO", "runtime_resumed", f"运行引擎恢复状态: {self._state}")
        self._emit_status_event("runtime_resumed")
        return self.get_status()

    def emergency_kill(self, *, reason: str = "emergency_kill") -> dict[str, Any]:
        """Immediate emergency stop: release all buttons, clear queue, halt worker."""
        self._stop_event.set()
        runner = self.active_runner
        if runner is not None:
            runner.scheduler.clear()
        self._release_inputs_safely()
        status = self.stop(reason=reason)
        self._emit_log(
            "WARNING",
            "emergency_kill",
            f"已触发紧急停机并释放全部按键 (reason={reason})",
        )
        return status

    def set_dry_run(self, enabled: bool) -> dict[str, Any]:
        """Toggle dry-run safety mode dynamically."""
        flag = bool(enabled)
        with self._lock:
            self.config.runtime.dry_run = flag
            if self.active_runner is not None:
                self.active_runner.config.dry_run = flag
                self.active_runner.scheduler.dry_run = flag
        self._emit_log("INFO", "dry_run_toggled", f"空跑模式已{'开启' if flag else '关闭'}")
        self._emit_status_event("dry_run_toggled")
        return self.get_status()

    def _release_inputs_safely(self) -> None:
        backend = self.backend
        if backend is None:
            return
        release_all = getattr(backend, "release_all", None)
        if callable(release_all):
            try:
                release_all()
            except Exception:
                logger.exception("Error releasing inputs on backend")
        inner = getattr(backend, "inner", None)
        if inner is not None:
            inner_release = getattr(inner, "release_all", None)
            if callable(inner_release):
                try:
                    inner_release()
                except Exception:
                    logger.exception("Error releasing inputs on inner backend")

    def _teardown_owned_resources(self) -> None:
        if self._focus_guard is not None:
            try:
                self._focus_guard.stop()
            except Exception:
                pass
        if self._owns_kill_switch and self.kill_switch is not None:
            try:
                self.kill_switch.stop()
            except Exception:
                pass
            self.kill_switch = None
            self._owns_kill_switch = False
        if self._owns_frame_provider and self.frame_provider is not None:
            stop_fn = getattr(self.frame_provider, "stop", None)
            if callable(stop_fn):
                try:
                    stop_fn()
                except Exception:
                    pass
            self.frame_provider = None
            self._owns_frame_provider = False
        if self._owns_backend and self.backend is not None:
            close_fn = getattr(self.backend, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
            self.backend = DryRunBackend()
            self._owns_backend = False

    def close(self) -> None:
        """Stop loop and clean up all owned resources."""
        if self._state in (STATE_RUNNING, STATE_PAUSED, STATE_PAUSED_UNFOCUSED):
            self.stop(reason="close")
        else:
            self._release_inputs_safely()
            self._teardown_owned_resources()

    # ------------------------------------------------------------------
    # Background automation loop
    # ------------------------------------------------------------------

    def _get_current_snapshot(
        self,
        *,
        timeout: float = 0.1,
        allow_lazy_attach: bool = True,
    ) -> Any:
        if (
            self.frame_provider is None
            and allow_lazy_attach
            and self._injected_frame_provider is None
        ):
            self._ensure_window_and_capture(start_capture=True, force_probe=False)

        provider = self.frame_provider
        if provider is None:
            if not self._window_has_live_hwnd():
                self._last_snapshot = None
            return None

        getter = getattr(provider, "get_snapshot", None)
        if callable(getter):
            try:
                snap = getter(timeout=timeout)
            except TypeError:
                snap = getter()
            if snap is not None:
                self._last_snapshot = snap
            elif self._injected_frame_provider is None and not self._window_has_live_hwnd():
                self._last_snapshot = None
            return snap
        if callable(provider):
            snap = provider()
            if snap is not None:
                self._last_snapshot = snap
            return snap
        return None

    def _interruptible_sleep(self, seconds: float) -> None:
        if seconds <= 0:
            return
        self._stop_event.wait(timeout=float(seconds))

    def _build_action_context(self) -> ActionContext:
        ctx = ActionContext(
            backend=self.backend,
            ocr=self.ocr,
            page_fsm=self.page_fsm,
            frame_provider=self.frame_provider,
            task_scheduler=self.task_scheduler,
            spend_guard=self.spend_guard,
            stats_store=self.stats_store,
            config=self.config.to_dict(),
            sleep_fn=self._interruptible_sleep,
            clock=self._clock,
            dry_run=self.config.runtime.dry_run,
            track_repository=self.repository,
            stop_event=self._stop_event,
            state=self._flow_state,
        )

        def _on_reset_to_page(target_page: str) -> bool:
            self._emit_log("INFO", "nav_reset_page", f"菜单导航: 切换至标签页 {target_page}")
            return reset_to_page(target_page, ctx)

        def _on_back_to_home() -> bool:
            self._emit_log("INFO", "nav_back_home", "菜单导航: 返回游戏主页栏")
            return back_to_home(ctx)

        def _on_enter_daily_event(page: Any, code: int, attempts: int = 0) -> bool:
            self._emit_log(
                "INFO",
                "nav_enter_event",
                f"活动轮播导航: 进入活动 code={code} (attempt={attempts})",
            )
            return _enter_daily_events(page, code, attempts, ctx=ctx)

        def _on_left_top_reset() -> None:
            self._emit_log("INFO", "garage_reset", "车库选车: 重置光标至左上角 (1, 1)")
            left_top_reset(ctx, mode=self._active_mode)

        def _on_restart_game(
            *,
            reason: str = "manual",
            page_name: str | None = None,
            wait_seconds: float | None = None,
            reset_data: bool = False,
        ) -> bool:
            if self.config.runtime.dry_run:
                self._emit_log(
                    "INFO",
                    "pc_restart_dry_run",
                    f"[空跑模式] 跳过 PC 游戏重启 (reason={reason}, page={page_name or self._active_page})",
                )
                return False
            self._emit_log(
                "WARNING",
                "pc_restart",
                f"执行 PC 游戏重启 (reason={reason}, page={page_name or self._active_page})",
            )
            with self._lock:
                self._pre_race_track = None
                self._black_screen_since = None
                self._next_page_hint = None
                self._last_snapshot = None
            # When invoked via restart_game(..., wait_seconds=...), restart_game already
            # recorded stats_store.record_restart(); avoid double-counting inside pc_restart.
            restart_ctx = (
                ActionContext(
                    backend=ctx.backend,
                    ocr=ctx.ocr,
                    page_fsm=ctx.page_fsm,
                    frame_provider=ctx.frame_provider,
                    task_scheduler=ctx.task_scheduler,
                    spend_guard=ctx.spend_guard,
                    stats_store=None if wait_seconds is not None else ctx.stats_store,
                    config=ctx.config,
                    sleep_fn=ctx.sleep_fn,
                    clock=ctx.clock,
                    dry_run=ctx.dry_run,
                    stop_event=ctx.stop_event,
                    state=ctx.state,
                )
                if wait_seconds is not None
                else ctx
            )
            return pc_restart(restart_ctx, reset_data=reset_data, reason=reason)

        def _on_enqueue_task(mode_name: str) -> str:
            enqueue_fn = getattr(self.task_scheduler, "enqueue_task", None)
            if callable(enqueue_fn):
                enqueued = enqueue_fn(mode_name, now=self._clock())
            else:
                self.task_scheduler.current_task = mode_name
                enqueued = mode_name
            self._emit_log("INFO", "task_enqueued", f"任务入队: {enqueued}")
            return str(enqueued)

        def _on_run_race(
            active_mode: str,
            pre_recognized_track: dict[str, Any] | None = None,
        ) -> RaceResult:
            return self._run_single_race(
                active_mode,
                pre_recognized_track=pre_recognized_track,
                sleep_fn=ctx.sleep_fn,
            )

        ctx.on_reset_to_page = _on_reset_to_page
        ctx.on_back_to_home = _on_back_to_home
        ctx.on_enter_daily_event = _on_enter_daily_event
        ctx.on_left_top_reset = _on_left_top_reset
        ctx.on_restart_game = _on_restart_game
        ctx.on_enqueue_task = _on_enqueue_task
        ctx.on_run_race = _on_run_race
        return ctx

    @staticmethod
    def _resolve_mode_config(cfg_dict: Mapping[str, Any], mode: str, fallback_key: str) -> dict[str, Any]:
        mode_map = {
            "多人一": "mp1",
            "多人二": "mp2",
            "多人三": "mp3",
            "寻车": "carhunt",
            "传奇寻车": "carhunt",
            "特殊寻车": "special_hunt",
            "SHOWROOM": "showroom",
            "聚光灯": "spotlight",
            "生涯": "career",
            "自定义": "custom",
        }
        sec_key = mode_map.get(mode, fallback_key)
        raw = cfg_dict.get(sec_key)
        if isinstance(raw, Mapping):
            return dict(raw)
        fallback = cfg_dict.get(fallback_key)
        return dict(fallback) if isinstance(fallback, Mapping) else {}

    def _run_single_race(
        self,
        mode: str,
        *,
        pre_recognized_track: dict[str, Any] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> RaceResult:
        with self._lock:
            cached_pre_track = (
                dict(pre_recognized_track)
                if pre_recognized_track
                else (dict(self._pre_race_track) if self._pre_race_track else None)
            )
            self._pre_race_track = None
            self._flow_state.pop("pre_race_track", None)

        snap = self._get_current_snapshot()
        ocr_track_info = None
        if cached_pre_track is None and snap is not None and hasattr(self.ocr, "get_track"):
            try:
                ocr_track_info = self.ocr.get_track(
                    snap,
                    mode=mode,
                    tracks=[
                        {
                            "tracken": m.tracken,
                            "trackcn": m.trackcn,
                            "location": m.location,
                            "track_lite": m.track_lite,
                        }
                        for m in self.repository.metadata
                    ],
                )
            except Exception:
                logger.debug("Track OCR skipped/failed", exc_info=True)

        cfg_dict = self.config.to_dict()
        mode_cfg = self._resolve_mode_config(cfg_dict, mode, self.config.task.mode)
        sr_feature = self._flow_state.get("showroom_feature")
        sr_stage = self._flow_state.get("showroom_current_stage")

        actions, track_cn, route_key, route_source, unsupported = resolve_race_route(
            mode,
            repository=self.repository,
            ocr_track_info=ocr_track_info,
            pre_recognized_track=cached_pre_track,
            mode_config=mode_cfg,
            showroom_feature=sr_feature,
            showroom_stage=sr_stage,
            force_improve=(
                mode == MODE_MP2 and bool(self.config.mp2.slipstream_mode)
            ),
        )
        race_cfg = RaceConfig(
            mode=mode,
            track_key=route_key,
            track_name_cn=track_cn,
            dry_run=self.config.runtime.dry_run,
            anti_spike_max_jump=int(
                max(1.0, self.config.race.anti_spike_max_jump_per_sec * 0.5)
            ),
            max_jump_per_sec=self.config.race.anti_spike_max_jump_per_sec,
            anti_spike_confirm_frames=self.config.race.anti_spike_confirm_frames,
            catchup_window=(
                self.config.race.catchup_max_gap
                if self.config.race.catchup_enabled
                else 0
            ),
            exit_check_after_s=float(self.config.race.progress_stall_exit_s),
            hard_timeout_s=float(self.config.race.max_race_duration_s),
            showroom_feature=str(sr_feature or ""),
            showroom_stage=int(sr_stage) if sr_stage is not None else None,
        )
        with self._lock:
            self._active_track = track_cn or route_key
            self._active_progress = 0

        self._emit_log(
            "INFO",
            "race_started",
            f"开始比赛 ({mode}): 赛道={track_cn or route_key or '未知'} "
            f"(路线={route_source or 'default'}, 动作数={len(actions)}, 预识别={'是' if cached_pre_track else '否'})",
        )
        self._emit_status_event("race_started")

        def _on_progress(upd: Any) -> None:
            with self._lock:
                self._active_progress = upd.progress

        def _on_incident(inc: IncidentSnapshot) -> None:
            self.incident_recorder.record(inc, frame_snapshot=self._last_snapshot)
            self._emit_log("WARNING", "race_incident", f"比赛异常快照: {inc.reason}")

        runner = RaceRunner(
            race_cfg,
            navigation=actions,
            backend=self.backend,
            ocr=self.ocr,
            frame_provider=self.frame_provider,
            template_matcher=self.template_matcher,
            page_fsm=self.page_fsm,
            stats_store=self.stats_store,
            on_incident=_on_incident,
            on_progress=_on_progress,
            clock=self._clock,
            sleep_fn=sleep_fn if sleep_fn is not None else self._interruptible_sleep,
            stop_event=self._stop_event,
            route_source=route_source,
            unsupported_track=unsupported,
            pre_recognized_track=cached_pre_track,
        )
        with self._lock:
            self.active_runner = runner
        try:
            result = runner.run()
            if result.counted:
                self.task_scheduler.record_race(self._clock())
            self._emit_log(
                "INFO",
                "race_finished",
                f"比赛结束 ({mode}): 赛道={result.track_name_cn or result.track_key} "
                f"进度={result.max_progress}% 排名={result.rank or '-'} 原因={result.exit_reason} 计次={result.counted}",
            )
            self._emit_status_event("race_finished")
            return result
        finally:
            with self._lock:
                self.active_runner = None

    def _identify_current_page(self, snap: Any, cfg_dict: dict[str, Any], mode: str) -> Any:
        try:
            return self.page_fsm.identify(
                snapshot=snap,
                config=cfg_dict,
                current_task=mode,
                next_page_hint=self._next_page_hint,
            )
        except TypeError:
            return self.page_fsm.identify(snapshot=snap)

    def _log_page_dispatch(
        self,
        page_name: str,
        action_name: str,
        description: str,
        *,
        mode: str,
        now: float,
    ) -> None:
        # Throttle identical idle/waiting logs (empty/loading) while logging every transition
        key = (page_name, action_name)
        is_idle_poll = page_name in ("empty", "scene_loading", "loading_game", "legendary_hunt_loading")
        if is_idle_poll and self._last_logged_key == key and (now - self._last_logged_ts) < 5.0:
            return
        self._last_logged_key = key
        self._last_logged_ts = now
        level = "WARNING" if page_name in ("confirm_buy", *ERROR_RECOVERY_PAGES) else "INFO"
        self._emit_log(
            level,
            f"page_{page_name}",
            f"[{mode}] 页面={page_name} -> {description}",
            data={"page": page_name, "mode": mode, "action": action_name},
        )

    def _step_once(self, ctx: ActionContext) -> dict[str, Any] | None:
        """Execute a single capture -> PageFSM -> dispatch_page_action tick."""
        now = self._clock()
        cfg_dict = self.config.to_dict()
        ctx.config = cfg_dict
        ctx.dry_run = bool(self.config.runtime.dry_run)
        ctx.backend = self.backend
        ctx.spend_guard = self.spend_guard

        mode = self.task_scheduler.dispatch(now)
        with self._lock:
            self._active_mode = mode
            self._active_task = mode

        if hasattr(self.page_fsm, "current_task"):
            self.page_fsm.current_task = mode
        if hasattr(self.page_fsm, "config"):
            self.page_fsm.config = cfg_dict

        snap = self._get_current_snapshot()
        ctx.frame_provider = self.frame_provider
        if snap is None:
            return None

        try:
            match = self._identify_current_page(snap, cfg_dict, mode)
        except Exception as exc:
            self._emit_log("WARNING", "ocr_error", f"页面识别异常: {exc}")
            return None

        page_name = str(getattr(match, "name", "empty") or "empty")
        next_pages = getattr(match, "next_page", None)
        if not next_pages:
            spec = getattr(match, "spec", None)
            next_pages = getattr(spec, "next_page", ()) if spec is not None else ()
        next_hint = next_pages[0] if isinstance(next_pages, (list, tuple)) and next_pages else None

        with self._lock:
            prev_page = self._active_page
            self._active_page = page_name
            self._next_page_hint = next_hint
            if page_name != "empty":
                self._black_screen_since = None
                self._flow_state["black_screen_started_at"] = None
            else:
                self._flow_state["black_screen_started_at"] = self._black_screen_since
            if page_name not in ERROR_RECOVERY_PAGES:
                self._flow_state["connect_error_count"] = 0
                self._flow_state["disconnect_error_count"] = 0

        try:
            outcome = dispatch_page_action(match, mode, ctx=ctx)
        except Exception as exc:
            logger.exception("Page action dispatch failed for %s", page_name)
            self._emit_log("WARNING", "dispatch_error", f"页面动作执行异常 ({page_name}): {exc}")
            return None

        action_ts = self._clock()
        action_name = str(outcome.get("action") or page_name)
        desc = str(outcome.get("description") or f"处理页面 {page_name}")

        with self._lock:
            self._last_page_action_ts = action_ts
            self._last_action = action_name
            self._last_action_desc = desc
            if page_name == "empty":
                self._black_screen_since = self._flow_state.get("black_screen_started_at")
            if page_name == "loading_race":
                rec_track = outcome.get("track") or self._flow_state.get("pre_race_track")
                if isinstance(rec_track, Mapping) and (
                    rec_track.get("tracken") or rec_track.get("trackcn")
                ):
                    self._pre_race_track = dict(rec_track)
                    self._active_track = str(
                        rec_track.get("trackcn") or rec_track.get("tracken") or ""
                    )

        self._log_page_dispatch(page_name, action_name, desc, mode=mode, now=action_ts)
        if page_name != prev_page:
            self._emit_status_event("page_changed")
        return outcome

    def _worker_loop(self) -> None:
        ctx = self._build_action_context()
        while not self._stop_event.is_set():
            with self._lock:
                state = self._state
            if state == STATE_PAUSED:
                self._stop_event.wait(timeout=self._loop_interval_s)
                continue
            if state == STATE_PAUSED_UNFOCUSED:
                # Keep refreshing live snapshots while unfocused (zero inputs sent;
                # ForegroundWindowGuard blocks all gamepad output).
                self._get_current_snapshot()
                ctx.frame_provider = self.frame_provider
                self._stop_event.wait(timeout=self._loop_interval_s)
                continue

            self._step_once(ctx)
            self._stop_event.wait(timeout=self._loop_interval_s)

    # ------------------------------------------------------------------
    # Status, Config, ROI Debug & Incidents API (for Web UI & CLI)
    # ------------------------------------------------------------------

    def get_status(self) -> dict[str, Any]:
        """Return a clean, JSON-serializable runtime status snapshot."""
        with self._lock:
            state = self._state
            started_at = self._started_at
            focused = self._focused
            mode = self._active_mode
            task = self._active_task
            track = self._active_track
            progress = self._active_progress
            page = self._active_page
            last_action = self._last_action
            last_action_desc = self._last_action_desc
            last_action_ts = self._last_page_action_ts

        if self._focus_guard is not None:
            focused = self._focus_guard.is_focused

        uptime = (
            max(0.0, self._clock() - started_at)
            if started_at is not None and state in (STATE_RUNNING, STATE_PAUSED, STATE_PAUSED_UNFOCUSED)
            else 0.0
        )

        vigem = get_vigem_setup_guidance()
        spend_status = {
            "enabled": bool(self.config.safety.spend_guard_enabled),
            "allow_premium_spend": bool(self.spend_guard.allow_premium_spend),
            "max_session_spends": int(self.spend_guard.max_session_spends),
            "session_spend_count": int(self.spend_guard.session_spend_count),
            "blocked_count": len(self.spend_guard.blocked_events),
        }

        window_found = self._window_has_live_hwnd()
        window_title = str(getattr(self.window, "matched_title", "") or "") if window_found else ""

        return {
            "state": state,
            "dry_run": bool(self.config.runtime.dry_run),
            "mode": mode,
            "task": task,
            "track": track,
            "progress": progress,
            "page": page,
            "current_page": page,
            "last_action": last_action,
            "last_action_desc": last_action_desc,
            "last_action_ts": last_action_ts,
            "focused": focused,
            "window_found": window_found,
            "window_title": window_title,
            "focus_guard_enabled": bool(self.config.window.focus_guard and self._enable_focus_guard),
            "spend_guard_enabled": bool(self.config.safety.spend_guard_enabled),
            "spend_guard": spend_status,
            "vigem": vigem,
            "kill_switch_hotkey": self.config.runtime.kill_switch_hotkey,
            "track_count": len(self.repository),
            "uptime_s": round(uptime, 2),
            "timestamp": time.time(),
        }

    def reload_config(
        self,
        config: AppConfig | Mapping[str, Any] | None = None,
        *,
        save: bool = False,
        explicit_spend_override: bool = False,
    ) -> AppConfig:
        """Reload or update AppConfig, enforcing SpendGuard safety against silent disable."""
        with self._lock:
            prev_cfg = self.config
            if config is None:
                default_cfg = self.project_root / "data" / "config.default.yaml"
                target = self.config_path if self.config_path.exists() else None
                new_cfg = load_config(
                    path=target,
                    default_path=default_cfg if default_cfg.exists() else None,
                )
            elif isinstance(config, AppConfig):
                new_cfg = config
            elif isinstance(config, Mapping):
                merged = _deep_merge_dict(prev_cfg.to_dict(), config)
                # Guard against silently disabling Spend Guard without explicit flag
                incoming_safety = config.get("safety") if isinstance(config.get("safety"), Mapping) else {}
                wants_disable = (
                    incoming_safety.get("spend_guard_enabled") is False
                    or incoming_safety.get("allow_premium_spend") is True
                )
                if wants_disable and not explicit_spend_override:
                    explicit_flag = bool(
                        incoming_safety.get("confirm_disable_spend_guard")
                        or config.get("confirm_disable_spend_guard")
                    )
                    if not explicit_flag:
                        merged.setdefault("safety", {})
                        merged["safety"]["spend_guard_enabled"] = prev_cfg.safety.spend_guard_enabled
                        merged["safety"]["allow_premium_spend"] = prev_cfg.safety.allow_premium_spend
                new_cfg = AppConfig.from_dict(merged)
            else:
                raise TypeError(f"Unsupported config object: {type(config).__name__}")

            self.config = new_cfg
            self.task_scheduler.reload_config(new_cfg, now=self._clock())
            self.spend_guard = self._build_spend_guard(new_cfg)
            self.repository.reload()
            self._active_mode = new_cfg.task.mode

            if save:
                save_config(new_cfg, self.config_path)

        self._emit_log("INFO", "config_reloaded", "配置已更新并重新加载")
        self._emit_status_event("config_reloaded")
        return self.config

    def capture_roi_debug(
        self,
        snapshot: Any = None,
        *,
        rule_names: Sequence[str] | None = None,
        include_core: bool = True,
        fmt: str = "jpeg",
        synthetic_fallback: bool = False,
    ) -> tuple[bytes | None, dict[str, Any]]:
        """Render annotated ROI overlay JPEG/PNG and OCR metadata for Web UI debugging."""
        snap = snapshot
        synthetic = False
        if snap is None:
            if not synthetic_fallback and self._injected_frame_provider is None:
                self._ensure_window_and_capture(start_capture=True, force_probe=True)

            snap = self._get_current_snapshot(timeout=1.5, allow_lazy_attach=False)
            if snap is None and self.frame_provider is not None:
                pw_fn = getattr(self.frame_provider, "capture_printwindow_snapshot", None)
                if callable(pw_fn):
                    try:
                        pw_snap = pw_fn()
                        if pw_snap is not None:
                            self._last_snapshot = pw_snap
                            snap = pw_snap
                    except Exception:
                        pass

            if snap is None and self._last_snapshot is not None:
                # Never return a stale snapshot from a dead/closed HWND.
                if self._injected_frame_provider is not None or self._window_has_live_hwnd():
                    snap = self._last_snapshot
                else:
                    self._last_snapshot = None

        if snap is None and synthetic_fallback:
            import numpy as np
            from a9auto.capture.wgc import FrameSnapshot

            canvas = np.full((720, 1280, 3), 24, dtype=np.uint8)
            snap = FrameSnapshot.from_bgr(canvas, source="synthetic_preview")
            synthetic = True

        if snap is None:
            configured = self.roi_inspector.collect_configured_rois(
                self.ocr,
                include_rules=bool(rule_names),
                include_core=include_core,
                rule_filter=rule_names,
            )
            return None, {
                "available": False,
                "reason": "no_frame_available",
                "synthetic": False,
                "annotations": [ann.to_dict() for ann in configured],
            }

        # Run live OCR inspection when recognizer is available (and not a blank synthetic frame);
        # otherwise fall back cleanly to configured ROI geometry boxes.
        annotations = []
        ocr_executed = False
        if not synthetic:
            try:
                annotations = self.roi_inspector.inspect_snapshot(
                    snap,
                    self.ocr,
                    rule_names=rule_names,
                    include_core=include_core,
                )
                ocr_executed = True
            except Exception as exc:
                logger.debug("ROI live OCR unavailable, falling back to box overlay: %s", exc)

        if not annotations:
            annotations = self.roi_inspector.collect_configured_rois(
                self.ocr,
                include_rules=bool(rule_names) or synthetic,
                include_core=include_core,
                rule_filter=rule_names if rule_names is not None else (
                    self.ocr.list_rules()[:12] if synthetic else None
                ),
            )

        image_bytes = self.roi_inspector.render_bytes(
            snap,
            annotations,
            fmt="png" if fmt.lower() == "png" else "jpeg",
        )
        meta = {
            "available": True,
            "synthetic": synthetic,
            "ocr_executed": ocr_executed,
            "width": snap.width,
            "height": snap.height,
            "timestamp": snap.timestamp,
            "source": getattr(snap, "source", "unknown"),
            "window_title": getattr(self.window, "matched_title", "") if self.window is not None else "",
            "hwnd": getattr(self.window, "hwnd", None) if self.window is not None else None,
            "format": "png" if fmt.lower() == "png" else "jpeg",
            "annotations": [ann.to_dict() for ann in annotations],
        }
        return image_bytes, meta

    def list_incidents(self) -> list[dict[str, Any]]:
        """List recorded incident snapshots sorted newest-first."""
        items: list[dict[str, Any]] = []
        for json_path in reversed(self.incident_recorder.list_incidents()):
            incident_id = json_path.stem
            try:
                data = json.loads(json_path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
            img_path = self.get_incident_image_path(incident_id)
            items.append(
                {
                    "id": incident_id,
                    "timestamp": data.get("timestamp", 0.0),
                    "reason": data.get("reason", ""),
                    "page_name": data.get("page_name", ""),
                    "page_stack": data.get("page_stack", []),
                    "ocr_text": data.get("ocr_text", ""),
                    "mode": data.get("mode", ""),
                    "track_key": data.get("track_key", ""),
                    "progress": data.get("progress", -1),
                    "has_image": img_path is not None,
                    "image_filename": img_path.name if img_path is not None else None,
                }
            )
        return items

    def get_incident_image_path(self, incident_id: str) -> Path | None:
        """Resolve an incident image safely (rejects any path traversal attempts)."""
        cleaned = str(incident_id or "").strip()
        if not cleaned or not _SAFE_INCIDENT_ID_RE.match(cleaned):
            return None
        base_dir = self.incident_recorder.directory.resolve()
        if not base_dir.exists():
            return None
        for ext in (".png", ".jpg"):
            candidate = (base_dir / f"{cleaned}{ext}").resolve()
            if candidate.parent == base_dir and candidate.is_file():
                return candidate
        return None
