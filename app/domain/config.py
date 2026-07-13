"""Game configuration.

Every constant here is a tuning knob, not a truth (open questions §12:
heartland rule and loop-area thresholds are deliberately unpinned).
Defaults live in code; production values live in the `game_config` table
and override these at load. The client fetches its subset via /v1/config
so beta tuning never requires an app release.
"""
from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any


@dataclass
class GameConfig:
    # --- geometry / cleaning ---
    max_speed_mps: float = 8.0            # outlier gate: implied speed above this drops the point
    smoothing_window: int = 5             # moving-average window (points)
    simplify_tolerance_m: float = 6.0     # Douglas-Peucker
    snap_close_tolerance_m: float = 50.0  # start/end snap (proposed 40-60m, validate in beta)
    min_loop_area_m2: float = 4_000.0     # kills GPS-jitter micro-loops & out-and-back slivers
    max_area_factor: float = 1.15         # anti-cheat: area vs. isoperimetric max (L^2/4pi)

    # --- classification (cadence, steps/min) ---
    walk_cadence_min: float = 60.0
    run_cadence_min: float = 140.0
    riding_speed_min_mps: float = 6.5     # sustained, with no step signal
    classify_window_s: float = 30.0

    # --- territory ---
    decay_days: int = 21
    hardness_max: int = 4
    heartland_min_distinct_days: int = 4   # UNPINNED (config-tunable)
    heartland_window_days: int = 14        # UNPINNED (config-tunable)

    # --- economy ---
    capture_base: float = 10.0
    steal_base: float = 15.0
    steal_hardness_coeff: float = 0.25
    refresh_base: float = 2.0
    refresh_max_per_cell_per_day: int = 1
    holding_coeff: float = 3.0
    holding_exponent: float = 0.7
    underdog_exponent: float = 0.6
    underdog_floor: float = 0.5
    underdog_cap: float = 2.5
    combined_multiplier_cap: float = 3.0   # dormant until Phase 3 (vassal x2 stacking)
    rating_window_days: int = 28

    # --- phase flags (Phase 2/3 features ship dark) ---
    enable_rulership: bool = False
    enable_squads: bool = False
    vassal_steal_multiplier: float = 2.0   # dormant
    ring_defense_multiplier: float = 1.5   # dormant

    # --- notifications / privacy ---
    reveal_delay_min_s: int = 30 * 60
    reveal_delay_max_s: int = 90 * 60
    daily_push_cap: int = 3

    # --- H3 ---
    h3_resolution: int = 10

    # Keys safe to expose to the client (geometry constants the app needs
    # for live on-device loop detection — must match server behavior).
    CLIENT_KEYS: tuple = field(
        default=(
            "max_speed_mps",
            "smoothing_window",
            "simplify_tolerance_m",
            "snap_close_tolerance_m",
            "min_loop_area_m2",
            "h3_resolution",
        ),
        repr=False,
    )

    @classmethod
    def from_overrides(cls, overrides: dict[str, Any]) -> "GameConfig":
        valid = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in overrides.items() if k in valid})

    def client_view(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.CLIENT_KEYS}
