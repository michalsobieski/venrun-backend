"""Classification + hexify tests."""
from datetime import datetime, timedelta, timezone

from app.domain.classification import classify_windows, split_claimable_stretches
from app.domain.config import GameConfig
from app.domain.hexify import loop_to_cells, path_to_cells
from app.domain.loops import extract_loops
from app.domain.models import Mode, TrackPoint, project

CFG = GameConfig(simplify_tolerance_m=1.0, smoothing_window=1)
T0 = datetime(2026, 7, 11, 7, 0, 0, tzinfo=timezone.utc)
LAT0, LON0 = 37.7666, -121.9500
KX, KY = 111_320.0 * 0.79, 110_540.0


def make_points(coords, dt_s=10.0, cadence=None):
    return [
        TrackPoint(
            lat=LAT0 + y / KY,
            lon=LON0 + x / KX,
            t=T0 + timedelta(seconds=i * dt_s),
            cadence_spm=cadence,
        )
        for i, (x, y) in enumerate(coords)
    ]


def test_run_walk_classified_by_cadence():
    run = make_points([(x, 0) for x in range(0, 300, 30)], cadence=170)
    walk = make_points([(x, 0) for x in range(0, 100, 10)], cadence=110)
    assert all(w.mode == Mode.RUN for w in classify_windows(run, CFG))
    assert all(w.mode == Mode.WALK for w in classify_windows(walk, CFG))


def test_driving_segment_cannot_close_a_loop():
    """Acceptance: a track whose loop is closed by a driving segment produces
    no claim from that segment, and the activity is shadow-flagged."""
    # Run three sides of a 300m square at 3 m/s with running cadence...
    side = []
    side += [(x, 0) for x in range(0, 301, 30)]
    side += [(300, y) for y in range(30, 301, 30)]
    side += [(x, 300) for x in range(270, -1, -30)]
    run_pts = make_points(side, dt_s=10, cadence=165)
    # ...then "drive" the last side home at 10 m/s with no cadence (60s,
    # long enough to occupy its own classification windows).
    t_start = run_pts[-1].t
    drive = [
        TrackPoint(
            lat=LAT0 + (300 - k * 100) / KY,
            lon=LON0 + 0 / KX,
            t=t_start + timedelta(seconds=(k + 1) * 10),
            cadence_spm=None,
        )
        for k in range(6)
    ]
    pts = run_pts + drive
    windows = classify_windows(pts, CFG)
    assert any(w.mode == Mode.RIDING for w in windows)
    stretches, flags = split_claimable_stretches(pts, windows)
    assert any(f.startswith("riding_segment") for f in flags)
    # No stretch closes a loop (the square was never completed on foot).
    for s in stretches:
        assert extract_loops(project(s), CFG) == []


def test_loop_and_path_cells():
    square = [(0, 0), (200, 0), (200, 200), (0, 200), (1, 1)]
    pts = make_points(square, dt_s=30)
    loops = extract_loops(project(pts), CFG)
    assert len(loops) == 1
    cells = loop_to_cells(loops[0], CFG)
    path = path_to_cells(pts, CFG)
    assert len(cells) >= len(path) > 3          # fill covers more than the path
    assert set(path) <= set(cells) or len(set(path) - set(cells)) <= 2
    assert all(isinstance(c, int) for c in cells)
