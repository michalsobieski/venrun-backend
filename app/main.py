"""FastAPI application — Territory Runner v1 API.

Auth note (v1 scaffold): endpoints take the player via a dependency that, in
dev, reads X-Player-Id directly. Production wires Sign in with Apple: the
app sends Apple's identity token, api/auth.py verifies it against Apple's
JWKS and maps apple_sub -> player_id. The dependency seam is already here so
swapping auth touches ONE function.
"""
from __future__ import annotations

from uuid import UUID

import h3
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field

from app.adapters.ingestion import ADAPTERS
from app.db import repo
from app.worker.queue import QUEUE

app = FastAPI(title="Territory Runner API", version="1.0")

# Viewport cap for /v1/map/cells: ~a few km^2 at res 10. Beyond this the
# client is told to zoom in rather than the server melting a huge array.
MAP_CELLS_MAX = 30_000

# Pad the requested bbox by roughly one res-10 cell (~66 m edge) so cells
# whose centroids sit just outside the viewport — but whose hexes visibly
# overlap it — are still returned. Also fixes the extreme-zoom case where
# a tiny bbox contains zero centroids yet clearly shows cells.
MAP_BBOX_PAD_DEG = 0.0015


# --------------------------------------------------------------- auth seam

async def current_player(x_player_id: str = Header(...)) -> UUID:
    """DEV ONLY: trusts a header. Replace body with Sign in with Apple
    token verification before TestFlight (see README §auth)."""
    try:
        return UUID(x_player_id)
    except ValueError:
        raise HTTPException(401, "invalid player id")


# --------------------------------------------------------------- schemas

class TrackPointIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    t: str
    cadence_spm: float | None = None
    hr_bpm: float | None = None
    h_accuracy_m: float | None = None


class ActivityIn(BaseModel):
    source: str
    source_activity_id: str | None = None
    started_at: str
    ended_at: str
    points: list[TrackPointIn] = Field(min_length=2, max_length=100_000)


# --------------------------------------------------------------- endpoints

@app.post("/v1/activities", status_code=202)
async def upload_activity(body: ActivityIn, player_id: UUID = Depends(current_player)):
    """Accept a raw track, persist, enqueue processing. Fast path: no
    geometry work happens in the request cycle."""
    if body.source not in ADAPTERS:
        raise HTTPException(400, f"unknown source {body.source}")
    payload = body.model_dump()
    track = ADAPTERS[body.source].parse(str(player_id), payload)

    activity_id = await repo.insert_activity(
        player_id=player_id,
        source=body.source,
        source_activity_id=body.source_activity_id,
        started_at=track.device_started_at,
        ended_at=track.device_ended_at,
        distance_m=track.distance_m(),
        raw_track=payload,
    )
    if activity_id is None:
        return {"status": "duplicate"}  # idempotent import (HealthKit backfill)

    await QUEUE.enqueue("process_activity", {"activity_id": str(activity_id)})
    return {"status": "queued", "activity_id": str(activity_id)}


@app.get("/v1/config")
async def client_config():
    """Client-safe subset of remote config: the geometry constants the app
    needs for LIVE loop detection, which must match server behavior."""
    cfg = await repo.load_game_config()
    return cfg.client_view()


@app.get("/v1/map/tiles/{z}/{x}/{y}.mvt")
async def map_tile(z: int, x: int, y: int):
    if not (0 <= z <= 16):
        raise HTTPException(400, "zoom out of range")
    tile = await repo.tile_mvt(z, x, y)
    return Response(content=tile, media_type="application/vnd.mapbox-vector-tile")


@app.get("/v1/map/cells")
async def map_cells(
    min_lat: float,
    min_lon: float,
    max_lat: float,
    max_lon: float,
    player_id: UUID = Depends(current_player),  # auth gate only; map is global
):
    """Viewport ownership as JSON — the iOS map's data source. Companion to
    the MVT tiles that needs no h3-pg: bbox -> polygon_to_cells (Python h3,
    already a dep for hexify) -> primary-key lookup -> boundaries computed
    here. Fine at dogfood scale; tiles+CDN remain the at-scale path."""
    if not (min_lat < max_lat and min_lon < max_lon):
        raise HTTPException(400, "bad bbox")

    lat0 = max(-90.0, min_lat - MAP_BBOX_PAD_DEG)
    lat1 = min(90.0, max_lat + MAP_BBOX_PAD_DEG)
    lon0 = max(-180.0, min_lon - MAP_BBOX_PAD_DEG)
    lon1 = min(180.0, max_lon + MAP_BBOX_PAD_DEG)

    bbox = h3.LatLngPoly(
        [(lat0, lon0), (lat0, lon1), (lat1, lon1), (lat1, lon0)]
    )
    cell_strs = h3.polygon_to_cells(bbox, 10)
    if len(cell_strs) > MAP_CELLS_MAX:
        return {"cells": [], "zoom_in": True}

    rows = await repo.get_map_cells([h3.str_to_int(c) for c in cell_strs])

    return {
        "cells": [
            {
                "h3": h3.int_to_str(r["cell_id"]),
                "owner_id": str(r["owner_id"]),
                "hardness": r["hardness"],
                "expires_at": r["expires_at"].isoformat(),
                # h3 returns ((lat, lng), ...) — the shape the client eats
                "boundary": [
                    [lat, lng]
                    for lat, lng in h3.cell_to_boundary(h3.int_to_str(r["cell_id"]))
                ],
            }
            for r in rows
        ],
        "zoom_in": False,
    }


@app.get("/v1/players/me/summary")
async def my_summary(player_id: UUID = Depends(current_player)):
    pool = await repo.get_pool()
    row = await pool.fetchrow(
        """
        SELECT
          (SELECT count(*) FROM cell_ownership WHERE owner_id=$1 AND expires_at > now()) AS cells_owned,
          (SELECT coalesce(sum(coalesce(cw.w,1.0)),0) FROM cell_ownership co
             LEFT JOIN cell_weights cw USING (cell_id)
             WHERE co.owner_id=$1 AND co.expires_at > now())           AS weighted_cells,
          (SELECT count(*) FROM cells_explored WHERE player_id=$1)     AS cells_explored,
          (SELECT coalesce(sum(points),0) FROM cell_events
             WHERE new_owner=$1 AND occurred_at > now() - interval '28 days') AS points_28d
        """,
        player_id,
    )
    return dict(row)


@app.get("/v1/players/me/notifications")
async def my_notifications(player_id: UUID = Depends(current_player)):
    """Only rows past their reveal delay are EVER returned — the privacy
    guarantee lives in the query, not in client behavior."""
    pool = await repo.get_pool()
    rows = await pool.fetch(
        """
        SELECT notification_id, kind, payload, visible_at
        FROM notifications
        WHERE player_id = $1 AND visible_at <= now()
        ORDER BY visible_at DESC LIMIT 50
        """,
        player_id,
    )
    return [dict(r) for r in rows]


@app.delete("/v1/players/me", status_code=204)
async def delete_me(player_id: UUID = Depends(current_player)):
    """Mandatory in-app account deletion (App Store 5.1.1(v))."""
    await repo.delete_player(player_id)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.on_event("shutdown")
async def shutdown():
    await repo.close_pool()
