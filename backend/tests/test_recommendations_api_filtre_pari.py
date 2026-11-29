"""Recos joueurs stockees en standard / supersub : le pari (buteur / passeur)
vient de bet_type, pour l'affichage comme pour le filtre."""
from types import SimpleNamespace

from app.api.history import pari_affiche
from app.api.recommendations import MarketType, _filtre_marche


def test_buteur_avec_remplacant_affiche_buteur():
    assert pari_affiche(SimpleNamespace(market_type="supersub", bet_type="goalscorer")) == "goalscorer"
    assert pari_affiche(SimpleNamespace(market_type="standard", bet_type="assist")) == "assist"
    assert pari_affiche(SimpleNamespace(market_type="h2h", bet_type="goal")) == "h2h"


def test_filtre_buteur_porte_aussi_sur_bet_type():
    sql = str(_filtre_marche(MarketType.GOALSCORER).compile(compile_kwargs={"literal_binds": True}))
    assert "bet_type = 'goalscorer'" in sql and "market_type = 'goalscorer'" in sql
    assert "bet_type" not in str(_filtre_marche(MarketType.H2H).compile(compile_kwargs={"literal_binds": True}))
