"""Comprehensive 1-to-1 Windows PC parity verification suite for a9auto-open.

Verifies:
1. All 71 pages in `data/rules/pages.yaml` resolve cleanly in `PageFSM`,
   all 16 `verify` overrides succeed (zero fail-closed hot pages), and all 71 pages
   dispatch to concrete handlers in `dispatch_page_action` (zero silently dropped pages).
2. Full end-to-end PC automation loop through `AutomationRuntime`:
   `game_home -> multi_player -> season_series -> select_car -> car_info ->
    loading_race (track capture) -> racing (route execution) -> race_results ->
    continue_page -> next race`.
3. `select_car` multi-row garage navigation (`move_to_position_v2`), feature matching
   (`is_available_car`), out-of-gas rotation, longest-refill free-gas selection,
   MP3 `(1,3)/(2,3)` slot enforcement, and MP3 exhausted fallback to MP2.
4. Daily/Special event carousel entry (`enter_carhunt`, `enter_special_hunt`,
   `enter_showroom`, `enter_spotlight_event`, `enter_custom_event`, `enter_career`
   chapters 1/2/6, packs & daily claim, gauntlet).
5. Error & resource recovery: `connect_error` retry & persistent restart,
   `concurrent_error` kicked pause, `tickets` free/ad/SpendGuard-blocked blue-coin,
   `confirm_buy` SpendGuard hard-reject, black-screen timeout -> `pc_restart`
   (and `pc_restart` strict no-op in `dry_run=True`).
6. Safety invariants: `ForegroundWindowGuard` focus-loss block & `release_all()`,
   `DryRun` zero hardware presses, and zero auth/DRM/Switch/Tesseract/`keep_active` code.
"""

from __future__ import annotations

import ast
import re
import shutil
import threading
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from a9auto.capture.wgc import FrameSnapshot
from a9auto.config import load_config
from a9auto.domain.models import PageMatch
from a9auto.domain.repository import TrackRepository
from a9auto.domain.rules import (
    MODE_CAR_HUNT,
    MODE_CAREER,
    MODE_CUSTOM_EVENT,
    MODE_GAUNTLET,
    MODE_MP1,
    MODE_MP2,
    MODE_MP3,
    MODE_SHOWROOM,
    MODE_SPECIAL_HUNT,
    MODE_SPOTLIGHT,
)
from a9auto.engine.actions import (
    ActionContext,
    PAGE_ACTION_HANDLERS,
    dispatch_page_action,
    enter_career,
    enter_carhunt,
    enter_custom_event,
    enter_daily_claim,
    enter_free_pack,
    enter_gauntlet,
    enter_gp_pack,
    enter_showroom,
    enter_special_hunt,
    enter_sponsor_pack,
    enter_spotlight_event,
    enter_vip_pack,
    handle_concurrent_error,
    handle_confirm_buy,
    handle_connect_error,
    handle_empty_page,
    is_available_car,
    move_to_position_v2,
    pc_restart,
    process_ticket_page,
    select_car,
    select_gauntlet_opponent,
)
from a9auto.engine.page_fsm import PageFSM, PageRegistry
from a9auto.engine.race_runner import RaceRunner
from a9auto.engine.runtime import AutomationRuntime, STATE_PAUSED_UNFOCUSED, STATE_RUNNING
from a9auto.engine.stats import LocalStatsStore
from a9auto.engine.tasks import TaskScheduler
from a9auto.input.base import DryRunBackend
from a9auto.input.guard import ForegroundWindowGuard
from a9auto.input.spend_guard import SpendGuard
from a9auto.vision.ocr import OcrEngine

from conftest import FakeClock, FakeGameWindow, RecordingBackend


PROJECT_ROOT = Path(__file__).resolve().parent.parent
RULES_DIR = PROJECT_ROOT / "data" / "rules"
TRACKS_DIR = PROJECT_ROOT / "data" / "tracks"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bright_snap(frame_id: int = 1, val: int = 120) -> FrameSnapshot:
    return FrameSnapshot.from_bgr(
        np.full((1080, 1920, 3), val, dtype=np.uint8),
        timestamp=float(frame_id),
        frame_id=frame_id,
    )


def _black_snap(frame_id: int = 99) -> FrameSnapshot:
    return FrameSnapshot.from_bgr(
        np.zeros((1080, 1920, 3), dtype=np.uint8),
        timestamp=float(frame_id),
        frame_id=frame_id,
    )


def _pressed_button_sequence(backend: RecordingBackend) -> list[str]:
    seq: list[str] = []
    for kind, payload in backend.calls:
        if kind == "press_group":
            buttons = payload[0]
            seq.extend(buttons)
        elif kind == "press":
            seq.append(str(payload))
    return seq


def _make_parity_config_dict() -> dict[str, Any]:
    return {
        "task": {"mode": "mp2"},
        "carhunt": {"page_feature": "H2_CARHUNT", "car_features": ["H2 SPEED"], "free_ticket_refill": True},
        "special_hunt": {"page_feature": "SPECIAL_HUNT_FEAT", "stage": 4, "car_features": ["ULTIMA"]},
        "spotlight": {"page_feature": "SPOTLIGHT_FEAT", "stage": 3, "garage_positions": [[1, 1], [1, 2]]},
        "showroom": {"page_feature": "SHOWROOM", "stage": 2, "garage_positions": [[1, 1]]},
        "custom": {"page_feature": "CUSTOM_FEAT", "event_type": "daily", "car_features": ["VIPER"]},
        "mp2": {"car_features": ["H2 SPEED", "VIPER"], "free_refuel": True},
        "mp3": {
            "garage_positions": [[1, 1], [1, 2], [1, 3], [2, 1], [2, 3]],
            "free_refuel": True,
        },
        "career": {"chapter_position": 6, "car_features": ["H2 SPEED"]},
        "window": {"black_screen_timeout_s": 30, "restart_wait_s": 5},
        "extra": {
            "enabled": False,
            "mp3_fallback_mode": "mp2",
            "kicked_pause_min": 2,
            "showroom_stage_lock": 0,
        },
    }


# Canonical OCR text for every one of the 71 pages in data/rules/pages.yaml
_ALL_71_PAGE_SAMPLES: dict[str, tuple[str | None, str | None]] = {
    "empty": ("", None),
    "world_series": ("全球联赛 排行榜", None),
    "season_series": ("赛季系列赛 排行榜", None),
    "carhunt": ("H2_CARHUNT 单人奖励", None),
    "car_info": ("最大速度 加速 操控性", None),
    "spotlight_event": ("SPOTLIGHT_FEAT 剩余时间", MODE_SPOTLIGHT),
    "spotlight_event_start": ("SPOTLIGHT_FEAT 最佳得分", MODE_SPOTLIGHT),
    "special_hunt_start": ("SPECIAL_HUNT_FEAT 剩余时间 完成", MODE_SPECIAL_HUNT),
    "special_hunt": ("SPECIAL_HUNT_FEAT 剩余时间 完成 更多", MODE_SPECIAL_HUNT),
    "showroom": ("剩余时间 完成 需要", MODE_SHOWROOM),
    "showroom_start": ("完成 阶段", MODE_SHOWROOM),
    "career_start_6": ("赛季旗帜 12/18", MODE_CAREER),
    "continue_page": ("继续", None),
    "multi_player": ("主页 每日赛事 多人游戏 分屏", None),
    "coop_series": ("合作比赛", MODE_MP3),
    "race_reward": ("比赛奖励 1000", None),
    "milestone_reward": ("恭喜 里程碑奖励", None),
    "select_car": ("车辆选择 挑战 比赛", None),
    "loading_game": ("GAMELOFT PLAYER", None),
    "loading_race": ("LOADING RACE", None),
    "legendary_hunt_loading": ("LIMITED-TIME EVENT LEGENDARY HUNT", None),
    "connect_controller": ("请在手柄上按下 A", None),
    "connected_controller": ("Controllers connected", None),
    "tickets": ("补充票券 剩余 5", None),
    "custom_event": ("CUSTOM_FEAT", MODE_CUSTOM_EVENT),
    "searching": ("正在搜索其他玩家", None),
    "racing": ("路程 45% 排名 2/8", None),
    "demoted": ("你已降级", None),
    "promoted": ("恭喜 你达成了黄金联赛", None),
    "disconnected": ("DISCONNECTED", None),
    "no_connection": ("NO CONNECTION", None),
    "concurrent_error": ("检测到并行存取行为", None),
    "error_code": ("错误代码 2-0-0", None),
    "race_results": ("RACE RESULTS", None),
    "race_score": ("获胜者 你的排名", None),
    "club_reward": ("YOUR CLUB ACHIEVED", None),
    "drive_syndicate": ("下一奖励 任务", None),
    "connect_error": ("连接错误", None),
    "offline_mode": ("离线模式", None),
    "system_error": ("软件已关闭", None),
    "server_error": ("服务器错误", None),
    "switch_home": ("12:30 Asphalt Legends Unite", None),
    "card_pack": ("卡牌包等级信息", None),
    "club": ("YOUR CLUB", None),
    "daily_events": ("开始 限时 赛事", None),
    "special_events": (None, None),  # Resolved via in_home + get_home_section fast-path
    "no_opponents": ("未找到对手", None),
    "career": ("主页 每日赛事 快速比赛", None),
    "grand_prix": ("大奖赛排名", None),
    "gauntlet_home": ("赛区 挑战", None),
    "gauntlet_select_opponent": ("选择一名对手", None),
    "gauntlet_race_result": ("比赛 下一场比赛", None),
    "legend_pass": ("主页 每日赛事 福利", None),
    "vip_reward": ("VIP 级别", None),
    "no_mp": ("NEW MULTIPLAYER SERIES COMING SOON", None),
    "select_user": ("请选择用户", None),
    "split_screen": ("分屏模式 下场比赛", None),
    "confirm_buy": ("确定要获得这些物品吗", None),
    "sleep_mode": ("Sleep Mode", None),
    "career_start_2": ("赛季旗帜 10/22", MODE_CAREER),
    "daily_goals": ("每日目标已完成", None),
    "credits_shop": ("CREDITS CREDITS CREDITS CREDITS", None),
    "game_home": ("GARAGE PROFILE", None),
    "claim_reward": ("领取系列赛奖励", None),
    "season_reward": ("赛季奖励", None),
    "completed_condition": ("完成 所有目标", None),
    "scene_loading": ("狂野飙车 竞速传奇", None),
    "next_button_page": ("NEXT", None),
    "friends": ("好友 俱乐部 平台", None),
    "assemble": ("准备好打造零件", None),
    "start_race": ("比赛 剩余时间", None),
}


# ---------------------------------------------------------------------------
# 1. All 71 pages in pages.yaml: PageFSM resolution, verify overrides & dispatch
# ---------------------------------------------------------------------------


def test_all_71_pages_resolve_verify_and_dispatch() -> None:
    registry = PageRegistry.from_yaml(RULES_DIR / "pages.yaml")
    specs = registry.all_specs()
    assert len(specs) == 71, f"Expected 71 pages in pages.yaml, got {len(specs)}"
    spec_names = [s.name for s in specs]
    assert set(spec_names) == set(_ALL_71_PAGE_SAMPLES.keys())

    cfg = _make_parity_config_dict()

    # 1a. Verify every single page resolves cleanly in PageFSM.identify()
    class _SpecialEventsOcr:
        def in_home(self, _snap: Any = None) -> bool:
            return True

        def get_home_section(self, _snap: Any = None) -> str:
            return "special_events"

    snap = _bright_snap(1)
    mismatches: list[tuple[str, str, int]] = []
    for name in spec_names:
        sample_text, task = _ALL_71_PAGE_SAMPLES[name]
        if name == "special_events":
            fsm = PageFSM(registry, ocr=_SpecialEventsOcr(), config=cfg)
            match = fsm.identify(snapshot=snap)
        else:
            fsm = PageFSM(registry, config=cfg, current_task=task)
            match = fsm.identify(text=sample_text, current_task=task)
        if match.name != name:
            mismatches.append((name, match.name, match.weight))
    assert mismatches == [], f"Pages failed to resolve in PageFSM: {mismatches}"

    # 1b. Verify all 14 hot pages + 2 additional verified pages (16 total) pass verify_page()
    class _AllTrueVerifyOcr:
        def evaluate_rule(self, _rule: str, _s: Any = None) -> bool:
            return True

        def is_carhunt_page(self, _s: Any = None, config: Any = None) -> bool:
            return True

        def read_region(self, _s: Any, **_kw: Any) -> str:
            return "/18 需要 最佳 完成 继续 恭喜 NEXT"

    verify_fsm = PageFSM(registry, ocr=_AllTrueVerifyOcr(), config=cfg)
    verify_specs = [s for s in specs if s.hot_page or "verify" in s.native_overrides]
    assert len(verify_specs) >= 16
    task_for_page = {
        "career_start_6": MODE_CAREER,
        "spotlight_event": MODE_SPOTLIGHT,
        "spotlight_event_start": MODE_SPOTLIGHT,
        "special_hunt": MODE_SPECIAL_HUNT,
        "special_hunt_start": MODE_SPECIAL_HUNT,
        "showroom": MODE_SHOWROOM,
        "showroom_start": MODE_SHOWROOM,
        "coop_series": MODE_MP3,
    }
    for spec in verify_specs:
        ok = verify_fsm.verify_page(
            spec,
            snapshot=snap,
            config=cfg,
            current_task=task_for_page.get(spec.name, MODE_MP2),
        )
        assert ok is True, f"Hot/verified page {spec.name!r} failed closed in verify_page()"

    # 1c. Verify EVERY ONE of the 71 pages has a concrete handler and dispatches cleanly
    missing_handlers = [n for n in spec_names if n not in PAGE_ACTION_HANDLERS]
    assert missing_handlers == [], f"Pages missing from PAGE_ACTION_HANDLERS: {missing_handlers}"

    class _DispatchStubOcr:
        def in_home(self, _s: Any = None) -> bool:
            return True

        def get_home_section(self, _s: Any = None) -> str:
            return "multi_player"

        def evaluate_rule(self, rule: str, _s: Any = None) -> bool:
            return rule in ("is_mp2", "is_car_info")

        def get_car_name(self, _s: Any = None) -> str:
            return "PININFARINA H2 SPEED"

        def get_gas_state(self, _s: Any = None) -> int:
            return 1

        def has_play(self, _s: Any = None) -> bool:
            return True

        def is_fill_gas(self, _s: Any = None) -> bool:
            return False

        def is_play_disabled(self, _s: Any = None) -> bool:
            return False

        def ticket_is_full(self, _s: Any = None) -> bool:
            return True

        def is_black_screen(self, _s: Any = None) -> bool:
            return False

        def get_defence_score(self, _s: Any = None) -> int:
            return 3000

        def get_track(self, _s: Any = None, **_kw: Any) -> dict[str, str]:
            return {"tracken": "GRAVEL GROOVES", "trackcn": "碎石沟"}

    for spec in specs:
        backend = RecordingBackend()
        clock = FakeClock(100.0)
        restarts: list[str] = []
        races: list[str] = []
        ctx = ActionContext(
            backend=backend,
            ocr=_DispatchStubOcr(),
            page_fsm=PageFSM(registry, ocr=_DispatchStubOcr(), config=cfg),
            frame_provider=lambda: snap,
            task_scheduler=TaskScheduler(cfg, now=100.0),
            spend_guard=SpendGuard(allow_premium_spend=False),
            config=cfg,
            sleep_fn=clock.sleep,
            clock=clock,
            dry_run=False,
            on_restart_game=lambda **kw: restarts.append(str(kw.get("reason"))) or True,
            on_run_race=lambda m, pre_recognized_track=None: races.append(m) or {"ok": True},
        )
        # Ensure concurrent_error doesn't spend fake sleep unnecessarily in 71-page sweep
        ctx.config["extra"] = dict(ctx.config["extra"], kicked_pause_min=0)
        match = PageMatch(name=spec.name, spec=spec, weight=10, verified=True, text="")
        outcome = dispatch_page_action(match, MODE_MP2, ctx=ctx)
        assert outcome.get("handled") is True, f"Page {spec.name!r} was silently dropped: {outcome}"
        assert outcome.get("action") != "noop", f"Page {spec.name!r} resolved to noop"
        if spec.name == "confirm_buy":
            assert outcome["result"]["action"] == "rejected"
            assert ("B", "B", "B") in [c[1][0] for c in backend.calls if c[0] == "press_group"]


# ---------------------------------------------------------------------------
# 2. End-to-End PC automation loop through AutomationRuntime
# ---------------------------------------------------------------------------


def test_runtime_e2e_mp2_full_loop_with_track_handoff(tmp_path: Path) -> None:
    """E2E simulated loop:
    game_home -> multi_player -> season_series -> select_car -> car_info ->
    loading_race (captures track!) -> racing (executes route actions!) ->
    race_results -> continue_page -> next race (season_series).
    """
    root = tmp_path / "proj"
    shutil.copytree(PROJECT_ROOT / "data", root / "data")
    (root / "logs").mkdir(parents=True, exist_ok=True)

    cfg = load_config(root / "data" / "config.default.yaml")
    cfg.runtime.dry_run = False
    cfg.task.mode = "mp2"
    cfg.task.car_hunt_interval_min = 0
    cfg.task.showroom_interval_min = 0
    cfg.task.special_hunt_interval_min = 0
    cfg.task.spotlight_interval_min = 0
    cfg.task.free_pack_interval_min = 0
    cfg.task.gp_pack_interval_min = 0
    cfg.task.sponsor_pack_interval_min = 0
    cfg.task.vip_pack_interval_min = 0
    cfg.task.daily_claim_interval_min = 0
    cfg.task.restart_interval_min = 0
    cfg.mp2.car_features = ["H2 SPEED"]
    cfg.race.progress_stall_exit_s = 60
    cfg.race.max_race_duration_s = 300

    clock = FakeClock(1000.0)
    backend = RecordingBackend()
    window = FakeGameWindow(focused=True)

    # Scripted screen state controlled per step
    screen: dict[str, Any] = {
        "page": "game_home",
        "full_text": "GARAGE PROFILE",
        "home_section": "game_home",
        "in_home": True,
        "mp2_verified": False,
        "car_name": "PININFARINA H2 SPEED",
        "gas": 1,
        "progress_seq": list(range(10, 101, 5)),
        "progress_idx": 0,
        "race_finished": False,
        "track_ocr_calls": [],
    }

    class _ScriptedFrameProvider:
        def __init__(self) -> None:
            self._fid = 0

        def get_snapshot(self, timeout: float = 0.1) -> FrameSnapshot:
            self._fid += 1
            return _bright_snap(self._fid)

    class _ScriptedOcr:
        def in_home(self, _s: Any = None) -> bool:
            return bool(screen["in_home"])

        def get_home_section(self, _s: Any = None) -> str | None:
            return screen["home_section"] if screen["in_home"] else None

        def is_quit_game(self, _s: Any = None) -> bool:
            return False

        def get_full_text(self, _s: Any = None) -> str:
            return str(screen["full_text"])

        def evaluate_rule(self, rule: str, _s: Any = None) -> bool:
            if rule == "is_mp2":
                return bool(screen["mp2_verified"])
            if rule == "is_car_info":
                return screen["page"] == "car_info"
            if rule == "is_select_car":
                return screen["page"] == "select_car"
            return False

        def read_region(self, _s: Any, **_kw: Any) -> str:
            if screen["page"] == "continue_page":
                return "继续"
            return ""

        def get_car_name(self, _s: Any = None) -> str:
            return str(screen["car_name"])

        def get_gas_state(self, _s: Any = None) -> int:
            return int(screen["gas"])

        def is_fill_gas(self, _s: Any = None) -> bool:
            return False

        def is_play_disabled(self, _s: Any = None) -> bool:
            return False

        def has_play(self, _s: Any = None) -> bool:
            return True

        def is_ticket_page(self, _s: Any = None) -> bool:
            return False

        def get_track(self, _s: Any = None, *, mode: str = "", tracks: Any = None) -> dict[str, str] | None:
            screen["track_ocr_calls"].append((screen["page"], mode))
            if screen["page"] == "loading_race":
                return {"tracken": "GRAVEL GROOVES", "trackcn": "碎石沟"}
            return None

        def get_touchdriver(self, _s: Any = None) -> int:
            return 1

        def get_progress(self, _s: Any = None, mode: str = "") -> tuple[int, float]:
            idx = screen["progress_idx"]
            seq = screen["progress_seq"]
            clock.advance(4.0)
            if idx < len(seq):
                val = seq[idx]
                screen["progress_idx"] += 1
                if val >= 99:
                    screen["race_finished"] = True
                    screen["full_text"] = "RACE RESULTS"
                return val, 0.01
            screen["race_finished"] = True
            screen["full_text"] = "RACE RESULTS"
            return 99, 0.01

        def get_pos(self, _s: Any = None) -> int:
            return 2

        def is_race_result(self, _s: Any = None) -> bool:
            return bool(screen["race_finished"])

        def get_racescore_rating(self, _s: Any = None) -> int:
            return 1650

        def has_next(self, _s: Any = None) -> bool:
            return False

        def is_black_screen(self, _s: Any = None) -> bool:
            return False

    rt = AutomationRuntime(
        config=cfg,
        project_root=root,
        window=window,
        frame_provider=_ScriptedFrameProvider(),
        ocr=_ScriptedOcr(),
        backend=backend,
        dry_run=False,
        enable_kill_switch=False,
        enable_focus_guard=False,
        clock=clock,
    )
    try:
        rt._interruptible_sleep = clock.sleep  # type: ignore[method-assign]
        ctx = rt._build_action_context()

        # Step 1: game_home -> dispatches enter_mp2
        screen.update(page="game_home", full_text="GARAGE PROFILE", in_home=True, home_section="multi_player", mp2_verified=True)
        o1 = rt._step_once(ctx)
        assert o1 is not None and o1["action"] == "enter_mp2"
        assert rt.get_status()["task"] == MODE_MP2

        # Step 2: multi_player -> dispatches enter_mp2
        screen.update(page="multi_player", full_text="主页 每日赛事 多人游戏 分屏", in_home=True, home_section="multi_player", mp2_verified=True)
        o2 = rt._step_once(ctx)
        assert o2 is not None and o2["page"] == "multi_player" and o2["action"] == "enter_mp2"

        # Step 3: season_series -> presses A to enter select_car
        screen.update(page="season_series", full_text="赛季系列赛 排行榜", in_home=False, mp2_verified=True)
        o3 = rt._step_once(ctx)
        assert o3 is not None and o3["page"] == "season_series" and o3["action"] == "enter_season_series"

        # Step 4: select_car -> selects H2 SPEED
        screen.update(page="select_car", full_text="车辆选择 挑战 比赛", in_home=False, mp2_verified=False)
        o4 = rt._step_once(ctx)
        assert o4 is not None and o4["page"] == "select_car"
        assert o4["result"]["status"] == "selected"
        assert o4["result"]["car_name"] == "PININFARINA H2 SPEED"

        # Step 5: car_info -> enter_race
        screen.update(page="car_info", full_text="最大速度 加速 操控性", in_home=False)
        o5 = rt._step_once(ctx)
        assert o5 is not None and o5["page"] == "car_info" and o5["action"] == "enter_race"

        # Step 6: loading_race -> captures track into runtime pre-race cache!
        screen.update(page="loading_race", full_text="LOADING RACE", in_home=False)
        o6 = rt._step_once(ctx)
        assert o6 is not None and o6["page"] == "loading_race"
        assert o6["track"] is not None and o6["track"]["tracken"] == "GRAVEL GROOVES"
        assert rt._pre_race_track is not None and rt._pre_race_track["tracken"] == "GRAVEL GROOVES"
        assert rt.get_status()["track"] == "碎石沟"

        # Step 7: racing -> consumes pre-recognized track, runs route actions, settles!
        backend_calls_before_race = len(backend.calls)
        screen.update(page="racing", full_text="路程 10% 排名 2/8", in_home=False)
        o7 = rt._step_once(ctx)
        assert o7 is not None and o7["page"] == "racing" and o7["action"] == "run_race"
        race_res = o7["result"]
        assert race_res.track_key == "GRAVEL GROOVES"
        assert race_res.track_name_cn == "碎石沟"
        assert race_res.counted is True
        assert race_res.rank == 2
        assert getattr(race_res, "final_pos", None) == 2
        assert race_res.extra.get("rating") == 1650
        assert race_res.dispatched_actions > 0
        # Pre-recognized track must have been used (no get_track call during racing!)
        assert all(pg == "loading_race" for pg, _ in screen["track_ocr_calls"])
        assert len(backend.calls) > backend_calls_before_race

        # Step 8: race_results -> advances settlement
        screen.update(page="race_results", full_text="RACE RESULTS", in_home=False)
        o8 = rt._step_once(ctx)
        assert o8 is not None and o8["page"] == "race_results" and o8["action"] == "settlement:race_results"

        # Step 9: continue_page -> advances to next race
        screen.update(page="continue_page", full_text="继续", in_home=False)
        o9 = rt._step_once(ctx)
        assert o9 is not None and o9["page"] == "continue_page" and o9["action"] == "settlement:continue_page"

        # Step 10: back to season_series for next race
        screen.update(page="season_series", full_text="赛季系列赛 排行榜", in_home=False, mp2_verified=True)
        o10 = rt._step_once(ctx)
        assert o10 is not None and o10["page"] == "season_series"

        # Verify status fields and Chinese logs
        status = rt.get_status()
        assert status["page"] == "season_series"
        assert status["task"] == MODE_MP2
        assert status["last_action"] == "enter_season_series"
        logs = rt.recent_logs(limit=50)
        assert any("预识别赛道" in entry["message"] for entry in logs)
        assert any("开始比赛" in entry["message"] for entry in logs)
        assert rt.stats_store.summary()["counted_races"] == 1
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# 3. select_car: multi-row nav, feature matching, refill & MP3 enforcement
# ---------------------------------------------------------------------------


def test_select_car_multi_row_navigation_and_feature_matching() -> None:
    # Multi-row traversal (row 4, col 5) with reset=True and relative delta with reset=False
    backend = RecordingBackend()
    clock = FakeClock(0.0)
    ctx = ActionContext(backend=backend, sleep_fn=clock.sleep, clock=clock)

    positions = [(1, 1), (4, 5), (2, 2)]
    assert move_to_position_v2(positions, 1, reset=True, mode=MODE_MP3, ctx=ctx, settle_s=0.1) is True
    pressed = _pressed_button_sequence(backend)
    assert pressed.count("DPAD_RIGHT") == 4
    assert pressed.count("DPAD_DOWN") == 3

    backend.calls.clear()
    assert (
        move_to_position_v2(
            positions,
            2,
            reset=False,
            previous_position=(4, 5),
            mode=MODE_MP3,
            ctx=ctx,
            settle_s=0.1,
        )
        is True
    )
    rel_pressed = _pressed_button_sequence(backend)
    assert rel_pressed.count("DPAD_LEFT") == 3
    assert rel_pressed.count("DPAD_UP") == 2

    # Feature matching helper
    assert is_available_car("Pininfarina H2 Speed", ["Viper", "H2 SPEED"]) == "H2 SPEED"
    assert is_available_car("Lamborghini Centenario", ["H2 SPEED", "VIPER"]) is None


def test_select_car_out_of_gas_rotation_longest_refill_and_mp3_slots_and_fallback() -> None:
    # A. MP3 slot enforcement: (1,1) has 5000s (NOT allowed), (1,3) has 1200s, (2,3) has 3600s -> MUST pick (2,3)!
    mp3_slots = [(1, 1), (1, 3), (2, 1), (2, 3)]
    slot_data = [
        {"name": "CAR_11", "gas": 0, "refill": 5000},
        {"name": "CAR_13", "gas": 0, "refill": 1200},
        {"name": "CAR_21", "gas": 0, "refill": 9000},
        {"name": "CAR_23", "gas": 0, "refill": 3600},
    ]
    inspect_idx = {"i": 0}

    class _Mp3RefillOcr:
        def get_car_name(self, _s: Any = None) -> str:
            return slot_data[min(inspect_idx["i"], len(slot_data) - 1)]["name"]

        def get_gas_state(self, _s: Any = None) -> int:
            return 0

        def is_fill_gas(self, _s: Any = None) -> bool:
            return False

        def is_car_info(self, _s: Any = None) -> bool:
            return True

        def is_ticket_page(self, _s: Any = None) -> bool:
            return False

        def get_refill_time(self, _s: Any = None) -> int:
            val = slot_data[min(inspect_idx["i"], len(slot_data) - 1)]["refill"]
            inspect_idx["i"] += 1
            return val

        def is_gas_watch_ad(self, _s: Any = None) -> bool:
            return False

        def is_gas_no_ad(self, _s: Any = None) -> bool:
            return False

        def get_left_gas(self, _s: Any = None) -> int:
            return 2

    backend = RecordingBackend()
    clock = FakeClock(0.0)
    cfg = {
        "mp3": {"garage_positions": [list(p) for p in mp3_slots], "free_refuel": True},
        "extra": {"enabled": False, "mp3_fallback_mode": "mp2"},
    }
    ctx = ActionContext(
        backend=backend,
        ocr=_Mp3RefillOcr(),
        frame_provider=lambda: _bright_snap(1),
        task_scheduler=TaskScheduler(cfg, now=0.0),
        config=cfg,
        sleep_fn=clock.sleep,
        clock=clock,
    )
    res = select_car(MODE_MP3, ctx=ctx)
    assert res["status"] == "refilled"
    assert res["position"] == (2, 3), f"Expected MP3 refill slot (2, 3), got {res['position']}"
    assert res["refill_time"] == 3600

    # B. MP3 exhausted (no refill slots configured / refill_used=True) -> fallback to MP2
    backend2 = RecordingBackend()
    reset_calls: list[str] = []
    sched2 = TaskScheduler(cfg, now=0.0)
    sched2.current_task = MODE_MP3
    inspect_idx["i"] = 0
    ctx2 = ActionContext(
        backend=backend2,
        ocr=_Mp3RefillOcr(),
        frame_provider=lambda: _bright_snap(1),
        task_scheduler=sched2,
        config={"mp3": {"garage_positions": [[1, 1], [2, 1]], "free_refuel": True}, "extra": {"mp3_fallback_mode": "mp2"}},
        sleep_fn=clock.sleep,
        clock=clock,
        on_reset_to_page=lambda pg: reset_calls.append(pg),
    )
    res2 = select_car(MODE_MP3, ctx=ctx2)
    assert res2["status"] == "mp3_fallback"
    assert res2["fallback_mode"] == MODE_MP2
    assert sched2.current_task == MODE_MP2
    assert reset_calls == ["daily_events"]


def test_select_car_feature_mode_rotates_and_steps_back_to_longest_refill() -> None:
    """In feature-scanning mode (MP2), if all matching cars are out of gas and
    free_refuel=True, cursor MUST navigate back to the longest-refill candidate
    before invoking gas refill (not blindly refill whichever car the scan ended on!)."""
    cars = [
        {"name": "PININFARINA H2 SPEED", "gas": 0, "refill": 3600},
        {"name": "DODGE VIPER ACR", "gas": 0, "refill": 600},
    ]
    cursor = {"idx": 0}
    refilled_at: list[int] = []

    class _TrackingBackend(RecordingBackend):
        def press_group(self, buttons, hold_s=0.13, gap_s=0.1):
            super().press_group(buttons, hold_s=hold_s, gap_s=gap_s)
            for b in buttons:
                if b == "ZR":
                    cursor["idx"] = min(len(cars) - 1, cursor["idx"] + 1)
                elif b == "ZL":
                    cursor["idx"] = max(0, cursor["idx"] - 1)

    class _FeatureOcr:
        def get_car_name(self, _s: Any = None) -> str:
            return cars[cursor["idx"]]["name"]

        def get_gas_state(self, _s: Any = None) -> int:
            return cars[cursor["idx"]]["gas"]

        def is_fill_gas(self, _s: Any = None) -> bool:
            return False

        def is_ticket_page(self, _s: Any = None) -> bool:
            return False

        def get_refill_time(self, _s: Any = None) -> int:
            return cars[cursor["idx"]]["refill"]

        def is_gas_watch_ad(self, _s: Any = None) -> bool:
            return False

        def is_gas_no_ad(self, _s: Any = None) -> bool:
            return False

        def get_left_gas(self, _s: Any = None) -> int:
            refilled_at.append(cursor["idx"])
            return 1

    backend = _TrackingBackend()
    clock = FakeClock(0.0)
    cfg = {"mp2": {"car_features": ["H2 SPEED", "VIPER"], "free_refuel": True}}
    ctx = ActionContext(
        backend=backend,
        ocr=_FeatureOcr(),
        frame_provider=lambda: _bright_snap(1),
        config=cfg,
        sleep_fn=clock.sleep,
        clock=clock,
    )
    res = select_car(MODE_MP2, ctx=ctx)
    assert res["status"] == "refilled"
    assert res["car_name"] == "PININFARINA H2 SPEED"
    assert res["refill_time"] == 3600
    assert refilled_at and refilled_at[0] == 0, (
        f"Expected cursor to return to index 0 (H2 SPEED, 3600s) before gas refill, "
        f"but refill ran at cursor index {refilled_at}"
    )


# ---------------------------------------------------------------------------
# 4. Daily / Special Event carousel, Career chapters 1/2/6, Packs & Gauntlet
# ---------------------------------------------------------------------------


def test_event_carousel_career_packs_and_gauntlet_entries() -> None:
    cfg = _make_parity_config_dict()
    clock = FakeClock(0.0)

    # 4a. Daily carousel: enter_carhunt & enter_custom_event (daily)
    daily_idx = {"i": 0}
    daily_tiles = ["OTHER_1", "OTHER_2", "H2_CARHUNT", "CUSTOM_FEAT"]

    class _CarouselBackend(RecordingBackend):
        def press_group(self, buttons, hold_s=0.13, gap_s=0.1):
            super().press_group(buttons, hold_s=hold_s, gap_s=gap_s)
            for b in buttons:
                if b == "DPAD_LEFT":
                    daily_idx["i"] = max(0, daily_idx["i"] - 1)
                elif b == "DPAD_RIGHT":
                    daily_idx["i"] = min(len(daily_tiles) - 1, daily_idx["i"] + 1)

    class _DailyOcr:
        def get_daily_event(self, _s: Any = None) -> str:
            return daily_tiles[daily_idx["i"]]

        def get_full_text(self, _s: Any = None) -> str:
            return ""

        def is_car_hunt(self, _s: Any = None, feature: str | None = None, config: Any = None) -> bool:
            return daily_tiles[daily_idx["i"]] == "H2_CARHUNT"

        def is_custom_event(self, _s: Any = None, feature: str | None = None, config: Any = None) -> bool:
            return daily_tiles[daily_idx["i"]] == "CUSTOM_FEAT"

        def has_event_claim(self, _s: Any = None) -> bool:
            return daily_idx["i"] == 1

    b_daily = _CarouselBackend()
    ctx_daily = ActionContext(
        backend=b_daily,
        ocr=_DailyOcr(),
        frame_provider=lambda: _bright_snap(1),
        config=cfg,
        sleep_fn=clock.sleep,
        clock=clock,
        on_reset_to_page=lambda _pg: True,
    )
    assert enter_carhunt(ctx_daily) is True
    assert ctx_daily.state["event_positions"][0] == 2
    assert enter_custom_event(ctx_daily) is True
    assert ctx_daily.state["event_positions"][2] == 3
    assert enter_daily_claim(ctx_daily) is True

    # 4b. Special carousel: enter_special_hunt, enter_showroom, enter_spotlight_event
    spec_idx = {"i": 0}
    spec_tiles = ["SPECIAL_HUNT_FEAT", "SHOWROOM 条件 MONZA", "SPOTLIGHT_FEAT", "FINALS ROUND"]

    class _SpecBackend(RecordingBackend):
        def press_group(self, buttons, hold_s=0.13, gap_s=0.1):
            super().press_group(buttons, hold_s=hold_s, gap_s=gap_s)
            for b in buttons:
                if b == "DPAD_UP":
                    spec_idx["i"] = max(0, spec_idx["i"] - 1)
                elif b == "DPAD_DOWN":
                    spec_idx["i"] = min(len(spec_tiles) - 1, spec_idx["i"] + 1)

    pack_state = {"name": "CLASSIC PACK", "text": "大奖赛排名"}

    class _SpecOcr:
        def get_special_event(self, _s: Any = None) -> str:
            return spec_tiles[spec_idx["i"]]

        def get_pack_name(self, _s: Any = None) -> str:
            return pack_state["name"]

        def read_region(self, _s: Any, **_kw: Any) -> str:
            return "领取 恭喜"

        def get_full_text(self, _s: Any = None) -> str:
            return pack_state["text"]

    b_spec = _SpecBackend()
    reg = PageRegistry.from_yaml(RULES_DIR / "pages.yaml")
    ctx_spec = ActionContext(
        backend=b_spec,
        ocr=_SpecOcr(),
        page_fsm=PageFSM(reg, ocr=_SpecOcr(), config=cfg),
        frame_provider=lambda: _bright_snap(1),
        config=cfg,
        sleep_fn=clock.sleep,
        clock=clock,
        on_reset_to_page=lambda _pg: True,
    )
    assert enter_special_hunt(ctx_spec) is True
    assert ctx_spec.state["special_hunt_stage"] == 4
    assert enter_showroom(ctx_spec) is True
    assert ctx_spec.state["showroom_current_stage"] == 2
    assert enter_spotlight_event(ctx_spec) is True
    assert ctx_spec.state["spotlight_stage"] == 3

    # 4c. Packs: free_pack, gp_pack, sponsor_pack, vip_pack
    pack_state["name"] = "CLASSIC PACK"
    assert enter_free_pack(ctx_spec) is True
    pack_state["text"] = "大奖赛排名"
    assert enter_gp_pack(ctx_spec) is True
    pack_state["name"] = "SPONSORSHIPS PACK"
    assert enter_sponsor_pack(ctx_spec) is True
    pack_state["text"] = "VIP 特权"
    assert enter_vip_pack(ctx_spec) is True

    # 4d. Career chapters 1, 2, 6
    for ch, expected_text in ((1, "主页 每日赛事 快速比赛"), (2, "VICTORY DRIVE 胜利之路"), (6, "REBORN 重生")):
        b_car = RecordingBackend()

        class _CareerOcr:
            def __init__(self, txt: str) -> None:
                self._txt = txt

            def get_full_text(self, _s: Any = None) -> str:
                return self._txt

            def read_region(self, _s: Any, **_kw: Any) -> str:
                return ""

        c_ocr = _CareerOcr(expected_text)
        ctx_car = ActionContext(
            backend=b_car,
            ocr=c_ocr,
            page_fsm=PageFSM(reg, ocr=c_ocr, config=cfg),
            frame_provider=lambda: _bright_snap(1),
            config={"career": {"chapter_position": ch}},
            sleep_fn=clock.sleep,
            clock=clock,
            on_reset_to_page=lambda _pg: True,
        )
        assert enter_career(ctx_car) is True, f"enter_career failed for chapter {ch}"

    # 4e. Gauntlet opponent selection picks lowest defence score (index 1: 2100)
    scores = iter([4200, 2100, 3800])

    class _GauntletOcr:
        def get_defence_score(self, _s: Any = None) -> int:
            return next(scores)

    b_g = RecordingBackend()
    ctx_g = ActionContext(
        backend=b_g,
        ocr=_GauntletOcr(),
        frame_provider=lambda: _bright_snap(1),
        sleep_fn=clock.sleep,
        clock=clock,
        on_reset_to_page=lambda _pg: True,
    )
    assert select_gauntlet_opponent(ctx_g) == 1


# ---------------------------------------------------------------------------
# 5. Error & Resource Recovery: connect_error, concurrent_error, tickets,
#    confirm_buy, black-screen timeout -> pc_restart (and dry_run no-op)
# ---------------------------------------------------------------------------


def test_error_and_resource_recovery_and_pc_restart_dry_run(tmp_path: Path) -> None:
    clock = FakeClock(500.0)
    cfg = _make_parity_config_dict()

    # 5a. connect_error retry (1, 2 -> retry A; 3 -> persistent restart)
    restarts: list[tuple[str, bool]] = []
    b_err = RecordingBackend()
    ctx_err = ActionContext(
        backend=b_err,
        config=cfg,
        sleep_fn=clock.sleep,
        clock=clock,
        on_restart_game=lambda **kw: restarts.append((str(kw.get("reason")), bool(kw.get("reset_data")))) or True,
    )
    assert handle_connect_error(ctx_err, max_retries=3)["action"] == "retry"
    assert handle_connect_error(ctx_err, max_retries=3)["action"] == "retry"
    r3 = handle_connect_error(ctx_err, max_retries=3)
    assert r3["action"] == "restarted" and r3["restarted"] is True
    assert restarts[-1][0] == "connect_error_persistent"

    # 5b. concurrent_error kicked pause respects kicked_pause_min (2 min = 120s)
    t_before = clock.now
    res_kick = handle_concurrent_error(ctx_err)
    assert res_kick["action"] == "kicked_pause"
    assert res_kick["pause_minutes"] == 2
    assert res_kick["aborted"] is False
    assert clock.now - t_before == pytest.approx(120.0)

    # 5c. tickets: free ticket, watch ad, and SpendGuard-blocked blue coin
    class _TicketOcr:
        def __init__(self, *, free=False, ad=False, blue_only=False) -> None:
            self.free = free
            self.ad = ad
            self.ad_done = False

        def ticket_is_full(self, _s: Any = None) -> bool:
            return self.ad_done

        def has_free_ticket(self, _s: Any = None) -> bool:
            return self.free

        def has_left_ticket(self, _s: Any = None) -> bool:
            return False

        def get_left_ticket(self, _s: Any = None) -> int:
            return 0

        def is_watch_ad(self, _s: Any = None) -> bool:
            return self.ad and not self.ad_done

        def is_ticket_no_ad(self, _s: Any = None) -> bool:
            return False

        def is_ticket_page(self, _s: Any = None) -> bool:
            return False

        def is_ad_page(self, _s: Any = None) -> bool:
            return False

        def ad_countdown(self, _s: Any = None) -> int:
            self.ad_done = True
            return 0

        def is_car_info(self, _s: Any = None) -> bool:
            return True

        def is_fill_gas(self, _s: Any = None) -> bool:
            return False

        def is_play_disabled(self, _s: Any = None) -> bool:
            return False

        def has_play(self, _s: Any = None) -> bool:
            return True

    # Free ticket
    ctx_t1 = ActionContext(
        backend=RecordingBackend(),
        ocr=_TicketOcr(free=True),
        frame_provider=lambda: _bright_snap(1),
        config={"carhunt": {"free_ticket_refill": True}},
        task_scheduler=TaskScheduler({"task": {"mode": "carhunt"}}, now=0.0),
        sleep_fn=clock.sleep,
        clock=clock,
    )
    ctx_t1.task_scheduler.current_task = MODE_CAR_HUNT
    assert process_ticket_page(ctx_t1)["action"] == "free_ticket"

    # Watch ad
    ctx_t2 = ActionContext(
        backend=RecordingBackend(),
        ocr=_TicketOcr(ad=True),
        frame_provider=lambda: _bright_snap(1),
        config={"carhunt": {"free_ticket_refill": True}},
        task_scheduler=TaskScheduler({"task": {"mode": "carhunt"}}, now=0.0),
        sleep_fn=clock.sleep,
        clock=clock,
    )
    ctx_t2.task_scheduler.current_task = MODE_CAR_HUNT
    assert process_ticket_page(ctx_t2)["action"] == "watch_ad"

    # Blue coin blocked by SpendGuard by default
    sg = SpendGuard(allow_premium_spend=False)
    b_t3 = RecordingBackend()
    ctx_t3 = ActionContext(
        backend=b_t3,
        ocr=_TicketOcr(blue_only=True),
        frame_provider=lambda: _bright_snap(1),
        spend_guard=sg,
        config={"carhunt": {"free_ticket_refill": False, "use_blue_tokens": True}},
        task_scheduler=TaskScheduler({"task": {"mode": "carhunt"}}, now=0.0),
        sleep_fn=clock.sleep,
        clock=clock,
        on_reset_to_page=lambda _pg: True,
    )
    ctx_t3.task_scheduler.current_task = MODE_CAR_HUNT
    res_t3 = process_ticket_page(ctx_t3)
    assert res_t3["action"] == "blocked_by_spend_guard"
    assert res_t3["authorized"] is False
    assert len(sg.blocked_events) == 1

    # 5d. confirm_buy SpendGuard hard-reject
    b_buy = RecordingBackend()
    ctx_buy = ActionContext(backend=b_buy, spend_guard=sg, sleep_fn=clock.sleep, clock=clock)
    res_buy = handle_confirm_buy(ctx_buy, reason="confirm_buy_page", cost=100)
    assert res_buy["action"] == "rejected" and res_buy["authorized"] is False
    assert ("B", "B", "B") in [c[1][0] for c in b_buy.calls if c[0] == "press_group"]

    # 5e. Black-screen timeout -> triggers pc_restart with reset_data=True!
    restarts.clear()
    black = _black_snap(1)
    ctx_blk = ActionContext(
        backend=RecordingBackend(),
        frame_provider=lambda: black,
        config={"window": {"black_screen_timeout_s": 30, "restart_wait_s": 0}},
        sleep_fn=clock.sleep,
        clock=clock,
        on_restart_game=lambda **kw: restarts.append((str(kw.get("reason")), bool(kw.get("reset_data")))) or True,
    )
    r_b1 = handle_empty_page(ctx_blk, now=1000.0)
    assert r_b1["action"] == "black_screen_wait" and r_b1["restarted"] is False
    r_b2 = handle_empty_page(ctx_blk, now=1031.0)
    assert r_b2["action"] == "restarted" and r_b2["restarted"] is True
    assert restarts == [("black_screen_timeout", True)], (
        f"Expected black_screen_timeout with reset_data=True propagated to on_restart_game, got {restarts}"
    )

    # 5f. pc_restart strict NO-OP in dry_run=True (zero subprocess calls)
    sub_calls: list[Any] = []
    ctx_dry_restart = ActionContext(
        backend=RecordingBackend(),
        config={"window": {"restart_wait_s": 0}},
        sleep_fn=clock.sleep,
        clock=clock,
        dry_run=True,
    )
    assert (
        pc_restart(
            ctx_dry_restart,
            reset_data=True,
            subprocess_run=lambda *a, **kw: sub_calls.append(("run", a)),
            subprocess_popen=lambda *a, **kw: sub_calls.append(("popen", a)),
        )
        is False
    )
    assert sub_calls == [], "pc_restart must NEVER spawn or kill processes in dry_run=True"


# ---------------------------------------------------------------------------
# 6. Safety invariants: FocusGuard, DryRun zero hardware press, zero banned code
# ---------------------------------------------------------------------------


def test_safety_invariants_focus_guard_dry_run_and_zero_banned_code(tmp_path: Path) -> None:
    # 6a. ForegroundWindowGuard blocks inputs & releases all on focus loss inside page dispatch
    win = FakeGameWindow(focused=True)
    inner = RecordingBackend()
    guard = ForegroundWindowGuard(inner, win, start_watcher=False)
    ctx_g = ActionContext(backend=guard, sleep_fn=lambda _: None)

    dispatch_page_action("season_series", MODE_MP2, ctx=ctx_g)
    presses_before = [c for c in inner.calls if c[0] == "press"]
    assert presses_before == [("press", "A")]

    win.focused = False
    dispatch_page_action("season_series", MODE_MP2, ctx=ctx_g)
    assert guard.blocked_count >= 1
    assert inner.release_all_count >= 1
    assert [c for c in inner.calls if c[0] == "press"] == [("press", "A")]
    guard.close()

    # 6b. DryRun NEVER emits hardware presses across ActionContext & RaceRunner
    hw_backend = RecordingBackend()
    ctx_dry = ActionContext(
        backend=hw_backend,
        config=_make_parity_config_dict(),
        sleep_fn=lambda _: None,
        dry_run=True,
    )
    for pg in ("season_series", "coop_series", "race_results", "continue_page", "confirm_buy", "connect_error"):
        dispatch_page_action(pg, MODE_MP2, ctx=ctx_dry)
    assert hw_backend.calls == [], f"dry_run=True emitted hardware calls: {hw_backend.calls}"

    # 6c. Zero auth/DRM/Switch/Tesseract/keep_active code anywhere in src/a9auto
    banned_imports = {"pytesseract", "tesseract", "serial", "nxbt"}
    banned_code_tokens = re.compile(
        r"\b(keep_active|pytesseract|verify_license|check_auth|switch_serial|ns_controller|joycon)\b",
        flags=re.IGNORECASE,
    )
    src_root = PROJECT_ROOT / "src" / "a9auto"
    violations: list[str] = []
    for py_file in sorted(src_root.rglob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0].lower()
                    if top in banned_imports:
                        violations.append(f"{py_file}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0].lower()
                if top in banned_imports:
                    violations.append(f"{py_file}: from {node.module} import ...")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if banned_code_tokens.search(node.name):
                    violations.append(f"{py_file}: def/class {node.name}")
            elif isinstance(node, ast.Name):
                if banned_code_tokens.search(node.id):
                    violations.append(f"{py_file}: identifier {node.id}")
    assert violations == [], f"Banned legacy/Switch/DRM/Tesseract symbols found: {violations}"
