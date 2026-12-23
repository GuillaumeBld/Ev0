# Penalties dans le pricing buteur (23/12/2026)

Avant : aucun tireur n'était jamais détecté (Bzzoiro ne sépare pas le xG des penalties), donc les penalties n'étaient comptés pour personne en particulier, sauf tireur désigné à la main. Et le rythme de la saison d'un tireur contenait ses penalties.

**Mesuré** sur 1 086 matchs avec carte des tirs de cinq compétitions suivies (août 2025 à décembre 2026, une seule bien couverte avant l’été 2026) : 302 penalties, 0,139 par équipe et par match, 83 % marqués, 7,9 % du xG d'équipe.

**Règle retenue**
- 8 % du xG de l'équipe est réservé aux penalties ; le total de l'équipe ne change pas.
- Cette part est répartie selon la probabilité de tirer de chaque titulaire : penalties déjà tirés (demi-vie 200 jours), complétés par le poids de buteur quand l'historique est mince.
- Sans carte des tirs, un penalty est déduit de la ligne du joueur (un penalty vaut 0,788 de xG). Sur les matchs de contrôle : 144 prévus, 137 réels.
- Les penalties de la saison en cours sont retirés du rythme de jeu ouvert, pour ne pas les compter deux fois.
- Un tireur désigné à la main prend toute la part.

**Résultat**, septembre à décembre 2026, avec le code livré (log-vraisemblance de la répartition des buts, plus haut = mieux) :

| | Avant | Après | Gain, intervalle à 90 % |
|---|---|---|---|
| Alpha | -1,8431 | -1,8399 | +0,0033 [+0,0006 ; +0,0056] |
| Beta | -1,8413 | -1,8382 | +0,0031 [+0,0003 ; +0,0056] |

- Le premier de la liste est le vrai tireur environ 63 fois sur 100 (142 penalties testés).
- Sur les vraies compos cotées : erreur logarithmique Beta 0,3345 avant, 0,3336 après.
- Values buteur : 285 paris, ROI -20,7 % avant ; 279 paris, ROI -21,3 % après [-41 ; -1]. **Aucune rentabilité démontrée.**

**Limites** : la demi-vie, les poids et la part de 8 % ont été choisis en regardant aussi l'automne 2026, le gain réel peut donc être plus faible. Retirer aussi les penalties des saisons passées n'aidait pas : non retenu.
