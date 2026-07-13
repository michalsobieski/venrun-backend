"""Polygon/path -> H3 cells.

Game state lives entirely on H3 resolution 10 (locked decision). Exact
polygons are stored only for the personal activity view and share cards.

Two distinct cell sets per activity:
  * loop.cells  — the FILL of each closed loop (what a claim owns)
  * path_cells  — cells TRAVERSED by the full original trace, computed once
                  (hardness is path-based; shared segments between lobes
                  must not double-count)
"""
from __future__ import annotations

import h3

from .config import GameConfig
from .models import Loop, ProjectedPoint, TrackPoint


def loop_to_cells(loop: Loop, cfg: GameConfig) -> list[int]:
    """All res-10 cells covered by the loop polygon (fill)."""
    ring_latlng = [(p.lat, p.lon) for p in loop.ring]
    poly = h3.LatLngPoly(ring_latlng)
    cells = h3.polygon_to_cells(poly, cfg.h3_resolution)
    # polygon_to_cells uses cell-center containment; add the boundary trace so
    # thin loops still claim the cells under the runner's actual path.
    boundary = path_to_cells_latlng(ring_latlng, cfg)
    return sorted(set(int(c, 16) for c in cells) | set(boundary))


def path_to_cells(points: list[TrackPoint] | list[ProjectedPoint], cfg: GameConfig) -> list[int]:
    """Cells traversed by a polyline (for hardness). Uses grid path between
    consecutive point cells so fast sampling gaps don't skip cells."""
    return path_to_cells_latlng([(p.lat, p.lon) for p in points], cfg)


def path_to_cells_latlng(latlngs: list[tuple[float, float]], cfg: GameConfig) -> list[int]:
    out: set[int] = set()
    prev_cell: str | None = None
    for lat, lon in latlngs:
        cell = h3.latlng_to_cell(lat, lon, cfg.h3_resolution)
        if prev_cell is not None and cell != prev_cell:
            try:
                for c in h3.grid_path_cells(prev_cell, cell):
                    out.add(int(c, 16))
            except h3.H3FailedError:  # pragma: no cover - antipodal etc.
                out.add(int(cell, 16))
        else:
            out.add(int(cell, 16))
        prev_cell = cell
    return sorted(out)


def cell_to_str(cell: int) -> str:
    return format(cell, "x")


def str_to_cell(s: str) -> int:
    return int(s, 16)
