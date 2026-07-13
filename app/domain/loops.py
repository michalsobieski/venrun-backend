"""Sequential loop extraction (paper.io-style).

Locked design (spec §4.1):
  * Walk the polyline; when a new segment intersects an earlier one, cut the
    sub-path between the intersections, close it at the crossing, emit it as
    a loop, REMOVE it from the working path, continue.
  * Consumed path does not re-close: a loop must close against the REMAINING
    trail. This is what makes live detection unambiguous.
  * Each loop carries its own closure timestamp (the conflict-resolution
    clock). Crossing time is interpolated along the new segment; the final
    snap-closed loop uses the run's last point time.
  * Each loop must individually pass the minimum-area filter (GPS jitter
    manufactures micro-loops at crossings and turnarounds).

This module is pure geometry: the same algorithm ships in Swift on-device.
Keep them in lockstep — this file is the reference implementation.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from shapely.geometry import Polygon
from shapely.validation import make_valid

from .config import GameConfig
from .models import ExtractionResult, Loop, ProjectedPoint

_EPS = 1e-9


def _seg_intersection(
    p1: ProjectedPoint, p2: ProjectedPoint, q1: ProjectedPoint, q2: ProjectedPoint
) -> tuple[float, float] | None:
    """Proper intersection of segments p1p2 and q1q2.
    Returns (s, u): parameters along p1p2 and q1q2, both in (0,1) exclusive-ish,
    or None. Collinear overlaps return None (GPS retracing a road is an
    out-and-back, not a loop closure)."""
    rx, ry = p2.x - p1.x, p2.y - p1.y
    sx, sy = q2.x - q1.x, q2.y - q1.y
    denom = rx * sy - ry * sx
    if abs(denom) < _EPS:
        return None
    qpx, qpy = q1.x - p1.x, q1.y - p1.y
    s = (qpx * sy - qpy * sx) / denom  # along p1p2
    u = (qpx * ry - qpy * rx) / denom  # along q1q2
    if -_EPS < s < 1 + _EPS and -_EPS < u < 1 + _EPS:
        return max(0.0, min(1.0, s)), max(0.0, min(1.0, u))
    return None


def _interp(a: ProjectedPoint, b: ProjectedPoint, t: float) -> ProjectedPoint:
    dt: timedelta = b.t - a.t
    return ProjectedPoint(
        x=a.x + (b.x - a.x) * t,
        y=a.y + (b.y - a.y) * t,
        t=a.t + dt * t,
        lat=a.lat + (b.lat - a.lat) * t,
        lon=a.lon + (b.lon - a.lon) * t,
    )


def _ring_polygon(ring: list[ProjectedPoint]) -> Polygon | None:
    """Build a valid polygon from a ring of points; None if degenerate."""
    if len(ring) < 3:
        return None
    poly = Polygon([(p.x, p.y) for p in ring])
    if not poly.is_valid:
        fixed = make_valid(poly).buffer(0)
        if fixed.is_empty:
            return None
        if fixed.geom_type == "MultiPolygon":
            fixed = max(fixed.geoms, key=lambda g: g.area)
        if fixed.geom_type != "Polygon":
            return None
        poly = fixed
    return poly


def extract_loops(
    points: list[ProjectedPoint], cfg: GameConfig
) -> list[Loop]:
    """Sequential extraction over a cleaned, projected polyline.

    Returns loops in closure order, each already area-filtered and carrying
    its own closure timestamp.
    """
    loops: list[Loop] = []
    if len(points) < 4:
        return loops

    path: list[ProjectedPoint] = [points[0]]

    for p in points[1:]:
        a = path[-1]
        # Find the first crossing along the new segment a->p against earlier
        # non-adjacent segments of the working path.
        best: tuple[float, int, ProjectedPoint] | None = None  # (s, j, X)
        for j in range(len(path) - 2):  # exclude segment adjacent to `a`
            hit = _seg_intersection(a, p, path[j], path[j + 1])
            if hit is None:
                continue
            s, u = hit
            if s < _EPS:  # crossing at current position: degenerate
                continue
            x = _interp(a, p, s)
            # crossing must not coincide with the shared vertex region
            if (x.x - a.x) ** 2 + (x.y - a.y) ** 2 < 1.0:  # < 1 m: jitter
                continue
            if best is None or s < best[0]:
                best = (s, j, x)

        if best is not None:
            s, j, x = best
            # Loop = crossing point + consumed sub-path + back to crossing.
            ring = [x] + path[j + 1 :] + [x]
            poly = _ring_polygon(ring)
            if poly is not None and poly.area >= cfg.min_loop_area_m2:
                loops.append(
                    Loop(
                        ring=ring,
                        closed_at=x.t,  # interpolated crossing time
                        closure_kind="self_intersection",
                        area_m2=poly.area,
                    )
                )
            # Consume the loop regardless of whether it passed the filter:
            # jitter micro-loops must not leave a tangled working path.
            path = path[: j + 1] + [x]

        path.append(p)

    # Final closure by start/end snap against the REMAINING path.
    if len(path) >= 4:
        dx, dy = path[-1].x - path[0].x, path[-1].y - path[0].y
        if (dx * dx + dy * dy) ** 0.5 <= cfg.snap_close_tolerance_m:
            ring = path + [path[0]]
            poly = _ring_polygon(ring)
            if poly is not None and poly.area >= cfg.min_loop_area_m2:
                loops.append(
                    Loop(
                        ring=ring,
                        closed_at=path[-1].t,
                        closure_kind="start_snap",
                        area_m2=poly.area,
                    )
                )

    return loops


def max_plausible_area_m2(distance_m: float, cfg: GameConfig) -> float:
    """Isoperimetric anti-cheat gate: a closed curve of length L encloses at
    most L^2/(4*pi) (a circle). Total claimed area beyond factor * that bound
    for the recorded distance is physically impossible -> quarantine."""
    import math

    if distance_m <= 0:
        return 0.0
    return cfg.max_area_factor * distance_m * distance_m / (4.0 * math.pi)
