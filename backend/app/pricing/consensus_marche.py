"""Proba mélangée modèle + marché, en OBSERVATION (ne décide d'aucune value).

Pourquoi : sur les 7 000 values buteur/passeur réglées du 24/11 au 21/12/2026,
notre proba voyait deux fois plus de buts qu'il n'y en a eu (678 prévus,
348 réels à partir du 06/12) et le ROI était de -36 % au but, -43 % à la
passe. La cote des books, même marge comprise, prédisait mieux. Mélangés par
régression logistique, le marché prend ~85 % du poids et il ne reste presque
plus de value.

Ces poids ont été appris sur l'ANCIEN calcul (avant le 23/12). Le nouveau
calcul est peut-être meilleur : on enregistre donc, pour chaque value, les
cotes de chaque book et la proba mélangée, sans rien filtrer, pour juger
dans quelques semaines si les values qui résistent au mélange gagnent.
Les entrées brutes sont gardées pour pouvoir réapprendre d'autres poids.
"""
from __future__ import annotations

import math

# logit(p) = constante + w_modele * logit(p_modele) + w_marche * logit(p_marche)
# Appris sur les values réglées jusqu'au 05/12/2026, jugés du 06 au 21/12.
POIDS: dict[str, tuple[float, float, float]] = {
    "goalscorer": (-0.80, -0.02, 0.85),
    "assist": (-0.78, 0.18, 0.82),
}
VERSION = "logit-2026-12-24"


def _logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def proba_marche(cotes: dict[str, float]) -> float | None:
    """Moyenne des 1/cote des books (marge comprise : la régression la corrige)."""
    valides = [c for c in cotes.values() if c and c > 1]
    if not valides:
        return None
    return sum(1 / c for c in valides) / len(valides)


def observation_marche(
    bet_type: str,
    p_modele: float,
    cotes: dict[str, float],
    meilleure_cote: float,
) -> dict | None:
    """Ce qu'on enregistre à côté d'une value. None si rien à comparer."""
    poids = POIDS.get(bet_type)
    q = proba_marche(cotes)
    if poids is None or q is None or not (0 < p_modele < 1):
        return None
    c, w_m, w_q = poids
    z = c + w_m * _logit(p_modele) + w_q * _logit(q)
    p_mel = 1 / (1 + math.exp(-z))
    return {
        "version": VERSION,
        "cotes_books": {b: round(v, 3) for b, v in sorted(cotes.items())},
        "proba_marche": round(q, 4),
        "proba_melangee": round(p_mel, 4),
        "edge_melange": round(meilleure_cote * p_mel - 1, 4),
    }
