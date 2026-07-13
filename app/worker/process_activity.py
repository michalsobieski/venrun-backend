"""process_activity — the pipeline orchestrator (spec §5.1).

    anti-cheat signal validation
    -> clean & simplify -> per-segment mode classification
    -> sequential loop extraction (per-loop timestamps)
    -> polygonize -> min/max area filters (inside extract_loops)
    -> hexify to H3 res 10
    -> resolve_claim() in one Postgres transaction PER LOOP
    -> path-cell hardening + exploration (once, from full trace)
    -> schedule notifications (reveal delay)

Anti-cheat posture is friendly-beta: quarantine only physically impossible
claims; everything ambiguous is accepted + shadow-flagged for the review
queue. Never accuse individuals.
"""
from __future__ import annotations

import logging
from datetime import datetime
from uuid import UUID

from shapely.geometry import Polygon

from app.adapters.ingestion import ADAPTERS
from app.db import repo
from app.domain.classification import classify_windows, split_claimable_stretches
from app.domain.cleaning import clean
from app.domain.config import GameConfig
from app.domain.hexify import loop_to_cells, path_to_cells
from app.domain.loops import extract_loops, max_plausible_area_m2
from app.domain.models import NormalizedTrack
from app.domain.scoring import hardness_resets_on_steal, underdog_multiplier

log = logging.getLogger(__name__)


async def process_activity(payload: dict) -> None:
    activity_id = UUID(payload["activity_id"])
    pool = await repo.get_pool()
    cfg = await repo.load_game_config()

    row = await pool.fetchrow(
        "SELECT player_id, source, raw_track, device_ended_at, distance_m FROM activities WHERE activity_id=$1",
        activity_id,
    )
    if row is None:
        raise ValueError(f"unknown activity {activity_id}")

    await repo.set_activity_status(activity_id, "processing")

    import json as _json
    raw = row["raw_track"] if isinstance(row["raw_track"], dict) else _json.loads(row["raw_track"])
    adapter = ADAPTERS[row["source"]]
    track: NormalizedTrack = adapter.parse(str(row["player_id"]), raw)
    player_id: UUID = row["player_id"]

    # ---- classification: riding segments never reach the polygon ----
    windows = classify_windows(track.points, cfg)
    stretches, flags = split_claimable_stretches(track.points, windows)

    # ---- extraction per contiguous claimable stretch ----
    all_loops = []
    for stretch in stretches:
        cleaned = clean(stretch, cfg)
        all_loops.extend(extract_loops(cleaned, cfg))
    all_loops.sort(key=lambda l: l.closed_at)

    # ---- anti-cheat: isoperimetric quarantine gate ----
    total_area = sum(l.area_m2 for l in all_loops)
    distance = track.distance_m()
    if all_loops and total_area > max_plausible_area_m2(distance, cfg):
        await repo.set_activity_status(
            activity_id, "quarantined",
            flags=flags + [f"implausible_area:{total_area:.0f}m2_for_{distance:.0f}m"],
        )
        log.warning("activity %s quarantined (area %.0f m2, dist %.0f m)",
                    activity_id, total_area, distance)
        return

    # ---- path cells: computed ONCE from the full original trace ----
    full_path_cells = path_to_cells(track.points, cfg)

    # ---- underdog inputs (attacker rating is per-activity, stable) ----
    attacker_rating = await repo.get_rating(player_id)

    # ---- resolve each loop in its own transaction, in closure order ----
    for loop in all_loops:
        loop.cells = loop_to_cells(loop, cfg)
        # U is per defender; v1 approximation locked in design review:
        # compute U against the dominant prior owner of the loop's cells.
        defender_id = await _dominant_defender(pool, loop.cells, player_id)
        if defender_id is not None:
            defender_rating = await repo.get_rating(defender_id)
            u = underdog_multiplier(defender_rating, attacker_rating, cfg)
        else:
            u = 1.0
        reset = hardness_resets_on_steal(u, cfg)

        async with pool.acquire() as conn:
            async with conn.transaction():
                claim_id = await repo.insert_claim(
                    conn,
                    activity_id=activity_id,
                    player_id=player_id,
                    ended_at=loop.closed_at,
                    closure_kind=loop.closure_kind,
                    area_m2=loop.area_m2,
                    cells=loop.cells,
                    polygon_wkt=_ring_wkt(loop),
                )
                verdicts = await repo.resolve_claim(conn, claim_id, u, reset, cfg)
                await repo.schedule_loss_notifications(
                    conn, claim_id, track.device_ended_at, cfg
                )
        log.info("claim %s resolved: %s", claim_id, verdicts)

    # ---- hardening + exploration: once, from the full trace ----
    async with pool.acquire() as conn:
        async with conn.transaction():
            await repo.harden_path_cells(
                conn, player_id, full_path_cells, track.device_ended_at
            )
            await repo.record_exploration(conn, player_id, full_path_cells)

    await repo.set_activity_status(activity_id, "processed", flags=flags or None)


async def _dominant_defender(pool, cells: list[int], attacker: UUID) -> UUID | None:
    """The prior owner holding the most cells in this loop (excluding the
    attacker). v1 simplification for the U computation; per-defender U is a
    Phase-2 refinement once multi-defender loops are common."""
    row = await pool.fetchrow(
        """
        SELECT owner_id FROM cell_ownership
        WHERE cell_id = ANY($1) AND owner_id <> $2 AND expires_at > now()
        GROUP BY owner_id ORDER BY count(*) DESC LIMIT 1
        """,
        cells, attacker,
    )
    return row["owner_id"] if row else None


def _ring_wkt(loop) -> str | None:
    """Exact polygon in WGS84 for the personal activity view / share cards."""
    try:
        coords = [(p.lon, p.lat) for p in loop.ring]
        poly = Polygon(coords)
        if not poly.is_valid:
            poly = poly.buffer(0)
        return poly.wkt if not poly.is_empty else None
    except Exception:  # display-only data: never fail the claim over it
        return None


async def run_decay(_payload: dict) -> None:
    """Scheduled job (cron): batch-expire ownership + emit decay events."""
    pool = await repo.get_pool()
    n = await pool.fetchval("SELECT run_decay()")
    log.info("decay expired %s cells", n)


async def award_holding_income(_payload: dict) -> None:
    """Daily tick: 3·(Σw_owned)^0.7 per player. Zero-weight cells contribute
    nothing to the sum by construction (LEFT JOIN default w=1, w=0 rows)."""
    pool = await repo.get_pool()
    cfg = await repo.load_game_config()
    await pool.execute(
        """
        INSERT INTO cell_events (cell_id, new_owner, event_type, points, multiplier_json)
        SELECT 0, owner_id, 'holding_income',
               $1 * power(sum_w, $2),
               jsonb_build_object('sum_w', sum_w, 'coeff', $1, 'exp', $2)
        FROM (
            SELECT co.owner_id, sum(coalesce(cw.w, 1.0)) AS sum_w
            FROM cell_ownership co
            LEFT JOIN cell_weights cw USING (cell_id)
            WHERE co.expires_at > now()
            GROUP BY co.owner_id
        ) t
        WHERE sum_w > 0
        """,
        cfg.holding_coeff, cfg.holding_exponent,
    )
