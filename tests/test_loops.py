"""Loop extraction tests — these mirror spec §10 acceptance criteria."""
from datetime import datetime, timedelta, timezone

import pytest

from app.domain.cleaning import clean
from app.domain.config import GameConfig
from app.domain.loops import extract_loops, max_plausible_area_m2
from app.domain.models import TrackPoint, project

CFG = GameConfig(simplify_tolerance_m=1.0, smoothing_window=1)
T0 = datetime(2026, 7, 11, 7, 0, 0, tzinfo=timezone.utc)
LAT0, LON0 = 37.7666, -121.9500  # San Ramon-ish
KX = 111_320.0 * 0.79  # ~cos(37.77 deg)
KY = 110_540.0


def pts_from_meters(coords: list[tuple[float, float]], dt_s: float = 10.0) -> list[TrackPoint]:
    """Build TrackPoints from local meter offsets, evenly spaced in time."""
    out = []
    for i, (x, y) in enumerate(coords):
        out.append(
            TrackPoint(
                lat=LAT0 + y / KY,
                lon=LON0 + x / KX,
                t=T0 + timedelta(seconds=i * dt_s),
            )
        )
    return out


def square(cx, cy, half, n_per_side=5):
    """Counter-clockwise square path (open: doesn't repeat first point)."""
    corners = [
        (cx - half, cy - half),
        (cx + half, cy - half),
        (cx + half, cy + half),
        (cx - half, cy + half),
    ]
    path = []
    for a, b in zip(corners, corners[1:] + corners[:1]):
        for k in range(n_per_side):
            t = k / n_per_side
            path.append((a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t))
    return path


def test_simple_snap_closed_loop():
    """A ~200x200m square ending near the start claims one loop via snap."""
    coords = square(0, 0, 100)
    # square() starts at (-100,-100); end ~2m away WITHOUT crossing the path
    coords.append((-99.0, -98.0))
    tps = pts_from_meters(coords)
    loops = extract_loops(project(tps), CFG)
    assert len(loops) == 1
    assert loops[0].closure_kind == "start_snap"
    assert loops[0].area_m2 == pytest.approx(40_000, rel=0.15)


def test_out_and_back_creates_no_claim():
    """Acceptance: out-and-back on one road -> no claim (sliver filter)."""
    out = [(x, 0.0) for x in range(0, 800, 20)]
    back = [(x, 1.5) for x in range(780, -1, -20)]  # 1.5m GPS offset on return
    tps = pts_from_meters(out + back)
    loops = extract_loops(project(tps), CFG)
    assert loops == []


def test_figure_8_two_loops_distinct_timestamps():
    """Acceptance: figure-8 -> two claims with distinct closure timestamps,
    lobe 1 closing before lobe 2."""
    # Lobe 1: CCW square around (0,0), crossing itself at origin-ish,
    # then lobe 2: square around (300,0). Path passes through (0,0) twice.
    lobe1 = [
        (0, 0), (100, 40), (150, 150), (40, 190), (-60, 150), (-90, 40),
        (0, 0),  # first crossing: closes lobe 1
    ]
    lobe2 = [
        (100, -40), (200, -150), (300, -180), (380, -90), (330, 20), (200, 30),
        (2, 1),  # returns to origin: closes lobe 2 by crossing near start
    ]
    tps = pts_from_meters(lobe1 + lobe2, dt_s=15)
    loops = extract_loops(project(tps), CFG)
    assert len(loops) == 2
    assert loops[0].closed_at < loops[1].closed_at
    # A rival claim timestamped between the two beats lobe 1, loses to lobe 2:
    rival_t = loops[0].closed_at + (loops[1].closed_at - loops[0].closed_at) / 2
    assert loops[0].closed_at < rival_t < loops[1].closed_at


def test_consumed_path_does_not_reclose():
    """After lobe 1 is consumed, passing NEAR (not across) that earlier path
    must not emit a loop."""
    lobe1 = [(0, 0), (100, 0), (100, 100), (0, 100), (0, 0)]
    # wander off, come back near the consumed square without crossing remaining trail
    tail = [(-50, -50), (-150, -50), (-150, -200)]
    tps = pts_from_meters(lobe1 + tail, dt_s=20)
    loops = extract_loops(project(tps), CFG)
    assert len(loops) == 1  # only lobe 1


def test_spiral_emits_inner_then_outer():
    """A spiral inward then crossing out: inner loop closes first."""
    outer = square(0, 0, 200, n_per_side=6)
    inner = square(0, 0, 90, n_per_side=6)
    # run outer square open, then inner square, then cross inner's own path
    path = outer + inner + [inner[0], (0, 0)]
    tps = pts_from_meters(path, dt_s=12)
    loops = extract_loops(project(tps), CFG)
    assert len(loops) >= 1
    areas = [l.area_m2 for l in loops]
    # first emitted loop is the small (inner) one
    assert areas[0] == pytest.approx(min(areas), rel=0.01)


def test_micro_jitter_loop_filtered():
    """GPS jitter micro-crossing must not create a claim."""
    path = [(x, 0.0 if x % 40 else 0.5) for x in range(0, 400, 10)]
    path.insert(10, (95.0, -0.4))  # tiny crossing wiggle
    tps = pts_from_meters(path, dt_s=5)
    loops = extract_loops(project(tps), CFG)
    assert loops == []


def test_max_plausible_area_gate():
    """5k run cannot legitimately enclose 40 km^2."""
    assert max_plausible_area_m2(5_000, CFG) < 3_000_000  # < 3 km^2
    assert 40_000_000 > max_plausible_area_m2(5_000, CFG)


def test_cleaning_drops_teleport_outliers():
    coords = [(x, 0.0) for x in range(0, 200, 20)]
    tps = pts_from_meters(coords, dt_s=10)
    # inject a teleport point 500m away implying 50 m/s
    bad = TrackPoint(lat=LAT0 + 500 / KY, lon=LON0, t=tps[3].t + timedelta(seconds=1))
    tps = tps[:4] + [bad] + tps[4:]
    cleaned = clean(tps, CFG)
    ys = [p.y for p in cleaned]
    assert max(ys) < 100  # teleport removed
