"""Tests Tache 2 de l'expansion ~57 competitions : la boucle de segmentation
stricte de `rebuild_team_registry.rebuild` doit desormais etre derivee du
`LEAGUE_REGISTRY` (Tache 1) au lieu du dict `EFFECTIFS_REGLEMENTAIRES`
code en dur (big-5), et ecrire `country` en plus de `league_api_id`/`season`.

Suit le pattern de `tests/scripts/test_rebuild_team_registry.py` pour le faux
client (mock de `get_all`), mais avec un moteur SQLite EN MEMOIRE REEL pour
`canonical_teams` (comme `tests/test_sync_squads.py` le fait pour d'autres
tables) : on veut prouver que `country` et le garde-fou "rien ecrit si abort"
tiennent au niveau de la base, pas seulement au niveau d'un mock.

`canonical_teams.aliases` est un ARRAY(Text) postgres, que SQLite ne sait pas
compiler nativement ; on enregistre, UNIQUEMENT dans ce module de test, un
compilateur DDL qui le fait passer pour un JSON generique — exactement le
meme procede que celui deja employe pour JSONB dans test_sync_squads.py.
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool

from app.ingestion.bzzoiro.league_registry import LEAGUE_REGISTRY
from app.models.canonical_teams import CanonicalTeam
from app.scripts.rebuild_team_registry import (
    EFFECTIFS_STRICTS,
    SegmentationError,
    rebuild,
)

SEASON = "2026-2027"


@compiles(ARRAY, "sqlite")
def _compile_array_as_json_for_sqlite(element, compiler, **kw):  # noqa: ARG001
    return "JSON"


@pytest.fixture
async def session_factory():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: CanonicalTeam.__table__.create(sync_conn))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        await engine.dispose()


def _event(home_id, home_nom, away_id, away_nom):
    return {
        "id": 1000 + home_id,
        "home_team_id": home_id, "home_team": home_nom,
        "away_team_id": away_id, "away_team": away_nom,
    }


def _events_pour(n_clubs: int, decalage: int = 0):
    """Fabrique des matchs couvrant exactement n_clubs clubs distincts.

    Fonctionne aussi pour un compte impair : le dernier match sans
    partenaire est accouple au premier club (deja compte), si bien que
    l'ensemble distinct final reste exactement n_clubs.
    """
    clubs = [(decalage + i, f"Club {decalage + i}") for i in range(1, n_clubs + 1)]
    evs = []
    i = 0
    while i + 1 < len(clubs):
        (hid, hn), (aid, an) = clubs[i], clubs[i + 1]
        evs.append(_event(hid, hn, aid, an))
        i += 2
    if i < len(clubs):
        hid, hn = clubs[i]
        aid, an = clubs[0]
        evs.append(_event(hid, hn, aid, an))
    return evs


def _client_nominal():
    """Faux client qui rend, pour chaque championnat strict, exactement son
    effectif reglementaire — avec des identifiants de club disjoints entre
    championnats (decalage de 1000 par championnat, largement > tout
    expected_count du registre)."""
    decalages = {lid: i * 1000 for i, lid in enumerate(EFFECTIFS_STRICTS)}

    async def _get_all(path, params=None):
        lid = params["league_id"]
        return _events_pour(EFFECTIFS_STRICTS[lid], decalages[lid])

    client = MagicMock()
    client.get_all = AsyncMock(side_effect=_get_all)
    return client


# ---------------------------------------------------------------------------
# L'ensemble strict derive du registre
# ---------------------------------------------------------------------------


def test_effectifs_stricts_derive_du_registre():
    attendu = {
        league_id: meta.expected_count
        for league_id, meta in LEAGUE_REGISTRY.items()
        if meta.kind in ("domestic_1", "domestic_2") and meta.format == "round_robin"
    }
    assert EFFECTIFS_STRICTS == attendu


def test_effectifs_stricts_contient_les_39_domestic_round_robin():
    # 29 initiaux + 10 championnats européens ajoutés le 14/11/2026 ;
    # jamais les féminins (rattachement par nom interdit).
    assert len(EFFECTIFS_STRICTS) == 39
    assert not {36, 72} & set(EFFECTIFS_STRICTS)
    for league_id in EFFECTIFS_STRICTS:
        meta = LEAGUE_REGISTRY[league_id]
        assert meta.kind in ("domestic_1", "domestic_2")
        assert meta.format == "round_robin"


def test_effectifs_stricts_exclut_uefa_et_selection():
    # 7 = Champions League (uefa_club, groups) : ne fixe pas un engagement
    # championnat, traite en Tache 4.
    assert 7 not in EFFECTIFS_STRICTS
    # 27 = Coupe du monde 2026 (selection, groups) : idem.
    assert 27 not in EFFECTIFS_STRICTS


# ---------------------------------------------------------------------------
# Ecriture nominale : league_api_id + season + country
# ---------------------------------------------------------------------------


async def test_ligue_round_robin_au_bon_compte_est_engagee_avec_country(session_factory):
    client = _client_nominal()

    async with session_factory() as session:
        comptes = await rebuild(session, client, season=SEASON)

        assert comptes == EFFECTIFS_STRICTS

        # Ligue 1 (id 6) : 18 clubs attendus, pays "France" dans le registre.
        lignes = (
            await session.execute(
                select(CanonicalTeam).where(CanonicalTeam.league_api_id == 6)
            )
        ).scalars().all()
        assert len(lignes) == 18
        for ligne in lignes:
            assert ligne.season == SEASON
            assert ligne.country == LEAGUE_REGISTRY[6].country == "France"

        # Serie A (id 4) : pays "Italy", pour confirmer que country suit bien
        # la ligue et n'est pas une valeur figee.
        serie_a = (
            await session.execute(
                select(CanonicalTeam).where(CanonicalTeam.league_api_id == 4)
            )
        ).scalars().all()
        assert len(serie_a) == 20
        for ligne in serie_a:
            assert ligne.country == "Italy"


async def test_club_existant_recupere_aussi_le_country(session_factory):
    """Un club deja present (apparie par bzz_team_id) doit voir son country
    mis a jour, pas seulement league_api_id/season — meme chemin de code que
    pour un club nouveau (cf. rebuild_team_registry.rebuild, branche
    `existant`)."""
    client = _client_nominal()

    async with session_factory() as session:
        # Pre-cree un club qui correspond au premier engage de Ligue 1 (id 6),
        # sans country ni engagement : simule une ligne canonique anterieure.
        decalage_l1 = list(EFFECTIFS_STRICTS).index(6) * 1000
        session.add(CanonicalTeam(
            name_fr="Club prealable",
            name_en="Club prealable",
            bzz_team_id=decalage_l1 + 1,
            league_api_id=None,
            season=None,
            country=None,
        ))
        await session.commit()

        await rebuild(session, client, season=SEASON)

        ligne = (
            await session.execute(
                select(CanonicalTeam).where(CanonicalTeam.bzz_team_id == decalage_l1 + 1)
            )
        ).scalar_one()
        assert ligne.league_api_id == 6
        assert ligne.season == SEASON
        assert ligne.country == "France"


# ---------------------------------------------------------------------------
# Garde-fous : abort-on-ecart et club en double championnat, rien n'est ecrit
# ---------------------------------------------------------------------------


async def test_ecart_de_compte_sur_une_ligue_n_ecrit_pas_cette_ligue_mais_les_autres(session_factory):
    """Un effectif hors norme (Ligue 1 a 17) : Ligue 1 garde ses engagements
    d'hier et est signalee ; les autres championnats sont reecrits — le
    tout-ou-rien global bloquait 20 championnats le 18/11/2026."""
    decalages = {lid: i * 1000 for i, lid in enumerate(EFFECTIFS_STRICTS)}

    async def _get_all(path, params=None):
        lid = params["league_id"]
        n = EFFECTIFS_STRICTS[lid]
        if lid == 6:
            n -= 1  # Ligue 1 : un club manquant.
        return _events_pour(n, decalages[lid])

    client = MagicMock()
    client.get_all = AsyncMock(side_effect=_get_all)

    async with session_factory() as session:
        session.add(CanonicalTeam(
            name_fr="Ancien engage",
            name_en="Ancien engage",
            bzz_team_id=999999,
            league_api_id=6,
            season=SEASON,
            country="France",
        ))
        await session.commit()

        ecarts: dict[int, str] = {}
        comptes = await rebuild(session, client, season=SEASON, ecarts=ecarts)

        assert set(ecarts) == {6} and "17" in ecarts[6] and "18" in ecarts[6]
        assert 6 not in comptes and len(comptes) == len(EFFECTIFS_STRICTS) - 1

        # Ligue 1 non reecrite : l'engagement d'hier reste en place.
        ligne = (
            await session.execute(
                select(CanonicalTeam).where(CanonicalTeam.bzz_team_id == 999999)
            )
        ).scalar_one()
        assert (ligne.league_api_id, ligne.season, ligne.country) == (6, SEASON, "France")

        # Les autres championnats sont ecrits.
        autre = next(lid for lid in EFFECTIFS_STRICTS if lid != 6)
        engages = (await session.execute(
            select(CanonicalTeam).where(CanonicalTeam.league_api_id == autre)
        )).scalars().all()
        assert len(engages) == EFFECTIFS_STRICTS[autre]


async def test_aucun_championnat_conforme_interrompt_sans_rien_ecrire(session_factory):
    async def _get_all(path, params=None):
        return _events_pour(EFFECTIFS_STRICTS[params["league_id"]] - 1, params["league_id"] * 1000)

    client = MagicMock()
    client.get_all = AsyncMock(side_effect=_get_all)

    async with session_factory() as session:
        with pytest.raises(SegmentationError):
            await rebuild(session, client, season=SEASON)
        assert (await session.execute(select(CanonicalTeam))).scalars().all() == []


async def test_club_engage_dans_deux_championnats_ecarte_les_deux(session_factory):
    decalages = {lid: i * 1000 for i, lid in enumerate(EFFECTIFS_STRICTS)}
    leagues = list(EFFECTIFS_STRICTS)
    premiere, deuxieme = leagues[0], leagues[1]

    async def _get_all(path, params=None):
        lid = params["league_id"]
        evs = _events_pour(EFFECTIFS_STRICTS[lid], decalages[lid])
        if lid == deuxieme:
            # Le club 1 (engage dans `premiere`, decalage 0) reapparait ici.
            evs[0].update(home_team_id=decalages[premiere] + 1, home_team="Club double")
        return evs

    client = MagicMock()
    client.get_all = AsyncMock(side_effect=_get_all)

    async with session_factory() as session:
        ecarts: dict[int, str] = {}
        comptes = await rebuild(session, client, season=SEASON, ecarts=ecarts)

        assert set(ecarts) == {premiere, deuxieme}
        assert all("deux championnats" in m for m in ecarts.values())
        assert premiere not in comptes and deuxieme not in comptes
        ecrits = (await session.execute(
            select(CanonicalTeam.league_api_id).distinct()
        )).scalars().all()
        assert premiere not in ecrits and deuxieme not in ecrits


# ---------------------------------------------------------------------------
# Correctif revue Tache 6 : `league_ids` isole le rebuild quotidien
# d'expansion de la fiabilite du referentiel big-5/C1 (constat CRITIQUE).
# ---------------------------------------------------------------------------


async def test_rebuild_scope_league_ids_segments_only_subset(session_factory):
    """`league_ids` fourni : seules les ligues du subset sont interrogees et
    segmentees — le compte rendu ne porte que sur elles."""
    client = _client_nominal()
    leagues = list(EFFECTIFS_STRICTS)
    subset = leagues[:2]
    hors_subset = leagues[2]

    async with session_factory() as session:
        comptes = await rebuild(session, client, season=SEASON, league_ids=subset)

        assert comptes == {lid: EFFECTIFS_STRICTS[lid] for lid in subset}

        # Le client n'a jamais ete interroge pour une ligue hors subset.
        appels = [c.args[1]["league_id"] for c in client.get_all.await_args_list]
        assert set(appels) == set(subset)
        assert hors_subset not in appels

        # Aucun club n'a ete cree pour la ligue hors subset.
        lignes_hors = (
            await session.execute(
                select(CanonicalTeam).where(CanonicalTeam.league_api_id == hors_subset)
            )
        ).scalars().all()
        assert lignes_hors == []


async def test_rebuild_scope_league_ids_preserves_engagement_hors_subset(session_factory):
    """Un club deja engage dans une ligue HORS du subset scope (ex : un club
    big-5 pendant un rebuild scope aux seules ligues d'expansion) garde son
    engagement intact — le reset en bloc ne doit JAMAIS deborder du scope."""
    client = _client_nominal()
    leagues = list(EFFECTIFS_STRICTS)
    subset = leagues[:2]
    hors_subset = leagues[2]
    pays_hors_subset = LEAGUE_REGISTRY[hors_subset].country

    async with session_factory() as session:
        session.add(CanonicalTeam(
            name_fr="Club big-5 engage",
            name_en="Club big-5 engage",
            bzz_team_id=999999,
            league_api_id=hors_subset,
            season=SEASON,
            country=pays_hors_subset,
        ))
        await session.commit()

        await rebuild(session, client, season=SEASON, league_ids=subset)

        ligne = (
            await session.execute(
                select(CanonicalTeam).where(CanonicalTeam.bzz_team_id == 999999)
            )
        ).scalar_one()
        # Engagement hors scope intact : ni desengage, ni son country efface.
        assert ligne.league_api_id == hors_subset
        assert ligne.season == SEASON
        assert ligne.country == pays_hors_subset


async def test_rebuild_scope_league_ids_ecart_affecte_seulement_le_subset(session_factory):
    """Un ecart d'effectif sur UNE ligue DU subset : cette ligue n'est pas
    reecrite, l'autre ligue du subset l'est, et une ligue engagee hors subset
    n'est ni inspectee ni affectee."""
    decalages = {lid: i * 1000 for i, lid in enumerate(EFFECTIFS_STRICTS)}
    leagues = list(EFFECTIFS_STRICTS)
    subset = leagues[:2]
    ligue_en_defaut = subset[0]
    hors_subset = leagues[2]
    pays_hors_subset = LEAGUE_REGISTRY[hors_subset].country

    async def _get_all(path, params=None):
        lid = params["league_id"]
        n = EFFECTIFS_STRICTS[lid]
        if lid == ligue_en_defaut:
            n -= 1  # un club manquant, uniquement sur cette ligue du subset.
        return _events_pour(n, decalages[lid])

    client = MagicMock()
    client.get_all = AsyncMock(side_effect=_get_all)

    async with session_factory() as session:
        session.add(CanonicalTeam(
            name_fr="Club big-5 engage",
            name_en="Club big-5 engage",
            bzz_team_id=999999,
            league_api_id=hors_subset,
            season=SEASON,
            country=pays_hors_subset,
        ))
        await session.commit()

        ecarts: dict[int, str] = {}
        comptes = await rebuild(session, client, season=SEASON, league_ids=subset, ecarts=ecarts)
        assert set(ecarts) == {ligue_en_defaut}
        assert set(comptes) == {subset[1]}

        # Le client n'a jamais ete interroge pour la ligue hors subset : un
        # ecart dans le subset n'a pas declenche d'enumeration hors scope.
        appels = [c.args[1]["league_id"] for c in client.get_all.await_args_list]
        assert hors_subset not in appels

        # L'engagement hors subset reste intact.
        ligne = (
            await session.execute(
                select(CanonicalTeam).where(CanonicalTeam.bzz_team_id == 999999)
            )
        ).scalar_one()
        assert ligne.league_api_id == hors_subset
        assert ligne.season == SEASON
        assert ligne.country == pays_hors_subset

        # Seule l'autre ligue du subset est ecrite, en plus de la ligne hors subset.
        total = (await session.execute(select(CanonicalTeam))).scalars().all()
        assert len(total) == 1 + EFFECTIFS_STRICTS[subset[1]]


class _FakeEventsClient:
    def __init__(self, engages: dict[int, dict[int, str]]) -> None:
        self.engages = engages

    async def get_all(self, path, params):
        teams = self.engages[params["league_id"]]
        ids = list(teams)
        return [
            {"home_team_id": ids[i], "home_team": teams[ids[i]],
             "away_team_id": ids[i + 1], "away_team": teams[ids[i + 1]]}
            for i in range(0, len(ids) - 1, 2)
        ]


@pytest.mark.asyncio
async def test_attach_league_clubs_matches_by_id_only_and_suffixes_homonyms():
    from unittest.mock import AsyncMock, MagicMock

    from app.scripts.rebuild_team_registry import SANS_SEGMENTATION, attach_league_clubs

    assert 36 in SANS_SEGMENTATION and 72 in SANS_SEGMENTATION and 34 in SANS_SEGMENTATION
    assert 39 not in SANS_SEGMENTATION and 29 not in SANS_SEGMENTATION  # coupe / international

    men = MagicMock(bzz_team_id=2829, league_api_id=3, name_fr="Real Madrid")
    elsewhere = MagicMock(bzz_team_id=500, league_api_id=9)

    by_id = {2829: None, 9001: None, 500: elsewhere}  # le club féminin a un AUTRE id
    added = []
    session = MagicMock()
    session.add.side_effect = added.append
    session.commit = AsyncMock()

    names = MagicMock()
    names.scalars.return_value.all.return_value = ["Real Madrid"]

    def _result(club_id):
        r = MagicMock()
        r.scalar_one_or_none.return_value = by_id.get(club_id)
        return r

    calls = iter([names, _result(9001), _result(9002), _result(500), _result(9003)])
    session.execute = AsyncMock(side_effect=lambda *_a, **_k: next(calls))
    client = _FakeEventsClient({36: {9001: "Real Madrid", 9002: "Madrid CFF", 500: "X", 9003: "Y"}})

    rapport = await attach_league_clubs(session, client, league_ids=[36], season="2026-2027")

    assert rapport[36] == {"crees": 3, "rattaches": 0, "deja_ailleurs": 1}
    assert men.league_api_id == 3  # jamais touché
    assert elsewhere.league_api_id == 9  # pas déplacé
    women = next(t for t in added if t.bzz_team_id == 9001)
    assert women.name_fr == "Real Madrid (F)" and women.name_en == "Real Madrid"
    assert women.league_api_id == 36 and women.country == "Spain"


def test_tout_championnat_domestique_a_un_circuit_de_rattachement():
    """Chaque championnat domestique du registre est segmenté (effectif
    strict) ou rattaché par identifiant — Liga 3 et Campeonato de Portugal
    (en poules) n'avaient aucun circuit (18/11/2026)."""
    from app.scripts.rebuild_team_registry import SANS_SEGMENTATION

    domestiques = {
        lid for lid, m in LEAGUE_REGISTRY.items() if m.kind in ("domestic_1", "domestic_2")
    }
    assert domestiques <= set(EFFECTIFS_STRICTS) | set(SANS_SEGMENTATION)
    assert not set(EFFECTIFS_STRICTS) & set(SANS_SEGMENTATION)
