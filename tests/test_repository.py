"""Offline tests for TrackRepository: 423 tracks, validation, lookup, and custom hot-reload."""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import pytest

from a9auto.domain.models import ActionEvent
from a9auto.domain.repository import TrackRepository


DATA_TRACKS = Path(__file__).resolve().parent.parent / "data" / "tracks"


def test_bundled_repository_loads_and_validates_all_423_tracks() -> None:
    repo = TrackRepository(DATA_TRACKS, auto_reload=False)
    report = repo.validate_all()

    assert report["valid"] is True, f"Validation errors: {report['errors'][:10]}"
    assert report["track_count"] == 423
    assert report["metadata_count"] == 260
    assert report["errors"] == []
    assert len(repo) == 423
    assert len(repo.metadata) == 260

    routes = repo.list_routes()
    assert len(routes) == 423

    rust_only = [r for r in routes if r.source == "rust_merged"]
    python_routes = [r for r in routes if r.source != "rust_merged"]
    assert len(rust_only) == 11
    assert len(python_routes) == 412

    for route in routes:
        expected_ni = route.source in ("win", "ns")
        assert route.need_improve is expected_ni, f"{route.key}: source={route.source}, need_improve={route.need_improve}"
        # Every route must expand cleanly and produce valid effective_actions
        eff = route.effective_actions()
        assert all(isinstance(ev, ActionEvent) for ev in eff)
        # Progress + delay order must be monotonic
        keys = [(ev.progress, ev.delay) for ev in eff]
        assert keys == sorted(keys), f"Out-of-order actions in {route.key}"


def test_gravel_grooves_invalid_token_cleaned() -> None:
    repo = TrackRepository(DATA_TRACKS, auto_reload=False)
    route = repo.get_route("GRAVEL GROOVES")
    assert route is not None
    raw_b = route.raw_actions.get("B", [])
    assert all("-1-0.109" not in str(tok) for tok in raw_b)
    assert all(ev.progress >= 0 and ev.duration >= 0 for ev in route.actions)


def test_lookup_by_key_english_chinese_and_track_lite() -> None:
    repo = TrackRepository(DATA_TRACKS, auto_reload=False)

    # Direct key & case-insensitive lookup
    r1 = repo.get_route("SHOWROOM BMW 4")
    r2 = repo.get_route("showroom bmw 4")
    assert r1 is not None and r2 is not None
    assert r1.key == r2.key == "SHOWROOM BMW 4"
    assert len(r1.actions) > 0

    # Metadata lookup & cross-resolution between English, Chinese, and track_lite
    sample_meta = next(
        m for m in repo.metadata if m.tracken and m.trackcn and m.track_lite and repo.get_route(m.tracken) is not None
    )
    assert repo.get_metadata(sample_meta.tracken) == sample_meta
    assert repo.get_metadata(sample_meta.trackcn) == sample_meta
    assert repo.get_metadata(sample_meta.track_lite) == sample_meta

    by_en = repo.get_route(sample_meta.tracken)
    by_cn = repo.get_route(sample_meta.trackcn)
    by_lite = repo.get_route(sample_meta.track_lite)
    assert by_en is not None and by_cn is not None and by_lite is not None
    assert by_en.key == by_cn.key == by_lite.key

    # Location-gated text detection
    detected = repo.detect_track_from_text(f"加载中 {sample_meta.location} {sample_meta.match_token}")
    assert detected is not None
    assert detected.tracken == sample_meta.tracken


def test_custom_override_hot_reload_json_and_ini(tmp_path: Path) -> None:
    tracks_dir = tmp_path / "tracks"
    custom_dir = tracks_dir / "custom"
    custom_dir.mkdir(parents=True)
    shutil.copy2(DATA_TRACKS / "metadata.json", tracks_dir / "metadata.json")
    shutil.copy2(DATA_TRACKS / "routes.json", tracks_dir / "routes.json")

    repo = TrackRepository(tracks_dir, auto_reload=True)
    orig = repo.get_route("GRAVEL GROOVES")
    assert orig is not None
    assert orig.source != "custom:override.json"

    # 1. Drop a custom JSON override and verify automatic hot-reload on next query
    override_file = custom_dir / "override.json"
    override_file.write_text(
        json.dumps(
            {
                "key": "GRAVEL GROOVES",
                "need_improve": False,
                "actions": {"L": [10], "B": ["20-1.5"]},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    reloaded = repo.get_route("GRAVEL GROOVES")
    assert reloaded is not None
    assert reloaded.source == "custom:override.json"
    assert reloaded.actions == (
        ActionEvent(10, "L", 0.0, 0.0),
        ActionEvent(20, "B", 1.5, 0.0),
    )

    # 2. Modify override file content & mtime -> hot-reloads new actions
    time.sleep(0.02)
    override_file.write_text(
        json.dumps(
            {
                "key": "GRAVEL GROOVES",
                "need_improve": False,
                "actions": {"R": [15.25], "YY-1": [50]},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    st = override_file.stat()
    os.utime(override_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    reloaded2 = repo.get_route("GRAVEL GROOVES")
    assert reloaded2 is not None
    assert reloaded2.actions == (
        ActionEvent(15, "R", 0.0, 0.25),
        ActionEvent(50, "YY-1", 0.0, 0.0),
    )

    # 3. Drop an INI override for a new track key -> hot-reloads cleanly
    ini_file = custom_dir / "extra.ini"
    ini_file.write_text(
        "[CUSTOM TEST TRACK]\nL = [5, 12.5]\nB = ['30-2.0']\n",
        encoding="utf-8",
    )
    ini_route = repo.get_route("CUSTOM TEST TRACK")
    assert ini_route is not None
    assert ini_route.source == "custom:extra.ini"
    assert ini_route.actions == (
        ActionEvent(5, "L", 0.0, 0.0),
        ActionEvent(12, "L", 0.0, 0.5),
        ActionEvent(30, "B", 2.0, 0.0),
    )


def test_save_custom_route_and_validation_rejects_bad_input(tmp_path: Path) -> None:
    tracks_dir = tmp_path / "tracks"
    tracks_dir.mkdir(parents=True)
    shutil.copy2(DATA_TRACKS / "metadata.json", tracks_dir / "metadata.json")
    shutil.copy2(DATA_TRACKS / "routes.json", tracks_dir / "routes.json")

    repo = TrackRepository(tracks_dir, auto_reload=True)

    # Save valid custom route
    saved_path = repo.save_custom_route(
        "MY CUSTOM/TRACK?",
        {"L": [10], "B": ["40-1.2"], "YY-2": [80]},
        need_improve=True,
    )
    assert saved_path.exists()
    assert saved_path.parent == tracks_dir / "custom"

    route = repo.get_route("MY CUSTOM/TRACK?")
    assert route is not None
    assert route.need_improve is True
    assert route.actions == (
        ActionEvent(10, "L", 0.0, 0.0),
        ActionEvent(40, "B", 1.2, 0.0),
        ActionEvent(80, "YY-2", 0.0, 0.0),
    )

    # Reject unknown action key
    with pytest.raises(ValueError, match="unknown action key"):
        repo.save_custom_route("BAD KEY", {"INVALID_ACT": [10]})

    # Reject invalid token syntax
    with pytest.raises(ValueError, match="invalid token"):
        repo.save_custom_route("BAD TOK", {"B": ["-1-0.109"]})

    # Reject empty key
    with pytest.raises(ValueError, match="non-empty"):
        repo.save_custom_route("   ", {"L": [10]})
