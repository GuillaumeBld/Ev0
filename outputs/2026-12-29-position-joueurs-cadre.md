# Position et rôle des joueurs : cadre pour un modèle Gamma (29/12/2026)

La position habituelle, mieux exploitée, améliore la prévision des buteurs. Elle n'apporte rien aux passeurs. La position du jour a un effet fort, mais on sait encore mal la prévoir avant le match.

## Ce qui existe déjà

Depuis le 23/12, `pricing/postes_reels.py` déduit 8 postes (central, latéral, sentinelle, milieu, meneur, ailier, attaquant de côté, avant-centre) des positions moyennes des 12 derniers matchs de l'équipe, dans les cinq grands championnats. Ce poste ne sert que de repli : plus un joueur a de matchs, moins il compte. Le poste n'est pas affiché. Un changement de position ne modifie pas directement la cote.

## Mesure

- 2 512 matchs des cinq grands championnats, août 2025 à décembre 2026, avec l'historique de 3 450 joueurs.
- Réglage sur octobre 2025 à mai 2026, jugement sur août à décembre 2026 (13 081 titulaires, 1 579 buts hors penalty, 1 176 passes décisives).
- Base de comparaison : reconstitution proche du calcul en ligne, sans la forme ni le module penalties.
- Gain = log-vraisemblance par but ou passe de la répartition entre titulaires, plus haut = mieux. Intervalles à 90 %.

| Piste | Buts | Passes décisives | Verdict |
|---|---|---|---|
| Poste réel déjà en ligne, contre G/D/M/F | +0,0123 [+0,0084 ; +0,0162] | +0,0035 [-0,0010 ; +0,0077] | utile au but |
| Correction d'échelle seule (écarts entre joueurs trop faibles) | +0,0042 [+0,0017 ; +0,0068] | -0,0020 [-0,0039 ; +0,0001] | à prendre au but |
| Position habituelle continue, en plus de l'échelle | +0,0058 [+0,0025 ; +0,0091] | -0,0023 [-0,0071 ; +0,0028] | à prendre au but |
| Glissement sur les 3 derniers matchs | -0,0003 [-0,0017 ; +0,0013] | +0,0009 [0,0000 ; +0,0018] | presque rien |
| Position du jour prévue par la compo | +0,0005 [-0,0012 ; +0,0020] | -0,0001 | à creuser (xG : +0,0012 [+0,0003 ; +0,0021]) |
| Ce que l'adversaire concède à ce rôle | +0,0005 [-0,0008 ; +0,0017] | -0,0007 [-0,0016 ; 0,0000] | presque rien |
| Position réelle du jour (connue après le match) | +0,0118 [+0,0022 ; +0,0210] | +0,0198 [+0,0130 ; +0,0264] | plafond théorique |

**Biais actuels au xG** (réel / prévu) : avant-centre 1,10, ailier 1,05, central 0,92, milieu 0,89, latéral 0,89, sentinelle 0,79. Le calcul est trop généreux avec les joueurs reculés.

**Position du jour.** Écart à la profondeur habituelle du joueur, sur 100 :

| Écart | Buts réels / prévus | Passes réelles / prévues |
|---|---|---|
| plus de 5 en arrière | 0,77 | 0,66 |
| 2 à 5 en arrière | 0,88 | 0,87 |
| stable | 0,97 | 1,03 |
| 2 à 5 en avant | 1,17 | 1,12 |
| plus de 5 en avant | 1,20 | 1,30 |

Un titulaire occupe un autre rôle que son rôle habituel dans 28 % des cas. Une partie de cet effet est une conséquence du match : un joueur qui tire beaucoup a une position moyenne plus avancée. Le plafond est donc surestimé.

**Prévisibilité.** Corrélation avec l'écart du jour : 0,18 avec les 3 derniers matchs, 0,26 en ajoutant les coéquipiers alignés.

## Valeur d'une compo avec disposition

Si l'on connaît le rôle de chaque titulaire (8 rôles), et pas seulement la liste des onze. Gain en plus de l'échelle et, au but, de la position habituelle. Intervalles à 90 %.

| Information | Buts | Passes décisives |
|---|---|---|
| Rôle du jour exact (estimation haute, vu après le match) | +0,0057 [+0,0011 ; +0,0106] | +0,0036 [+0,0009 ; +0,0064] |
| Rôle du match suivant, à la place du rôle du jour (estimation prudente) | +0,0017 [+0,0005 ; +0,0030] | +0,0020 [+0,0007 ; +0,0032] |

La seconde ligne écarte l'effet du match lui-même : les tirs du jour ne peuvent pas influencer la position du match suivant. Le bon réglage n'applique que 15 à 50 % de l'écart moyen entre deux rôles au but, 10 à 30 % à la passe. Une vraie disposition d'avant-match n'a pas été testée : il faut un historique de compos avec placement.

## Cadre du modèle Gamma

Gamma = Beta, plus la position. Alpha et Beta restent inchangés.

1. **Position habituelle, buteurs seulement.** Profondeur et largeur continues, plus la correction d'échelle. Passeurs identiques à Beta.
2. **Rôle du jour.** Choix du rôle d'un joueur dans le calculateur, quand la presse ou la compo annonce un repositionnement. Le facteur se règle sur les matchs passés, avec un effet réduit par rapport au tableau ci-dessus.
3. **Prévision automatique du rôle du jour.** Bzzoiro donne la formation avec la compo ; elle est archivée mais pas exploitée. À tester contre la corrélation de 0,26.
4. **Couverture.** Positions moyennes hors des cinq grands championnats, si Bzzoiro les fournit.

**Règle de passage.** Rejouer Gamma avec le vrai code contre Beta sur les mêmes matchs, puis l'observer sur les matchs à venir. Aucune value ni alerte ne vient de Gamma tant qu'il ne bat pas Beta hors échantillon et face aux cotes.

## Limites

- Aucune rentabilité testée ici : une meilleure prévision ne garantit pas de value, les bookmakers connaissent aussi les rôles.
- Une dizaine de pistes essayées sur la même période de jugement.
- La position moyenne n'est pas une carte de chaleur : elle ne dit pas où un joueur touche le ballon. Aucune carte de chaleur parmi les données ingérées ; l'offre de Bzzoiro reste à vérifier.
- « Prévu » est ramené au total réel de chaque équipe : seules les parts entre titulaires sont jugées.

## Couplage Bzzoiro (qui joue) et FotMob (où) : vérification du 29/12/2026

Lecture des pages publiques de FotMob, une par une. L'API de FotMob est interdite aux robots (`robots.txt`) et protégée : elle n'a pas été contournée. Les conditions d'utilisation restent à lire avant toute collecte régulière.

- **Place exacte :** oui, code de poste et coordonnées pour chaque titulaire, plus la formation.
- **Liaison des joueurs :** 593 titulaires sur 594 reliés dans 27 matchs, dont 558 par nom identique et 35 par rapprochement (21 nom et initiale, 14 un seul mot commun, à contrôler).
- **Qualité des places :** corrélation avec la position moyenne Bzzoiro du même match de 0,82 en profondeur et 0,87 en largeur (515 joueurs). L'axe de largeur est inversé entre les deux sources.
- **Matchs passés :** la page suit la prochaine confrontation. 27 matchs sur 60 tirés au hasard cette saison affichent encore leur compo ; les autres montrent déjà le match retour.
- **Compos probables :** vues en Premier League et au Portugal, jusqu'à 27 h avant. Championship et Écosse : dernier onze aligné seulement. Aucun match assez proche pour juger la Ligue 1, la Liga, la Bundesliga, les Pays-Bas ou la Ligue 2. Serie A et Belgique non lues (redirection).
- **Accord des onze probables :** 78 joueurs de champ communs sur 80 avec les compos saisies à la main (8 équipes), 36 titulaires sur 44 avec les probables Bzzoiro (4 équipes). Trop peu pour dire laquelle est la plus juste.

## Heatmaps

- Les données de heatmap FotMob passent par l'API interdite : non récupérées.
- Substituts testés avec nos données (touches, centres, zones de tir, dispersion de position) : aucun gain sur les buts ; sur les passes, xA mieux prévus mais passes décisives moins bien ou sans gain.
- Les pages publiques donnent les touches dans la surface adverse par joueur : meilleur substitut, à tester en premier.
- TheStatsAPI documente des heatmaps par joueur avec clé d'accès : prix, couverture et droits non vérifiés.
