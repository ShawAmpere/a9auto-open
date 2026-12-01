"""Offline tests for FrameSnapshot, OcrEngine, TemplateMatcher, RoiInspector, PageFSM, TaskScheduler, IncidentRecorder."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from a9auto.capture.wgc import FrameSnapshot, StaticFrameProvider
from a9auto.config import load_config
from a9auto.domain.models import IncidentSnapshot
from a9auto.engine.actions import get_black_screen_timeout, get_restart_wait_seconds
from a9auto.engine.page_fsm import IncidentRecorder, PageFSM, PageRegistry, PageStack
from a9auto.engine.tasks import TaskScheduler
from a9auto.vision.inspector import RoiInspector
from a9auto.vision.ocr import OcrEngine, extract_white_text
from a9auto.vision.template import DEFAULT_SIGN_CROP, TemplateMatcher


PROJECT_ROOT = Path(__file__).resolve().parent.parent
RULES_DIR = PROJECT_ROOT / "data" / "rules"
TEMPLATES_DIR = PROJECT_ROOT / "data" / "templates"


def test_frame_snapshot_immutability_scaling_and_reuse(tmp_path: Path) -> None:
    arr_720 = np.zeros((720, 1280, 3), dtype=np.uint8)
    arr_720[:, :, 2] = 200  # red in BGR
    snap = FrameSnapshot.from_bgr(arr_720, timestamp=12.5, frame_id=7)

    assert snap.width == 1280 and snap.height == 720
    assert snap.image.flags.writeable is False
    # Mutating original input array must not mutate snapshot
    arr_720[0, 0, 2] = 0
    assert int(snap.image[0, 0, 2]) == 200

    # 1080p rect scaling -> 720p (2/3 scale)
    scaled = snap.scale_rect_from_1080p((300, 150, 900, 450))
    assert scaled == (200, 100, 600, 300)
    crop = snap.crop_1080p((300, 150, 900, 450))
    assert crop.shape == (200, 400, 3)

    # Encoding & save
    jpg = snap.encode_jpeg()
    png = snap.encode_png()
    assert jpg[:2] == b"\xff\xd8"
    assert png[:4] == b"\x89PNG"
    saved = Path(snap.save(tmp_path / "snap.png"))
    assert saved.exists() and saved.read_bytes()[:4] == b"\x89PNG"


def test_ocr_engine_yaml_rules_white_threshold_and_snapshot_reuse() -> None:
    # 1. Verify strict white threshold > 210 (210 -> 0, 211 -> 255)
    grad = np.array([[209, 210, 211, 255]], dtype=np.uint8)
    mask = extract_white_text(grad, threshold=210)
    assert mask.tolist() == [[0, 0, 255, 255]]

    # 2. Verify all 38 YAML rules load and snapshot reuse + per-snapshot caching works
    calls: list[tuple[tuple[int, ...], bool]] = []
    responses: dict[tuple[int, int], str] = {}

    def fake_recognizer(image: np.ndarray, *, use_det: bool = False, **_kw) -> tuple[list, float]:
        calls.append((tuple(image.shape), use_det))
        h, w = image.shape[:2]
        text = responses.get((w, h), "全球联赛 补充票券 路程 100% 350 M")
        return ([[text, 0.99]], 0.001)

    rng = np.random.default_rng(7)
    frame = rng.integers(0, 255, size=(1080, 1920, 3), dtype=np.uint8)
    snap = FrameSnapshot.from_bgr(frame, frame_id=42)
    provider = StaticFrameProvider(snap)

    ocr = OcrEngine(
        rules_path=RULES_DIR / "ocr.yaml",
        recognizer=fake_recognizer,
        frame_provider=provider,
    )
    assert ocr.white_threshold == 210
    assert len(ocr.list_rules()) >= 38

    # Evaluate rule twice on same snapshot -> second call hits per-snapshot cache (zero extra recognizer calls!)
    assert ocr.evaluate_rule("is_mp1", snap) is True
    calls_after_first = len(calls)
    assert ocr.is_mp1(snap) is True
    assert len(calls) == calls_after_first
    assert provider.call_count == 0, "Passing explicit snapshot must never re-capture from provider"

    # Progress 100% regex fix & >100 rejection
    prog_crop = ocr.progress_crops["normal"]
    pw, ph = prog_crop[2] - prog_crop[0], prog_crop[3] - prog_crop[1]
    responses[(pw, ph)] = "路程 100%"
    val, _ = ocr.get_progress(FrameSnapshot.from_bgr(frame, frame_id=43), mode="多人二")
    assert val == 100

    responses[(pw, ph)] = "路程 105%"
    val_bad, _ = ocr.get_progress(FrameSnapshot.from_bgr(frame, frame_id=44), mode="多人二")
    assert val_bad == -1

    # Distance parsing & refill time parsing
    dist_crop = ocr.distance_crop
    dw, dh = dist_crop[2] - dist_crop[0], dist_crop[3] - dist_crop[1]
    responses[(dw, dh)] = "420 M"
    dist, _ = ocr.get_distance(FrameSnapshot.from_bgr(frame, frame_id=45))
    assert dist == 420
    assert ocr.get_refill_time(text="1小时 25分 10秒") == 3600 + 25 * 60 + 10
    assert ocr.get_refill_time(text="2H 3M") == 7380


def test_template_matcher_and_roi_inspector() -> None:
    matcher = TemplateMatcher(TEMPLATES_DIR)
    templates = matcher.list_templates()
    assert len(templates) == 7
    assert "logo.jpg" in templates

    logo = matcher.load_template("logo.jpg")
    assert logo is not None
    lh, lw = logo.shape[:2]

    # Place logo.jpg on LEFT side (x < 100 inside sign crop) and RIGHT side (x >= 100)
    # Use a lightly textured background (simulating live track scenery) so edge_density >= 0.05
    rng = np.random.default_rng(123)
    base_bg = rng.integers(30, 140, size=(1080, 1920, 3), dtype=np.uint8)
    x1, y1, x2, y2 = DEFAULT_SIGN_CROP
    canvas_l = base_bg.copy()
    canvas_l[y1 + 10 : y1 + 10 + lh, x1 + 20 : x1 + 20 + lw] = cv2.cvtColor(logo, cv2.COLOR_GRAY2BGR)
    snap_l_1080 = FrameSnapshot.from_bgr(canvas_l, frame_id=1)
    assert matcher.match_sign(snap_l_1080) == ("L", True)

    # Also verify 720p resolution scaling works cleanly!
    canvas_r = base_bg.copy()
    canvas_r[y1 + 10 : y1 + 10 + lh, x1 + 150 : x1 + 150 + lw] = cv2.cvtColor(logo, cv2.COLOR_GRAY2BGR)
    canvas_r_720 = cv2.resize(canvas_r, (1280, 720), interpolation=cv2.INTER_AREA)
    snap_r_720 = FrameSnapshot.from_bgr(canvas_r_720, frame_id=2)
    assert matcher.match_sign(snap_r_720) == ("R", True)

    # RoiInspector overlay encoding
    ocr = OcrEngine(rules_path=RULES_DIR / "ocr.yaml", recognizer=lambda img, **_kw: ([["路程 50%", 0.9]], 0.0))
    inspector = RoiInspector()
    anns = inspector.inspect_snapshot(snap_l_1080, ocr, rule_names=["is_mp1"])
    assert len(anns) >= 4
    png_bytes = inspector.render_bytes(snap_l_1080, anns, fmt="png")
    jpg_bytes = inspector.render_bytes(snap_l_1080, anns, fmt="jpeg")
    assert png_bytes[:4] == b"\x89PNG"
    assert jpg_bytes[:2] == b"\xff\xd8"


def test_page_fsm_loads_71_pages_weights_hot_page_and_stack() -> None:
    registry = PageRegistry.from_yaml(RULES_DIR / "pages.yaml")
    # 71 pages in YAML (+ empty if not already among 71)
    assert len(registry) >= 71
    assert len(registry.unregistered_page_ids) == 7

    full_ocr_calls = 0

    class MockOcr:
        def get_full_text(self, snapshot=None) -> str:
            nonlocal full_ocr_calls
            full_ocr_calls += 1
            return "赛季系列赛 排行榜"

        def evaluate_rule(self, rule_name: str, snapshot=None) -> bool:
            return rule_name == "is_mp2"

    fsm = PageFSM(registry=registry, ocr=MockOcr())
    snap = FrameSnapshot.from_bgr(np.zeros((1080, 1920, 3), dtype=np.uint8), frame_id=10)

    # First identify hits full-frame OCR and recognizes season_series (hot_page=True)
    m1 = fsm.identify(snapshot=snap)
    assert m1.name == "season_series"
    assert full_ocr_calls == 1

    # Second identify uses hot_page fast-path verification without calling full-frame OCR!
    m2 = fsm.identify(snapshot=snap)
    assert m2.name == "season_series"
    assert m2.verified is True
    assert full_ocr_calls == 1, "hot_page verify should reuse snapshot without full-frame OCR"

    # Explicit text weights
    assert fsm.identify(text="路程 45% 排名 2/8").name == "racing"
    assert fsm.identify(text="主页 每日赛事 多人游戏 分屏").name == "multi_player"
    assert fsm.identify(text="RACE RESULTS").name == "race_results"

    # PageStack capacity 10 & uniformity check
    stack = PageStack(maxlen=10)
    for _ in range(12):
        stack.push("select_car")
    assert len(stack) == 10
    assert stack.is_uniform({"select_car"}) is True


def test_task_scheduler_custom_series_intervals_mp3_fallback_and_app_config() -> None:
    # 1. Chinese/legacy dict config
    cfg_zh = {
        "高级配置": {
            "是否启用": True,
            "任务调度": ["重启", "SHOWROOM-2", "多人二-2"],
            "任务时间上限": 10,
            "多三备选任务": "多人一",
        }
    }
    sched = TaskScheduler(cfg_zh, now=0.0)
    assert sched.is_custom_dispatch() is True
    assert sched.dispatch(0.0) == "重启"
    sched.set_done(5.0)  # AUTO_DONE_TASKS advances immediately
    assert sched.dispatch(5.0) == "SHOWROOM"
    sched.record_race(60.0)
    assert sched.dispatch(60.0) == "SHOWROOM"  # 1/2 done
    sched.record_race(120.0)  # 2/2 -> advances to 多人二
    assert sched.dispatch(120.0) == "多人二"
    sched.record_race(180.0)
    sched.record_race(240.0)  # quota reached, but time limit 600s not yet reached!
    assert sched.dispatch(240.0) == "多人二"
    sched.record_race(610.0)  # >= 600s -> cycles back to 重启
    assert sched.dispatch(610.0) == "重启"

    assert sched.mp3_exhausted() == "多人一"

    # 2. Typed AppConfig integration (from data/config.default.yaml)
    app_cfg = load_config(PROJECT_ROOT / "data" / "config.default.yaml")
    app_cfg.extra.enabled = True
    app_cfg.extra.task_schedule = ["重启", "SHOWROOM-1", "多人二-1"]
    app_cfg.extra.mp3_fallback_mode = "mp1"
    sched_app = TaskScheduler(app_cfg, now=0.0)
    assert sched_app.is_custom_dispatch() is True, "TaskScheduler must support AppConfig.extra.task_schedule"
    assert sched_app.dispatch(0.0) == "重启"
    assert sched_app.mp3_exhausted() == "多人一", "TaskScheduler.mp3_exhausted must normalize AppConfig mp3_fallback_mode"

    # 3. Default interval scheduling with AppConfig
    app_cfg_int = load_config(PROJECT_ROOT / "data" / "config.default.yaml")
    app_cfg_int.extra.enabled = False
    app_cfg_int.task.mode = "mp2"
    app_cfg_int.task.car_hunt_interval_min = 60
    app_cfg_int.task.showroom_interval_min = 0
    sched_int = TaskScheduler(app_cfg_int, now=0.0)
    first = sched_int.dispatch(0.0)
    assert first == "寻车", f"Expected interval task '寻车' from AppConfig.task.car_hunt_interval_min, got {first!r}"
    sched_int.set_done(10.0)
    second = sched_int.dispatch(20.0)
    assert second == "多人二", f"Expected primary mode '多人二' from AppConfig.task.mode='mp2', got {second!r}"

    # 4. Actions timeout/wait helpers must also read AppConfig.window.{black_screen_timeout_s, restart_wait_s}
    app_cfg.window.black_screen_timeout_s = 45
    app_cfg.window.restart_wait_s = 15
    assert get_black_screen_timeout(app_cfg.to_dict()) == 45.0
    assert get_restart_wait_seconds(app_cfg.to_dict()) == 15.0


def test_incident_recorder_enforces_max_20_rotation(tmp_path: Path) -> None:
    inc_dir = tmp_path / "incidents"
    recorder = IncidentRecorder(inc_dir, max_incidents=20)
    snap = FrameSnapshot.from_bgr(np.zeros((64, 64, 3), dtype=np.uint8), frame_id=1)

    for i in range(25):
        recorder.record(
            IncidentSnapshot(
                timestamp=1000.0 + i,
                reason=f"test_incident_{i}",
                page_name="empty",
            ),
            frame_snapshot=snap,
        )

    json_files = sorted(inc_dir.glob("incident_*.json"))
    png_files = sorted(inc_dir.glob("incident_*.png"))
    assert len(json_files) == 20
    assert len(png_files) == 20
    assert len(recorder.list_incidents()) == 20

    # Verify oldest 5 (0..4) were pruned and latest 20 (5..24) remain
    oldest_text = json_files[0].read_text(encoding="utf-8")
    newest_text = json_files[-1].read_text(encoding="utf-8")
    assert "test_incident_5" in oldest_text
    assert "test_incident_24" in newest_text


class _FakeWin32Backend:
    """Controllable offline Win32 backend supporting DWM bounds, iconic state, and HWND swaps."""

    def __init__(self, windows: dict[int, dict]) -> None:
        self.windows = windows  # hwnd -> {title, visible, iconic, win_rect, dwm_rect, client_rect, fg}

    def IsWindow(self, hwnd: int) -> bool:
        return hwnd in self.windows

    def IsWindowVisible(self, hwnd: int) -> bool:
        return bool(self.windows.get(hwnd, {}).get("visible", False))

    def IsIconic(self, hwnd: int) -> bool:
        return bool(self.windows.get(hwnd, {}).get("iconic", False))

    def GetWindowText(self, hwnd: int) -> str:
        return str(self.windows.get(hwnd, {}).get("title", ""))

    def GetForegroundWindow(self) -> int:
        for hwnd, info in self.windows.items():
            if info.get("fg"):
                return hwnd
        return 0

    def EnumWindows(self, callback, _extra) -> None:
        for hwnd in list(self.windows.keys()):
            if not callback(hwnd, _extra):
                break

    def GetWindowRect(self, hwnd: int):
        return self.windows[hwnd]["win_rect"]

    def get_dwm_frame_bounds(self, hwnd: int):
        return self.windows[hwnd].get("dwm_rect", self.windows[hwnd]["win_rect"])

    def GetClientRect(self, hwnd: int):
        cl, ct, cr, cb = self.windows[hwnd]["client_rect"]
        return (0, 0, cr - cl, cb - ct)

    def ClientToScreen(self, hwnd: int, pt):
        cl, ct, _, _ = self.windows[hwnd]["client_rect"]
        return (cl + pt[0], ct + pt[1])


def test_game_window_dwm_client_offset_and_best_candidate_selection() -> None:
    from a9auto.capture.window import GameWindow

    backend = _FakeWin32Backend(
        {
            # Excluded a9auto console window mentioning Asphalt
            10: {
                "title": "a9auto - Asphalt Console",
                "visible": True,
                "iconic": False,
                "win_rect": (0, 0, 1280, 720),
                "dwm_rect": (0, 0, 1280, 720),
                "client_rect": (0, 0, 1280, 720),
            },
            # Minimized large window must lose to non-minimized game window
            20: {
                "title": "Asphalt Minimized",
                "visible": True,
                "iconic": True,
                "win_rect": (0, 0, 1920, 1080),
                "dwm_rect": (0, 0, 1920, 1080),
                "client_rect": (0, 0, 1920, 1080),
            },
            # Small splash window
            30: {
                "title": "Asphalt Legends",
                "visible": True,
                "iconic": False,
                "win_rect": (100, 100, 500, 350),
                "dwm_rect": (100, 100, 500, 350),
                "client_rect": (100, 100, 500, 350),
            },
            # Real D3D12 game window with 10px DWM drop shadow (exact real-world geometry)
            40: {
                "title": "Asphalt - v53.5.3a - D3D12",
                "visible": True,
                "iconic": False,
                "win_rect": (1437, 677, 2229, 1221),   # 792x544
                "dwm_rect": (1447, 677, 2219, 1211),   # 772x534 (WGC size)
                "client_rect": (1449, 729, 2217, 1209),  # 768x480 (client area)
            },
        }
    )

    win = GameWindow(title_keywords=("Asphalt",), backend=backend)
    assert win.find_window() is True
    assert win.hwnd == 40
    assert win.matched_title == "Asphalt - v53.5.3a - D3D12"
    assert win.is_minimized() is False
    assert win.get_current_title() == "Asphalt - v53.5.3a - D3D12"
    assert win.get_dwm_frame_bounds() == (1447, 677, 2219, 1211)

    # Default & WGC DWM frame size (772x534) -> exact (2, 52, 2, 2) offsets -> 768x480
    assert win.get_client_offset() == (2, 52, 2, 2)
    assert win.get_client_offset(frame_size=(772, 534)) == (2, 52, 2, 2)
    # PrintWindow outer frame size (792x544) -> matches GetWindowRect -> (12, 52, 12, 12) -> 768x480
    assert win.get_client_offset(frame_size=(792, 544)) == (12, 52, 12, 12)
    # Already client-sized frame (768x480) -> zero offsets
    assert win.get_client_offset(frame_size=(768, 480)) == (0, 0, 0, 0)


def test_wgc_provider_clears_stale_splash_on_closed_and_rebinds_to_d3d12_hwnd() -> None:
    import threading
    from a9auto.capture.wgc import WgcFrameProvider
    from a9auto.capture.window import GameWindow

    backend = _FakeWin32Backend(
        {
            101: {
                "title": "Asphalt Legends",
                "visible": True,
                "iconic": False,
                "win_rect": (0, 0, 400, 250),
                "dwm_rect": (0, 0, 400, 250),
                "client_rect": (0, 0, 400, 250),
            }
        }
    )
    win = GameWindow(title_keywords=("Asphalt",), backend=backend)

    sessions: list[dict] = []

    class _FakeControl:
        def __init__(self, stop_ev: threading.Event) -> None:
            self._ev = stop_ev

        def stop(self) -> None:
            self._ev.set()

    class _FakeFrame:
        def __init__(self, buf: np.ndarray) -> None:
            self.frame_buffer = buf

    def fake_factory(*, cursor_capture, draw_border, window_name):
        rec: dict = {
            "window_name": window_name,
            "handlers": {},
            "stop_ev": threading.Event(),
            "started": threading.Event(),
        }
        sessions.append(rec)

        class _FakeCapture:
            def event(self, fn):
                rec["handlers"][fn.__name__] = fn
                return fn

            def start(self):
                rec["started"].set()
                rec["stop_ev"].wait(timeout=5.0)

        return _FakeCapture()

    provider = WgcFrameProvider(
        win,
        capture_factory=fake_factory,
        auto_rebind=True,
        printwindow_fallback=False,
        supervisor_interval_s=10.0,
    )
    try:
        provider.start()
        assert len(sessions) == 1
        assert sessions[0]["started"].wait(timeout=1.0)
        assert provider.bound_hwnd == 101

        # Deliver splash frame (blue-ish)
        splash_buf = np.full((250, 400, 4), (200, 10, 10, 255), dtype=np.uint8)
        ctrl0 = _FakeControl(sessions[0]["stop_ev"])
        sessions[0]["handlers"]["on_frame_arrived"](_FakeFrame(splash_buf), ctrl0)
        snap1 = provider.get_snapshot(timeout=0.5)
        assert snap1 is not None and snap1.width == 400 and snap1.height == 250

        # Splash closes and real D3D12 window (HWND 202) opens with DWM borders!
        del backend.windows[101]
        sessions[0]["handlers"]["on_closed"]()
        sessions[0]["stop_ev"].set()

        # Stale splash snapshot must be cleared immediately when on_closed fires!
        assert provider._latest_snapshot is None

        backend.windows[202] = {
            "title": "Asphalt - v53.5.3a - D3D12",
            "visible": True,
            "iconic": False,
            "win_rect": (1437, 677, 2229, 1221),
            "dwm_rect": (1447, 677, 2219, 1211),  # 772x534
            "client_rect": (1449, 729, 2217, 1209),  # 768x480
        }

        # ensure_live() seamlessly rebinds to HWND 202
        assert provider.ensure_live() is True
        assert provider.bound_hwnd == 202
        assert win.hwnd == 202
        assert len(sessions) == 2
        assert sessions[1]["started"].wait(timeout=1.0)

        # Deliver 772x534 WGC frame -> cropped cleanly to 768x480 client pixels (no title bar!)
        d3d_buf = np.full((534, 772, 4), (10, 220, 20, 255), dtype=np.uint8)
        ctrl1 = _FakeControl(sessions[1]["stop_ev"])
        sessions[1]["handlers"]["on_frame_arrived"](_FakeFrame(d3d_buf), ctrl1)

        snap2 = provider.get_snapshot(timeout=0.5)
        assert snap2 is not None
        assert (snap2.width, snap2.height) == (768, 480)
        assert int(snap2.image[0, 0, 1]) == 220
    finally:
        provider.stop()


def test_runtime_dry_run_enables_live_capture_and_roi_debug_lazy_rebind(
    tmp_path: Path,
    monkeypatch,
) -> None:
    import shutil
    from a9auto.capture.wgc import WgcFrameProvider
    from a9auto.capture.window import GameWindow
    from a9auto.engine.runtime import AutomationRuntime, STATE_PAUSED_UNFOCUSED
    from conftest import RecordingBackend

    root = tmp_path / "proj"
    shutil.copytree(PROJECT_ROOT / "data", root / "data")
    (root / "logs").mkdir(parents=True, exist_ok=True)

    backend = _FakeWin32Backend(
        {
            303: {
                "title": "Asphalt - v53.5.3a - D3D12",
                "visible": True,
                "iconic": False,
                "fg": False,  # occluded / unfocused!
                "win_rect": (0, 0, 792, 544),
                "dwm_rect": (10, 0, 782, 534),
                "client_rect": (12, 52, 780, 532),  # 768x480
            }
        }
    )

    started_hwnds: list[int | None] = []
    live_snap = FrameSnapshot.from_bgr(np.full((480, 768, 3), 90, dtype=np.uint8), source="wgc", frame_id=1)

    class _MockWgcProvider:
        def __init__(self, window: GameWindow) -> None:
            self.window = window
            self._running = False
            self.calls = 0

        def start(self) -> None:
            if self.window.hwnd is None and not self.window.find_window(interactive=False):
                raise RuntimeError("not found")
            self._running = True
            started_hwnds.append(self.window.hwnd)

        def stop(self) -> None:
            self._running = False

        def is_running(self) -> bool:
            return self._running

        def ensure_live(self) -> bool:
            if not self.window.is_window_alive():
                self.window.clear_dead_hwnd()
                if not self.window.find_window(interactive=False):
                    self._running = False
                    return False
                self._running = True
                started_hwnds.append(self.window.hwnd)
            return self._running

        def get_snapshot(self, timeout: float = 1.0):
            self.calls += 1
            if not self.ensure_live():
                return None
            return live_snap

    monkeypatch.setattr("a9auto.capture.wgc.WgcFrameProvider", _MockWgcProvider)

    # 1. Dry-Run start() MUST enable live WgcFrameProvider while keeping focus guard active
    win = GameWindow(title_keywords=("Asphalt",), backend=backend)
    rt = AutomationRuntime(
        project_root=root,
        config_path=root / "data" / "config.yaml",
        window=win,
        backend=RecordingBackend(),
        dry_run=True,
        enable_kill_switch=False,
        enable_focus_guard=True,
        loop_interval_s=0.05,
    )
    try:
        st = rt.start(dry_run=True)
        assert st["dry_run"] is True
        assert st["state"] == STATE_PAUSED_UNFOCUSED
        assert rt.frame_provider is not None
        assert started_hwnds == [303]
        rt.stop()

        # 2. capture_roi_debug() BEFORE start() lazily attaches live capture even when stopped/idle
        img_bytes, meta = rt.capture_roi_debug(synthetic_fallback=False)
        assert img_bytes is not None and img_bytes[:2] == b"\xff\xd8"
        assert meta["available"] is True
        assert (meta["width"], meta["height"]) == (768, 480)
        assert meta["hwnd"] == 303

        # 3. If game window closes (dead HWND), capture_roi_debug must NOT return stale _last_snapshot!
        del backend.windows[303]
        img_dead, meta_dead = rt.capture_roi_debug(synthetic_fallback=False)
        assert img_dead is None
        assert meta_dead["available"] is False
    finally:
        rt.close()

