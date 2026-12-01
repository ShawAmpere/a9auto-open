"""Offline tests for AutomationRuntime and FastAPI/WebSocket local Web UI."""

from __future__ import annotations

import shutil
import threading
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from a9auto.capture.wgc import FrameSnapshot, StaticFrameProvider
from a9auto.config import load_config
from a9auto.domain.models import IncidentSnapshot, RaceResult
from a9auto.engine.runtime import (
    AutomationRuntime,
    STATE_IDLE,
    STATE_PAUSED,
    STATE_PAUSED_UNFOCUSED,
    STATE_RUNNING,
    STATE_STOPPED,
)
from a9auto.web.server import OfflineRuntimeAdapter, create_app

from conftest import FakeGameWindow, RecordingBackend


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _make_isolated_project(tmp_path: Path) -> Path:
    """Copy bundled data/ into an isolated tmp_path project root so tests never mutate repo files."""
    root = tmp_path / "proj"
    shutil.copytree(PROJECT_ROOT / "data", root / "data")
    (root / "logs").mkdir(parents=True, exist_ok=True)
    return root


def test_automation_runtime_lifecycle_focus_guard_and_emergency_kill(tmp_path: Path) -> None:
    root = _make_isolated_project(tmp_path)
    window = FakeGameWindow(focused=True)
    backend = RecordingBackend()
    snap = FrameSnapshot.from_bgr(np.full((720, 1280, 3), 30, dtype=np.uint8), frame_id=1)
    provider = StaticFrameProvider(snap)

    events_seen: list[dict] = []
    rt = AutomationRuntime(
        project_root=root,
        config_path=root / "data" / "config.yaml",
        window=window,
        frame_provider=provider,
        backend=backend,
        dry_run=True,
        enable_kill_switch=False,
        enable_focus_guard=True,
        loop_interval_s=0.05,
    )
    unsub = rt.subscribe_events(events_seen.append)
    try:
        assert rt.get_status()["state"] == STATE_IDLE

        st = rt.start(dry_run=True)
        assert st["state"] == STATE_RUNNING
        assert st["dry_run"] is True

        # Focus loss transitions RUNNING -> PAUSED_UNFOCUSED and releases all inputs
        focus_lost = threading.Event()
        unsub2 = rt.subscribe_events(
            lambda ev: focus_lost.set() if ev.get("event") == "focus_lost" else None
        )
        try:
            window.focused = False
            assert focus_lost.wait(timeout=1.0), "Runtime did not transition on focus loss"
            assert rt.get_status()["state"] == STATE_PAUSED_UNFOCUSED
            assert backend.release_all_count >= 1
            assert window.activate_calls == 0

            # Focus restored -> RUNNING cleanly without stealing focus
            focus_back = threading.Event()
            unsub3 = rt.subscribe_events(
                lambda ev: focus_back.set() if ev.get("event") == "focus_restored" else None
            )
            try:
                window.focused = True
                assert focus_back.wait(timeout=1.0)
                assert rt.get_status()["state"] == STATE_RUNNING
            finally:
                unsub3()
        finally:
            unsub2()

        assert rt.pause()["state"] == STATE_PAUSED
        assert rt.resume()["state"] == STATE_RUNNING

        # Emergency kill immediately releases all inputs & stops
        prev_releases = backend.release_all_count
        killed = rt.emergency_kill(reason="test_kill")
        assert killed["state"] == STATE_STOPPED
        assert backend.release_all_count > prev_releases

        # Silent Spend Guard disable is ignored by reload_config unless explicit_spend_override=True
        rt.reload_config({"safety": {"spend_guard_enabled": False, "allow_premium_spend": True}})
        assert rt.config.safety.spend_guard_enabled is True
        assert rt.config.safety.allow_premium_spend is False

        assert len(rt.recent_logs(limit=20)) >= 3
        assert len(events_seen) >= 3
    finally:
        unsub()
        rt.close()


def test_web_ui_rest_endpoints_tracks_config_stats_incidents_and_roi(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from a9auto.capture.window import GameWindow

    # Keep this offline unit test deterministic even if Asphalt is running on the host desktop.
    monkeypatch.setattr(GameWindow, "find_window", lambda self, interactive=False: False)
    root = _make_isolated_project(tmp_path)
    backend = RecordingBackend()
    snap = FrameSnapshot.from_bgr(np.full((720, 1280, 3), 45, dtype=np.uint8), frame_id=9)
    provider = StaticFrameProvider(snap)

    rt = AutomationRuntime(
        project_root=root,
        config_path=root / "data" / "config.yaml",
        backend=backend,
        dry_run=True,
        enable_kill_switch=False,
        enable_focus_guard=False,
        loop_interval_s=0.05,
    )
    app = create_app(runtime=rt, project_root=root, config_path=root / "data" / "config.yaml")

    try:
        with TestClient(app) as client:
            # 1. Index HTML & static assets (5 Chinese tabs)
            r_idx = client.get("/")
            assert r_idx.status_code == 200
            for label in ("控制面板", "赛道跑法时间轴", "OCR 调试器", "运行统计", "配置"):
                assert label in r_idx.text
            assert client.get("/static/app.js").status_code == 200
            assert client.get("/static/style.css").status_code == 200

            # 2. Status & Dry-Run toggle
            st = client.get("/api/status").json()
            assert st["state"] == "IDLE"
            assert st["dry_run"] is True
            assert st["spend_guard_enabled"] is True
            assert "vigem" in st
            assert isinstance(st["vigem"]["installed"], bool)
            assert isinstance(st["vigem"]["driver_installed"], bool)
            assert isinstance(st["vigem"]["vgamepad_installed"], bool)
            assert isinstance(st["vigem"]["message"], str)

            js_text = client.get("/static/app.js").text
            assert "ViGEmBus 驱动已就绪（缺 vgamepad）" in js_text

            r_dry_off = client.post("/api/control/dry-run", json={"enabled": False})
            assert r_dry_off.status_code == 200
            assert r_dry_off.json()["dry_run"] is False
            r_dry_on = client.post("/api/control/dry-run", json={"enabled": True})
            assert r_dry_on.status_code == 200
            assert r_dry_on.json()["dry_run"] is True
            assert client.post("/api/control/dry-run", json={"enabled": "yes"}).status_code == 422

            # 3. Lifecycle controls (start, pause, resume, kill)
            assert client.post("/api/control/start", json={"dry_run": True}).json()["status"]["state"] == "RUNNING"
            assert client.post("/api/control/pause").json()["status"]["state"] == "PAUSED"
            assert client.post("/api/control/resume").json()["status"]["state"] == "RUNNING"
            prev_rel = backend.release_all_count
            r_kill = client.post("/api/control/kill")
            assert r_kill.status_code == 200
            assert r_kill.json()["killed"] is True
            assert r_kill.json()["status"]["state"] == "STOPPED"
            assert backend.release_all_count > prev_rel

            # 4. Config GET & PUT (including Spend Guard hard protection)
            cfg_resp = client.get("/api/config")
            assert cfg_resp.status_code == 200
            assert cfg_resp.json()["config"]["safety"]["spend_guard_enabled"] is True

            # Attempting to disable Spend Guard without confirmation must fail with 400
            r_bad_cfg = client.put("/api/config", json={"safety": {"spend_guard_enabled": False}})
            assert r_bad_cfg.status_code == 400
            r_bad_spend = client.put("/api/config", json={"safety": {"allow_premium_spend": True}})
            assert r_bad_spend.status_code == 400

            # Valid config update persists to isolated data/config.yaml
            r_ok_cfg = client.put("/api/config", json={"task": {"mode": "mp1"}, "window": {"resize_preset": "1280x720"}})
            assert r_ok_cfg.status_code == 200
            assert r_ok_cfg.json()["config"]["task"]["mode"] == "mp1"
            assert (root / "data" / "config.yaml").exists()

            # 5. Tracks list (423), detail, validate, and custom save
            t_list = client.get("/api/tracks").json()
            assert t_list["total"] == 423
            assert t_list["filtered"] == 423

            t_search = client.get("/api/tracks", params={"q": "GRAVEL GROOVES"}).json()
            assert t_search["filtered"] >= 1
            assert any(t["key"] == "GRAVEL GROOVES" for t in t_search["tracks"])

            t_detail = client.get("/api/tracks/GRAVEL%20GROOVES").json()
            assert t_detail["key"] == "GRAVEL GROOVES"
            assert len(t_detail["events"]) > 0

            # Validate invalid token -> valid=False
            r_val_bad = client.post("/api/tracks/GRAVEL%20GROOVES/validate", json={"B": ["-1-0.109"]}).json()
            assert r_val_bad["valid"] is False and len(r_val_bad["errors"]) >= 1

            # Save custom track override
            r_save_bad = client.put("/api/tracks/GRAVEL%20GROOVES/custom", json={"B": ["-1-0.109"]})
            assert r_save_bad.status_code == 400

            r_save = client.put(
                "/api/tracks/GRAVEL%20GROOVES/custom",
                json={"need_improve": False, "actions": {"L": [10], "B": ["25-1.5"], "YY-2": [60]}},
            )
            assert r_save.status_code == 200
            save_data = r_save.json()
            assert save_data["ok"] is True
            assert Path(save_data["saved_path"]).exists()
            assert save_data["track"]["is_custom"] is True
            assert save_data["track"]["action_count"] == 3

            t_custom = client.get("/api/tracks", params={"custom_only": "true"}).json()
            assert t_custom["custom_count"] >= 1
            assert any(t["key"] == "GRAVEL GROOVES" for t in t_custom["tracks"])

            # 6. Stats endpoint
            rt.stats_store.record_race(
                RaceResult(
                    mode="多人二",
                    track_key="GRAVEL GROOVES",
                    track_name_cn="碎石沟",
                    car_name="H2S",
                    duration_s=62.5,
                    max_progress=100,
                    exit_reason="settlement",
                    counted=True,
                    rank=2,
                )
            )
            stats_data = client.get("/api/stats").json()
            assert stats_data["total_races"] == 1
            assert stats_data["counted_races"] == 1
            assert stats_data["avg_rank"] == 2.0

            # 7. Incidents endpoint & path-traversal protection
            inc = rt.incident_recorder.record(
                IncidentSnapshot(timestamp=1234.5, reason="race_timeout", page_name="racing"),
                frame_snapshot=snap,
            )
            inc_id = Path(inc.json_path).stem
            inc_list = client.get("/api/incidents").json()
            assert inc_list["count"] == 1
            assert inc_list["incidents"][0]["id"] == inc_id
            assert inc_list["incidents"][0]["has_image"] is True

            img_resp = client.get(f"/api/incidents/{inc_id}/image")
            assert img_resp.status_code == 200
            assert img_resp.headers["content-type"].startswith("image/")
            assert img_resp.content[:4] == b"\x89PNG"

            # Path traversal attempts must be rejected cleanly (400 or 404, never 200)
            for bad_id in ("..%2F..%2Fconfig", "bad.id", "nonexistent_id"):
                bad_resp = client.get(f"/api/incidents/{bad_id}/image")
                assert bad_resp.status_code in (400, 404)

            # 8. ROI Inspector endpoint (unavailable -> 404; test_frame -> 200 JPEG/PNG/JSON; live -> 200 JPEG)
            assert client.get("/api/debug/roi").status_code == 404
            r_roi_json = client.get("/api/debug/roi", params={"format": "json"})
            assert r_roi_json.status_code == 200
            assert r_roi_json.json()["available"] is False

            r_roi_tf_jpg = client.get("/api/debug/roi", params={"test_frame": "true", "format": "jpeg"})
            assert r_roi_tf_jpg.status_code == 200
            assert r_roi_tf_jpg.headers["content-type"] == "image/jpeg"
            assert r_roi_tf_jpg.content[:2] == b"\xff\xd8"

            r_roi_tf_png = client.get("/api/debug/roi", params={"test_frame": "true", "format": "png", "rules": "is_mp1"})
            assert r_roi_tf_png.status_code == 200
            assert r_roi_tf_png.content[:4] == b"\x89PNG"

            # Attach live frame_provider and verify live ROI rendering
            rt.frame_provider = provider
            r_roi_live = client.get("/api/debug/roi", params={"format": "jpeg"})
            assert r_roi_live.status_code == 200
            assert r_roi_live.content[:2] == b"\xff\xd8"
    finally:
        rt.close()


def test_web_ui_websocket_events_and_offline_adapter(tmp_path: Path) -> None:
    root = _make_isolated_project(tmp_path)
    adapter = OfflineRuntimeAdapter(project_root=root, config_path=root / "data" / "config.yaml", dry_run=True)
    app = create_app(runtime=adapter, project_root=root, config_path=root / "data" / "config.yaml")

    with TestClient(app) as client:
        with client.websocket_connect("/ws/events") as ws:
            init_msg = ws.receive_json()
            assert init_msg["type"] == "init"
            assert init_msg["status"]["state"] == "IDLE"
            assert isinstance(init_msg["logs"], list)

            ws.send_json({"type": "ping"})
            pong = ws.receive_json()
            assert pong["type"] == "pong"

            ws.send_json({"type": "status"})
            st_msg = ws.receive_json()
            assert st_msg["type"] == "status"
            assert st_msg["data"]["dry_run"] is True

            # Trigger an HTTP mutation and verify live event arrives over WebSocket
            client.post("/api/control/dry-run", json={"enabled": False})
            received_types = set()
            for _ in range(4):
                msg = ws.receive_json()
                received_types.add(msg.get("type"))
                if msg.get("type") == "status" and msg.get("status", {}).get("dry_run") is False:
                    break
            assert "status" in received_types or "log" in received_types

        # After disconnect, subscriber list must be cleaned up
        assert len(adapter._subscribers) == 0


def test_cli_zero_arg_defaults_to_serve_with_browser(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import a9auto.__main__ as cli
    import a9auto.web.server as web_server

    monkeypatch.delenv("A9AUTO_NO_BROWSER", raising=False)
    monkeypatch.delenv("A9AUTO_PORT", raising=False)

    captured: dict = {}

    def fake_run_server(*, host: str, port: int, open_browser: bool, runtime) -> None:
        captured["host"] = host
        captured["port"] = port
        captured["open_browser"] = open_browser
        captured["runtime"] = runtime

    monkeypatch.setattr(web_server, "run_server", fake_run_server)

    rc = cli.main([])
    out = capsys.readouterr().out

    assert rc == 0
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8765
    assert captured["open_browser"] is True
    assert captured["runtime"] is not None
    assert "http://127.0.0.1:8765" in out
    assert "Ctrl+C" in out


def test_cli_config_only_without_subcommand_defaults_to_serve(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import a9auto.__main__ as cli
    import a9auto.web.server as web_server

    monkeypatch.delenv("A9AUTO_NO_BROWSER", raising=False)
    monkeypatch.delenv("A9AUTO_PORT", raising=False)

    cfg_file = tmp_path / "custom.yaml"
    cfg_file.write_text(
        "runtime:\n  web_host: 127.0.0.1\n  web_port: 18777\n  dry_run: true\n",
        encoding="utf-8",
    )

    captured: dict = {}

    def fake_run_server(*, host: str, port: int, open_browser: bool, runtime) -> None:
        captured["host"] = host
        captured["port"] = port
        captured["open_browser"] = open_browser
        captured["config_path"] = runtime.config_path
        captured["dry_run"] = runtime.config.runtime.dry_run

    monkeypatch.setattr(web_server, "run_server", fake_run_server)

    rc = cli.main(["--config", str(cfg_file)])
    assert rc == 0
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 18777
    assert captured["open_browser"] is True
    assert captured["config_path"] == cfg_file.resolve()
    assert captured["dry_run"] is True


def test_cli_serve_env_overrides_and_cli_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import a9auto.__main__ as cli
    import a9auto.web.server as web_server

    monkeypatch.setenv("A9AUTO_NO_BROWSER", "1")
    monkeypatch.setenv("A9AUTO_PORT", "18766")

    calls: list[dict] = []

    def fake_run_server(*, host: str, port: int, open_browser: bool, runtime) -> None:
        calls.append({"host": host, "port": port, "open_browser": open_browser})

    monkeypatch.setattr(web_server, "run_server", fake_run_server)

    # Zero-arg honors A9AUTO_PORT and A9AUTO_NO_BROWSER
    assert cli.main([]) == 0
    assert calls[-1] == {"host": "127.0.0.1", "port": 18766, "open_browser": False}

    # Explicit CLI --port overrides A9AUTO_PORT while A9AUTO_NO_BROWSER still applies when --no-browser not passed
    assert cli.main(["serve", "--port", "19001"]) == 0
    assert calls[-1] == {"host": "127.0.0.1", "port": 19001, "open_browser": False}

    # Existing subcommand parsing remains intact
    parser = cli.build_parser()
    ns_val = parser.parse_args(["validate-tracks"])
    assert ns_val.command == "validate-tracks"
    assert ns_val.func is cli.cmd_validate_tracks
