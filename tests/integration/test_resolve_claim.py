"""Integration tests for the SQL layer — require a live Postgres with the
migrations applied (docker compose up -d db && python db/migrate.py).

These encode spec §10 "Claim resolution" acceptance criteria:
  * capture / steal / refresh verdicts and their point values
  * refresh day-gating (max once per cell per day)
  * heartland cells contest to neutral, never change owner
  * expired cells treated as unclaimed before the decay job runs
  * idempotency: re-resolving a claim is a no-op
  * newest ended_at wins between rival claims
  * w=0 cells paint but score zero

Skipped automatically when TERRITORY_DATABASE_URL is unreachable.
"""
from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest

asyncpg = pytest.importorskip("asyncpg")

DSN = os.environ.get(
    "TERRITORY_DATABASE_URL",
    "postgresql://territory:territory@localhost:5432/territory",
)
T0 = datetime(2026, 7, 11, 7, 0, tzinfo=timezone.utc)
CELLS_A = [0x8A283082A677FFF + i for i in range(10)]  # synthetic bigint ids


_LOOP = asyncio.new_event_loop()


@pytest.fixture(scope="module")
def conn():
    async def _connect():
        return await asyncpg.connect(DSN)

    try:
        c = _LOOP.run_until_complete(_connect())
    except Exception as e:  # pragma: no cover
        pytest.skip(f"no database available: {e}")
    yield c
    _LOOP.run_until_complete(c.close())


def run(coro):
    return _LOOP.run_until_complete(coro)


async def make_player(c, name):
    return await c.fetchval(
        "INSERT INTO players (display_name) VALUES ($1) RETURNING player_id", name
    )


async def make_claim(c, player, cells, ended_at):
    act = await c.fetchval(
        """INSERT INTO activities (player_id, source, device_started_at, device_ended_at, raw_track)
           VALUES ($1,'native',$2,$3,'{}') RETURNING activity_id""",
        player, ended_at - timedelta(minutes=30), ended_at,
    )
    return await c.fetchval(
        """INSERT INTO claims (activity_id, player_id, ended_at, closure_kind, area_m2, cells)
           VALUES ($1,$2,$3,'start_snap',10000,$4) RETURNING claim_id""",
        act, player, ended_at, cells,
    )


async def resolve(c, claim_id, u=1.0, reset=False):
    return dict(
        await c.fetchrow(
            "SELECT * FROM resolve_claim($1,$2,$3,4,'14 days','21 days')",
            claim_id, u, reset,
        )
    )


def test_capture_then_steal_then_refresh(conn):
    async def _t():
        alice = await make_player(conn, "alice")
        bob = await make_player(conn, "bob")
        cells = [uuid.uuid4().int % (2**62) for _ in range(10)]

        # Alice captures 10 neutral cells: 10 pts each.
        c1 = await make_claim(conn, alice, cells, T0)
        r1 = await resolve(conn, c1)
        assert r1["captured"] == 10 and r1["points_total"] == pytest.approx(100)

        # Idempotency: resolving again changes nothing.
        r1b = await resolve(conn, c1)
        assert r1b["captured"] == 0 and r1b["points_total"] == 0

        # Bob steals them an hour later at U=1: 15·(1+0) each.
        c2 = await make_claim(conn, bob, cells, T0 + timedelta(hours=1))
        r2 = await resolve(conn, c2)
        assert r2["stolen"] == 10
        assert r2["points_total"] == pytest.approx(150)

        # Alice's OLDER overlapping claim resolves late: newest-wins blocks it.
        c3 = await make_claim(conn, alice, cells, T0 + timedelta(minutes=30))
        r3 = await resolve(conn, c3)
        assert r3["stolen"] == 0 and r3["blocked"] == 10

        # Bob re-runs his cells same day: refresh, day-gated once.
        c4 = await make_claim(conn, bob, cells, T0 + timedelta(hours=2))
        r4 = await resolve(conn, c4)
        assert r4["refreshed"] == 10 and r4["points_total"] == pytest.approx(20)
        c5 = await make_claim(conn, bob, cells, T0 + timedelta(hours=3))
        r5 = await resolve(conn, c5)
        assert r5["refreshed"] == 10 and r5["points_total"] == 0  # gated

    run(_t())


def test_heartland_contests_to_neutral(conn):
    async def _t():
        home = await make_player(conn, "homebody")
        raider = await make_player(conn, "raider")
        cells = [uuid.uuid4().int % (2**62) for _ in range(3)]

        # Homebody touches the cells on 4 distinct days -> heartland-qualified.
        for d in range(4):
            cid = await make_claim(conn, home, cells, T0 + timedelta(days=d))
            await resolve(conn, cid)

        raid = await make_claim(conn, raider, cells, T0 + timedelta(days=4, hours=1))
        r = await resolve(conn, raid)
        assert r["contested"] == 3 and r["stolen"] == 0

        # Cells are now NEUTRAL (not raider's): heartland protects existence.
        owners = await conn.fetch(
            "SELECT owner_id FROM cell_ownership WHERE cell_id = ANY($1)", cells
        )
        assert owners == []  # contested to neutral = no ownership rows

    run(_t())


def test_expired_cells_capture_before_decay_job(conn):
    async def _t():
        p1 = await make_player(conn, "lapsed")
        p2 = await make_player(conn, "newcomer")
        cells = [uuid.uuid4().int % (2**62) for _ in range(2)]
        c1 = await make_claim(conn, p1, cells, T0 - timedelta(days=30))
        await resolve(conn, c1)
        # 30 days later (> 21-day decay), decay job has NOT run.
        c2 = await make_claim(conn, p2, cells, T0)
        r = await resolve(conn, c2)
        assert r["captured"] == 2  # capture, not steal

    run(_t())


def test_zero_weight_cells_paint_but_score_zero(conn):
    async def _t():
        p = await make_player(conn, "lakerunner")
        cells = [uuid.uuid4().int % (2**62) for _ in range(4)]
        await conn.executemany(
            "INSERT INTO cell_weights (cell_id, w, runnable) VALUES ($1, 0, false) ON CONFLICT DO NOTHING",
            [(c,) for c in cells],
        )
        cid = await make_claim(conn, p, cells, T0)
        r = await resolve(conn, cid)
        assert r["captured"] == 4          # painted (ownable)
        assert r["points_total"] == 0      # zero across every stream
        owned = await conn.fetchval(
            "SELECT count(*) FROM cell_ownership WHERE owner_id=$1 AND cell_id=ANY($2)", p, cells
        )
        assert owned == 4

    run(_t())


def test_delete_player_scrubs_but_preserves_integrity(conn):
    """Account deletion (App Store 5.1.1(v)): raw GPS, polygons, cell sets
    and identifiers are scrubbed; territory is released; rows referenced by
    the append-only event log survive with opaque uuids only."""
    async def _t():
        p = await make_player(conn, "leaver")
        cells = [uuid.uuid4().int % (2**62) for _ in range(5)]
        cid = await make_claim(conn, p, cells, T0)
        await resolve(conn, cid)
        await conn.execute("SELECT delete_player($1)", p)

        row = await conn.fetchrow(
            """SELECT
                 (SELECT count(*) FROM cell_ownership WHERE owner_id=$1) AS owned,
                 (SELECT cells FROM claims WHERE player_id=$1) AS claim_cells,
                 (SELECT display_name FROM players WHERE player_id=$1) AS name,
                 (SELECT deleted_at IS NOT NULL FROM players WHERE player_id=$1) AS tomb,
                 (SELECT count(*) FROM cell_events WHERE new_owner=$1) AS events""",
            p,
        )
        assert row["owned"] == 0            # territory released
        assert row["claim_cells"] == []     # location history scrubbed
        assert row["name"] == "Deleted Runner" and row["tomb"]
        assert row["events"] >= 5           # economy history intact (opaque id)

    run(_t())
