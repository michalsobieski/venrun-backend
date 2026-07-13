-- ============================================================
-- 003_seed_config.sql — remote-config defaults
-- Mirrors app/domain/config.py defaults. Change values HERE (or
-- via admin tooling), never by redeploying code, and never by
-- shipping an app release: the client reads /v1/config.
-- ============================================================
INSERT INTO game_config (key, value) VALUES
  ('max_speed_mps',                 '8.0'),
  ('smoothing_window',              '5'),
  ('simplify_tolerance_m',          '6.0'),
  ('snap_close_tolerance_m',        '50.0'),
  ('min_loop_area_m2',              '4000.0'),
  ('max_area_factor',               '1.15'),
  ('walk_cadence_min',              '60.0'),
  ('run_cadence_min',               '140.0'),
  ('riding_speed_min_mps',          '6.5'),
  ('classify_window_s',             '30.0'),
  ('decay_days',                    '21'),
  ('heartland_min_distinct_days',   '4'),
  ('heartland_window_days',         '14'),
  ('underdog_exponent',             '0.6'),
  ('underdog_floor',                '0.5'),
  ('underdog_cap',                  '2.5'),
  ('combined_multiplier_cap',       '3.0'),
  ('holding_coeff',                 '3.0'),
  ('holding_exponent',              '0.7'),
  ('rating_window_days',            '28'),
  ('enable_rulership',              'false'),
  ('enable_squads',                 'false'),
  ('reveal_delay_min_s',            '1800'),
  ('reveal_delay_max_s',            '5400'),
  ('daily_push_cap',                '3'),
  ('h3_resolution',                 '10')
ON CONFLICT (key) DO NOTHING;
