"""Ingestion adapters.

HARD INVARIANT (spec §5.1): every source is an adapter producing a
NormalizedTrack onto the same queue. Nothing downstream may assume
"recorded by us." Adding Garmin in v1.1 means adding ONE file here that
parses FIT-webhook payloads into NormalizedTrack — zero downstream changes.

Payload wire format (both native app and HealthKit import send this):
{
  "source": "native" | "healthkit",
  "source_activity_id": "optional-dedupe-key",
  "started_at": "2026-07-11T07:00:00Z",
  "ended_at":   "2026-07-11T07:45:00Z",
  "points": [
    {"lat": .., "lon": .., "t": "...Z", "cadence_spm": .., "hr_bpm": ..,
     "h_accuracy_m": ..},
    ...
  ]
}
"""
from __future__ import annotations

from datetime import datetime
from typing import Protocol

from app.domain.models import NormalizedTrack, Source, TrackPoint


class IngestionAdapter(Protocol):
    source: Source

    def parse(self, player_id: str, payload: dict) -> NormalizedTrack: ...


def _parse_dt(v: str) -> datetime:
    return datetime.fromisoformat(v.replace("Z", "+00:00"))


def _parse_points(raw: list[dict]) -> list[TrackPoint]:
    pts = [
        TrackPoint(
            lat=float(p["lat"]),
            lon=float(p["lon"]),
            t=_parse_dt(p["t"]),
            cadence_spm=p.get("cadence_spm"),
            hr_bpm=p.get("hr_bpm"),
            h_accuracy_m=p.get("h_accuracy_m"),
        )
        for p in raw
    ]
    pts.sort(key=lambda p: p.t)
    return pts


class _JsonTrackAdapter:
    """Shared implementation: native and HealthKit differ only in `source`
    and in which optional fields they populate (HealthKit sources may lack
    cadence — classification degrades to its speed-only fallback)."""

    def __init__(self, source: Source):
        self.source = source

    def parse(self, player_id: str, payload: dict) -> NormalizedTrack:
        points = _parse_points(payload["points"])
        if not points:
            raise ValueError("empty track")
        return NormalizedTrack(
            player_id=player_id,
            source=self.source,
            points=points,
            device_started_at=_parse_dt(payload["started_at"]),
            device_ended_at=_parse_dt(payload["ended_at"]),
            source_activity_id=payload.get("source_activity_id"),
        )


NATIVE = _JsonTrackAdapter(Source.NATIVE)
HEALTHKIT = _JsonTrackAdapter(Source.HEALTHKIT)

ADAPTERS: dict[str, IngestionAdapter] = {
    Source.NATIVE.value: NATIVE,
    Source.HEALTHKIT.value: HEALTHKIT,
    # Source.GARMIN.value: GarminFitAdapter(),   # v1.1 — the only line that changes
}
