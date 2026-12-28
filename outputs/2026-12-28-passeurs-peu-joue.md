# Passeurs ayant peu joué cette saison

**Constat.** Le niveau passeur vient surtout de la carrière. Ev0 surestime donc les joueurs qui ont peu joué cette saison (automne 2026, 8 530 joueurs-matchs, parts ramenées au total de l'équipe) :

| Matchs pleins joués | xA réels / prévus | Passes réelles | Passes prévues |
|---|---|---|---|
| moins de 2 | 0,84 [0,74 ; 0,94] | 24 | 35 |
| 2 à 5 | 0,91 [0,86 ; 0,96] | 134 | 133 |
| 5 à 8 | 0,99 [0,96 ; 1,02] | 220 | 217 |
| 8 à 12 | 1,06 [1,03 ; 1,09] | 277 | 259 |
| 12 et plus | 1,04 [1,00 ; 1,08] | 140 | 150 |

**Correction** (`team_xg._decote_peu_joue`). Niveau passeur × (n + 0,6 × 2) / (n + 2), n = matchs pleins de la saison : 0,60 à 0 match, 0,80 à 2, 0,93 à 10. Le reste du onze récupère la différence. Les buteurs ne changent pas.

**Effet** (intervalles à 90 %).
- Sur les xA : +0,0025 [+0,0014 ; +0,0037], positif en début et en fin d'automne.
- Sur les passes décisives, avec le code livré : +0,0020 [-0,0006 ; +0,0046]. Bon sens, pas démontré.
- Values passeur (correction simulée) : ROI -23 % sur 203 paris, contre -26 % sur 198. Toujours perdant.

**Limites.** Un seul automne, et le réglage a été choisi sur ces mêmes matchs. À refaire dans 1 à 2 mois.

**Non retenu : buteurs quand la star est absente.** Sur 92 matchs, baisser les remplaçants ou monter les attaquants habituels n'améliore pas nettement la prévision.
