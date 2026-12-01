"""Track metadata and route repository with custom override hot-reload."""

from __future__ import annotations

import ast
import configparser
import json
import logging
import os
import re
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .models import ActionEvent, TrackMeta, TrackRoute
from .rules import (
    ACTION_ORDER,
    VALID_ACTIONS,
    expand_route_actions,
    parse_action_token,
)

logger = logging.getLogger(__name__)

_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")


def _sanitize_filename(name: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", name.strip()).strip("._")
    return cleaned or "custom_route"


def _extract_raw_actions(entry: Mapping[str, Any]) -> dict[str, list[Any]]:
    """Extract canonical action arrays from either nested or flat route records."""
    source_map: Mapping[str, Any]
    if isinstance(entry.get("actions"), Mapping):
        source_map = entry["actions"]
    else:
        source_map = entry
    raw: dict[str, list[Any]] = {}
    for action in ACTION_ORDER:
        if action in source_map and source_map[action] is not None:
            vals = source_map[action]
            if isinstance(vals, (list, tuple)):
                raw[action] = list(vals)
    return raw


def _parse_ini_file(path: Path) -> dict[str, dict[str, Any]]:
    """Parse legacy INI route override files safely using ast.literal_eval."""
    parser = configparser.ConfigParser()
    parser.optionxform = str  # preserve exact action & track case
    parser.read(path, encoding="utf-8")
    routes: dict[str, dict[str, Any]] = {}
    for section in parser.sections():
        record: dict[str, Any] = {}
        for key, raw_val in parser[section].items():
            if key in VALID_ACTIONS:
                try:
                    parsed = ast.literal_eval(raw_val)
                except (SyntaxError, ValueError) as exc:
                    logger.warning(
                        "Failed to parse INI token %s[%s] in %s: %s",
                        section,
                        key,
                        path,
                        exc,
                    )
                    continue
                if isinstance(parsed, (list, tuple)):
                    record[key] = list(parsed)
                else:
                    record[key] = [parsed]
        if record:
            routes[section] = record
    return routes


def _parse_custom_json_file(path: Path) -> dict[str, dict[str, Any]]:
    """Parse a custom JSON route override file in multiple supported layouts."""
    with path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)
    if not isinstance(payload, dict):
        logger.warning("Custom route JSON %s must be an object; skipping", path)
        return {}

    # Layout 1: single route object {"key": "TRACK", "actions": {...}}
    if "key" in payload and isinstance(payload.get("key"), str) and (
        isinstance(payload.get("actions"), Mapping)
        or any(k in payload for k in VALID_ACTIONS)
    ):
        key = payload["key"]
        return {key: payload}

    # Layout 2: wrapped {"tracks": {key: {...}}}
    if isinstance(payload.get("tracks"), Mapping):
        return {
            str(k): v
            for k, v in payload["tracks"].items()
            if isinstance(v, Mapping)
        }

    # Layout 3: direct mapping {route_key: {action: [...]}}
    return {
        str(k): v
        for k, v in payload.items()
        if not str(k).startswith("_") and isinstance(v, Mapping)
    }


class TrackRepository:
    """Loads bundled track metadata + routes and hot-reloads custom overrides."""

    def __init__(
        self,
        data_dir: str | Path | None = None,
        *,
        metadata_path: str | Path | None = None,
        routes_path: str | Path | None = None,
        custom_dir: str | Path | None = None,
        auto_reload: bool = True,
    ) -> None:
        base_dir = Path(data_dir) if data_dir is not None else self._default_tracks_dir()
        self.metadata_path = Path(metadata_path) if metadata_path is not None else base_dir / "metadata.json"
        self.routes_path = Path(routes_path) if routes_path is not None else base_dir / "routes.json"
        self.custom_dir = Path(custom_dir) if custom_dir is not None else base_dir / "custom"
        self.auto_reload = auto_reload

        self._lock = threading.RLock()
        self._metadata: list[TrackMeta] = []
        self._meta_by_en: dict[str, TrackMeta] = {}
        self._meta_by_cn: dict[str, TrackMeta] = {}
        self._meta_by_lite: dict[str, TrackMeta] = {}

        self._base_routes: dict[str, TrackRoute] = {}
        self._custom_routes: dict[str, TrackRoute] = {}
        self._routes: dict[str, TrackRoute] = {}
        self._key_lower_index: dict[str, str] = {}
        self._custom_fingerprint: dict[str, tuple[int, int]] = {}

        self.reload()

    @staticmethod
    def _default_tracks_dir() -> Path:
        # Resolve D:\a9auto-open\data\tracks relative to package root or CWD.
        cwd_candidate = Path.cwd() / "data" / "tracks"
        if cwd_candidate.exists():
            return cwd_candidate
        pkg_root = Path(__file__).resolve().parents[3]
        return pkg_root / "data" / "tracks"

    def reload(self) -> None:
        """Reload metadata, base routes, and custom overrides from disk."""
        with self._lock:
            self._load_metadata()
            self._load_base_routes()
            self._load_custom_routes(force=True)
            self._rebuild_merged_index()

    def _load_metadata(self) -> None:
        self._metadata = []
        self._meta_by_en = {}
        self._meta_by_cn = {}
        self._meta_by_lite = {}

        if not self.metadata_path.exists():
            logger.debug("Track metadata file not found: %s", self.metadata_path)
            return

        with self.metadata_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)

        if isinstance(raw, dict):
            rows = raw.get("tracks", raw.get("data", []))
        elif isinstance(raw, list):
            rows = raw
        else:
            rows = []

        for row in rows:
            if not isinstance(row, Mapping):
                continue
            tracken = str(row.get("tracken", "")).strip()
            trackcn = str(row.get("trackcn", "")).strip()
            location = str(row.get("location", "")).strip()
            track_lite = str(row.get("track_lite", "")).strip()
            raw_len = row.get("length", 0)
            try:
                length = int(raw_len) if raw_len else 0
            except (TypeError, ValueError):
                length = 0
            aliases_raw = row.get("aliases", ())
            aliases = (
                tuple(str(a) for a in aliases_raw if a)
                if isinstance(aliases_raw, (list, tuple))
                else ()
            )
            meta = TrackMeta(
                tracken=tracken,
                trackcn=trackcn,
                location=location,
                track_lite=track_lite,
                length=length,
                aliases=aliases,
            )
            self._metadata.append(meta)
            if tracken:
                self._meta_by_en.setdefault(tracken.lower(), meta)
            if trackcn:
                self._meta_by_cn.setdefault(trackcn, meta)
            if track_lite:
                self._meta_by_lite.setdefault(track_lite, meta)
            for alias in aliases:
                self._meta_by_cn.setdefault(alias, meta)
                self._meta_by_en.setdefault(alias.lower(), meta)

    def _find_meta_for_key(self, key: str) -> TrackMeta | None:
        return (
            self._meta_by_en.get(key.lower())
            or self._meta_by_cn.get(key)
            or self._meta_by_lite.get(key)
        )

    def _build_route(
        self,
        key: str,
        entry: Mapping[str, Any],
        *,
        default_source: str,
        default_need_improve: bool = False,
    ) -> TrackRoute:
        raw_actions = _extract_raw_actions(entry)
        events = tuple(expand_route_actions(raw_actions))
        source = str(entry.get("_source", entry.get("source", default_source)))
        need_improve = bool(entry.get("need_improve", default_need_improve))
        progress_unit = str(entry.get("progress_unit", "percent") or "percent")
        trackcn = str(entry.get("trackcn", "") or "").strip()
        meta = self._find_meta_for_key(key) or (
            self._find_meta_for_key(trackcn) if trackcn else None
        )
        if not trackcn and meta is not None:
            trackcn = meta.trackcn
        return TrackRoute(
            key=key,
            actions=events,
            source=source,
            need_improve=need_improve,
            progress_unit=progress_unit,
            trackcn=trackcn,
            raw_actions=raw_actions,
            metadata=meta,
        )

    def _load_base_routes(self) -> None:
        self._base_routes = {}
        if not self.routes_path.exists():
            logger.debug("Track routes file not found: %s", self.routes_path)
            return

        with self.routes_path.open("r", encoding="utf-8") as fh:
            payload = json.load(fh)

        if isinstance(payload, dict) and isinstance(payload.get("tracks"), Mapping):
            tracks_map = payload["tracks"]
        elif isinstance(payload, Mapping):
            tracks_map = {
                k: v for k, v in payload.items() if not str(k).startswith("_")
            }
        else:
            tracks_map = {}

        for key, entry in tracks_map.items():
            if not isinstance(entry, Mapping):
                continue
            self._base_routes[str(key)] = self._build_route(
                str(key),
                entry,
                default_source="bundled",
                default_need_improve=False,
            )

    def _scan_custom_fingerprint(self) -> dict[str, tuple[int, int]]:
        if not self.custom_dir.exists():
            return {}
        fp: dict[str, tuple[int, int]] = {}
        for path in sorted(self.custom_dir.iterdir()):
            if path.is_file() and path.suffix.lower() in (".json", ".ini"):
                try:
                    st = path.stat()
                    fp[str(path)] = (st.st_mtime_ns, st.st_size)
                except OSError:
                    continue
        return fp

    def _load_custom_routes(self, *, force: bool = False) -> bool:
        fp = self._scan_custom_fingerprint()
        if not force and fp == self._custom_fingerprint:
            return False

        self._custom_fingerprint = fp
        self._custom_routes = {}

        if not self.custom_dir.exists():
            return True

        for path in sorted(self.custom_dir.iterdir()):
            if not path.is_file():
                continue
            suffix = path.suffix.lower()
            try:
                if suffix == ".json":
                    parsed = _parse_custom_json_file(path)
                elif suffix == ".ini":
                    parsed = _parse_ini_file(path)
                else:
                    continue
            except Exception as exc:
                logger.warning("Failed to load custom route file %s: %s", path, exc)
                continue

            for key, entry in parsed.items():
                self._custom_routes[key] = self._build_route(
                    key,
                    entry,
                    default_source=f"custom:{path.name}",
                    default_need_improve=False,
                )
        return True

    def _rebuild_merged_index(self) -> None:
        merged = dict(self._base_routes)
        merged.update(self._custom_routes)
        self._routes = merged
        self._key_lower_index = {k.lower(): k for k in merged}
        self._cn_to_key: dict[str, str] = {}
        for k, route in merged.items():
            if route.trackcn:
                self._cn_to_key.setdefault(route.trackcn, k)
            if route.metadata is not None:
                if route.metadata.trackcn:
                    self._cn_to_key.setdefault(route.metadata.trackcn, k)
                if route.metadata.track_lite:
                    self._cn_to_key.setdefault(route.metadata.track_lite, k)

    def reload_custom_if_changed(self) -> bool:
        """Hot-reload `data/tracks/custom/*.json` and `*.ini` if files changed."""
        with self._lock:
            changed = self._load_custom_routes(force=False)
            if changed:
                self._rebuild_merged_index()
                logger.info(
                    "Hot-reloaded custom track routes (%d overrides)",
                    len(self._custom_routes),
                )
            return changed

    def _maybe_hot_reload(self) -> None:
        if self.auto_reload:
            self.reload_custom_if_changed()

    @property
    def metadata(self) -> list[TrackMeta]:
        with self._lock:
            return list(self._metadata)

    def __len__(self) -> int:
        with self._lock:
            self._maybe_hot_reload()
            return len(self._routes)

    def list_keys(self) -> list[str]:
        with self._lock:
            self._maybe_hot_reload()
            return sorted(self._routes.keys())

    def list_tracks(self) -> list[str]:
        """Alias for `list_keys()` used by CLI and Web UI."""
        return self.list_keys()

    def list_routes(self) -> list[TrackRoute]:
        with self._lock:
            self._maybe_hot_reload()
            return [self._routes[k] for k in sorted(self._routes.keys())]

    def get_metadata(self, name: str) -> TrackMeta | None:
        """Look up track metadata by English name, Chinese name, or track_lite."""
        if not name:
            return None
        key = name.strip()
        with self._lock:
            return (
                self._meta_by_en.get(key.lower())
                or self._meta_by_cn.get(key)
                or self._meta_by_lite.get(key)
            )

    def detect_track_from_text(
        self,
        text: str,
        *,
        locations: tuple[str, ...] | None = None,
    ) -> TrackMeta | None:
        """Match OCR loading-screen text against track metadata using location gating."""
        if not text:
            return None
        with self._lock:
            loc_pool = (
                locations
                if locations is not None
                else tuple({m.location for m in self._metadata if m.location})
            )
            has_location = any(loc in text for loc in loc_pool)
            for meta in self._metadata:
                token = meta.match_token
                if token and token in text and (not has_location or meta.location in text):
                    return meta
        return None

    def get_route(
        self,
        name: str,
        *,
        track_name_cn: str = "",
    ) -> TrackRoute | None:
        """Resolve a route by route key, English name, Chinese name, or track_lite.

        Custom overrides always take precedence over bundled routes, including
        Chinese-name custom overrides when `track_name_cn` is supplied.
        """
        with self._lock:
            self._maybe_hot_reload()
            candidates: list[str] = []
            if name:
                candidates.append(name.strip())
            if track_name_cn:
                candidates.append(track_name_cn.strip())

            # Check custom overrides first for both name and track_name_cn
            for cand in candidates:
                if cand in self._custom_routes:
                    return self._custom_routes[cand]
                lowered = cand.lower()
                for ckey, croute in self._custom_routes.items():
                    if ckey.lower() == lowered:
                        return croute

            # Direct match against merged routes and route-level Chinese names
            for cand in candidates:
                if cand in self._routes:
                    return self._routes[cand]
                matched_key = self._key_lower_index.get(cand.lower())
                if matched_key is not None:
                    return self._routes[matched_key]
                cn_key = self._cn_to_key.get(cand)
                if cn_key is not None and cn_key in self._routes:
                    return self._routes[cn_key]

            # Resolve via metadata (English <-> Chinese <-> track_lite)
            for cand in candidates:
                meta = self.get_metadata(cand)
                if meta is None:
                    continue
                for alias in (meta.tracken, meta.trackcn, meta.track_lite, *meta.aliases):
                    if not alias:
                        continue
                    if alias in self._routes:
                        return self._routes[alias]
                    matched_key = self._key_lower_index.get(alias.lower())
                    if matched_key is not None:
                        return self._routes[matched_key]
            return None

    def get_navigation(
        self,
        name: str,
        *,
        force_improve: bool = False,
        track_name_cn: str = "",
    ) -> tuple[list[ActionEvent] | None, TrackRoute | None]:
        """Return `(effective_actions, route)` for `name`, or `(None, None)`."""
        route = self.get_route(name, track_name_cn=track_name_cn)
        if route is None:
            return None, None
        return route.effective_actions(force_improve=force_improve), route

    def save_custom_route(
        self,
        key: str,
        raw_actions: Mapping[str, Any],
        *,
        need_improve: bool = False,
        filename: str | None = None,
    ) -> Path:
        """Validate and persist a custom edited route to `data/tracks/custom/<safe_name>.json`."""
        cleaned_key = key.strip()
        if not cleaned_key:
            raise ValueError("Route key must be a non-empty string")

        errors = self.validate_raw_record(cleaned_key, raw_actions)
        if errors:
            raise ValueError(f"Invalid custom route {cleaned_key!r}: {'; '.join(errors)}")

        sanitized_actions = _extract_raw_actions(raw_actions)
        self.custom_dir.mkdir(parents=True, exist_ok=True)
        stem = _sanitize_filename(filename or cleaned_key)
        if not stem.endswith(".json"):
            target = self.custom_dir / f"{stem}.json"
        else:
            target = self.custom_dir / stem

        payload = {
            "key": cleaned_key,
            "_source": f"custom:{target.name}",
            "need_improve": bool(need_improve),
            "actions": sanitized_actions,
        }
        tmp_path = target.with_suffix(".json.tmp")
        with tmp_path.open("w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp_path, target)

        with self._lock:
            self._load_custom_routes(force=True)
            self._rebuild_merged_index()
        return target

    @staticmethod
    def validate_raw_record(key: str, raw_record: Mapping[str, Any]) -> list[str]:
        """Validate all keys and action tokens in a raw route mapping."""
        errors: list[str] = []
        source_map: Mapping[str, Any] = (
            raw_record["actions"]
            if isinstance(raw_record.get("actions"), Mapping)
            else raw_record
        )
        metadata_keys = {
            "key",
            "source",
            "need_improve",
            "progress_unit",
            "trackcn",
            "track_name",
        }
        for action, tokens in source_map.items():
            if str(action).startswith("_") or action in metadata_keys:
                continue
            if action not in VALID_ACTIONS:
                errors.append(f"{key}: unknown action key {action!r}")
                continue
            if not isinstance(tokens, (list, tuple)):
                errors.append(f"{key}.{action}: expected list, got {type(tokens).__name__}")
                continue
            for token in tokens:
                if parse_action_token(action, token) is None:
                    errors.append(f"{key}.{action}: invalid token {token!r}")
        return errors

    def validate_all(self) -> dict[str, Any]:
        """Validate every route loaded in the repository.

        Returns a structured report dict with `valid`, `track_count`, `errors`,
        and per-track `by_track` error mapping.
        """
        with self._lock:
            self._maybe_hot_reload()
            by_track: dict[str, list[str]] = {}
            all_errors: list[str] = []
            for key, route in self._routes.items():
                errs = self.validate_raw_record(key, route.raw_actions)
                if errs:
                    by_track[key] = errs
                    all_errors.extend(errs)
            return {
                "valid": len(all_errors) == 0,
                "track_count": len(self._routes),
                "metadata_count": len(self._metadata),
                "custom_count": len(self._custom_routes),
                "errors": all_errors,
                "by_track": by_track,
            }
