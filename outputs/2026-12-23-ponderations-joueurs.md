# Pondérations et données joueurs (23/12/2026)

Poids appris sur 2022-25 (5 564 buts, 4 205 passes décisives, cinq grands championnats et Ligue des champions), puis jugés sur septembre à décembre 2026 (1 659 buts, 1 166 passes). Mesure : part des buts ou passes de l'équipe attribuée au bon joueur (log-vraisemblance, plus haut = mieux).

| | En ligne | Poids appris | Conclusion |
|---|---|---|---|
| Buteur (Beta) | -1,8413 | -1,8452 | rien à gagner, inchangé |
| Passeur | -2,0274 | -2,0228 | passes clés utiles |

- Buteur, poids appris : xG environ 65 %, tirs cadrés 24 %, buts 8 %. Ajoutés au calcul en ligne, les tirs et tirs cadrés aident de septembre à mi-novembre et dégradent ensuite : non retenus. Touches sans valeur seules.
- Passeur, poids appris : passes clés 56 %, xA 27 %, passes décisives 11 %, centres 5 %.
- La forme récente (demi-vie 60 jours) pèse 0 à 7 % au but et presque rien à la passe hors passes clés et centres.
- Retenu : passes clés de la saison à 40 % au plus dans le rythme passeur. Passeur en ligne -2,0274, modifié -2,0214, gain +0,0060 [+0,0013 ; +0,0106] à 90 %, positif sur les deux moitiés.
- Sur les vraies compos cotées : erreur logarithmique 0,3100 avant, 0,3081 après. Values passeur : 205 paris, 28 gagnés, ROI -17,6 % [-42 ; +10]. Pas de rentabilité démontrée.

Limite : le poids de 40 % et l'échelle ont été choisis en regardant aussi l'automne 2026 ; l'ordre de grandeur vient des saisons 2022-25.
