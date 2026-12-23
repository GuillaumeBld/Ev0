# Backtest des values sur les vraies compos (27/11 au 21/12/2026)

Recalcul des cotes « avec sub » de 422 équipes-matchs (cinq grands championnats, plus leurs clubs en C1, C3 et C4), avec le onze réellement aligné, le xG marché de clôture, la dernière cote avant le coup d'envoi et uniquement les stats connues avant chaque match. Value = meilleure cote Betclic / PMU / Unibet supérieure de 5 % à la plus haute des cotes Alpha et Beta.

| | Paris | Gagnés | Prévus | ROI | Fourchette à 90 % |
|---|---|---|---|---|---|
| Buteur, ancien calcul | 575 | 110 | 149 | -8,4 % | -24 à +9 % |
| Passeur, ancien calcul | 289 | 31 | 55 | -34,3 % | -54 à -14 % |
| Buteur, nouveau calcul | 285 | 47 | 64 | -20,7 % | -41 à 0 % |
| Passeur, nouveau calcul | 198 | 25 | 36 | -25,8 % | -49 à 0 % |

- Le nouveau calcul prédit mieux (erreur logarithmique buteur 0,3347 contre 0,3534 en Alpha et 0,3345 contre 0,3420 en Beta) et élimine la moitié des values, mais celles qui restent ne sont pas démontrées rentables.
- Il fait jeu égal avec les bookmakers. Combinés, les deux prédisent mieux que chacun seul, à poids à peu près égaux.

## Limites

- Un mois de matchs : les ROI ont une marge d'environ 15 à 25 points.
- Coupes nationales de la saison en cours absentes des stats recalculées. Écart avec le site : médiane 1,00, 80 % des joueurs entre 0,81 et 1,27.
- Le remplaçant de chaque joueur est déduit des temps de jeu, pas lu dans les changements.
- Le poids de la forme (10 %) a été choisi en regardant aussi le mois testé ; les autres réglages viennent d'août à novembre. Les moyennes par poste réel s'appuient sur des matchs antérieurs au 22/11, mais une partie des positions moyennes utilisées au réglage est postérieure.

## Compos

Sur 506 officielles contrôlables avec les temps de jeu, 4 contiennent une erreur prouvée : Dortmund (06/12), Celta (10/12), Ajax et Lincoln (17/12). Ce contrôle porte sur la version finale enregistrée ; les versions fausses affichées avant correction ne sont pas archivées.
