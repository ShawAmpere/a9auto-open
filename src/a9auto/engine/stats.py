"""Pure local JSONL statistics store replacing legacy cloud online_tracker."""

from __future__ import annotations

import json
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

from a9auto.domain.models import RaceResult


class LocalStatsStore:
    """Append-only local JSONL store (`logs/stats.jsonl`) with Web UI summary aggregation."""

    def __init__(self, path: str | Path = "logs/stats.jsonl") -> None:
        self.path = Path(path)
        self._lock = threading.RLock()

    def _append(self, record: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    def record_race(self, result: RaceResult) -> dict[str, Any]:
        """Persist a completed or interrupted race result."""
        payload = result.to_dict()
        payload["type"] = "race"
        payload.setdefault("timestamp", result.ended_at or time.time())
        return self._append(payload)

    def record_unsupported_track(
        self,
        track_key: str,
        *,
        mode: str = "",
        track_name_cn: str = "",
        ocr_text: str = "",
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Record an unrecognized or unsupported track occurrence."""
        return self._append(
            {
                "type": "unsupported_track",
                "timestamp": time.time() if timestamp is None else float(timestamp),
                "track_key": track_key,
                "track_name_cn": track_name_cn,
                "mode": mode,
                "ocr_text": ocr_text,
            }
        )

    def record_restart(
        self,
        reason: str = "",
        *,
        mode: str = "",
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Record a game restart event."""
        return self._append(
            {
                "type": "restart",
                "timestamp": time.time() if timestamp is None else float(timestamp),
                "reason": reason,
                "mode": mode,
            }
        )

    def record_event(
        self,
        event_type: str,
        data: dict[str, Any] | None = None,
        *,
        timestamp: float | None = None,
    ) -> dict[str, Any]:
        """Persist an arbitrary structured telemetry event."""
        record = dict(data or {})
        record["type"] = event_type
        record["timestamp"] = time.time() if timestamp is None else float(timestamp)
        return self._append(record)

    def read_all(self) -> list[dict[str, Any]]:
        """Load all valid JSONL records from disk."""
        with self._lock:
            if not self.path.exists():
                return []
            records: list[dict[str, Any]] = []
            with self.path.open("r", encoding="utf-8") as fh:
                for line in fh:
                    text = line.strip()
                    if not text:
                        continue
                    try:
                        obj = json.loads(text)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(obj, dict):
                        records.append(obj)
            return records

    def recent_races(self, limit: int = 20) -> list[dict[str, Any]]:
        races = [r for r in self.read_all() if r.get("type") == "race"]
        return races[-limit:] if limit > 0 else races

    def summary(self, *, recent_limit: int = 20) -> dict[str, Any]:
        """Aggregate totals, breakdowns, ranks, durations, unsupported tracks, and restarts."""
        records = self.read_all()

        total_races = 0
        counted_races = 0
        dry_run_races = 0
        duration_sum = 0.0
        duration_count = 0

        by_mode: Counter[str] = Counter()
        by_track: Counter[str] = Counter()
        by_car: Counter[str] = Counter()
        by_exit_reason: Counter[str] = Counter()
        rank_counts: Counter[str] = Counter()
        ranks: list[int] = []
        unsupported_tracks: Counter[str] = Counter()
        restarts = 0
        races_list: list[dict[str, Any]] = []

        for rec in records:
            rtype = rec.get("type")
            if rtype == "race":
                total_races += 1
                races_list.append(rec)
                if rec.get("counted"):
                    counted_races += 1
                if rec.get("dry_run"):
                    dry_run_races += 1
                mode = str(rec.get("mode") or "unknown")
                by_mode[mode] += 1
                track = str(rec.get("track_name_cn") or rec.get("track_key") or "unknown")
                by_track[track] += 1
                car = str(rec.get("car_name") or "").strip()
                if car:
                    by_car[car] += 1
                exit_reason = str(rec.get("exit_reason") or "unknown")
                by_exit_reason[exit_reason] += 1

                dur = rec.get("duration_s")
                if isinstance(dur, (int, float)) and dur >= 0:
                    duration_sum += float(dur)
                    duration_count += 1

                rank = rec.get("rank")
                if isinstance(rank, int) and rank > 0:
                    ranks.append(rank)
                    rank_counts[str(rank)] += 1

                if rec.get("unsupported_track"):
                    ukey = str(rec.get("track_key") or rec.get("track_name_cn") or "unknown")
                    unsupported_tracks[ukey] += 1
            elif rtype == "unsupported_track":
                ukey = str(rec.get("track_key") or rec.get("track_name_cn") or "unknown")
                unsupported_tracks[ukey] += 1
            elif rtype == "restart":
                restarts += 1

        avg_duration = round(duration_sum / duration_count, 3) if duration_count else 0.0
        avg_rank = round(sum(ranks) / len(ranks), 2) if ranks else None

        return {
            "total_races": total_races,
            "counted_races": counted_races,
            "dry_run_races": dry_run_races,
            "avg_duration_s": avg_duration,
            "avg_rank": avg_rank,
            "ranks": dict(sorted(rank_counts.items(), key=lambda kv: int(kv[0]))),
            "by_mode": dict(by_mode),
            "by_track": dict(by_track),
            "by_car": dict(by_car),
            "by_exit_reason": dict(by_exit_reason),
            "unsupported_tracks": dict(unsupported_tracks),
            "unsupported_track_count": sum(unsupported_tracks.values()),
            "restarts": restarts,
            "recent_races": races_list[-recent_limit:] if recent_limit > 0 else races_list,
        }
