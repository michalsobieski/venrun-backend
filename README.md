# Territory Runner — Backend (v1)

> ⚠️ **Working title.** "Territory Runner" is an existing competitor's name.
> Rename before anything public: bundle id, this repo, `app/settings.py`.

Backend for a location-based iPhone/Apple Watch game: claim territory by
running closed loops. FastAPI + PostgreSQL (PostGIS + h3-pg), Python 3.12.

## Quick start (local)

```bash
docker compose up -d db                 # postgis + h3-pg preinstalled
pip install -r requirements-dev.txt
python db/migrate.py                    # applies db/migrations/*.sql in order
uvicorn app.main:app --reload           # API on :8000
python -m app.worker.main               # worker (separate terminal)
pytest tests -q                         # unit + integration (needs the db)
```

Default DSN is `postgresql://territory:territory@localhost:5432/territory`;
override with `TERRITORY_DATABASE_URL`.

Smoke test:

```bash
PLAYER=$(psql $TERRITORY_DATABASE_URL -tAc \
  "INSERT INTO players (display_name) VALUES ('me') RETURNING player_id")
curl -X POST localhost:8000/v1/activities \
  -H "X-Player-Id: $PLAYER" -H "Content-Type: application/json" \
  -d @examples/square_run.json          # 202 -> worker resolves the claim
```

## Architecture

```
app/domain/       PURE logic, no IO — unit-tested exhaustively
  models.py         track/loop types, local projection
  config.py         GameConfig: every constant is remote-config tunable
  cleaning.py       outlier drop -> smooth -> Douglas-Peucker
  classification.py per-window cadence classification (walk/run/riding)
  loops.py          sequential loop extraction, per-loop closure timestamps
  hexify.py         polygon/path -> H3 res-10 bigint cells
  scoring.py        economy formulas; Phase-3 multipliers dormant behind flags
app/adapters/     one adapter per source -> NormalizedTrack (source-agnostic)
app/worker/       Postgres job queue (SKIP LOCKED) + pipeline orchestrator
app/db/repo.py    thin asyncpg layer; no game rules here
app/main.py       FastAPI endpoints
db/migrations/    schema, resolve_claim()/run_decay()/delete_player(), config seed
```

Rules live in exactly two places: **pure Python** (geometry, scoring math)
and **SQL functions** (concurrent state transitions). `resolve_claim()` is
the single authority for ownership changes — capture/steal/refresh/contest
verdicts, newest-wins with deterministic tiebreak, heartland protection,
day-gating, idempotency, sorted-order locking. Never mutate `cell_ownership`
outside it.

Two clocks, deliberately distinct:
- **Game time** — a loop's closure timestamp (`claims.ended_at`, and
  `cell_events.occurred_at` for claim events). Drives conflict resolution,
  heartland qualification, reveal delays.
- **Wall clock** — decay and holding-income events only.

## The client contract

The iOS app's *live* loop detection must match server behavior, so the
cleaning/extraction constants are served at `GET /v1/config` and
`app/domain/{cleaning,loops}.py` is the reference implementation to port to
Swift. Keep them in lockstep; the server remains authoritative.

Upload wire format: see the docstring in `app/adapters/ingestion.py`.

## Auth (required before TestFlight)

`current_player()` in `app/main.py` is a **dev stub** trusting an
`X-Player-Id` header. Replace its body with Sign in with Apple verification:

1. App sends Apple's identity token (JWT) in `Authorization: Bearer`.
2. Verify signature against Apple's JWKS (`https://appleid.apple.com/auth/keys`),
   check `aud == TERRITORY_APPLE_BUNDLE_ID`, `iss == https://appleid.apple.com`.
3. Map `sub` -> player via `repo.get_or_create_player(apple_sub, ...)`.

The dependency seam means this touches one function; every endpoint already
receives `player_id` through it.

## Database extensions

- **PostGIS** — required (polygon storage, tiles).
- **h3-pg** — required **only for map tiles** (`h3_cell_to_boundary_geometry`).
  All game logic runs on plain bigints; migration 001 tolerates its absence
  (dev/CI without tiles). Cloud SQL for Postgres supports both extensions.

## Deploy (v1 posture)

Personal GCP project (keep it separate from any employer infra):

- **Cloud SQL** (Postgres 16, PostGIS + h3 enabled) — smallest HA-off tier
  is fine for beta.
- **Cloud Run**, two services from the same image: `api`
  (uvicorn, min-instances 0-1) and `worker` (`python -m app.worker.main`,
  min-instances 1 — it polls).
- **Cloud Scheduler** -> tiny authenticated endpoint or direct SQL job
  enqueueing `run_decay` (hourly) and `holding_income` (daily).
- Tiles: put a CDN (Cloud CDN / Cloudflare) in front of
  `/v1/map/tiles/...` before any public beta; the query is uncached.

The job queue is Postgres-backed by design (`app/worker/queue.py`); the
`JobQueue` protocol is the seam for Pub/Sub when volume demands.

## Extension seams (what "no major rework" means here)

| Future feature | Where it lands |
|---|---|
| Garmin (v1.1) | one adapter file in `app/adapters/`; nothing downstream changes |
| Rulership (Phase 3) | `rulerships` table exists; scoring multipliers implemented but dormant behind `enable_rulership`; encirclement recompute reads `cell_events` |
| Clubs/squads (Phase 2) | new tables + `enable_squads`; leaderboards read `cell_events` |
| Per-defender underdog U | `_dominant_defender()` in `process_activity.py` is the marked v1 approximation |
| Cell weights (POI/density) | populate `cell_weights` offline; missing rows default w=1.0; w=0 = unrunnable (paints, scores zero) |
| Monetization | `player_cosmetics` is economy-isolated; gate it without touching gameplay numbers |
| Anti-cheat hardening | `activities.flags` shadow-flags + quarantine status; add device attestation at the ingestion boundary |

## Tuning without deploys

Every constant in `app/domain/config.py` can be overridden by a row in
`game_config` (seeded by migration 003). Deliberately **unpinned pending
beta data**: `heartland_min_distinct_days`, `heartland_window_days`,
`min_loop_area_m2`, `snap_close_tolerance_m`. Every scoring event logs its
inputs (`cell_events.multiplier_json`) so constant changes can be replayed
against history before flipping them live.

## Invariants (do not break)

1. No points for distance or pace, ever (structurally enforced — see
   `tests/test_scoring.py::test_no_code_path_awards_points_from_distance_or_pace`).
2. `cell_events` is append-only.
3. Nothing about an attack is visible to the victim before
   `notifications.visible_at` (reveal delay 30-90 min, randomized).
4. Notification payloads never contain attacker routes.
5. Riding segments never contribute to a claim polygon.
6. Every source goes through an adapter; nothing downstream branches on source.
7. Account deletion (`delete_player()`) removes raw GPS and PII; opaque
   uuids remain in the event log for economy integrity.
