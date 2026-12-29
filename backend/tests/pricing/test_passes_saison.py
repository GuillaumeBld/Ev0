"""Passes decisives de la saison dans le rythme passeur (29/12/2026)."""
import pytest

from app.pricing.team_xg import _melanger_passes_saison, compute_player_shares


def _j(pid, passes=2):
    return {"player_id": pid, "player_name": f"J{pid}", "position": "CM", "matches_played": 20,
            "minutes_played": 1800, "minutes_saison": 1800, "npxg_per_90": 0.1, "xg_per_90": 0.1,
            "xa_per_90": 0.12, "carriere_xa_per_90": 0.12, "assist_n90": 40.0, "assists_total": passes}


def test_le_rythme_suit_les_passes_donnees():
    assert _melanger_passes_saison(0.1, {"minutes_saison": 1800, "assists_total": 2}) == pytest.approx(0.1)
    haut = _melanger_passes_saison(0.1, {"minutes_saison": 1800, "assists_total": 10})
    assert haut == pytest.approx(0.7 * 0.1 + 0.3 * 13 / 50)
    assert _melanger_passes_saison(0.1, {"minutes_saison": 1800, "assists_total": 0}) < 0.1


def test_sans_match_cette_saison_rien_ne_change():
    assert _melanger_passes_saison(0.1, {}) == 0.1
    assert _melanger_passes_saison(0.1, {"minutes_saison": 0, "assists_total": 5}) == 0.1
    assert _melanger_passes_saison(0.1, {"minutes_saison": 900}) == 0.1


def test_le_total_de_l_equipe_et_les_buteurs_ne_bougent_pas():
    avec = {s.player_id: s for s in compute_player_shares([_j(1, 10)] + [_j(i) for i in range(2, 12)], "T", 1.5)}
    sans = {s.player_id: s for s in compute_player_shares([_j(i) for i in range(1, 12)], "T", 1.5)}
    assert avec[1].xa_share > sans[1].xa_share
    assert sum(s.xa_share for s in avec.values()) == pytest.approx(1.0)
    assert all(avec[i].npxg_share == pytest.approx(sans[i].npxg_share) for i in avec)
