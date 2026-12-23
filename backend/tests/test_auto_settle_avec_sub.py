"""Un pari "ou son remplacant" suit la feuille de match.

Jusqu'au 23/12/2026 les changements etaient enregistres mais jamais lus par le
reglement : le but du remplacant etait inscrit PERDU.
"""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.ingestion.auto_settle import Changement, Regleur, remplacants
from app.ingestion.bzzoiro.sync_incidents import _parse_incidents

COUP_ENVOI = datetime(2026, 12, 20, 15, tzinfo=UTC)


def _reco(market="supersub", bet="goalscorer", pid=10, nom="Jean Titulaire", **k):
    return SimpleNamespace(id=1, player_id=pid, player_name=nom, market_type=market, bet_type=bet,
              best_odds=3.0, generated_utc=k.get("genere", COUP_ENVOI - timedelta(hours=1)))


def _but(pid, nom, type_="goal"):
    return SimpleNamespace(player_id=pid, player_name=nom, event_type=type_)


def _sub(eid, enom, sid, snom):
    return SimpleNamespace(player_id=eid, player_name=enom, related_player_id=sid,
              related_player_name=snom, event_type="substitution")


def _regleur(events, minutes, apres=timedelta(hours=3)):
    r = Regleur(None, maintenant=COUP_ENVOI + apres)
    buts = [e for e in events if e.event_type in ("goal", "penalty_goal", "own_goal")]
    f = SimpleNamespace(id=1, external_id="bzz_1", home_score=len(buts), away_score=0,
           home_team="A", away_team="B", kickoff_utc=COUP_ENVOI, status="finished")
    r._minutes_id[1] = minutes
    r._couverture[1] = {"types": {e.event_type for e in events}, "goals": len(buts)}

    async def evs(_f, types):
        return [e for e in events if e.event_type in types]

    r._evenements_du_match = evs
    return r, f


MINUTES = {10: 60.0, 20: 30.0, 30: 10.0, 40: 90.0}


async def _resultat(events, reco=None, minutes=MINUTES, **k):
    r, f = _regleur(events, minutes, **k)
    return (await r.verdict(reco or _reco(), f)).resultat


async def test_but_du_remplacant_gagne():
    ev = [_sub(20, "R. Entrant", 10, "J. Titulaire"), _but(20, "R. Entrant")]
    assert await _resultat(ev) == "won"


async def test_meme_but_perdu_pour_un_pari_sans_sub():
    ev = [_sub(20, "R. Entrant", 10, "J. Titulaire"), _but(20, "R. Entrant")]
    assert await _resultat(ev, _reco("standard")) == "lost"


async def test_remplacant_du_remplacant_gagne():
    ev = [_sub(30, "T. Dernier", 20, "R. Entrant"), _sub(20, "R. Entrant", 10, "J. Titulaire"),
          _but(30, "T. Dernier")]
    assert await _resultat(ev) == "won"


async def test_passe_du_remplacant_gagne_le_pari_passeur_seulement():
    ev = [_sub(20, "R. Entrant", 10, "J. Titulaire"), _but(40, "A. Autre"),
          _but(20, "R. Entrant", "assist")]
    assert await _resultat(ev, _reco(bet="assist")) == "won"
    assert await _resultat(ev) == "lost"


async def test_entrant_d_un_autre_joueur_ne_compte_pas():
    ev = [_sub(20, "R. Entrant", 40, "A. Autre"), _but(20, "R. Entrant")]
    assert await _resultat(ev) == "lost"


async def test_csc_du_remplacant_ne_gagne_pas():
    ev = [_sub(20, "R. Entrant", 10, "J. Titulaire"), _but(20, "R. Entrant", "own_goal")]
    assert await _resultat(ev) == "lost"


async def test_joueur_jamais_entre_reste_annule():
    ev = [_sub(20, "R. Entrant", 40, "A. Autre"), _but(20, "R. Entrant")]
    assert await _resultat(ev, minutes={**MINUTES, 10: 0.0}) == "void"


async def test_sans_aucun_changement_publie_on_attend_puis_perdu():
    ev = [_but(40, "A. Autre")]
    assert await _resultat(ev) is None
    assert await _resultat(ev, apres=timedelta(hours=7)) == "lost"
    # Le joueur a marque lui-meme : rien a attendre.
    assert await _resultat([_but(10, "J. Titulaire")]) == "won"


async def test_cote_sans_sub_d_avant_le_24_11_non_creditee():
    ev = [_sub(20, "R. Entrant", 10, "J. Titulaire"), _but(20, "R. Entrant")]
    assert await _resultat(ev, _reco(genere=datetime(2026, 11, 20, tzinfo=UTC))) == "lost"


def test_ancien_changement_sans_identifiant_du_sortant():
    subs = [Changement("R. Entrant", 20, "J. Titulaire", None)]
    assert remplacants(subs, 10, "Jean Titulaire") == [(20, "R. Entrant")]


def test_homonymes_non_credites():
    subs = [Changement("X", 20, "J. Silva", None), Changement("Y", 21, "J. Silva", None)]
    assert remplacants(subs, 10, "Joao Silva") == []


def test_identifiant_prime_sur_le_nom():
    subs = [Changement("X", 20, "J. Silva", 99), Changement("Y", 21, "J. Silva", 10)]
    assert remplacants(subs, 10, "Joao Silva") == [(21, "Y")]


def test_le_sortant_est_ingere_avec_son_identifiant():
    ligne = _parse_incidents([{
        "type": "substitution", "minute": 76, "player_in": "M. Merino", "player_in_id": 451,
        "player_out": "M. Ødegaard", "player_out_id": 447}])[0]
    assert (ligne["player_id"], ligne["related_player_id"]) == (451, 447)


@pytest.mark.parametrize("nom,attendu", [("A", "won"), ("B", "lost"), ("Nul", "lost")])
async def test_1n2_juge_au_score(nom, attendu):
    r, f = _regleur([_but(40, "A. Autre")], MINUTES, apres=timedelta(hours=7))
    assert (await r.verdict(_reco("h2h", nom=nom, pid=None), f)).resultat == attendu
