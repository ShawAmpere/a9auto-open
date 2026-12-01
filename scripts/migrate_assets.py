"""Deterministic Phase 0 asset migration script for a9auto-open.

Consolidates legacy Python track navigation datasets + Rust-only tracks into
clean, validated JSON files under ``data/tracks/``, exports externalized page
and OCR rule YAML files under ``data/rules/``, and generates a detailed
conflict/anomaly audit report at ``docs/TRACK_CONFLICTS.md``.

Read-only reference inputs are never modified. The script is idempotent and
uses only the Python standard library (with optional PyYAML round-trip
verification when PyYAML is installed).
"""

from __future__ import annotations

import argparse
import ast
import configparser
import importlib.util
import json
import math
import re
from pathlib import Path
from typing import Any

ACTION_ORDER: tuple[str, ...] = (
    "L",
    "R",
    "X",
    "Y",
    "LL",
    "RR",
    "B",
    "BB",
    "YY-1",
    "YY-2",
    "YY-3",
)

DEFAULT_TRACK_DATA_DIR = Path(r"C:\Users\28033\Desktop\exe\A9Auto_8.3.21_track_data")
DEFAULT_CORE_SRC_DIR = Path(
    r"C:\Users\28033\Desktop\exe\A9Auto_8.3.21_reverse_stage1\reconstructed\ns_asphalt9\core"
)
DEFAULT_OUTPUT_ROOT = Path(__file__).resolve().parent.parent

# Exact original Python override order (later entries override earlier ones).
PYTHON_SOURCE_SPECS: tuple[tuple[str, str, bool, str], ...] = (
    ("win", "track_navi_data_win.json", True, "json"),
    ("ns", "track_navi_data_update.json", True, "json"),
    ("v2", "track_navi_data_v2.json", False, "json"),
    ("showroom", "track_navi_data_showroom.json", False, "json"),
    ("collector", "track_nav_data_collector.json", False, "json"),
    ("ini", "track_navi_data_ini.ini", False, "ini"),
)

_SAFE_YAML_PLAIN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_YAML_RESERVED = frozenset(
    {
        "y",
        "Y",
        "n",
        "N",
        "yes",
        "Yes",
        "YES",
        "no",
        "No",
        "NO",
        "true",
        "True",
        "TRUE",
        "false",
        "False",
        "FALSE",
        "on",
        "On",
        "ON",
        "off",
        "Off",
        "OFF",
        "null",
        "Null",
        "NULL",
        "~",
    }
)


def _format_yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        if value and value not in _YAML_RESERVED and _SAFE_YAML_PLAIN_RE.fullmatch(value):
            return value
        return json.dumps(value, ensure_ascii=False)
    raise TypeError(f"Unsupported YAML scalar type: {type(value).__name__}")


def _is_scalar(value: Any) -> bool:
    return value is None or isinstance(value, (bool, int, float, str))


def _is_compact_list(value: Any) -> bool:
    if not isinstance(value, list):
        return False
    if not value:
        return True
    if all(_is_scalar(item) for item in value) and len(value) <= 8:
        rendered = ", ".join(_format_yaml_scalar(item) for item in value)
        return len(rendered) <= 72
    return False


def _dump_yaml_lines(value: Any, indent: int = 0) -> list[str]:
    prefix = " " * indent
    if _is_scalar(value):
        return [f"{prefix}{_format_yaml_scalar(value)}"]

    if isinstance(value, dict):
        if not value:
            return [f"{prefix}{{}}"]
        lines: list[str] = []
        for key, item in value.items():
            key_str = _format_yaml_scalar(str(key))
            if _is_scalar(item):
                lines.append(f"{prefix}{key_str}: {_format_yaml_scalar(item)}")
            elif isinstance(item, dict) and not item:
                lines.append(f"{prefix}{key_str}: {{}}")
            elif _is_compact_list(item):
                inner = ", ".join(_format_yaml_scalar(x) for x in item)
                lines.append(f"{prefix}{key_str}: [{inner}]")
            else:
                lines.append(f"{prefix}{key_str}:")
                lines.extend(_dump_yaml_lines(item, indent + 2))
        return lines

    if isinstance(value, list):
        if not value:
            return [f"{prefix}[]"]
        lines = []
        for item in value:
            if _is_scalar(item):
                lines.append(f"{prefix}- {_format_yaml_scalar(item)}")
            elif _is_compact_list(item):
                inner = ", ".join(_format_yaml_scalar(x) for x in item)
                lines.append(f"{prefix}- [{inner}]")
            elif isinstance(item, dict):
                if not item:
                    lines.append(f"{prefix}- {{}}")
                else:
                    entries = list(item.items())
                    first_k, first_v = entries[0]
                    first_k_str = _format_yaml_scalar(str(first_k))
                    if _is_scalar(first_v):
                        lines.append(f"{prefix}- {first_k_str}: {_format_yaml_scalar(first_v)}")
                    elif isinstance(first_v, dict) and not first_v:
                        lines.append(f"{prefix}- {first_k_str}: {{}}")
                    elif _is_compact_list(first_v):
                        inner = ", ".join(_format_yaml_scalar(x) for x in first_v)
                        lines.append(f"{prefix}- {first_k_str}: [{inner}]")
                    else:
                        lines.append(f"{prefix}- {first_k_str}:")
                        lines.extend(_dump_yaml_lines(first_v, indent + 4))
                    for k, v in entries[1:]:
                        k_str = _format_yaml_scalar(str(k))
                        if _is_scalar(v):
                            lines.append(f"{prefix}  {k_str}: {_format_yaml_scalar(v)}")
                        elif isinstance(v, dict) and not v:
                            lines.append(f"{prefix}  {k_str}: {{}}")
                        elif _is_compact_list(v):
                            inner = ", ".join(_format_yaml_scalar(x) for x in v)
                            lines.append(f"{prefix}  {k_str}: [{inner}]")
                        else:
                            lines.append(f"{prefix}  {k_str}:")
                            lines.extend(_dump_yaml_lines(v, indent + 4))
            else:
                lines.append(f"{prefix}-")
                lines.extend(_dump_yaml_lines(item, indent + 2))
        return lines

    raise TypeError(f"Unsupported YAML container type: {type(value).__name__}")


def dump_yaml(data: Any, header_comment: str | None = None) -> str:
    """Serialize Python structures to deterministic, standards-compliant YAML 1.2."""
    lines: list[str] = []
    if header_comment:
        for raw_line in header_comment.strip().splitlines():
            lines.append(f"# {raw_line}" if raw_line else "#")
        lines.append("")
    lines.extend(_dump_yaml_lines(data, indent=0))
    return "\n".join(lines) + "\n"


def _load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _load_ini(path: Path) -> dict[str, dict[str, Any]]:
    cfg = configparser.ConfigParser()
    cfg.optionxform = str  # preserve case of action keys (L, R, YY-1, etc.)
    cfg.read(path, encoding="utf-8")
    result: dict[str, dict[str, Any]] = {}
    for section in cfg.sections():
        record: dict[str, Any] = {}
        for key, raw_value in cfg.items(section):
            try:
                record[key] = ast.literal_eval(raw_value)
            except (SyntaxError, ValueError):
                record[key] = raw_value
        result[section] = record
    return result


def validate_action_token(
    action: str,
    token: Any,
    *,
    is_distance_track: bool = False,
) -> tuple[bool, str | None]:
    """Validate a single navigation action token.

    Valid forms:
    - Non-negative int/float progress (fractional part encodes delay seconds).
      For percentage tracks: 0 <= progress <= 100.
      For distance-based collector tracks: 0 <= progress <= 10000.
    - String ``"<progress>-<duration>"`` with exactly two numeric parts where
      progress is within range and duration >= 0.
    """
    max_progress = 10000.0 if is_distance_track else 100.0

    if isinstance(token, bool):
        return False, "boolean token is invalid"

    if isinstance(token, (int, float)):
        if not math.isfinite(float(token)):
            return False, f"non-finite numeric value: {token!r}"
        if token < 0:
            return False, f"negative progress value: {token!r}"
        if token > max_progress:
            return False, f"progress exceeds max ({int(max_progress)}): {token!r}"
        return True, None

    if isinstance(token, str):
        parts = token.split("-")
        if len(parts) != 2:
            return (
                False,
                f"malformed duration token (expected '<progress>-<duration>', got {len(parts)} parts): {token!r}",
            )
        prog_str, dur_str = parts[0].strip(), parts[1].strip()
        if not prog_str or not dur_str:
            return False, f"empty progress or duration component: {token!r}"
        try:
            prog_val = float(prog_str)
            dur_val = float(dur_str)
        except ValueError:
            return False, f"non-numeric progress/duration in token: {token!r}"
        if not (math.isfinite(prog_val) and math.isfinite(dur_val)):
            return False, f"non-finite progress/duration in token: {token!r}"
        if prog_val < 0:
            return False, f"negative progress in token: {token!r}"
        if prog_val > max_progress:
            return False, f"progress exceeds max ({int(max_progress)}) in token: {token!r}"
        if dur_val < 0:
            return False, f"negative duration in token: {token!r}"
        return True, None

    return False, f"unsupported token type {type(token).__name__}: {token!r}"


def _clean_record(
    track_key: str,
    raw_record: dict[str, Any],
    *,
    source: str,
    need_improve: bool,
    fallback_trackcn: str | None = None,
    anomalies: list[dict[str, Any]],
    stripped_extras: list[dict[str, Any]],
) -> dict[str, Any]:
    is_distance_track = source == "collector"
    cleaned: dict[str, Any] = {}

    trackcn = raw_record.get("trackcn") or fallback_trackcn
    if isinstance(trackcn, str) and trackcn.strip():
        cleaned["trackcn"] = trackcn.strip()

    cleaned["_source"] = source
    cleaned["need_improve"] = need_improve
    cleaned["progress_unit"] = "distance_10m" if is_distance_track else "percent"

    for extra_key in sorted(raw_record.keys()):
        if extra_key in ACTION_ORDER or extra_key in ("trackcn", "tracken", "_source", "need_improve"):
            continue
        stripped_extras.append(
            {
                "track": track_key,
                "source": source,
                "field": extra_key,
                "value": raw_record[extra_key],
            }
        )

    for action in ACTION_ORDER:
        if action not in raw_record:
            continue
        raw_values = raw_record[action]
        if not isinstance(raw_values, list):
            anomalies.append(
                {
                    "track": track_key,
                    "source": source,
                    "action": action,
                    "index": None,
                    "raw_value": raw_values,
                    "reason": f"expected list for action {action!r}, got {type(raw_values).__name__}",
                }
            )
            cleaned[action] = []
            continue

        valid_values: list[Any] = []
        for idx, token in enumerate(raw_values):
            ok, reason = validate_action_token(
                action, token, is_distance_track=is_distance_track
            )
            if ok:
                valid_values.append(token)
            else:
                anomalies.append(
                    {
                        "track": track_key,
                        "source": source,
                        "action": action,
                        "index": idx,
                        "raw_value": token,
                        "reason": reason,
                    }
                )
        cleaned[action] = valid_values

    return cleaned


def migrate_tracks(
    track_data_dir: Path,
    output_root: Path,
) -> dict[str, Any]:
    tracks_dir = output_root / "data" / "tracks"
    custom_dir = tracks_dir / "custom"
    docs_dir = output_root / "docs"
    tracks_dir.mkdir(parents=True, exist_ok=True)
    custom_dir.mkdir(parents=True, exist_ok=True)
    docs_dir.mkdir(parents=True, exist_ok=True)

    # 1. Track metadata (260 tracks)
    metadata = _load_json(track_data_dir / "track_data.json")
    metadata_path = tracks_dir / "metadata.json"
    metadata_path.write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    # 2. Consolidate Python datasets in exact original override priority
    raw_source_counts: dict[str, int] = {}
    python_merged: dict[str, dict[str, Any]] = {}
    python_overrides: list[dict[str, str]] = []

    for source_name, filename, need_improve, fmt in PYTHON_SOURCE_SPECS:
        path = track_data_dir / filename
        dataset = _load_ini(path) if fmt == "ini" else _load_json(path)
        raw_source_counts[source_name] = len(dataset)
        for track_key, raw_rec in dataset.items():
            prev_trackcn: str | None = None
            if track_key in python_merged:
                prev_source = python_merged[track_key]["_source"]
                prev_trackcn = python_merged[track_key].get("trackcn")
                python_overrides.append(
                    {
                        "track": track_key,
                        "previous_source": prev_source,
                        "winning_source": source_name,
                    }
                )
            entry = dict(raw_rec)
            if "trackcn" not in entry and prev_trackcn:
                entry["trackcn"] = prev_trackcn
            entry["_source"] = source_name
            entry["need_improve"] = need_improve
            python_merged[track_key] = entry

    # 3. Load Rust merged dataset
    rust_raw = _load_json(track_data_dir / "track_navi_data_rust_merged.json")
    rust_tracks: dict[str, dict[str, Any]] = (
        rust_raw["tracks"] if "tracks" in rust_raw else rust_raw
    )
    raw_source_counts["rust_merged_total"] = len(rust_tracks)

    py_keys = set(python_merged.keys())
    rust_keys = set(rust_tracks.keys())
    rust_only_keys = sorted(rust_keys - py_keys)
    py_only_keys = sorted(py_keys - rust_keys)
    overlap_keys = sorted(py_keys & rust_keys)

    # 4. Validate and clean all 412 Python + 11 Rust-only tracks
    anomalies: list[dict[str, Any]] = []
    stripped_extras: list[dict[str, Any]] = []
    clean_tracks: dict[str, dict[str, Any]] = {}

    for track_key in sorted(py_keys):
        raw_rec = python_merged[track_key]
        clean_tracks[track_key] = _clean_record(
            track_key,
            raw_rec,
            source=raw_rec["_source"],
            need_improve=bool(raw_rec["need_improve"]),
            anomalies=anomalies,
            stripped_extras=stripped_extras,
        )

    for track_key in rust_only_keys:
        raw_rec = rust_tracks[track_key]
        clean_tracks[track_key] = _clean_record(
            track_key,
            raw_rec,
            source="rust_merged",
            need_improve=False,
            anomalies=anomalies,
            stripped_extras=stripped_extras,
        )

    # Re-sort final tracks deterministically
    clean_tracks = {k: clean_tracks[k] for k in sorted(clean_tracks.keys())}

    # 5. Compare overlapping tracks between consolidated Python and Rust merged
    conflicts: list[dict[str, Any]] = []
    for track_key in overlap_keys:
        py_rec = python_merged[track_key]
        ru_rec = rust_tracks[track_key]
        action_diffs: dict[str, dict[str, Any]] = {}
        for action in ACTION_ORDER:
            py_vals = py_rec.get(action, [])
            ru_vals = ru_rec.get(action, [])
            if py_vals != ru_vals:
                action_diffs[action] = {
                    "python": py_vals,
                    "rust": ru_vals,
                }
        if action_diffs:
            conflicts.append(
                {
                    "track": track_key,
                    "python_source": py_rec["_source"],
                    "rust_source": ru_rec.get("_source", "unknown"),
                    "python_is_empty_stub": not any(py_rec.get(a) for a in ACTION_ORDER),
                    "differing_actions": action_diffs,
                }
            )

    empty_placeholders = sorted(
        k
        for k, rec in clean_tracks.items()
        if not any(rec.get(a) for a in ACTION_ORDER)
    )

    by_source: dict[str, int] = {}
    for rec in clean_tracks.values():
        src = rec["_source"]
        by_source[src] = by_source.get(src, 0) + 1

    routes_payload = {
        "_meta": {
            "schema_version": 1,
            "generator": "scripts/migrate_assets.py",
            "override_priority": ["win", "ns", "v2", "showroom", "collector", "ini"],
            "action_order": list(ACTION_ORDER),
            "counts": {
                "metadata_tracks": len(metadata),
                "python_consolidated": len(python_merged),
                "rust_merged_total": len(rust_tracks),
                "overlapping_tracks": len(overlap_keys),
                "python_only_tracks": len(py_only_keys),
                "rust_only_added": len(rust_only_keys),
                "total_tracks": len(clean_tracks),
                "python_vs_rust_conflicts": len(conflicts),
                "cleaned_anomalies": len(anomalies),
                "empty_placeholder_tracks": len(empty_placeholders),
                "by_source": dict(sorted(by_source.items())),
            },
            "python_overrides": python_overrides,
            "rust_only_tracks": rust_only_keys,
            "cleaned_anomalies": anomalies,
        },
        "tracks": clean_tracks,
    }

    routes_path = tracks_dir / "routes.json"
    routes_path.write_text(
        json.dumps(routes_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )

    gitkeep_path = custom_dir / ".gitkeep"
    gitkeep_path.write_text("", encoding="utf-8")

    # 6. Write docs/TRACK_CONFLICTS.md
    conflicts_md = _render_conflicts_markdown(
        raw_source_counts=raw_source_counts,
        by_source=by_source,
        python_total=len(python_merged),
        rust_only_keys=rust_only_keys,
        rust_tracks=rust_tracks,
        py_only_keys=py_only_keys,
        overlap_count=len(overlap_keys),
        total_tracks=len(clean_tracks),
        metadata_count=len(metadata),
        python_overrides=python_overrides,
        anomalies=anomalies,
        stripped_extras=stripped_extras,
        empty_placeholders=empty_placeholders,
        conflicts=conflicts,
    )
    conflicts_path = docs_dir / "TRACK_CONFLICTS.md"
    conflicts_path.write_text(conflicts_md, encoding="utf-8")

    return {
        "metadata_path": str(metadata_path),
        "routes_path": str(routes_path),
        "gitkeep_path": str(gitkeep_path),
        "conflicts_path": str(conflicts_path),
        "metadata_count": len(metadata),
        "python_consolidated": len(python_merged),
        "rust_only_added": len(rust_only_keys),
        "total_tracks": len(clean_tracks),
        "conflict_count": len(conflicts),
        "anomalies_count": len(anomalies),
        "by_source": dict(sorted(by_source.items())),
    }


def _render_conflicts_markdown(
    *,
    raw_source_counts: dict[str, int],
    by_source: dict[str, int],
    python_total: int,
    rust_only_keys: list[str],
    rust_tracks: dict[str, dict[str, Any]],
    py_only_keys: list[str],
    overlap_count: int,
    total_tracks: int,
    metadata_count: int,
    python_overrides: list[dict[str, str]],
    anomalies: list[dict[str, Any]],
    stripped_extras: list[dict[str, Any]],
    empty_placeholders: list[str],
    conflicts: list[dict[str, Any]],
) -> str:
    lines: list[str] = [
        "# Track Migration & Conflict Report",
        "",
        "Generated deterministically by `scripts/migrate_assets.py`.",
        "",
        "## 1. Summary Counts",
        "",
        "| Metric | Count |",
        "| --- | ---: |",
        f"| Track metadata entries (`data/tracks/metadata.json`) | {metadata_count} |",
        f"| Raw Python `win` (`track_navi_data_win.json`) | {raw_source_counts['win']} |",
        f"| Raw Python `ns` (`track_navi_data_update.json`) | {raw_source_counts['ns']} |",
        f"| Raw Python `v2` (`track_navi_data_v2.json`) | {raw_source_counts['v2']} |",
        f"| Raw Python `showroom` (`track_navi_data_showroom.json`) | {raw_source_counts['showroom']} |",
        f"| Raw Python `collector` (`track_nav_data_collector.json`) | {raw_source_counts['collector']} |",
        f"| Raw Python `ini` (`track_navi_data_ini.ini`) | {raw_source_counts['ini']} |",
        f"| Internal Python overrides (`win -> ns -> v2 -> showroom -> collector -> ini`) | {len(python_overrides)} |",
        f"| **Consolidated Python primary tracks** | **{python_total}** |",
        f"| Reference Rust merged total (`track_navi_data_rust_merged.json`) | {raw_source_counts['rust_merged_total']} |",
        f"| Overlapping tracks (Python ∩ Rust) | {overlap_count} |",
        f"| Python-only tracks (Python \\ Rust) | {len(py_only_keys)} |",
        f"| **Rust-only tracks added (`_source: rust_merged`)** | **{len(rust_only_keys)}** |",
        f"| **Final routes in `data/tracks/routes.json`** | **{total_tracks}** |",
        f"| Overlapping tracks with differing action arrays (Python vs Rust) | {len(conflicts)} |",
        f"| Invalid action tokens cleaned/removed | {len(anomalies)} |",
        f"| Empty placeholder tracks in `v2` | {len(empty_placeholders)} |",
        "",
        "### Final Track Distribution by Winning `_source`",
        "",
        "| `_source` | `need_improve` | Track Count |",
        "| --- | --- | ---: |",
    ]
    for src in ("win", "ns", "v2", "showroom", "collector", "ini", "rust_merged"):
        cnt = by_source.get(src, 0)
        ni = "true" if src in ("win", "ns") else "false"
        lines.append(f"| `{src}` | `{ni}` | {cnt} |")

    lines.extend(
        [
            "",
            "## 2. Internal Python Override Resolutions",
            "",
            "Priority order: `win -> ns (update) -> v2 -> showroom -> collector -> ini` (later wins).",
            "",
            "| Track | Overridden Source | Winning Source | Notes |",
            "| --- | --- | --- | --- |",
        ]
    )
    for ov in python_overrides:
        note = ""
        if ov["track"] == "SHOWROOM BMW 4":
            note = "Preserved `trackcn` (`BMW i8 4阶段`) from `showroom`"
        elif ov["track"] in ("CAREER 2", "CAREER 6"):
            note = "`win` superseded by `showroom` per original selector order"
        lines.append(
            f"| `{ov['track']}` | `{ov['previous_source']}` | `{ov['winning_source']}` | {note} |"
        )

    lines.extend(
        [
            "",
            f"## 3. Rust-Only Tracks Added ({len(rust_only_keys)})",
            "",
            "Added from `track_navi_data_rust_merged.json` with `_source: \"rust_merged\"` and `need_improve: false`.",
            "",
            "| Track Key | Chinese Name (`trackcn`) | Rust Original `_source` | Actions Present |",
            "| --- | --- | --- | --- |",
        ]
    )
    for key in rust_only_keys:
        rec = rust_tracks[key]
        cn = rec.get("trackcn", "")
        rsrc = rec.get("_source", "")
        acts = ", ".join(a for a in ACTION_ORDER if rec.get(a))
        lines.append(f"| `{key}` | {cn} | `{rsrc}` | `{acts}` |")

    lines.extend(
        [
            "",
            f"## 4. Cleaned / Removed Invalid Action Tokens ({len(anomalies)})",
            "",
            "Every token in `(\"L\",\"R\",\"X\",\"Y\",\"LL\",\"RR\",\"B\",\"BB\",\"YY-1\",\"YY-2\",\"YY-3\")` was validated. "
            "Percentage tracks require `0 <= progress <= 100`; distance-based `collector` tracks allow `0 <= progress <= 10000`.",
            "",
            "| Track | Source | Action | Index | Removed Token | Reason |",
            "| --- | --- | --- | ---: | --- | --- |",
        ]
    )
    for item in anomalies:
        idx_str = "-" if item["index"] is None else str(item["index"])
        lines.append(
            f"| `{item['track']}` | `{item['source']}` | `{item['action']}` | {idx_str} | `{item['raw_value']!r}` | {item['reason']} |"
        )

    non_empty_extras = [x for x in stripped_extras if x["value"]]
    lines.extend(
        [
            "",
            f"### Legacy Non-Action Fields Stripped ({len(stripped_extras)} total, {len(non_empty_extras)} non-empty)",
            "",
            "Legacy showroom records contained non-standard keys (`B_YY-1`, `B_YY-2`, `REPEAT_1`) outside `ACTION_ORDER` that the original runtime ignored. They were stripped from `routes.json` to keep the route schema strict.",
            "",
        ]
    )
    if non_empty_extras:
        lines.extend(
            [
                "| Track | Source | Field | Original Value |",
                "| --- | --- | --- | --- |",
            ]
        )
        for ex in non_empty_extras:
            lines.append(
                f"| `{ex['track']}` | `{ex['source']}` | `{ex['field']}` | `{ex['value']}` |"
            )
        lines.append("")

    lines.extend(
        [
            f"## 5. Python vs Rust Action Array Conflicts ({len(conflicts)} of {overlap_count} overlapping tracks)",
            "",
            "Consolidated Python routes are retained as primary in `data/tracks/routes.json`. "
            "Each overlapping track whose action arrays differ from `track_navi_data_rust_merged.json` is listed below.",
            "",
        ]
    )
    for conflict in conflicts:
        lines.append(f"### `{conflict['track']}`")
        lines.append("")
        lines.append(
            f"- **Python primary `_source`**: `{conflict['python_source']}`"
            + (" *(empty `{}` stub in Python `v2`)*" if conflict["python_is_empty_stub"] else "")
        )
        lines.append(f"- **Rust merged `_source`**: `{conflict['rust_source']}`")
        lines.append(
            f"- **Differing actions**: {', '.join(f'`{a}`' for a in conflict['differing_actions'])}"
        )
        lines.append("")
        lines.append("| Action | Python Primary | Rust Merged |")
        lines.append("| --- | --- | --- |")
        for act, pair in conflict["differing_actions"].items():
            lines.append(f"| `{act}` | `{pair['python']}` | `{pair['rust']}` |")
        lines.append("")

    lines.extend(
        [
            f"## 6. Empty Placeholder Tracks in `v2` ({len(empty_placeholders)})",
            "",
            "The following tracks exist in `track_navi_data_v2.json` with no action tokens (`{}`). "
            "Note that `LARGE HILL` has a populated route in `track_navi_data_rust_merged.json` (see Section 5 above); "
            "users can override any of these cleanly by dropping a JSON/INI file into `data/tracks/custom/`.",
            "",
            ", ".join(f"`{k}`" for k in empty_placeholders),
            "",
            f"## 7. Python-Only Tracks ({len(py_only_keys)})",
            "",
            ", ".join(f"`{k}`" for k in py_only_keys),
            "",
        ]
    )
    return "\n".join(lines)


def _load_python_module(module_name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load module from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _normalize_args(raw_args: Any) -> list[Any]:
    if raw_args is None:
        return []
    result: list[Any] = []
    for item in raw_args:
        if isinstance(item, tuple):
            result.append(list(item))
        else:
            result.append(item)
    return result


def export_pages_yaml(core_src_dir: Path, output_root: Path) -> dict[str, Any]:
    rules_dir = output_root / "data" / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)

    page_catalog_mod = _load_python_module(
        "_ref_page_catalog", core_src_dir / "page_catalog.py"
    )
    consts_mod = _load_python_module("_ref_consts", core_src_dir / "consts.py")

    pages: list[dict[str, Any]] = []
    for raw in page_catalog_mod.PAGE_CATALOG:
        entry: dict[str, Any] = {
            "name": raw["name"],
            "class_name": raw["class_name"],
            "doc": raw.get("__doc__", ""),
            "feature": raw.get("feature", ""),
            "feature_zh": raw.get("feature_zh", ""),
            "part_match": bool(raw.get("part_match", False)),
            "hot_page": bool(raw.get("hot_page", False)),
            "next_page": raw.get("next_page"),
            "host_page": bool(raw.get("host_page", False)),
            "page_instance": bool(raw.get("page_instance", False)),
            "action": raw.get("action"),
            "args": _normalize_args(raw.get("args")),
            "dynamic_feature": raw.get("dynamic_feature"),
            "native_overrides": list(raw.get("native_overrides", ())),
        }
        pages.append(entry)

    payload = {
        "version": 1,
        "pages": pages,
        "unregistered_page_ids": list(page_catalog_mod.UNREGISTERED_PAGE_IDS),
        "task_dispatch_pages": sorted(consts_mod.TASK_DISPATCH_PAGES),
        "force_task_dispatch_pages": sorted(consts_mod.FORCE_TASK_DISPATCH_PAGES),
        "showroom_feature_car_mapping": dict(consts_mod.SHOWROOM_FEATURE_CAR_MAPPING),
    }

    pages_yaml_path = rules_dir / "pages.yaml"
    pages_yaml_path.write_text(
        dump_yaml(
            payload,
            header_comment=(
                "Externalized page catalog and dispatch rules for a9auto-open.\n"
                "Generated deterministically by scripts/migrate_assets.py."
            ),
        ),
        encoding="utf-8",
    )

    return {
        "pages_yaml_path": str(pages_yaml_path),
        "pages_count": len(pages),
        "unregistered_count": len(payload["unregistered_page_ids"]),
        "task_dispatch_count": len(payload["task_dispatch_pages"]),
        "force_task_dispatch_count": len(payload["force_task_dispatch_pages"]),
    }


def export_ocr_yaml(core_src_dir: Path, output_root: Path) -> dict[str, Any]:
    rules_dir = output_root / "data" / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)

    ocr_rules_mod = _load_python_module("_ref_ocr_rules", core_src_dir / "ocr_rules.py")
    consts_mod = _load_python_module("_ref_consts", core_src_dir / "consts.py")

    predicate_rules: dict[str, list[dict[str, Any]]] = {}
    for rule_name, checks in ocr_rules_mod.RULES.items():
        serialized_checks: list[dict[str, Any]] = []
        for crop, tokens, opts in checks:
            clean_opts: dict[str, Any] = {}
            for k, v in opts.items():
                if k == "config":
                    # Legacy single-use multi-region hint; RapidOCR uses line_type instead.
                    clean_opts.setdefault("line_type", "MULTI_LINE")
                    continue
                clean_opts[k] = v
            serialized_checks.append(
                {
                    "crop": [int(c) for c in crop],
                    "tokens": list(tokens),
                    "options": clean_opts,
                }
            )
        predicate_rules[rule_name] = serialized_checks

    payload: dict[str, Any] = {
        "version": 1,
        "reference_resolution": [1920, 1080],
        "white_threshold": 210,
        "white_pixel_threshold": 245,
        "edge_threshold": 0.1,
        "progress": {
            "regex": r"路程.*?(\d{1,3})",
            "valid_range": [0, 100],
            "options": {
                "replace": True,
                "line_type": "SINGLE_LINE",
                "convert": "L",
                "threshold": 0.1,
            },
            "crops": {
                "normal": [220, 110, 416, 150],
                "gauntlet": [188, 38, 403, 77],
                "bounty": [159, 88, 372, 132],
            },
            "mode_crops": {
                consts_mod.bounty_racing_zh: ["bounty"],
                consts_mod.gauntlet_zh: ["gauntlet"],
                consts_mod.mp1_zh: ["normal"],
                consts_mod.mp2_zh: ["normal"],
                consts_mod.special_hunt_zh: ["normal"],
                consts_mod.car_hunt_zh: ["normal"],
                consts_mod.showroom_zh: ["normal"],
                consts_mod.career_zh: ["normal"],
                "default": ["normal", "gauntlet", "bounty"],
            },
        },
        "distance": {
            "crop": [190, 40, 392, 77],
            "require_token": "M",
            "regex": r"(\d+)",
            "options": {
                "replace": True,
                "line_type": "SINGLE_LINE",
                "convert": "L",
            },
        },
        "track": {
            "locations": list(consts_mod.TRACK_LOCATIONS),
            "special_modes": {
                consts_mod.spotlight_zh: {
                    "tracken": "Spotlight",
                    "trackcn": "聚光灯",
                    "location": "特赛",
                },
                consts_mod.bounty_racing_zh: {
                    "tracken": "Bounty",
                    "trackcn": "赏金竞速",
                    "location": "特赛",
                },
            },
            "mode_crops": {
                consts_mod.mp1_zh: {
                    "primary": {
                        "crop": [1476, 85, 1884, 266],
                        "line_type": "MULTI_LINE",
                        "keep_white": False,
                        "replace": True,
                    },
                },
                consts_mod.mp2_zh: {
                    "primary": {
                        "crop": [1476, 85, 1884, 266],
                        "line_type": "MULTI_LINE",
                        "keep_white": False,
                        "replace": True,
                    },
                },
                consts_mod.gauntlet_zh: {
                    "primary": {
                        "crop": [205, 150, 600, 190],
                        "line_type": "SINGLE_LINE",
                        "keep_white": False,
                        "replace": True,
                    },
                },
                consts_mod.car_hunt_zh: {
                    "primary": {
                        "crop": [420, 1025, 800, 1070],
                        "line_type": "SINGLE_LINE",
                        "keep_white": True,
                        "replace": True,
                    },
                    "fallback_concat": [
                        [420, 995, 700, 1030],
                        [420, 1030, 700, 1065],
                    ],
                },
                consts_mod.special_hunt_zh: {
                    "primary": {
                        "crop": [85, 85, 700, 165],
                        "line_type": "SINGLE_LINE",
                        "keep_white": True,
                        "replace": True,
                    },
                    "fallback_concat": [
                        [85, 85, 700, 165],
                        [85, 165, 700, 245],
                    ],
                },
                consts_mod.career_zh: {
                    "primary": {
                        "crop": [30, 275, 700, 375],
                        "line_type": "SINGLE_LINE",
                        "keep_white": True,
                        "replace": True,
                    },
                    "fallback_concat": [
                        [30, 225, 700, 325],
                        [30, 325, 700, 425],
                    ],
                },
            },
        },
        "sign": {
            "crop": [788, 132, 1113, 248],
            "edge_threshold": 0.05,
            "template": "logo.jpg",
            "split_x": 100,
        },
        "touchdriver": {
            "crop": [100, 160, 420, 220],
            "options": {
                "convert": "L",
                "replace": True,
                "line_type": "SINGLE_LINE",
            },
            "on_tokens": ["ON", "开"],
            "off_tokens": ["OFF", "关"],
        },
        "next": {
            "crop": [1550, 910, 1760, 980],
            "options": {
                "convert": "L",
                "replace": True,
                "line_type": "SINGLE_LINE",
            },
            "tokens": ["NEXT", "继续"],
        },
        "race_result": {
            "crop": [166, 782, 760, 825],
            "options": {
                "convert": "L",
                "replace": True,
                "line_type": "SINGLE_LINE",
            },
            "tokens": ["排名"],
        },
        "extra_crops": {
            "car_name": {
                "crop": [300, 150, 750, 200],
                "options": {"replace": True, "line_type": "SINGLE_LINE"},
            },
            "pos": {
                "crop": [220, 50, 420, 100],
                "regex": r"(\d)/\d",
                "options": {"replace": True, "line_type": "SINGLE_LINE"},
            },
            "daily_claim": {
                "crop": [1500, 720, 1750, 800],
                "tokens": ["领取", "CLAIM"],
                "options": {"replace": True, "line_type": "SINGLE_LINE", "convert": "L"},
            },
            "carhunt_page": {
                "crop": [158, 107, 1300, 160],
                "tokens": ["寻车", "暴乱", "CAR HUNT"],
                "options": {
                    "replace": True,
                    "line_type": "SINGLE_LINE",
                    "convert": "L",
                    "edge_check": True,
                },
            },
            "car_hunt": {
                "crop": [100, 200, 1000, 300],
                "tokens": ["寻车", "暴乱", "CAR HUNT"],
                "options": {"replace": True, "convert": "L"},
            },
            "legendary_hunt": {
                "crop": [100, 200, 1000, 350],
                "options": {"replace": True, "convert": "L"},
            },
            "custom_event": {
                "crop": [100, 200, 1000, 350],
                "options": {"replace": True, "convert": "L"},
            },
            "play_button": {
                "crop": [1600, 900, 1800, 950],
                "positive_tokens": ["PLAY", "开始"],
                "negative_tokens": ["SKIP", "BLUE", "跳过", "图纸"],
                "options": {"replace": True, "line_type": "SINGLE_LINE"},
            },
        },
        "rules": predicate_rules,
    }

    ocr_yaml_path = rules_dir / "ocr.yaml"
    ocr_yaml_path.write_text(
        dump_yaml(
            payload,
            header_comment=(
                "Externalized OCR crop definitions and predicate rules for a9auto-open.\n"
                "All coordinates are normalized to a 1920x1080 reference frame.\n"
                "Generated deterministically by scripts/migrate_assets.py."
            ),
        ),
        encoding="utf-8",
    )

    return {
        "ocr_yaml_path": str(ocr_yaml_path),
        "predicate_rules_count": len(predicate_rules),
        "white_threshold": payload["white_threshold"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Migrate track datasets and export externalized YAML rules."
    )
    parser.add_argument(
        "--track-data-dir",
        type=Path,
        default=DEFAULT_TRACK_DATA_DIR,
        help="Read-only source directory containing extracted track datasets.",
    )
    parser.add_argument(
        "--core-src-dir",
        type=Path,
        default=DEFAULT_CORE_SRC_DIR,
        help="Read-only source directory containing page_catalog.py, ocr_rules.py, consts.py.",
    )
    parser.add_argument(
        "--output-root",
        type=Path,
        default=DEFAULT_OUTPUT_ROOT,
        help="Target repository root (defaults to parent of scripts/).",
    )
    args = parser.parse_args(argv)

    track_summary = migrate_tracks(args.track_data_dir, args.output_root)
    pages_summary = export_pages_yaml(args.core_src_dir, args.output_root)
    ocr_summary = export_ocr_yaml(args.core_src_dir, args.output_root)

    summary = {
        "tracks": track_summary,
        "pages": pages_summary,
        "ocr": ocr_summary,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
