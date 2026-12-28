"""La cote sans sub suppose le joueur titulaire (28/12/2026)."""
import pytest

from app.pricing import team_xg
from app.pricing.temps_jeu import minutes_titulaire


def _j(pid, **k):
    return {"player_id": pid, "player_name": f"J{pid}", "position": "CM", "matches_played": 20,
            "minutes_played": 1000, "npxg_per_90": 0.15, "xg_per_90": 0.15, "xa_per_90": 0.1,
            "form_xg_5": 0.4, **k}


def _cotes(**k):
    onze = [_j(1, **k)] + [_j(i) for i in range(2, 12)]
    return {a.player_id: a for a in team_xg.compute_lineup_allocation(onze, set(range(1, 12)), "T", 1.5)}


def test_minutes_ramenees_vers_le_poste():
    assert minutes_titulaire("ATT", 0, 0) == 70
    assert minutes_titulaire("ATT", 1800, 20) == pytest.approx(88.18, abs=0.01)


def test_seule_la_cote_sans_sub_bouge():
    avant, apres = _cotes(), _cotes(minutes_titulaire=80.0)
    assert avant[1].expected_minutes == 50 and apres[1].expected_minutes == 80
    assert apres[1].fair_odds_goal < avant[1].fair_odds_goal
    assert apres[1].fair_odds_assist < avant[1].fair_odds_assist
    for i in avant:
        assert apres[i].fair_odds_goal_supersub == avant[i].fair_odds_goal_supersub
        assert apres[i].fair_odds_assist_supersub == avant[i].fair_odds_assist_supersub
    assert apres[1].fair_odds_goal > apres[1].fair_odds_goal_supersub
