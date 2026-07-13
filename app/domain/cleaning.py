"""GPS trace cleaning.

Order matters and mirrors the on-device live pipeline exactly, because the
client's live loop detection and the server's authoritative extraction must
agree: drop outliers -> smooth -> simplify.
"""
from __future__ import annotations

from shapely.geometry import LineString

from .config import GameConfig
from .models import ProjectedPoint, TrackPoint, _haversine_m, project


def drop_outliers(points: list[TrackPoint], cfg: GameConfig) -> list[TrackPoint]:
    """Drop points implying speed above max_speed_mps from the previous kept point."""
    if len(points) < 2:
        return list(points)
    kept = [points[0]]
    for p in points[1:]:
        dt = (p.t - kept[-1].t).total_seconds()
        if dt <= 0:
            continue  # duplicate / out-of-order timestamps
        if _haversine_m(kept[-1], p) / dt > cfg.max_speed_mps:
            continue
        kept.append(p)
    return kept


def smooth(points: list[ProjectedPoint], cfg: GameConfig) -> list[ProjectedPoint]:
    """Centered moving average on x/y. Time and lat/lon carried through
    (lat/lon of smoothed points recomputed from anchor is unnecessary:
    downstream geometry runs in meters; lat/lon retained for cell mapping
    uses the *original* values, which is fine at this smoothing scale)."""
    n = len(points)
    w = max(1, cfg.smoothing_window)
    if n < 3 or w == 1:
        return list(points)
    half = w // 2
    out: list[ProjectedPoint] = []
    for i, p in enumerate(points):
        lo, hi = max(0, i - half), min(n, i + half + 1)
        xs = sum(q.x for q in points[lo:hi]) / (hi - lo)
        ys = sum(q.y for q in points[lo:hi]) / (hi - lo)
        out.append(ProjectedPoint(x=xs, y=ys, t=p.t, lat=p.lat, lon=p.lon))
    return out


def simplify(points: list[ProjectedPoint], cfg: GameConfig) -> list[ProjectedPoint]:
    """Douglas-Peucker via shapely, preserving original point identity
    (we keep the subset of input points nearest to the simplified vertices,
    so timestamps stay real rather than interpolated)."""
    if len(points) < 3:
        return list(points)
    line = LineString([(p.x, p.y) for p in points])
    simplified = line.simplify(cfg.simplify_tolerance_m, preserve_topology=False)
    coords = list(simplified.coords)
    # Map simplified vertices back to original points (DP output is a subset
    # of input vertices when preserve_topology=False, so exact match works;
    # fall back to nearest for safety).
    out: list[ProjectedPoint] = []
    j = 0
    for cx, cy in coords:
        best, best_d = None, float("inf")
        for k in range(j, len(points)):
            d = (points[k].x - cx) ** 2 + (points[k].y - cy) ** 2
            if d < best_d:
                best, best_d, bj = points[k], d, k
            if d == 0.0:
                break
        out.append(best)
        j = bj
    return out


def clean(points: list[TrackPoint], cfg: GameConfig) -> list[ProjectedPoint]:
    """Full cleaning pipeline: TrackPoints in, projected+cleaned points out."""
    kept = drop_outliers(points, cfg)
    projected = project(kept)
    return simplify(smooth(projected, cfg), cfg)
