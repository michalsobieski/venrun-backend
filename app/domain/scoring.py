"""Scoring economy — pure functions, spec §4.3.

Invariants (locked decisions):
  * NO points for distance or pace, ever. There is deliberately no function
    in this module that accepts distance or speed.
  * All constants come from GameConfig (tunable without deploy).
  * Every scoring event must be logged with its inputs (multiplier_json) so
    tuning changes can be replayed against history — the SQL layer enforces
    this; these functions return the inputs alongside the result.
  * Phase 3 multipliers (vassal x2, ring-defense x1.5) exist here but are
    dead code paths until cfg.enable_rulership flips.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import GameConfig


@dataclass(frozen=True)
class ScoreResult:
    points: float
    multiplier_inputs: dict  # goes verbatim into cell_events.multiplier_json


def clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def underdog_multiplier(
    rating_defender: float, rating_attacker: float, cfg: GameConfig
) -> float:
    """U = clamp(floor, cap, (R_def / R_att)^exp).

    Ratings are 28-day trailing EARNED POINTS with a slow-decay floor
    (computed upstream); the floor blocks rating-tanking.
    """
    ra = max(1e-9, rating_attacker)
    rd = max(1e-9, rating_defender)
    return clamp((rd / ra) ** cfg.underdog_exponent, cfg.underdog_floor, cfg.underdog_cap)


def capture_points(w: float, cfg: GameConfig) -> ScoreResult:
    return ScoreResult(
        points=cfg.capture_base * w,
        multiplier_inputs={"w": w, "base": cfg.capture_base},
    )


def steal_points(
    w: float,
    hardness: int,
    u: float,
    cfg: GameConfig,
    *,
    is_vassal_vs_ruler: bool = False,
) -> ScoreResult:
    """15 · w · U · (1 + 0.25·hardness); vassal x2 dormant until Phase 3.

    Multiplier stacking is capped (combined_multiplier_cap) because stacking
    is where scoring systems get exploited.
    """
    mult = u
    if cfg.enable_rulership and is_vassal_vs_ruler:
        mult = min(cfg.combined_multiplier_cap, u * cfg.vassal_steal_multiplier)
    pts = cfg.steal_base * w * mult * (1.0 + cfg.steal_hardness_coeff * hardness)
    return ScoreResult(
        points=pts,
        multiplier_inputs={
            "w": w,
            "hardness": hardness,
            "U": u,
            "combined_multiplier": mult,
            "vassal": bool(cfg.enable_rulership and is_vassal_vs_ruler),
            "base": cfg.steal_base,
        },
    )


def refresh_points(w: float, cfg: GameConfig, *, ring_defense: bool = False) -> ScoreResult:
    """2 · w, max once per cell per day (day-gating enforced in SQL).
    Ring-defense x1.5 dormant until Phase 3."""
    mult = cfg.ring_defense_multiplier if (cfg.enable_rulership and ring_defense) else 1.0
    return ScoreResult(
        points=cfg.refresh_base * w * mult,
        multiplier_inputs={"w": w, "ring_defense": mult != 1.0, "base": cfg.refresh_base},
    )


def holding_income(sum_w_owned: float, cfg: GameConfig) -> ScoreResult:
    """Daily tick: 3 · (Σw)^0.7 — sublinear so hoarding decays.
    Zero-weight (unrunnable) cells add nothing to the sum by construction."""
    pts = cfg.holding_coeff * max(0.0, sum_w_owned) ** cfg.holding_exponent
    return ScoreResult(
        points=pts,
        multiplier_inputs={
            "sum_w": sum_w_owned,
            "coeff": cfg.holding_coeff,
            "exp": cfg.holding_exponent,
        },
    )


def hardness_resets_on_steal(u: float, cfg: GameConfig) -> bool:
    """Punching down (U at floor): loser's cells reset to hardness 0 so the
    raid is cheap to reverse — whale raids on beginners are dead money."""
    return u <= cfg.underdog_floor + 1e-9
