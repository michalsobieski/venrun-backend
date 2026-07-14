"""Database access (asyncpg). Thin repository layer — all game rules live
either in pure domain functions or in the SQL functions, never here."""
from __future__ import annotations

import json
import random
from datetime import datetime, timedelta
from typing import Any, Optional
from uuid import UUID

import asyncpg

from app.domain.config import GameConfig
from app.settings import settings

_pool: Optional[asyncpg.Pool] = None


async def get_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        _pool = await asyncpg.create_pool(dsn=settings.database_url, min_size=2, max_size=10)
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


# ---------------------------------------------------------------- config

async def load_game_config() -> GameConfig:
    pool = await get_pool()
    rows = await pool.fetch("SELECT key, value FROM game_config")
    overrides: dict[str, Any] = {r["key"]: json.loads(r["value"]) for r in rows}
    return GameConfig.from_overrides(overrides)


# ---------------------------------------------------------------- players

async def get_or_create_player(apple_sub: str, display_name: str) -> UUID:
    pool = await get_pool()
    row = await pool.fetchrow(
        """
        INSERT INTO players (apple_sub, display_name) VALUES ($1, $2)
        ON CONFLICT (apple_sub) DO UPDATE SET apple_sub = EXCLUDED.apple_sub
        RETURNING player_id
        """,
        apple_sub,
        display_name,
    )
    return row["player_id"]


async def delete_player(player_id: UUID) -> None:
    pool = await get_pool()
    await pool.execute("SELECT delete_player($1)", player_id)


async def get_rating(player_id: UUID) -> float:
    """28-day trailing earned points with slow-decay floor. If the nightly
    job hasn't computed one yet, fall back to a live query."""
    pool = await get_pool()
    row = await pool.fetchrow(
        "SELECT GREATEST(rating, floor_value) AS r FROM player_ratings WHERE player_id = $1",
        player_id,
    )
    if row:
        return max(1.0, row["r"])
    row = await pool.fetchrow(
        """
        SELECT coalesce(sum(points), 0) AS r FROM cell_events
        WHERE new_owner = $1 AND occurred_at >= now() - ($2 || ' days')::interval
        """,
        player_id,
        str(GameConfig().rating_window_days),
    )
    return max(1.0, row["r"])


# ---------------------------------------------------------------- activities

async def insert_activity(
    player_id: UUID,
    source: str,
    source_activity_id: str | None,
    started_at: datetime,
    ended_at: datetime,
    distance_m: float,
    raw_track: dict,
) -> UUID | None:
    """Insert; returns None on duplicate import (dedupe by source id)."""
    pool = await get_pool()
    row = await pool.fetchrow(
        """
        INSERT INTO activities (player_id, source, source_activity_id,
                                device_started_at, device_ended_at, distance_m, raw_track)
        VALUES ($1,$2,$3,$4,$5,$6,$7)
        ON CONFLICT (player_id, source, source_activity_id) DO NOTHING
        RETURNING activity_id
        """,
        player_id, source, source_activity_id, started_at, ended_at, distance_m,
        json.dumps(raw_track),
    )
    return row["activity_id"] if row else None


async def set_activity_status(activity_id: UUID, status: str, flags: list[str] | None = None) -> None:
    pool = await get_pool()
    if flags:
        await pool.execute(
            "UPDATE activities SET status=$2, flags = flags || $3 WHERE activity_id=$1",
            activity_id, status, flags,
        )
    else:
        await pool.execute("UPDATE activities SET status=$2 WHERE activity_id=$1", activity_id, status)


# ---------------------------------------------------------------- claims

async def insert_claim(
    conn: asyncpg.Connection,
    activity_id: UUID,
    player_id: UUID,
    ended_at: datetime,
    closure_kind: str,
    area_m2: float,
    cells: list[int],
    polygon_wkt: str | None,
) -> UUID:
    row = await conn.fetchrow(
        """
        INSERT INTO claims (activity_id, player_id, ended_at, closure_kind, area_m2, cells, polygon)
        VALUES ($1,$2,$3,$4,$5,$6, CASE WHEN $7::text IS NULL THEN NULL
                                        ELSE ST_GeomFromText($7, 4326) END)
        RETURNING claim_id
        """,
        activity_id, player_id, ended_at, closure_kind, area_m2, cells, polygon_wkt,
    )
    return row["claim_id"]


async def resolve_claim(
    conn: asyncpg.Connection,
    claim_id: UUID,
    underdog: float,
    hardness_reset: bool,
    cfg: GameConfig,
) -> dict:
    row = await conn.fetchrow(
        """
        SELECT * FROM resolve_claim($1, $2, $3, $4, ($5 || ' days')::interval,
                                    ($6 || ' days')::interval)
        """,
        claim_id, underdog, hardness_reset,
        cfg.heartland_min_distinct_days, str(cfg.heartland_window_days),
        str(cfg.decay_days),
    )
    return dict(row)


async def harden_path_cells(conn: asyncpg.Connection, player_id: UUID, cells: list[int], day: datetime) -> None:
    """Hardness is path-based: +1 per day-gated traversal of OWN cells,
    computed once from the full trace (not per lobe)."""
    await conn.execute(
        """
        UPDATE cell_ownership SET
            hardness = LEAST(4, hardness + 1),
            last_hardened_on = $3::date
        WHERE cell_id = ANY($2) AND owner_id = $1
          AND (last_hardened_on IS NULL OR last_hardened_on < $3::date)
        """,
        player_id, cells, day,
    )


async def record_exploration(conn: asyncpg.Connection, player_id: UUID, cells: list[int]) -> int:
    """Non-zero-sum exploration layer: first visits."""
    result = await conn.execute(
        """
        INSERT INTO cells_explored (player_id, cell_id)
        SELECT $1, unnest($2::bigint[])
        ON CONFLICT DO NOTHING
        """,
        player_id, cells,
    )
    return int(result.split()[-1])


# ---------------------------------------------------------------- events -> notifications

async def schedule_loss_notifications(
    conn: asyncpg.Connection, claim_id: UUID, activity_ended_at: datetime, cfg: GameConfig
) -> None:
    """Aggregate this claim's steal/contest events into per-victim
    notifications with the privacy reveal delay. Payload carries counts and
    cell ids only — NEVER the attacker's route."""
    delay_s = random.randint(cfg.reveal_delay_min_s, cfg.reveal_delay_max_s)
    visible_at = activity_ended_at + timedelta(seconds=delay_s)
    await conn.execute(
        """
        INSERT INTO notifications (player_id, kind, payload, visible_at)
        SELECT prev_owner, 'territory_loss',
               jsonb_build_object('cells_lost', count(*),
                                  'cell_ids', jsonb_agg(cell_id)),
               $2
        FROM cell_events
        WHERE claim_id = $1 AND event_type IN ('steal','contest') AND prev_owner IS NOT NULL
        GROUP BY prev_owner
        """,
        claim_id, visible_at,
    )


# ---------------------------------------------------------------- map tiles

async def tile_mvt(z: int, x: int, y: int) -> bytes:
    """Vector tile of current ownership, ST_AsMVT straight from Postgres.
    Cache in front of this (CDN / in-process LRU) before launch."""
    pool = await get_pool()
    row = await pool.fetchrow(
        """
        WITH bounds AS (SELECT ST_TileEnvelope($1,$2,$3) AS geom),
        cells AS (
            SELECT co.owner_id::text AS owner,
                   co.hardness,
                   ST_AsMVTGeom(
                       ST_Transform(h3_cell_to_boundary_geometry(co.cell_id::h3index), 3857),
                       bounds.geom) AS geom
            FROM cell_ownership co, bounds
            WHERE ST_Intersects(
                ST_Transform(h3_cell_to_boundary_geometry(co.cell_id::h3index), 3857),
                bounds.geom)
        )
        SELECT ST_AsMVT(cells.*, 'territory') AS tile FROM cells
        """,
        z, x, y,
    )
    return bytes(row["tile"]) if row and row["tile"] else b""


# ---------------------------------------------------------------- map cells (JSON, dev/mobile)

async def get_map_cells(cell_ids: list[int]) -> list[asyncpg.Record]:
    """Live ownership rows for the given H3 cells. JSON-map companion to
    tile_mvt() that needs no h3-pg — boundary geometry is computed in
    Python by the route. Expired-but-not-yet-decayed rows are excluded,
    matching resolve_claim()'s 'expired == unclaimed' rule."""
    if not cell_ids:
        return []
    pool = await get_pool()
    return await pool.fetch(
        """
        SELECT cell_id, owner_id, hardness, expires_at
        FROM cell_ownership
        WHERE cell_id = ANY($1::bigint[])
          AND expires_at > now()
        """,
        cell_ids,
    )