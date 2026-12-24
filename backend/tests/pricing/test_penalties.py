"""Repartition des penalties entre les tireurs probables (23/12/2026)."""
import math

import pytest

from app.pricing import team_xg
from app.pricing.penalties import (
    PART_XG_PENALTY,
    parts_penalty,
    proba_penalty,
    retirer_penalties_saison,
)


def _j(pid, xg=0.15, pen=0.0):
    return {"player_id": pid, "player_name": f"J{pid}", "position": "CM", "matches_played": 20,
            "minutes_played": 1800, "npxg_per_90": xg, "xg_per_90": xg, "xa_per_90": 0.1,
            "pen_historique": pen}


def _cotes(joueurs, pen_id=None, xi=range(1, 12)):
    a = team_xg.compute_lineup_allocation(joueurs, set(xi), "T", 1.5, pen_taker_id=pen_id)
    return {x.player_id: x for x in a}


def _lam(a):
    return -math.log(1 - a.p_goal_supersub)


def test_pas_de_penalty_sous_son_xg():
    assert proba_penalty(0.7, 1, 1, 1) == 0.0
    assert proba_penalty(0.7884, 1, 1, 1) > 0.8
    assert proba_penalty(None, None, None, None) == 0.0


def test_les_postes_totalisent_un():
    p = parts_penalty({1: 3.0}, {1: 0.1, 2: 0.4, 3: 0.2}, {1, 2})
    assert p[1] + p[2] == pytest.approx(1.0)
    assert p[1] > 0.8 and 0 < p[3] < p[2]
    assert parts_penalty({}, {1: 0.0}, {1}) == {}


def test_le_tireur_habituel_monte_et_le_total_ne_bouge_pas():
    sans = _cotes([_j(i) for i in range(1, 12)])
    avec = _cotes([_j(i, pen=4.0 if i == 3 else 0.0) for i in range(1, 12)])
    assert _lam(avec[3]) > _lam(sans[3]) + 0.08
    for c in (sans, avec):
        assert sum(map(_lam, c.values())) == pytest.approx(1.5, abs=0.002)
    assert [i for i, a in avec.items() if a.is_pen_taker] == [3]
    assert not any(a.is_pen_taker for a in sans.values())


def test_le_tireur_designe_prend_tout():
    c = _cotes([_j(i, pen=4.0 if i == 3 else 0.0) for i in range(1, 12)], pen_id=5)
    assert c[5].lambda_penalty == pytest.approx(PART_XG_PENALTY * 1.5)
    assert c[3].lambda_penalty == 0.0


def test_retrait_des_penalties_de_la_saison():
    p = {"npxg_per_90": 0.5, "xg_per_90": 0.5, "goals_total": 10, "minutes_played": 900}
    retirer_penalties_saison(p, 2.0)
    assert p["npxg_per_90"] == pytest.approx(0.5 - 0.1576)
    assert p["goals_total"] == pytest.approx(8.4)
    retirer_penalties_saison(p, 50.0)
    assert 0 < p["npxg_per_90"] < 0.001
