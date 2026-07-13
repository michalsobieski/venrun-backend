"""Scoring economy tests — spec §4.3 formulas and §10 acceptance criteria."""
import inspect

import pytest

from app.domain import scoring
from app.domain.config import GameConfig
from app.domain.scoring import (
    capture_points,
    hardness_resets_on_steal,
    holding_income,
    refresh_points,
    steal_points,
    underdog_multiplier,
)

CFG = GameConfig()


def test_capture():
    assert capture_points(1.0, CFG).points == 10.0
    assert capture_points(0.0, CFG).points == 0.0  # unrunnable cell: w=0


def test_whale_raids_beginner_worked_example():
    """Acceptance: 30 cells, w=1, hardness 0, defender 5x below
    -> U bottoms at 0.5 -> ~225 points, and cells reset to hardness 0."""
    u = underdog_multiplier(rating_defender=100, rating_attacker=500, cfg=CFG)
    assert u == pytest.approx(0.5)
    per_cell = steal_points(w=1.0, hardness=0, u=u, cfg=CFG).points
    assert 30 * per_cell == pytest.approx(225.0)
    assert hardness_resets_on_steal(u, CFG) is True


def test_underdog_punching_up_caps():
    u = underdog_multiplier(rating_defender=5000, rating_attacker=100, cfg=CFG)
    assert u == pytest.approx(2.5)  # capped
    assert hardness_resets_on_steal(u, CFG) is False


def test_steal_hardness_premium():
    """Hard cells pay more when they fall: h=4 -> x2 vs h=0."""
    p0 = steal_points(1.0, 0, 1.0, CFG).points
    p4 = steal_points(1.0, 4, 1.0, CFG).points
    assert p4 == pytest.approx(2.0 * p0)


def test_vassal_multiplier_dormant_in_v1():
    """Phase 3 flag off: is_vassal_vs_ruler must change nothing."""
    a = steal_points(1.0, 2, 2.0, CFG, is_vassal_vs_ruler=True).points
    b = steal_points(1.0, 2, 2.0, CFG, is_vassal_vs_ruler=False).points
    assert a == b


def test_vassal_multiplier_caps_when_enabled():
    cfg = GameConfig(enable_rulership=True)
    r = steal_points(1.0, 0, u=2.5, cfg=cfg, is_vassal_vs_ruler=True)
    # 2.5 * 2 = 5 -> capped at 3.0
    assert r.multiplier_inputs["combined_multiplier"] == pytest.approx(3.0)


def test_holding_income_sublinear():
    """Owning 10x the territory yields ~5x the income."""
    h1 = holding_income(100, CFG).points
    h10 = holding_income(1000, CFG).points
    assert h10 / h1 == pytest.approx(10 ** 0.7, rel=1e-6)
    assert 4.0 < h10 / h1 < 6.0


def test_refresh_and_zero_weight():
    assert refresh_points(1.0, CFG).points == 2.0
    assert refresh_points(0.0, CFG).points == 0.0
    assert holding_income(0.0, CFG).points == 0.0


def test_every_score_result_carries_replay_inputs():
    for r in (
        capture_points(1.2, CFG),
        steal_points(1.2, 3, 1.7, CFG),
        refresh_points(0.8, CFG),
        holding_income(250, CFG),
    ):
        assert r.multiplier_inputs  # non-empty: offline recompute possible


def test_no_code_path_awards_points_from_distance_or_pace():
    """Acceptance criterion, enforced structurally: no scoring function
    accepts distance, pace, or speed."""
    banned = {"distance", "pace", "speed", "km", "meters"}
    for name, fn in inspect.getmembers(scoring, inspect.isfunction):
        params = set(inspect.signature(fn).parameters)
        assert not (params & banned), f"{name} accepts {params & banned}"
