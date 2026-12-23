"""Les passes cles entrent dans le rythme passeur (23/12/2026)."""
import pytest

from app.pricing.team_xg import _melanger_passes_cles, compute_player_shares


def _joueur(pid, cles, minutes=1800):
    return {
        "player_id": pid, "player_name": f"J{pid}", "position": "CM",
        "matches_played": max(1, minutes // 90), "minutes_played": minutes,
        "npxg_per_90": 0.1, "xg_per_90": 0.1, "xa_per_90": 0.12, "minutes_xg": minutes,
        "part_non_mesuree": 0.0, "carriere_xa_per_90": 0.12, "assist_n90": 40.0,
        "key_pass_per_90": cles,
    }


def test_sans_passe_cle_renseignee_rien_ne_change():
    assert _melanger_passes_cles(0.2, {"key_pass_per_90": None}, 1800) == 0.2
    assert _melanger_passes_cles(0.2, {"key_pass_per_90": 2.0}, 0) == 0.2


def test_le_poids_monte_avec_les_matchs():
    r = [_melanger_passes_cles(0.1, {"key_pass_per_90": 3.0}, 90 * n) for n in (1, 5, 20)]
    assert 0.1 < r[0] < r[1] < r[2] < 0.3


def test_a_rythme_egal_le_createur_prend_plus_et_le_total_reste_un():
    onze = [_joueur(1, 3.0)] + [_joueur(i, 1.0) for i in range(2, 12)]
    parts = {s.player_id: s.xa_share for s in compute_player_shares(onze, "T", 1.5)}
    assert parts[1] > parts[2]
    assert sum(parts.values()) == pytest.approx(1.0)
