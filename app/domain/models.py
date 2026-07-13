"""Core domain models.

Pure data structures shared across the pipeline. No IO, no framework imports.

Coordinate conventions:
  - Public interfaces use WGS84 (lat, lon) degrees.
  - Internal geometry uses a local equirectangular projection in meters,
    anchored at the track's first point (adequate at run scale, < 50 km).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class Mode(str, Enum):
    """Per-segment locomotion classification. RIDING segments never
    contribute to claim polygons (locked decision: biking excluded)."""

    WALK = "walk"
    RUN = "run"
    RIDING = "riding"
    UNKNOWN = "unknown"


class Source(str, Enum):
    """Ingestion source. Source-agnostic ingestion is a hard invariant:
    nothing downstream may branch on this except analytics/anti-cheat."""

    NATIVE = "native"
    HEALTHKIT = "healthkit"
    GARMIN = "garmin"  # v1.1 — adapter slot exists, unused


@dataclass(frozen=True)
class TrackPoint:
    lat: float
    lon: float
    t: datetime
    cadence_spm: Optional[float] = None  # steps per minute, if the source has it
    hr_bpm: Optional[float] = None
    h_accuracy_m: Optional[float] = None


@dataclass
class NormalizedTrack:
    """The single format every ingestion adapter must produce.

    `device_ended_at` is the conflict-resolution clock for the *activity*;
    individual loops carry their own closure timestamps.
    """

    player_id: str
    source: Source
    points: list[TrackPoint]
    device_started_at: datetime
    device_ended_at: datetime
    source_activity_id: Optional[str] = None  # dedupe key for imports

    def distance_m(self) -> float:
        pts = self.points
        return sum(_haversine_m(a, b) for a, b in zip(pts, pts[1:]))


@dataclass
class ProjectedPoint:
    """Track point in local planar meters, retaining time + original coords."""

    x: float
    y: float
    t: datetime
    lat: float
    lon: float


@dataclass
class Loop:
    """One closed loop extracted from a track. One Loop == one claim row.

    `closed_at` is THE conflict-resolution clock (per-loop timestamps were a
    locked design refinement: a figure-8's lobes compete on the clock at
    which each actually existed).
    """

    ring: list[ProjectedPoint]  # closed: ring[0] is the crossing/snap point
    closed_at: datetime
    closure_kind: str  # "self_intersection" | "start_snap"
    area_m2: float = 0.0
    cells: list[int] = field(default_factory=list)  # H3 res-10 ids (ints)


@dataclass
class ExtractionResult:
    loops: list[Loop]
    path_cells: list[int]  # cells traversed by the FULL original trace
    # (hardness is path-based, computed once, not per lobe)
    flags: list[str] = field(default_factory=list)  # anti-cheat shadow-flags


def _haversine_m(a: TrackPoint, b: TrackPoint) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(a.lat), math.radians(b.lat)
    dp = p2 - p1
    dl = math.radians(b.lon - a.lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(h))


def project(points: list[TrackPoint]) -> list[ProjectedPoint]:
    """Equirectangular projection anchored at the first point."""
    if not points:
        return []
    lat0, lon0 = points[0].lat, points[0].lon
    kx = 111_320.0 * math.cos(math.radians(lat0))
    ky = 110_540.0
    return [
        ProjectedPoint(
            x=(p.lon - lon0) * kx,
            y=(p.lat - lat0) * ky,
            t=p.t,
            lat=p.lat,
            lon=p.lon,
        )
        for p in points
    ]
