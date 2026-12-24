from app.pricing.consensus_marche import observation_marche, proba_marche


def test_proba_marche_moyenne_des_books():
    assert abs(proba_marche({"betclic": 4.0, "unibet": 5.0}) - (0.25 + 0.2) / 2) < 1e-9
    assert proba_marche({}) is None
    assert proba_marche({"pmu": 1.0}) is None


def test_observation_ramene_vers_le_marche():
    """Modèle à 40 %, marché à 20 % : la proba mélangée est proche du marché."""
    obs = observation_marche("goalscorer", 0.40, {"betclic": 5.0}, 5.0)
    assert obs["proba_marche"] == 0.2
    assert obs["proba_melangee"] < 0.25
    assert abs(obs["edge_melange"] - (5.0 * obs["proba_melangee"] - 1)) < 1e-3
    assert obs["cotes_books"] == {"betclic": 5.0}


def test_observation_absente_sans_cote_ou_marche_inconnu():
    assert observation_marche("goalscorer", 0.3, {}, 4.0) is None
    assert observation_marche("h2h", 0.3, {"betclic": 4.0}, 4.0) is None
    assert observation_marche("assist", 0.0, {"betclic": 4.0}, 4.0) is None
