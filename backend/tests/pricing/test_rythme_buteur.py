"""Rythme buteur revu le 23/12/2026 : saison ramenee vers le passe puis le poste."""
import pytest

from app.pricing.career_blend import _tailles
from app.pricing.postes_reels import poste_reel, postes_depuis_positions
from app.pricing.team_xg import compute_player_shares, rythme_buteur


def _joueur(pid, position, xg90, minutes, **extra):
    return {
        "player_id": pid, "player_name": f"J{pid}", "position": position,
        "matches_played": max(1, round(minutes / 80)), "minutes_played": minutes,
        "npxg_per_90": xg90, "xg_per_90": xg90, "xa_per_90": 0.1,
        "minutes_xg": minutes, "part_non_mesuree": 0.0, **extra,
    }


def test_onyeka_sept_matchs_forts_ne_font_pas_un_titulaire_etabli():
    """671 minutes a 0,58 xG/90, 38 matchs a 0,34 avant : entre les deux."""
    p = _joueur(1, "CM", 0.58, 671, passe_goal_rate=0.34, passe_goal_n90=19.0)
    r, poids = rythme_buteur(p, 671, 671)
    assert 0.33 < r < 0.42
    assert 0.0 < poids < 1.0


def test_plus_l_echantillon_grandit_plus_la_saison_compte():
    taux = [rythme_buteur(_joueur(1, "FW", 0.9, m), m, m)[0] for m in (0, 90, 900, 2700)]
    assert taux == sorted(taux)
    assert taux[0] == pytest.approx(0.347)


def test_quelques_minutes_n_explosent_pas_la_part():
    """Cas reel : 1 minute jouee, 0,55 xG, soit 49,7 xG/90."""
    p = _joueur(1, "CM", 49.7, 1, form_xg_5=0.55, matches_played=5)
    onze = [p] + [_joueur(i, "CM", 0.13, 1800) for i in range(2, 12)]
    part = next(s for s in compute_player_shares(onze, "T", 1.5) if s.player_id == 1).npxg_share
    assert part < 0.15


def test_la_qualite_des_tirs_ne_compte_plus_deux_fois():
    base = _joueur(1, "CM", 0.4, 1800)
    autres = [_joueur(i, "CM", 0.2, 1800) for i in range(2, 12)]

    def part(p):
        return next(s for s in compute_player_shares([p, *autres], "T", 1.5) if s.player_id == 1).npxg_share

    fort = {**base, "shot_accuracy": 0.9, "xg_per_shot": 0.3, "avg_rating": 8.0}
    assert part(fort) == pytest.approx(part(base))


def test_poste_reel_sert_de_repli():
    meneur = rythme_buteur(_joueur(1, "CM", 0, 0, poste_reel="meneur"), 0, 0)[0]
    sentinelle = rythme_buteur(_joueur(1, "CM", 0, 0, poste_reel="sentinelle"), 0, 0)[0]
    assert meneur > 3 * sentinelle


def test_beta_n_utilise_pas_deux_fois_le_passe():
    p = _joueur(1, "FW", 0.5, 900, rythme_beta=True, goal_n90=28.0,
                passe_goal_rate=0.1, passe_goal_n90=18.0)
    assert rythme_buteur(p, 900, 900)[0] == pytest.approx((28 * 0.5 + 7 * 0.347) / 35)


def test_tailles_retire_la_saison_lue_par_alpha():
    but = [(0, 900, 0.6), (1, 1800, 0.3)]
    t = _tailles(but, but, 2026, 2026)
    assert t["goal_n90"] == pytest.approx(10 + 10)
    assert t["passe_goal_rate"] == pytest.approx(0.3)
    assert t["passe_goal_n90"] == pytest.approx(10)
    assert _tailles(but[:1], but[:1], 2026, 2026)["passe_goal_n90"] == 0


@pytest.mark.parametrize("famille,x,y,attendu", [
    ("D", -8, 10, "central"), ("D", 3, 35, "lateral"), ("M", 6, 30, "ailier"),
    ("M", 8, 5, "meneur"), ("M", 0, 8, "milieu"), ("M", -6, 5, "sentinelle"),
    ("F", 10, 5, "avant_centre"), ("F", 10, 25, "attaquant_cote"), ("G", -30, 0, None),
])
def test_poste_reel(famille, x, y, attendu):
    assert poste_reel(famille, x, y) == attendu


def test_positions_rapportees_a_l_equipe_et_entrants_ignores():
    equipe = [{"player_id": i, "pos": "M", "x": 40, "y": 50, "n": 50} for i in range(1, 9)]
    equipe.append({"player_id": 9, "pos": "M", "x": 60, "y": 50, "n": 50})
    equipe.append({"player_id": 10, "pos": "M", "x": 90, "y": 50, "n": 3})
    postes = postes_depuis_positions([equipe])
    assert postes[9] == "meneur"
    assert 10 not in postes
    assert postes_depuis_positions([equipe[:4], []]) == {}
