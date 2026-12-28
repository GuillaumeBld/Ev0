"""Passeurs ayant peu joue cette saison (28/12/2026)."""
import pytest

from app.pricing.team_xg import _decote_peu_joue, compute_player_shares


def _j(pid, saison=None):
    p = {"player_id": pid, "player_name": f"J{pid}", "position": "CM", "matches_played": 20,
         "minutes_played": 1800, "npxg_per_90": 0.1, "xg_per_90": 0.1, "xa_per_90": 0.12,
         "carriere_xa_per_90": 0.12, "assist_n90": 40.0}
    return p if saison is None else {**p, "minutes_saison": saison}


def test_la_decote_diminue_avec_les_matchs():
    assert _decote_peu_joue({}) == 1.0
    assert _decote_peu_joue({"minutes_saison": 0}) == pytest.approx(0.6)
    assert _decote_peu_joue({"minutes_saison": 180}) == pytest.approx(0.8)
    assert 0.92 < _decote_peu_joue({"minutes_saison": 900}) < 0.95


def test_le_reste_du_onze_recupere_la_difference_et_le_but_ne_bouge_pas():
    parts = {s.player_id: s for s in compute_player_shares(
        [_j(1, 0)] + [_j(i, 1800) for i in range(2, 12)], "T", 1.5)}
    temoin = {s.player_id: s for s in compute_player_shares([_j(i) for i in range(1, 12)], "T", 1.5)}
    assert parts[1].xa_share < temoin[1].xa_share
    assert parts[2].xa_share > temoin[2].xa_share
    assert sum(s.xa_share for s in parts.values()) == pytest.approx(1.0)
    assert all(parts[i].npxg_share == pytest.approx(temoin[i].npxg_share) for i in parts)


def test_debut_de_saison_personne_n_a_joue_rien_ne_change():
    parts = compute_player_shares([_j(i, 0) for i in range(1, 12)], "T", 1.5)
    assert all(s.xa_share == pytest.approx(1 / 11) for s in parts)
