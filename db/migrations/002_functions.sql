-- ============================================================
-- 002_functions.sql — claim resolution, decay, deletion
-- ============================================================

-- ------------------------------------------------------------
-- resolve_claim: authoritative per-loop resolution + scoring.
--
-- Rules encoded here (spec §4.2/§4.3):
--   * newest run wins:     claims.ended_at (loop closure) decides
--   * exact-tie tiebreak:  lower claim_id wins (deterministic => idempotent)
--   * expired cells:       treated as unclaimed before physical removal
--   * heartland:           frequency-gated cells can only be CONTESTED
--                          to neutral, never stolen
--   * deadlock avoidance:  cells locked in sorted order, always
--   * idempotency:         a claim already resolved is a no-op
--   * scoring:             capture 10w | steal 15·w·U·(1+0.25h) |
--                          refresh 2w day-gated; U and hardness-reset
--                          are computed by the caller (Python owns the
--                          rating query); w=0 cells paint but score 0
--   * every event row carries points + multiplier_json (replayable)
-- ------------------------------------------------------------
CREATE OR REPLACE FUNCTION resolve_claim(
    p_claim_id        uuid,
    p_underdog        double precision,          -- U, computed by caller from ratings
    p_hardness_reset  boolean,                   -- caller: U at floor => reset stolen cells
    p_heartland_min_days int DEFAULT 4,          -- config: heartland_min_distinct_days
    p_heartland_window   interval DEFAULT interval '14 days',
    p_decay               interval DEFAULT interval '21 days'
) RETURNS TABLE (
    captured int, stolen int, refreshed int, contested int, blocked int,
    points_total double precision
)
LANGUAGE plpgsql AS $$
DECLARE
    v_player   uuid;
    v_ended_at timestamptz;
    v_cells    bigint[];
    v_cell     bigint;
    v_row      cell_ownership%ROWTYPE;
    v_w        real;
    v_pts      double precision;
    v_day      date;
    n_cap int := 0; n_steal int := 0; n_ref int := 0; n_con int := 0; n_blk int := 0;
    v_total double precision := 0;
    v_heartland boolean;
BEGIN
    SELECT c.player_id, c.ended_at, c.cells
      INTO v_player, v_ended_at, v_cells
      FROM claims c WHERE c.claim_id = p_claim_id
      FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'unknown claim %', p_claim_id;
    END IF;

    -- Idempotency: already resolved -> return zeros, change nothing.
    IF EXISTS (SELECT 1 FROM claims c WHERE c.claim_id = p_claim_id AND c.resolved_at IS NOT NULL) THEN
        RETURN QUERY SELECT 0,0,0,0,0, 0::double precision;
        RETURN;
    END IF;

    v_day := (v_ended_at AT TIME ZONE 'utc')::date;

    -- Lock existing ownership rows for these cells IN SORTED ORDER:
    -- concurrent overlapping claims queue instead of deadlocking.
    PERFORM 1 FROM cell_ownership
     WHERE cell_id = ANY (v_cells)
     ORDER BY cell_id
     FOR UPDATE;

    -- Iterate cells in sorted order (matches the lock order above).
    v_cells := ARRAY(SELECT unnest(v_cells) ORDER BY 1);
    FOREACH v_cell IN ARRAY v_cells
    LOOP
        SELECT coalesce(w, 1.0) INTO v_w FROM cell_weights WHERE cell_id = v_cell;
        IF NOT FOUND THEN v_w := 1.0; END IF;

        SELECT * INTO v_row FROM cell_ownership WHERE cell_id = v_cell;

        IF NOT FOUND OR v_row.expires_at <= v_ended_at THEN
            -- ---- CAPTURE (unclaimed or expired-not-yet-decayed) ----
            v_pts := 10.0 * v_w;
            INSERT INTO cell_ownership (cell_id, owner_id, claim_id,
                    first_claimed_at, last_touched_at, expires_at,
                    hardness, last_hardened_on, last_refreshed_on)
            VALUES (v_cell, v_player, p_claim_id,
                    v_ended_at, v_ended_at, v_ended_at + p_decay,
                    0, v_day, NULL)
            ON CONFLICT (cell_id) DO UPDATE SET
                owner_id = EXCLUDED.owner_id, claim_id = EXCLUDED.claim_id,
                first_claimed_at = EXCLUDED.first_claimed_at,
                last_touched_at = EXCLUDED.last_touched_at,
                expires_at = EXCLUDED.expires_at,
                hardness = 0, last_hardened_on = EXCLUDED.last_hardened_on,
                last_refreshed_on = NULL;
            INSERT INTO cell_events (cell_id, claim_id, new_owner, prev_owner, event_type, points, multiplier_json, occurred_at)
            VALUES (v_cell, p_claim_id, v_player,
                    CASE WHEN v_row.cell_id IS NOT NULL THEN v_row.owner_id END,
                    'capture', v_pts, jsonb_build_object('w', v_w), v_ended_at);
            n_cap := n_cap + 1; v_total := v_total + v_pts;

        ELSIF v_row.owner_id = v_player THEN
            -- ---- REFRESH own cell ----
            v_pts := 0;
            IF v_row.last_refreshed_on IS DISTINCT FROM v_day THEN
                v_pts := 2.0 * v_w;   -- day-gated
            END IF;
            UPDATE cell_ownership SET
                last_touched_at = GREATEST(last_touched_at, v_ended_at),
                expires_at = GREATEST(expires_at, v_ended_at + p_decay),
                claim_id = p_claim_id,
                hardness = LEAST(4, hardness + CASE WHEN last_hardened_on IS DISTINCT FROM v_day THEN 1 ELSE 0 END),
                last_hardened_on = v_day,
                last_refreshed_on = CASE WHEN v_pts > 0 THEN v_day ELSE last_refreshed_on END
            WHERE cell_id = v_cell;
            INSERT INTO cell_events (cell_id, claim_id, new_owner, prev_owner, event_type, points, multiplier_json, occurred_at)
            VALUES (v_cell, p_claim_id, v_player, v_player, 'refresh', v_pts,
                    jsonb_build_object('w', v_w, 'day_gated', v_pts = 0), v_ended_at);
            n_ref := n_ref + 1; v_total := v_total + v_pts;

        ELSE
            -- Newest-wins guard: an OLDER loop cannot take a cell touched later.
            -- Tie: lower claim_id wins (deterministic, idempotent re-order).
            IF v_row.last_touched_at > v_ended_at
               OR (v_row.last_touched_at = v_ended_at AND v_row.claim_id < p_claim_id) THEN
                n_blk := n_blk + 1;
                CONTINUE;  -- rival's newer touch stands; no event
            END IF;

            -- Heartland check: defender genuinely re-runs this cell on a
            -- habitual cadence -> cannot be stolen, only contested to neutral.
            SELECT count(DISTINCT (occurred_at AT TIME ZONE 'utc')::date)
                   >= p_heartland_min_days
              INTO v_heartland
              FROM cell_events e
             WHERE e.cell_id = v_cell
               AND e.new_owner = v_row.owner_id
               AND e.event_type IN ('capture','steal','refresh')
               AND e.occurred_at >= v_ended_at - p_heartland_window;

            IF v_heartland THEN
                -- ---- CONTEST to neutral (blocked steal) ----
                DELETE FROM cell_ownership WHERE cell_id = v_cell;
                INSERT INTO cell_events (cell_id, claim_id, new_owner, prev_owner, event_type, points, multiplier_json, occurred_at)
                VALUES (v_cell, p_claim_id, NULL, v_row.owner_id, 'contest', 0,
                        jsonb_build_object('w', v_w, 'heartland', true), v_ended_at);
                n_con := n_con + 1;
            ELSE
                -- ---- STEAL ----
                v_pts := 15.0 * v_w * p_underdog * (1.0 + 0.25 * v_row.hardness);
                INSERT INTO cell_events (cell_id, claim_id, new_owner, prev_owner, event_type, points, multiplier_json, occurred_at)
                VALUES (v_cell, p_claim_id, v_player, v_row.owner_id, 'steal', v_pts,
                        jsonb_build_object('w', v_w, 'U', p_underdog,
                                           'hardness', v_row.hardness,
                                           'hardness_reset', p_hardness_reset), v_ended_at);
                UPDATE cell_ownership SET
                    owner_id = v_player, claim_id = p_claim_id,
                    first_claimed_at = v_ended_at,
                    last_touched_at = v_ended_at,
                    expires_at = v_ended_at + p_decay,
                    hardness = CASE WHEN p_hardness_reset THEN 0 ELSE 0 END,
                    -- stolen cells always restart at hardness 0 for the new
                    -- owner; p_hardness_reset is logged for the punch-down
                    -- economics audit trail
                    last_hardened_on = v_day,
                    last_refreshed_on = NULL
                WHERE cell_id = v_cell;
                n_steal := n_steal + 1; v_total := v_total + v_pts;
            END IF;
        END IF;
    END LOOP;

    UPDATE claims SET resolved_at = now() WHERE claim_id = p_claim_id;

    RETURN QUERY SELECT n_cap, n_steal, n_ref, n_con, n_blk, v_total;
END;
$$;

-- ------------------------------------------------------------
-- run_decay: batch-expire ownership; expired cells are ALREADY
-- treated as unclaimed by resolve_claim, so this job is cleanup +
-- decay events for notifications ("your Elm St territory faded").
-- ------------------------------------------------------------
CREATE OR REPLACE FUNCTION run_decay(p_now timestamptz DEFAULT now())
RETURNS int
LANGUAGE plpgsql AS $$
DECLARE
    v_count int;
BEGIN
    WITH gone AS (
        DELETE FROM cell_ownership
         WHERE expires_at <= p_now
        RETURNING cell_id, owner_id
    )
    INSERT INTO cell_events (cell_id, claim_id, new_owner, prev_owner, event_type, points)
    SELECT cell_id, NULL, NULL, owner_id, 'decay', 0 FROM gone;
    GET DIAGNOSTICS v_count = ROW_COUNT;
    RETURN v_count;
END;
$$;

-- ------------------------------------------------------------
-- delete_player: mandatory in-app account deletion (App Store).
-- Tombstone strategy: anonymize the player row, release all
-- territory (as decay events), drop private data. cell_events
-- history keeps the opaque uuid (no PII) for economy integrity.
-- ------------------------------------------------------------
CREATE OR REPLACE FUNCTION delete_player(p_player_id uuid)
RETURNS void
LANGUAGE plpgsql AS $$
BEGIN
    -- release territory
    WITH gone AS (
        DELETE FROM cell_ownership WHERE owner_id = p_player_id
        RETURNING cell_id
    )
    INSERT INTO cell_events (cell_id, claim_id, new_owner, prev_owner, event_type, points)
    SELECT cell_id, NULL, NULL, p_player_id, 'decay', 0 FROM gone;

    -- Scrub private data. Activities/claims rows survive (claims reference
    -- activities; the event log references claims) but everything that
    -- reconstructs WHERE this person ran is removed: raw GPS, polygons,
    -- claimed-cell sets, import identifiers.
    UPDATE activities SET raw_track = '{}'::jsonb, source_activity_id = NULL,
                          distance_m = NULL, flags = '{}'
     WHERE player_id = p_player_id;
    UPDATE claims SET polygon = NULL, cells = '{}' WHERE player_id = p_player_id;
    DELETE FROM notifications WHERE player_id = p_player_id;
    DELETE FROM cells_explored WHERE player_id = p_player_id;
    DELETE FROM player_ratings WHERE player_id = p_player_id;
    DELETE FROM rulerships WHERE subject_id = p_player_id OR ruler_id = p_player_id;

    -- tombstone
    UPDATE players SET
        apple_sub = NULL,
        display_name = 'Deleted Runner',
        home_anchor = NULL,
        deleted_at = now()
    WHERE player_id = p_player_id;
END;
$$;
