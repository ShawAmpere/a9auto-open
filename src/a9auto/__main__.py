"""Command-line entry point for a9auto-open.

All heavy runtime subsystems (capture, vision, input, engine, web) are imported
lazily so lightweight commands such as ``validate-tracks`` and ``migrate-config``
work cleanly without optional Windows drivers or GUI libraries installed.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import sys
from typing import Sequence

from a9auto.config import AppConfig, load_config, migrate_legacy_toml, normalize_mode

VALID_ACTION_TOKENS: tuple[str, ...] = (
    "L", "R", "X", "Y", "LL", "RR", "B", "BB", "YY-1", "YY-2", "YY-3"
)


def _setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def _validate_tracks_standalone(data_dir: Path) -> tuple[bool, list[str]]:
    """Fallback Phase 0 validator before ``a9auto.domain.repository`` is available."""
    messages: list[str] = []
    ok = True

    routes_path = data_dir / "tracks" / "routes.json"
    meta_path = data_dir / "tracks" / "metadata.json"
    templates_dir = data_dir / "templates"
    pages_yaml = data_dir / "rules" / "pages.yaml"
    ocr_yaml = data_dir / "rules" / "ocr.yaml"

    if not routes_path.exists():
        ok = False
        messages.append(f"MISSING: {routes_path}")
    else:
        raw = json.loads(routes_path.read_text(encoding="utf-8"))
        tracks = raw.get("tracks", raw) if isinstance(raw, dict) else {}
        invalid_tokens: list[str] = []
        for name, rec in tracks.items():
            if not isinstance(rec, dict):
                invalid_tokens.append(f"{name}: non-dict record")
                continue
            for token, entries in rec.items():
                if token.startswith("_") or token in {"need_improve", "source", "track_name"}:
                    continue
                if token not in VALID_ACTION_TOKENS:
                    invalid_tokens.append(f"{name}: unknown token {token!r}")
        messages.append(
            f"routes.json: {len(tracks)} tracks loaded, {len(invalid_tokens)} token issues"
        )
        if invalid_tokens:
            ok = False
            messages.extend(f"  - {item}" for item in invalid_tokens[:20])

    if not meta_path.exists():
        ok = False
        messages.append(f"MISSING: {meta_path}")
    else:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        count = len(meta.get("tracks", meta)) if isinstance(meta, dict) else len(meta)
        messages.append(f"metadata.json: {count} entries")

    tpl_files = sorted(templates_dir.glob("*.jpg")) if templates_dir.exists() else []
    messages.append(f"templates: {len(tpl_files)} .jpg files")
    if len(tpl_files) < 7:
        ok = False
        messages.append(f"ERROR: expected at least 7 template .jpg files in {templates_dir}")

    for rule_path in (pages_yaml, ocr_yaml):
        if not rule_path.exists():
            ok = False
            messages.append(f"MISSING: {rule_path}")
        else:
            try:
                import yaml

                parsed = yaml.safe_load(rule_path.read_text(encoding="utf-8"))
                messages.append(f"{rule_path.name}: valid YAML ({type(parsed).__name__})")
            except ModuleNotFoundError:
                messages.append(f"{rule_path.name}: present (PyYAML not installed to parse)")
            except Exception as exc:
                ok = False
                messages.append(f"INVALID YAML in {rule_path}: {exc}")

    return ok, messages


def cmd_validate_tracks(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    data_dir = Path(args.data_dir).resolve() if args.data_dir else cfg.resolve_data_dir()

    try:
        from a9auto.domain.repository import TrackRepository

        repo = TrackRepository(data_dir / "tracks")
        report = repo.validate_all()
        if isinstance(report, dict):
            errors = report.get("errors", [])
            track_count = report.get("track_count", len(repo.list_tracks()) if hasattr(repo, "list_tracks") else 0)
            print(f"[validate-tracks] TrackRepository: {track_count} tracks, {len(errors)} errors")
            for err in errors[:30]:
                print(f"  - {err}")
            return 0 if not errors else 1
        elif isinstance(report, (list, tuple)):
            print(f"[validate-tracks] TrackRepository: {len(report)} issues")
            for err in report[:30]:
                print(f"  - {err}")
            return 0 if not report else 1
        else:
            print(f"[validate-tracks] TrackRepository validation result: {report}")
            return 0 if report else 1
    except ImportError:
        ok, messages = _validate_tracks_standalone(data_dir)
        for line in messages:
            print(f"[validate-tracks] {line}")
        return 0 if ok else 1


def _run_engine(cfg: AppConfig, dry_run: bool, track_override: str | None = None) -> int:
    cfg.runtime.dry_run = dry_run or cfg.runtime.dry_run
    _setup_logging(cfg.runtime.log_level)
    logger = logging.getLogger("a9auto.cli")

    if track_override and cfg.runtime.dry_run:
        try:
            from a9auto.domain.repository import TrackRepository

            repo = TrackRepository(cfg.resolve_data_dir() / "tracks")
            route = repo.get_route(track_override)
            if route is None:
                logger.error("Track not found: %s", track_override)
                return 2
            print(f"[dry-run] Track: {route.name} ({len(route.actions)} actions)")
            for ev in route.actions[:50]:
                print(f"  p={ev.progress:3d}%  action={ev.action:<4s}  dur={ev.duration:.3f}s  delay={ev.delay:.3f}s")
            if len(route.actions) > 50:
                print(f"  ... ({len(route.actions) - 50} more actions)")
            return 0
        except ImportError as exc:
            logger.error("Track domain module not installed yet: %s", exc)
            return 1

    try:
        from a9auto.capture.dpi import enable_dpi_awareness
        from a9auto.capture.window import GameWindow
        from a9auto.capture.wgc import WgcFrameProvider
        from a9auto.domain.repository import TrackRepository
        from a9auto.engine.race_runner import RaceRunner
        from a9auto.input.base import DryRunBackend
        from a9auto.input.guard import ForegroundWindowGuard
        from a9auto.input.hotkey import KillSwitch
        from a9auto.input.spend_guard import SpendGuard
        from a9auto.vision.ocr import OcrEngine
    except ImportError as exc:
        logger.error("Runtime subsystem not yet available: %s", exc)
        return 1

    enable_dpi_awareness()
    data_dir = cfg.resolve_data_dir()
    logs_dir = cfg.resolve_logs_dir()

    if cfg.runtime.dry_run:
        backend = DryRunBackend()
        logger.info("Running in DRY-RUN mode: no hardware controller input will be emitted.")
    else:
        from a9auto.input.vigem import ViGEmGamepad, check_vigem_installed

        if not check_vigem_installed():
            logger.error(
                "ViGEmBus driver not detected. Install ViGEmBus or run with `a9auto dry-run`."
            )
            return 2
        raw_gamepad = ViGEmGamepad()
        window = GameWindow(
            title_keywords=cfg.window.title_keywords,
            lock_resize=cfg.window.lock_resize,
            resize_preset=cfg.window.resize_preset,
        )
        backend = (
            ForegroundWindowGuard(raw_gamepad, window)
            if cfg.window.focus_guard
            else raw_gamepad
        )

    spend_guard = SpendGuard(
        allow_premium_spend=(
            cfg.safety.allow_premium_spend and not cfg.safety.spend_guard_enabled
        )
        or (cfg.safety.allow_premium_spend and cfg.safety.max_premium_spends_per_session > 0),
        max_session_spends=cfg.safety.max_premium_spends_per_session,
    )
    kill_switch = KillSwitch(
        on_trigger=backend.release_all,
        backend=backend,
    )
    repo = TrackRepository(data_dir / "tracks")
    ocr = OcrEngine(rules_path=data_dir / "rules" / "ocr.yaml")
    logger.info(
        "Initialized a9auto engine (mode=%s, dry_run=%s, spend_guard_allow=%s, tracks=%s, logs=%s, ocr=%s)",
        cfg.task.mode,
        cfg.runtime.dry_run,
        getattr(spend_guard, "allow_premium_spend", False),
        len(repo.list_tracks()) if hasattr(repo, "list_tracks") else "ok",
        logs_dir,
        type(ocr).__name__,
    )
    kill_switch.start()
    try:
        # Delegate to high-level runner if wired up
        if hasattr(RaceRunner, "run_session"):
            RaceRunner.run_session(cfg=cfg, backend=backend, repo=repo, ocr=ocr, spend_guard=spend_guard)
        else:
            logger.info("Core subsystems ready. Use `a9auto serve` for interactive Web UI control.")
    except KeyboardInterrupt:
        logger.info("Interrupted by user, releasing all virtual inputs.")
    finally:
        backend.release_all()
        kill_switch.stop()
        if hasattr(backend, "close"):
            backend.close()
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.mode:
        cfg.task.mode = normalize_mode(args.mode, cfg.task.mode)
    return _run_engine(cfg, dry_run=bool(args.dry_run))


def cmd_dry_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.mode:
        cfg.task.mode = normalize_mode(args.mode, cfg.task.mode)
    return _run_engine(cfg, dry_run=True, track_override=args.track)


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    if args.dry_run:
        cfg.runtime.dry_run = True
    host = args.host or cfg.runtime.web_host
    port = args.port or cfg.runtime.web_port
    _setup_logging(cfg.runtime.log_level)

    try:
        import uvicorn
        from a9auto.web.server import create_app
    except ImportError as exc:
        print(f"[serve] Web UI dependencies or module not available: {exc}", file=sys.stderr)
        return 1

    app = create_app(cfg)
    uvicorn.run(app, host=host, port=port)
    return 0


def cmd_migrate_config(args: argparse.Namespace) -> int:
    cfg = migrate_legacy_toml(args.input, output_yaml=args.output)
    print(f"[migrate-config] Migrated {args.input} -> {args.output} (mode={cfg.task.mode}, spend_guard={cfg.safety.spend_guard_enabled})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="a9auto",
        description="Open-source Windows PC Asphalt 9 / ALU automation engine",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to config.yaml or legacy config.toml",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_val = sub.add_parser("validate-tracks", help="Validate externalized tracks, rules, and templates")
    p_val.add_argument("--data-dir", default=None, help="Override path to data/ directory")
    p_val.set_defaults(func=cmd_validate_tracks)

    p_run = sub.add_parser("run", help="Run the Windows PC automation engine")
    p_run.add_argument("--mode", default=None, help="Override mode (mp1|mp2|mp3|custom|career)")
    p_run.add_argument("--dry-run", action="store_true", help="Disable hardware controller output")
    p_run.set_defaults(func=cmd_run)

    p_dry = sub.add_parser("dry-run", help="Run in safe Dry-Run mode (no gamepad output)")
    p_dry.add_argument("--mode", default=None, help="Override mode (mp1|mp2|mp3|custom|career)")
    p_dry.add_argument("--track", default=None, help="Inspect expanded actions for a single track offline")
    p_dry.set_defaults(func=cmd_dry_run)

    p_srv = sub.add_parser("serve", help="Start the local FastAPI + WebSocket Web UI")
    p_srv.add_argument("--host", default=None, help="Bind host (default from config: 127.0.0.1)")
    p_srv.add_argument("--port", type=int, default=None, help="Bind port (default from config: 8765)")
    p_srv.add_argument("--dry-run", action="store_true", help="Start Web UI with Dry-Run enabled")
    p_srv.set_defaults(func=cmd_serve)

    p_mig = sub.add_parser("migrate-config", help="Convert a legacy config.toml into config.yaml")
    p_mig.add_argument("--input", required=True, help="Path to legacy config.toml")
    p_mig.add_argument("--output", default="config.yaml", help="Output YAML path")
    p_mig.set_defaults(func=cmd_migrate_config)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
