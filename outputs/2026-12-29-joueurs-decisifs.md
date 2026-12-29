# Joueurs très décisifs : Ev0 est-il trop sévère ?

8 530 joueurs-matchs, automne 2026, joueurs à 5 matchs pleins et plus. Prévisions ramenées au total réel de l'équipe (intervalles à 90 %).

**Buteurs : non.** Les joueurs décisifs dans au moins 40 % de leurs matchs marquent 300 buts pour 294 prévus (1,02 [0,96 ; 1,08]). Donner plus de poids aux vrais buts n'améliore pas nettement la prévision.

**Passeurs : oui.** Ceux qui donnent beaucoup de passes continuent d'en donner plus que prévu.

| Passes par 90 min cette saison | Réelles | Prévues avant | Prévues après |
|---|---|---|---|
| moins de 0,05 | 151 | 185 | 172 |
| 0,05 à 0,15 | 143 | 152 | 151 |
| 0,15 à 0,30 | 195 | 183 | 187 |
| plus de 0,30 | 175 | 139 | 149 |

**Correction** (`team_xg._melanger_passes_saison`). Passes réelles de la saison, ramenées vers le niveau du joueur comme 30 matchs, pour 30 % du niveau passeur. Buteurs inchangés.

**Effet avec le code livré.** Prévision des passes décisives : +0,0032 [+0,0005 ; +0,0057]. Première moitié de l'automne +0,0019 (non démontré), seconde +0,0049 [+0,0001 ; +0,0093].

**Limites.** Réglage choisi sur ces mêmes matchs, plusieurs réglages voisins essayés avec des gains proches. Un seul automne. Values passeur : ROI -26 % sur 219 paris, contre -23 % sur 202 ; toujours perdant, écart non significatif. Le total xG d'équipe du test est le même pour toutes les équipes : seules les parts sont jugées.
