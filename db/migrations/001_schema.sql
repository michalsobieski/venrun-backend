-- ============================================================
-- 001_schema.sql — Territory Runner v1 core schema
-- Requires: PostgreSQL 15+, PostGIS, h3-pg ("h3" extension)
-- Design invariants:
--   * game state lives on H3 res-10 cells stored as bigint
--   * cell_events is APPEND-ONLY and is the event source for
--     notifications, Phase-3 encirclement, and analytics export
--   * account deletion is designed in (tombstone anonymization),
--     never retrofitted
--   * every tuning constant lives in game_config, not in code
-- ============================================================

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS pgcrypto;    -- gen_random_uuid
-- h3-pg is required ONLY for map-tile rendering (h3_cell_to_boundary_geometry):
-- all game logic runs on plain bigints. Optional so minimal dev DBs work.
DO $$ BEGIN
    CREATE EXTENSION IF NOT EXISTS h3;
    CREATE EXTENSION IF NOT EXISTS h3_postgis;
EXCEPTION WHEN OTHERS THEN
    RAISE NOTICE 'h3-pg not installed: map tiles unavailable, game logic unaffected';
END $$;

-- ------------------------------------------------------------
-- Players. deleted_at supports the mandatory in-app account
-- deletion: rows are anonymized, never hard-deleted, because
-- cell_events is append-only and referenced by analytics.
-- ------------------------------------------------------------
CREATE TABLE players (
    player_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    apple_sub     text UNIQUE,              -- Sign in with Apple subject; NULL after deletion
    display_name  text NOT NULL,
    home_anchor   geometry(Point, 4326),    -- ALWAYS pre-fuzzed (~1km offset) before insert
    created_at    timestamptz NOT NULL DEFAULT now(),
    deleted_at    timestamptz               -- tombstone marker
);

-- 28-day trailing earned points with a slow-decay floor (blocks
-- rating-tanking). Recomputed by a nightly job from cell_events.
CREATE TABLE player_ratings (
    player_id   uuid PRIMARY KEY REFERENCES players,
    rating      double precision NOT NULL DEFAULT 0,
    floor_value double precision NOT NULL DEFAULT 0,  -- decays slowly; rating >= floor
    computed_at timestamptz NOT NULL DEFAULT now()
);

-- ------------------------------------------------------------
-- Activities: one uploaded workout from any source.
-- Source-agnostic ingestion is a hard invariant.
-- ------------------------------------------------------------
CREATE TABLE activities (
    activity_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    player_id          uuid NOT NULL REFERENCES players,
    source             text NOT NULL CHECK (source IN ('native','healthkit','garmin')),
    source_activity_id text,                 -- dedupe key for imports
    device_started_at  timestamptz NOT NULL,
    device_ended_at    timestamptz NOT NULL, -- device time drives fairness for late syncs
    uploaded_at        timestamptz NOT NULL DEFAULT now(),
    distance_m         double precision,
    raw_track          jsonb NOT NULL,       -- normalized track; archived to GCS/BQ nightly
    status             text NOT NULL DEFAULT 'pending'
                       CHECK (status IN ('pending','processing','processed','quarantined','failed')),
    flags              text[] NOT NULL DEFAULT '{}',   -- shadow-flags (never user-visible)
    UNIQUE (player_id, source, source_activity_id)
);
CREATE INDEX activities_status_idx ON activities (status) WHERE status = 'pending';
CREATE INDEX activities_player_idx ON activities (player_id, device_ended_at DESC);

-- ------------------------------------------------------------
-- Claims: ONE ROW PER LOOP (an activity can own many).
-- ended_at = LOOP CLOSURE TIME (per-loop clocks; figure-8 lobes
-- compete on the clock at which each actually existed).
-- ------------------------------------------------------------
CREATE TABLE claims (
    claim_id     uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    activity_id  uuid NOT NULL REFERENCES activities,
    player_id    uuid NOT NULL REFERENCES players,
    ended_at     timestamptz NOT NULL,        -- loop closure time, NOT activity end
    closure_kind text NOT NULL CHECK (closure_kind IN ('self_intersection','start_snap')),
    area_m2      double precision NOT NULL,
    polygon      geometry(Polygon, 4326),     -- display/share-card only; game runs on cells
    cells        bigint[] NOT NULL,           -- H3 res-10 fill
    resolved_at  timestamptz                  -- idempotency marker for resolve_claim
);
CREATE INDEX claims_player_idx ON claims (player_id, ended_at DESC);

-- ------------------------------------------------------------
-- Live ownership. One row per currently-owned cell.
-- hardness 0-4, day-gated: +1 per distinct local day traversed.
-- ------------------------------------------------------------
CREATE TABLE cell_ownership (
    cell_id          bigint PRIMARY KEY,
    owner_id         uuid NOT NULL REFERENCES players,
    claim_id         uuid NOT NULL REFERENCES claims,
    first_claimed_at timestamptz NOT NULL,
    last_touched_at  timestamptz NOT NULL,
    expires_at       timestamptz NOT NULL,
    hardness         smallint NOT NULL DEFAULT 0 CHECK (hardness BETWEEN 0 AND 4),
    last_hardened_on date,                    -- day-gate for hardness
    last_refreshed_on date                    -- day-gate for refresh points
);
CREATE INDEX cell_ownership_owner_idx ON cell_ownership (owner_id);
CREATE INDEX cell_ownership_expiry_idx ON cell_ownership (expires_at);

-- ------------------------------------------------------------
-- Append-only event log. Event source for notifications,
-- Phase-3 encirclement recompute, and analytics (nightly BQ export).
-- points + multiplier_json make every scoring event replayable.
-- ------------------------------------------------------------
CREATE TABLE cell_events (
    event_id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    cell_id         bigint NOT NULL,
    claim_id        uuid,
    new_owner       uuid,
    prev_owner      uuid,
    event_type      text NOT NULL CHECK (event_type IN
                    ('capture','steal','refresh','contest','blocked','decay','holding_income')),
    points          double precision NOT NULL DEFAULT 0,
    multiplier_json jsonb,
    -- GAME TIME, not processing time: resolve_claim writes the loop's
    -- closure timestamp here. Heartland qualification, reveal delays, and
    -- Phase-3 encirclement recompute all depend on this. Only wall-clock
    -- events (decay, holding income) use the default.
    occurred_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX cell_events_prev_owner_idx ON cell_events (prev_owner, occurred_at DESC);
CREATE INDEX cell_events_new_owner_idx  ON cell_events (new_owner, occurred_at DESC);
CREATE INDEX cell_events_cell_idx       ON cell_events (cell_id, occurred_at DESC);

-- ------------------------------------------------------------
-- Cell weights: precomputed from population density / POI / OSM
-- land-use. Unrunnable cells (water, freeways, restricted): w=0,
-- runnable=false — ownable and painted, but excluded from every
-- scoring stream. Missing row => w defaults to 1.0 (see function).
-- ------------------------------------------------------------
CREATE TABLE cell_weights (
    cell_id  bigint PRIMARY KEY,
    w        real NOT NULL DEFAULT 1.0 CHECK (w >= 0),
    runnable boolean NOT NULL DEFAULT true
);

-- ------------------------------------------------------------
-- Rulership: table exists, feature DORMANT until Phase 3.
-- ------------------------------------------------------------
CREATE TABLE rulerships (
    subject_id uuid PRIMARY KEY REFERENCES players,
    ruler_id   uuid NOT NULL REFERENCES players,
    since      timestamptz NOT NULL DEFAULT now(),
    coverage   real NOT NULL
);

-- ------------------------------------------------------------
-- Cosmetics: cleanly separated from the points economy (locked
-- monetization decision — a future subscription can gate this
-- table without touching a single gameplay number).
-- ------------------------------------------------------------
CREATE TABLE player_cosmetics (
    player_id   uuid NOT NULL REFERENCES players,
    cosmetic_id text NOT NULL,
    unlocked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (player_id, cosmetic_id)
);

-- ------------------------------------------------------------
-- Exploration layer: first-visit tracking (non-zero-sum).
-- ------------------------------------------------------------
CREATE TABLE cells_explored (
    player_id      uuid NOT NULL REFERENCES players,
    cell_id        bigint NOT NULL,
    first_visited  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (player_id, cell_id)
);

-- ------------------------------------------------------------
-- Remote config: server-delivered tuning constants. The client
-- fetches its subset; beta tuning never requires an app release.
-- ------------------------------------------------------------
CREATE TABLE game_config (
    key        text PRIMARY KEY,
    value      jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- ------------------------------------------------------------
-- Job queue (Postgres-backed for v1; the worker consumes via
-- FOR UPDATE SKIP LOCKED; swap for Pub/Sub behind the same
-- JobQueue interface when volume demands).
-- ------------------------------------------------------------
CREATE TABLE jobs (
    job_id      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind        text NOT NULL,               -- 'process_activity' | 'run_decay' | ...
    payload     jsonb NOT NULL,
    run_after   timestamptz NOT NULL DEFAULT now(),
    attempts    int NOT NULL DEFAULT 0,
    locked_at   timestamptz,
    done_at     timestamptz,
    failed_at   timestamptz,
    error       text
);
CREATE INDEX jobs_ready_idx ON jobs (run_after) WHERE done_at IS NULL AND failed_at IS NULL;

-- ------------------------------------------------------------
-- Notifications with the privacy reveal delay baked into the
-- schema: NOTHING is externally visible before visible_at
-- (ended_at + random 30-90 min). Digest jobs read only rows
-- whose visible_at has passed.
-- ------------------------------------------------------------
CREATE TABLE notifications (
    notification_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    player_id       uuid NOT NULL REFERENCES players,
    kind            text NOT NULL,           -- 'territory_loss' | 'decay_warning' | 'digest'
    payload         jsonb NOT NULL,          -- cells changed; NEVER attacker routes
    created_at      timestamptz NOT NULL DEFAULT now(),
    visible_at      timestamptz NOT NULL,    -- reveal delay enforced here
    sent_at         timestamptz
);
CREATE INDEX notifications_due_idx ON notifications (visible_at) WHERE sent_at IS NULL;
