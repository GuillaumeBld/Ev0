# Cotes sans sub : temps de jeu du titulaire (28/12/2026)

**Défaut.** La cote sans remplaçant utilisait le temps de jeu moyen sur tous les matchs, entrées en jeu comprises. Un titulaire du jour souvent entré du banc était compté comme un joueur à mi-temps : cote sans sub trop haute. Les cotes avec sub n'utilisent pas ce temps de jeu et ne changent pas.

**Correction.** Moyenne des matchs de la saison où le joueur a joué au moins 46 minutes (90 au plus par match), ramenée vers la moyenne de son poste comme 2 matchs (défenseur 82, milieu 76, attaquant 70). Elle s'applique aussi sans compo : la cote sans sub se lit « s'il débute ».

**Temps de jeu** (10 988 titularisations, septembre à décembre 2026) : erreur moyenne 16,4 minutes avant, 8,8 après.

**Cotes**, sur 4 220 titulaires des vraies compos, joueur seul :

| | Réel | Prévu avant | Prévu après | Gain de log-vraisemblance, intervalle à 90 % |
|---|---|---|---|---|
| Buteurs (Beta) | 493 | 401 | 516 | +0,0101 [+0,0055 ; +0,0145] |
| Passeurs | 382 | 297 | 389 | +0,0050 [+0,0017 ; +0,0084] |
| But ou passe | 816 | 657 | 841 | +0,0137 [+0,0075 ; +0,0200] |

**Limites.** Le nouveau calcul prévoit environ 5 % de buteurs de trop. Rentabilité des paris sans sub non testée. Le seuil a été choisi sur la même période. L'autopilote reçoit ce temps de jeu et le lambda en entrée : ses valeurs montent et il n'a pas été réentraîné.
