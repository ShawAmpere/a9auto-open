"""Command-line entry point for a9auto-open.

All heavy runtime subsystems (capture, vision, input, engine, web) are imported
lazily so lightweight commands such as ``validate-tracks``, ``doctor``, and
``migrate-config`` work cleanly without optional Windows drivers installed.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import logging
import os
from pathlib import Path
import platform
import sys
import time
from typing import Sequence

from a9auto.config import (
    AppConfig,
    load_config,
    migrate_legacy_toml,
    normalize_mode,
    resolve_project_root,
)

VALID_ACTION_TOKENS: tuple[str, ...] = (
    "L", "R", "X", "Y", "LL", "RR", "B", "BB", "YY-1", "YY-2", "YY-3"
)


def _setup_logging(level_name: str) -> None:
    level = getattr(logging, level_name.upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def _enable_dpi_safely() -> None:
    if sys.platform != "win32":
        return
    try:
        from a9auto.capture.dpi import enable_dpi_awareness

        enable_dpi_awareness()
    except Exception:
        pass


def _validate_tracks_standalone(data_dir: Path) -> tuple[bool, list[str]]:
    """Fallback validator if ``a9auto.domain.repository`` is unavailable."""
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
            for token in rec:
                if token.startswith("_") or token in {
                    "need_improve",
                    "source",
                    "track_name",
                    "progress_unit",
                    "trackcn",
                }:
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
                messages.append(f"{rule_path.name}: present (PyYAML not installed)")
            except Exception as exc:
                ok = False
                messages.append(f"INVALID YAML in {rule_path}: {exc}")

    return ok, messages


def _validate_tracks_with_repo(data_dir: Path) -> tuple[bool, str, list[str]]:
    from a9auto.domain.repository import TrackRepository

    repo = TrackRepository(data_dir / "tracks")
    report = repo.validate_all()
    if isinstance(report, dict):
        errors = list(report.get("errors", []))
        track_count = int(
            report.get(
                "track_count",
                len(repo.list_tracks()) if hasattr(repo, "list_tracks") else 0,
            )
        )
        summary = f"TrackRepository: {track_count} tracks, {len(errors)} errors"
        return (len(errors) == 0), summary, [str(e) for e in errors]
    if isinstance(report, (list, tuple)):
        errors = [str(e) for e in report]
        summary = f"TrackRepository: {len(errors)} issues"
        return (len(errors) == 0), summary, errors
    return bool(report), f"TrackRepository validation result: {report}", []


def cmd_validate_tracks(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    data_dir = Path(args.data_dir).resolve() if args.data_dir else cfg.resolve_data_dir()

    try:
        ok, summary, errors = _validate_tracks_with_repo(data_dir)
        print(f"[validate-tracks] {summary}")
        for err in errors[:30]:
            print(f"  - {err}")
        return 0 if ok else 1
    except ImportError:
        ok, messages = _validate_tracks_standalone(data_dir)
        for line in messages:
            print(f"[validate-tracks] {line}")
        return 0 if ok else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    """Check Windows DPI, ViGEmBus driver, RapidOCR ONNX models, and track/rule assets."""
    cfg = load_config(args.config)
    project_root = resolve_project_root()
    data_dir = Path(args.data_dir).resolve() if args.data_dir else cfg.resolve_data_dir(project_root)
    models_dir = project_root / "models"

    has_fatal = False
    print(f"[doctor] a9auto-open environment check (root={project_root})")
    print(f"[doctor] OS / Python: {platform.system()} {platform.release()} / Python {platform.python_version()}")

    # 1. Windows DPI Awareness
    try:
        from a9auto.capture.dpi import enable_dpi_awareness

        dpi_mode = enable_dpi_awareness()
        print(f"[OK]   DPI Awareness: {dpi_mode}")
    except Exception as exc:
        print(f"[WARN] DPI Awareness check failed: {exc}")

    # 2. ViGEmBus driver status
    try:
        from a9auto.input.vigem import (
            VIGEM_DOWNLOAD_URL,
            check_vigem_status,
            locate_vigem_installer,
        )

        installed, detail = check_vigem_status(probe_device=False)
        if installed:
            print(f"[OK]   ViGEmBus: {detail}")
        else:
            installer = locate_vigem_installer()
            extra = f" (local installer: {installer})" if installer else f" (download: {VIGEM_DOWNLOAD_URL})"
            print(f"[WARN] ViGEmBus: {detail}{extra}")
    except Exception as exc:
        print(f"[WARN] ViGEmBus check error: {exc}")

    # 3. RapidOCR & ONNX models
    has_rapidocr = importlib.util.find_spec("rapidocr_onnxruntime") is not None
    onnx_files = sorted(models_dir.rglob("*.onnx")) if models_dir.is_dir() else []
    if onnx_files:
        print(f"[OK]   External ONNX models: {len(onnx_files)} file(s) in {models_dir}")
    elif has_rapidocr:
        print(f"[OK]   RapidOCR package installed (bundled models available; external dir {models_dir} empty)")
    else:
        print(
            f"[WARN] RapidOCR / ONNX models: rapidocr_onnxruntime not installed and no *.onnx in {models_dir}"
        )

    # 4. Optional Windows / Web runtime libraries
    optional_pkgs = [
        ("pyyaml", "yaml"),
        ("opencv", "cv2"),
        ("numpy", "numpy"),
        ("pillow", "PIL"),
        ("fastapi", "fastapi"),
        ("uvicorn", "uvicorn"),
        ("windows-capture", "windows_capture"),
        ("vgamepad", "vgamepad"),
        ("pywin32", "win32gui"),
    ]
    present = [label for label, mod in optional_pkgs if importlib.util.find_spec(mod) is not None]
    missing = [label for label, mod in optional_pkgs if importlib.util.find_spec(mod) is None]
    print(f"[INFO] Packages present ({len(present)}): {', '.join(present) or 'none'}")
    if missing:
        print(f"[WARN] Optional packages missing ({len(missing)}): {', '.join(missing)}")

    # 5. Externalized data & track validation
    for rel in (
        "config.default.yaml",
        "rules/pages.yaml",
        "rules/ocr.yaml",
        "tracks/routes.json",
        "tracks/metadata.json",
    ):
        p = data_dir / rel
        if p.exists():
            print(f"[OK]   Asset: {p}")
        else:
            has_fatal = True
            print(f"[FAIL] Missing required asset: {p}")

    tpl_count = len(list((data_dir / "templates").glob("*.jpg"))) if (data_dir / "templates").is_dir() else 0
    if tpl_count >= 7:
        print(f"[OK]   Templates: {tpl_count} .jpg files in {data_dir / 'templates'}")
    else:
        has_fatal = True
        print(f"[FAIL] Templates: expected >=7 .jpg files, found {tpl_count}")

    try:
        ok, summary, errors = _validate_tracks_with_repo(data_dir)
        if ok:
            print(f"[OK]   {summary}")
        else:
            has_fatal = True
            print(f"[FAIL] {summary}")
            for err in errors[:10]:
                print(f"       - {err}")
    except Exception as exc:
        has_fatal = True
        print(f"[FAIL] Track validation error: {exc}")

    # 6. Safety defaults check
    print(
        f"[OK]   Safety defaults: spend_guard_enabled={cfg.safety.spend_guard_enabled}, "
        f"allow_premium_spend={cfg.safety.allow_premium_spend}, "
        f"focus_guard={cfg.window.focus_guard}, lock_resize={cfg.window.lock_resize}"
    )

    return 1 if has_fatal else 0


def _run_engine(
    cfg: AppConfig,
    *,
    config_path: str | None,
    dry_run: bool,
    track_override: str | None = None,
) -> int:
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
                print(
                    f"  p={ev.progress:3d}%  action={ev.action:<4s}  "
                    f"dur={ev.duration:.3f}s  delay={ev.delay:.3f}s"
                )
            if len(route.actions) > 50:
                print(f"  ... ({len(route.actions) - 50} more actions)")
            return 0
        except ImportError as exc:
            logger.error("Track domain module not installed yet: %s", exc)
            return 1

    try:
        from a9auto.capture.dpi import enable_dpi_awareness
        from a9auto.engine.runtime import AutomationRuntime
        from a9auto.input.vigem import check_vigem_installed
    except ImportError as exc:
        logger.error("Runtime subsystem not available: %s", exc)
        return 1

    enable_dpi_awareness()

    if not cfg.runtime.dry_run and not check_vigem_installed():
        logger.error(
            "ViGEmBus driver not detected. Install ViGEmBus, run `a9auto doctor`, or use `a9auto dry-run`."
        )
        return 2

    runtime = AutomationRuntime(
        config=cfg,
        config_path=Path(config_path).resolve() if config_path else None,
        dry_run=cfg.runtime.dry_run,
        enable_kill_switch=True,
        enable_focus_guard=cfg.window.focus_guard,
    )
    try:
        status = runtime.start(dry_run=cfg.runtime.dry_run)
        logger.info(
            "AutomationRuntime started (state=%s, mode=%s, dry_run=%s, tracks=%s, kill_hotkey=%s)",
            status.get("state"),
            status.get("mode"),
            status.get("dry_run"),
            status.get("track_count"),
            status.get("kill_switch_hotkey"),
        )
        while True:
            cur = runtime.get_status()
            if cur.get("state") in {"STOPPED", "IDLE"}:
                break
            time.sleep(0.25)
    except KeyboardInterrupt:
        logger.info("Interrupted by user, triggering emergency stop and releasing inputs.")
        runtime.emergency_kill(reason="keyboard_interrupt")
    finally:
        runtime.close()
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    _enable_dpi_safely()
    cfg = load_config(args.config)
    if args.mode:
        cfg.task.mode = normalize_mode(args.mode, cfg.task.mode)
    return _run_engine(cfg, config_path=args.config, dry_run=bool(args.dry_run))


def cmd_dry_run(args: argparse.Namespace) -> int:
    _enable_dpi_safely()
    cfg = load_config(args.config)
    if args.mode:
        cfg.task.mode = normalize_mode(args.mode, cfg.task.mode)
    return _run_engine(
        cfg,
        config_path=args.config,
        dry_run=True,
        track_override=args.track,
    )


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _resolve_serve_port(cli_port: int | None, default_port: int) -> int:
    if cli_port is not None:
        return int(cli_port)
    raw = os.environ.get("A9AUTO_PORT", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if 1 <= parsed <= 65535:
                return parsed
            logging.getLogger("a9auto.cli").warning(
                "Ignoring out-of-range A9AUTO_PORT=%r; falling back to %d",
                raw,
                default_port,
            )
        except ValueError:
            logging.getLogger("a9auto.cli").warning(
                "Ignoring invalid A9AUTO_PORT=%r; falling back to %d",
                raw,
                default_port,
            )
    return int(default_port)


def cmd_serve(args: argparse.Namespace) -> int:
    _enable_dpi_safely()
    cfg = load_config(args.config)
    if getattr(args, "dry_run", False):
        cfg.runtime.dry_run = True
    host = getattr(args, "host", None) or cfg.runtime.web_host
    _setup_logging(cfg.runtime.log_level)
    port = _resolve_serve_port(getattr(args, "port", None), cfg.runtime.web_port)
    no_browser = bool(getattr(args, "no_browser", False)) or _env_truthy("A9AUTO_NO_BROWSER")

    if getattr(args, "command", None) is None:
        print(
            f"[a9auto] Starting local Web UI at http://{host}:{port} (press Ctrl+C to exit)...",
            flush=True,
        )

    try:
        from a9auto.engine.runtime import AutomationRuntime
        from a9auto.web.server import run_server
    except ImportError as exc:
        print(f"[serve] Web UI dependencies or runtime not available: {exc}", file=sys.stderr)
        return 1

    runtime = AutomationRuntime(
        config=cfg,
        config_path=Path(args.config).resolve() if args.config else None,
        dry_run=cfg.runtime.dry_run,
        enable_kill_switch=False,
        enable_focus_guard=cfg.window.focus_guard,
    )
    try:
        run_server(
            host=host,
            port=port,
            open_browser=not no_browser,
            runtime=runtime,
        )
    except KeyboardInterrupt:
        pass
    finally:
        runtime.close()
    return 0


def cmd_migrate_config(args: argparse.Namespace) -> int:
    cfg = migrate_legacy_toml(args.input, output_yaml=args.output)
    print(
        f"[migrate-config] Migrated {args.input} -> {args.output} "
        f"(mode={cfg.task.mode}, spend_guard={cfg.safety.spend_guard_enabled})"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="a9auto",
        description=(
            "Open-source Windows PC Asphalt 9 / ALU automation engine "
            "(defaults to launching the local Web UI when run with no subcommand)"
        ),
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to config.yaml or legacy config.toml",
    )
    parser.set_defaults(
        func=cmd_serve,
        host=None,
        port=None,
        dry_run=False,
        no_browser=False,
    )

    sub = parser.add_subparsers(dest="command", required=False)

    p_doc = sub.add_parser(
        "doctor",
        help="Diagnose Windows DPI, ViGEmBus driver, RapidOCR ONNX models, and track assets",
    )
    p_doc.add_argument("--data-dir", default=None, help="Override path to data/ directory")
    p_doc.set_defaults(func=cmd_doctor)

    p_val = sub.add_parser(
        "validate-tracks",
        help="Validate externalized tracks, rules, and templates",
    )
    p_val.add_argument("--data-dir", default=None, help="Override path to data/ directory")
    p_val.set_defaults(func=cmd_validate_tracks)

    p_run = sub.add_parser("run", help="Run the Windows PC automation engine")
    p_run.add_argument("--mode", default=None, help="Override mode (mp1|mp2|mp3|custom|career)")
    p_run.add_argument("--dry-run", action="store_true", help="Disable hardware controller output")
    p_run.set_defaults(func=cmd_run)

    p_dry = sub.add_parser("dry-run", help="Run in safe Dry-Run mode (no gamepad output)")
    p_dry.add_argument("--mode", default=None, help="Override mode (mp1|mp2|mp3|custom|career)")
    p_dry.add_argument(
        "--track",
        default=None,
        help="Inspect expanded actions for a single track offline",
    )
    p_dry.set_defaults(func=cmd_dry_run)

    p_srv = sub.add_parser("serve", help="Start the local FastAPI + WebSocket Web UI")
    p_srv.add_argument("--host", default=None, help="Bind host (default from config: 127.0.0.1)")
    p_srv.add_argument("--port", type=int, default=None, help="Bind port (default from config: 8765)")
    p_srv.add_argument("--dry-run", action="store_true", help="Start Web UI with Dry-Run enabled")
    p_srv.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not automatically open the browser when starting the Web UI",
    )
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
