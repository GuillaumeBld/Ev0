"""Ingestion des donnees de match depuis l'API Bzzoiro v2.

Les colonnes shotmap / incidents / momentum / average_positions / lineups de
bzz_events existent depuis la CDM 2026, mais sont restees vides pour le
football de clubs : sync_events lit `row.get("shotmap")` sur /api/events/, qui
ne renvoie pas ce champ. Mesure du 25/08/2026 sur les cinq championnats :
0 compo et 0 carte de tirs sur 8 965 matchs termines.

L'API v2 les fournit toutes. Deux regimes, dictes par la nature de la donnee :

- AVANT match, seules les compos evoluent. Bzzoiro publie une compo
  "predicted" un a deux jours avant (mesure : Real Madrid-Real Sociedad a
  J-23h, Barcelone-Athletic a J-47h), puis la passe a "confirmed" peu avant le
  coup d'envoi. ATTENTION : "confirmed" arrive vers H-3, AVANT la vraie
  officielle, et Bzzoiro la corrige ensuite (mesure du 04/12 : 66 compos
  "confirmed" sur 172 avaient au moins un titulaire faux, ex. Inter-Genoa
  sans Bisseck ni Spence). Une compo "confirmed" reste donc suivie jusqu'au
  coup d'envoi, avec un dernier controle apres.
- APRES match, tout devient definitif : tirs, momentum, positions moyennes,
  incidents, et la compo officielle. On interroge une fois, et on n'y
  revient plus.

La compo des matchs PASSES n'est pas un agrement d'affichage. Sans elle, le
titulaire se devine par son temps de jeu : un titulaire remplace a la 60e
compte pour un remplacant, un entrant de la 20e compte pour un titulaire.
Toute estimation d'un rythme "sur 90 minutes" hérite de cette confusion.

Aucun de ces points d'acces n'est pagine : get_page, jamais get_all.
"""
from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.bzzoiro.constants import TARGET_LEAGUE_INTERNAL_IDS
from app.ingestion.bzzoiro.sync_bzzoiro_lineups import _POSITION_MAP

logger = logging.getLogger(__name__)

# Championnats du perimetre : les cinq domestiques. La Ligue des champions est
# exclue jusqu'aux tirages de la phase de ligue.
LEAGUES_FICHE_MATCH: list[int] = [
    v for k, v in TARGET_LEAGUE_INTERNAL_IDS.items() if k != "champions_league"
]

# Rythme de veille (revu le 08/12/2026, abonnement Bzzoiro illimite).
#
# Hors veille serree : la probable Bzzoiro bouge jusqu'a la veille du match
# (blessure a l'entrainement, conference de presse). La relire seulement a
# H-24 et H-6 laissait affichee une prevision perimee (C1 du 09/12 : 10 compos
# d'equipe sur 16 differaient de la derniere prevision Bzzoiro). Une relecture
# par heure.
PAS_HORS_VEILLE = timedelta(hours=1)
# Veille serree : une requete a chaque passage du job (5 min), MEME quand une
# officielle est deja en base -- Bzzoiro la corrige jusqu'a 26 min avant le
# coup d'envoi (45 corrections du 04 au 08/12).
VEILLE_SERREE = timedelta(minutes=90)
# Bzzoiro passe parfois sa compo a "confirmed" AVANT l'annonce reelle, avec un
# contenu encore provisoire (08/12 : Barca-City, Bayern, Naples, Roma,
# Man United "officielles" a 18 h 48 UTC, remplacees a 19 h 03 apres
# l'annonce UEFA de 19 h). Les clubs publient leur onze une heure avant le
# coup d'envoi : un "confirmed" plus precoce reste classe probable.
SEUIL_OFFICIELLE = timedelta(minutes=65)
# Le seuil ci-dessus ne suffit pas : un "confirmed" provisoire encore en place
# a H-65 etait affiche officiel a la minute pres, avant d'etre corrige. Un onze
# n'est donc officiel qu'une fois STABLE (revu le 23/12/2026) :
# - vu identique, "confirmed", pendant au moins DUREE_STABLE ;
# - s'il etait deja "confirmed" avant H-65, donc avant l'annonce des clubs,
#   il ne prouve rien : on attend H-50, ou qu'il change.
# D'ici la il reste affiche en probable, avec les memes joueurs.
DUREE_STABLE = timedelta(minutes=4)
SEUIL_CONFIRMEE_PRECOCE = timedelta(minutes=50)
# Dernier controle apres le coup d'envoi : le onze reellement aligne (un
# forfait a l'echauffement corrige encore la compo). Une seule requete.
CONTROLE_FINAL = timedelta(minutes=30)
# Matchs commences depuis moins de 6 h restent dans la boucle, le temps du
# controle final.
FENETRE_APRES = timedelta(hours=6)
# Matchs sans compo a suivre : un match annule ou reporte n'aura pas de onze
# ce jour-la (Rayo-Athletic, annule, gardait une "officielle" du 06/12).
STATUTS_SANS_COMPO = ("postponed", "canceled", "cancelled")
# Derniere requete restee sans compo, par match (memoire du worker : un
# redemarrage coute au pire une requete de plus par match).
_DERNIERE_SANS_COMPO: dict[int, datetime] = {}
# Onze "confirmed" suivi par (match, camp) : (titulaires, premiere vue). Memoire
# du worker : un redemarrage retarde au pire l'officielle d'un passage (5 min).
_ONZE_CONFIRME: dict[tuple[int, str], tuple[frozenset, datetime]] = {}


def sans_donnees():
    """Clause selectionnant les matchs dont la carte des tirs manque.

    PIEGE JSONB : sync_events ecrivait `row.get("shotmap")` -- soit None --
    dans une colonne JSONB, ce qui stocke `null` au sens JSON et non NULL au
    sens SQL. Un filtre `shotmap IS NULL` ne correspond alors a RIEN : le
    rattrapage annoncait 0 traite indefiniment, sans que rien ne l'explique.

    Mesure du 25/08/2026 : sur les 8 965 matchs termines du perimetre,
    jsonb_typeof(shotmap) vaut 'null' pour les 8 965.

    Une liste VIDE n'est PAS reprise : elle signifie "verifie, Bzzoiro n'a
    pas de tirs pour ce match". Les donnees de tirs ne remontent pas avant
    2025 ; sans cette marque, le job horaire reinterrogerait 6 200 matchs
    anciens indefiniment, 600 requetes par heure pour rien.
    """
    from app.models.bzzoiro import BzzEvent

    return or_(
        BzzEvent.shotmap.is_(None),
        func.jsonb_typeof(BzzEvent.shotmap) == "null",
    )


def sans_compos():
    """Clause selectionnant les matchs termines dont la compo manque.

    Meme piege JSONB que ci-dessus, et meme convention : un objet VIDE
    signifie "verifie, Bzzoiro n'a pas la compo" et sort le match de la file.

    Pourquoi les compos des matchs PASSES comptent : sans elles, on devine le
    titulaire par son temps de jeu. Un titulaire remplace a la 60e passe alors
    pour un remplacant, et un entrant de la 20e passe pour un titulaire. Cette
    approximation contamine toute estimation d'un rythme "sur 90 minutes".

    Verifie le 31/08/2026 : Bzzoiro rend une compo confirmee sur les cinq
    saisons, jusqu'au 31/12/2021 -- titulaires, remplacants, formation,
    numeros et capitaine.
    """
    from app.models.bzzoiro import BzzEvent

    return or_(
        BzzEvent.lineups.is_(None),
        func.jsonb_typeof(BzzEvent.lineups) == "null",
    )


# ── Recuperation ────────────────────────────────────────────────────────────


async def fetch_lineups(client: Any, event_api_id: int) -> dict[str, Any] | None:
    """Compos publiees pour ce match, ou None si aucune."""
    try:
        return await client.get_page(f"/api/v2/events/{event_api_id}/lineups/")
    except Exception as exc:
        logger.debug("compos indisponibles pour %s : %s", event_api_id, exc)
        return None


def xg_match(stats: dict[str, Any] | None) -> tuple[float | None, float | None]:
    """xG reel (domicile, exterieur) de /api/v2/events/{id}/stats/.

    Avant le 04/12/2026, il arrivait avec la liste des matchs v1
    (`actual_home_xg`). La liste v2 ne le porte plus : il est dans
    `stats.home.xg.actual` -- meme valeur (Arsenal-City du 29/11 : 2.0 / 1.1).
    """
    bloc = (stats or {}).get("stats") or {}

    def _cote(camp: str) -> float | None:
        xg = (bloc.get(camp) or {}).get("xg")
        return xg.get("actual") if isinstance(xg, dict) else None

    return _cote("home"), _cote("away")


def ecrire_xg_match(ev: Any, stats: dict[str, Any] | None) -> None:
    """Recopie l'xG du match s'il est connu ; ne remplace jamais par du vide."""
    home, away = xg_match(stats)
    if home is not None and away is not None:
        ev.home_xg, ev.away_xg = home, away


async def fetch_match_stats(client: Any, event_api_id: int) -> dict[str, Any] | None:
    """Statistiques, carte des tirs, momentum et positions moyennes."""
    try:
        return await client.get_page(f"/api/v2/events/{event_api_id}/stats/")
    except Exception as exc:
        logger.debug("stats indisponibles pour %s : %s", event_api_id, exc)
        return None


async def fetch_incidents(client: Any, event_api_id: int) -> list[dict] | None:
    """Buts, cartons et periodes."""
    try:
        data = await client.get_page(f"/api/v2/events/{event_api_id}/incidents/")
    except Exception as exc:
        logger.debug("incidents indisponibles pour %s : %s", event_api_id, exc)
        return None
    return data.get("incidents") if isinstance(data, dict) else data


# ── Statut de la compo ──────────────────────────────────────────────────────


def _a_des_titulaires(brut: dict[str, Any] | None) -> bool:
    """Vrai si la reponse porte au moins un onze de depart.

    Bzzoiro repond parfois une enveloppe sans joueur : c'est un "il n'y a pas
    de compo", pas un echec. Sans ce test on archiverait une coquille vide en
    croyant avoir la donnee.
    """
    blocs = (brut or {}).get("lineups") or {}
    return any((blocs.get(cote) or {}).get("players") for cote in ("home", "away"))


def est_confirmee(brut: dict[str, Any] | None) -> bool:
    """Vrai si Bzzoiro declare la compo officielle.

    Valeurs observees le 25/08/2026 : "predicted" pour une compo probable
    publiee un a deux jours avant, "confirmed" pour l'officielle.
    """
    return bool(brut) and brut.get("lineup_status") == "confirmed"


def type_de_compo(
    brut: dict[str, Any] | None,
    coup_envoi: datetime | None = None,
    maintenant: datetime | None = None,
) -> str:
    """Type attendu par lineup_resolver.PRIORITY.

    official (0) quand Bzzoiro confirme ET que l'annonce des clubs a pu avoir
    lieu (moins de SEUIL_OFFICIELLE avant le coup d'envoi), bzzoiro (1)
    sinon. Un "confirmed" plus precoce est une prevision deguisee : il reste
    probable. Les deux types coexistent : c'est ce qui historise la compo
    probable une fois l'officielle publiee, sans table supplementaire.

    Sans coup d'envoi connu (rattrapage d'apres match), on suit Bzzoiro.
    """
    if not est_confirmee(brut):
        return "bzzoiro"
    if coup_envoi is None:
        return "official"
    maintenant = maintenant or datetime.now(UTC)
    return "official" if coup_envoi - maintenant <= SEUIL_OFFICIELLE else "bzzoiro"


# ── Regle d'interrogation ───────────────────────────────────────────────────


async def doit_interroger(
    session: AsyncSession,
    fixture_id: int,
    coup_envoi: datetime | None,
    maintenant: datetime,
    derniere_sans_compo: datetime | None = None,
) -> bool:
    """Faut-il interroger l'API pour ce match, maintenant ?

    - plus de 90 minutes avant -> une requete par heure, qu'il y ait une
      probable ou non : la prevision Bzzoiro evolue jusqu'a la veille ;
    - dans les 90 dernieres minutes -> a chaque passage (5 min), MEME si une
      officielle est deja en base : Bzzoiro la corrige jusqu'au coup d'envoi ;
    - apres le coup d'envoi -> une derniere requete a +30 min, puis plus rien.
    """
    from app.ingestion.lineup_resolver import MANUAL_TYPES
    from app.models.lineups import TeamLineup

    lignes = (await session.execute(
        select(TeamLineup.lineup_type, TeamLineup.updated_at)
        .where(TeamLineup.fixture_id == fixture_id)
    )).all()
    # Seules les compos captees chez Bzzoiro comptent : une compo enregistree
    # a la main ne dit rien de ce que Bzzoiro publie.
    lignes = [(t, u) for t, u in lignes if t not in MANUAL_TYPES]
    # Derniere requete, avec ou sans compo rendue : une reponse vide ne
    # rafraichit pas updated_at, la memoire du worker la note.
    captures = [u for _, u in lignes if u is not None]
    if derniere_sans_compo is not None:
        captures.append(derniere_sans_compo)
    derniere = max(captures, default=None)

    if coup_envoi is None:
        # Sans coup d'envoi connu, mieux vaut une requete de trop qu'une compo
        # manquee.
        return True

    reste = coup_envoi - maintenant
    if reste <= timedelta(0):
        # Match commence : un seul controle final, a +30 min.
        if -reste < CONTROLE_FINAL:
            return False
        return derniere is None or derniere < coup_envoi + CONTROLE_FINAL
    if reste <= VEILLE_SERREE:
        return True
    return derniere is None or maintenant - derniere >= PAS_HORS_VEILLE


# ── Ecriture des compos ─────────────────────────────────────────────────────


def _entier(v: Any) -> int | None:
    """Le numero de maillot est parfois rendu comme une chaine."""
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _parse_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


async def ecrire_compos(
    session: AsyncSession,
    fixture_id: int,
    equipes: dict[str, str],
    brut: dict[str, Any] | None,
    coup_envoi: datetime | None = None,
) -> int:
    """Ecrit une ligne team_lineups par camp pourvu. Rend le nombre ecrit.

    Ne remplace que la ligne du MEME type : une compo probable deja en base
    survit a la publication de l'officielle, ce qui historise sans table
    supplementaire.

    published_at = moment ou CE onze est apparu chez nous. Il est fixe a la
    creation de la ligne et ne bouge plus tant que le onze est le meme : le
    updated_at de Bzzoiro change a chaque consultation et faisait croire a une
    officielle publiee a l'instant.
    """
    from app.models.lineups import TeamLineup, TeamLineupPlayer

    if not brut:
        return 0

    maintenant = datetime.now(UTC)
    blocs = brut.get("lineups") or {}
    statut = brut.get("lineup_status")
    type_du_match = type_de_compo(brut, coup_envoi, maintenant)
    # Rattrapage d'apres match : l'heure de Bzzoiro est la seule disponible.
    publie = maintenant if coup_envoi is not None else _parse_date(brut.get("updated_at"))

    ecrites = 0
    for cote, nom_equipe in equipes.items():
        bloc = blocs.get(cote) or {}
        titulaires = bloc.get("players") or []
        if not titulaires:
            continue

        type_compo = type_du_match
        if coup_envoi is not None and est_confirmee(brut):
            stable = onze_stable(fixture_id, cote, titulaires, coup_envoi, maintenant)
            if type_compo == "official" and not stable:
                # Une officielle deja affichee que Bzzoiro vient de changer est
                # corrigee tout de suite : la garder montrerait un onze perime.
                deja_officielle = (await session.execute(
                    select(TeamLineup.id).where(
                        TeamLineup.fixture_id == fixture_id,
                        TeamLineup.team == nom_equipe,
                        TeamLineup.lineup_type == "official",
                    )
                )).scalar_one_or_none()
                if deja_officielle is None or len(titulaires) != 11:
                    type_compo = "bzzoiro"

        existante = (await session.execute(
            select(TeamLineup).where(
                TeamLineup.fixture_id == fixture_id,
                TeamLineup.team == nom_equipe,
                TeamLineup.lineup_type == type_compo,
            )
        )).scalar_one_or_none()

        if existante is not None:
            anciens = (await session.execute(
                select(TeamLineupPlayer.player_api_id, TeamLineupPlayer.is_starter)
                .where(TeamLineupPlayer.lineup_id == existante.id)
            )).all()
            nouveaux = {(_entier(j.get("id")), True) for j in titulaires} | {
                (_entier(j.get("id")), False) for j in bloc.get("substitutes") or []
            }
            if {(a, b) for a, b in anciens} == nouveaux:
                # Meme compo : on note seulement qu'elle a ete reverifiee.
                existante.lineup_status = statut
                existante.updated_at = maintenant
                ecrites += 1
                continue
            if type_compo == "official":
                logger.info(
                    "compo officielle corrigee par Bzzoiro : %s (match %s)",
                    nom_equipe, fixture_id,
                )
            await session.delete(existante)
            await session.flush()

        compo = TeamLineup(
            fixture_id=fixture_id,
            team=nom_equipe,
            lineup_type=type_compo,
            source="bzzoiro_v2",
            created_by="system",
            lineup_status=statut,
            published_at=publie,
        )
        session.add(compo)
        await session.flush()

        remplacants = bloc.get("substitutes") or []
        tous = [(x, True) for x in titulaires] + [(x, False) for x in remplacants]
        for j, titulaire in tous:
            session.add(TeamLineupPlayer(
                lineup_id=compo.id,
                player_name=j.get("name") or "",
                # L'API rend G/D/M/F, le modele attend GK/DEF/MID/FWD.
                position=_POSITION_MAP.get(j.get("position") or "", "MID"),
                is_starter=titulaire,
                jersey_number=_entier(j.get("jersey_number")),
                # L'API v2 rend l'identifiant Atlas (bzz_players.api_id) : sans
                # lui, le calculateur ne sait pas quels joueurs cocher.
                player_api_id=_entier(j.get("id")),
            ))
        ecrites += 1

    if ecrites:
        await session.commit()
    return ecrites


def onze_stable(
    fixture_id: int,
    cote: str,
    titulaires: list[dict[str, Any]],
    coup_envoi: datetime,
    maintenant: datetime,
) -> bool:
    """Vrai si ce onze "confirmed" peut etre affiche comme officiel.

    A appeler a chaque lecture d'un onze "confirmed", y compris avant H-65 :
    c'est ce qui permet de reconnaitre un onze anterieur a l'annonce des clubs.
    """
    onze = frozenset(j.get("id") or j.get("name") for j in titulaires)
    cle = (fixture_id, cote)
    connu = _ONZE_CONFIRME.get(cle)
    if connu is None or connu[0] != onze:
        connu = (onze, maintenant)
        _ONZE_CONFIRME[cle] = connu
    if maintenant >= coup_envoi:
        # Match commence : c'est le onze aligne.
        return True
    if len(titulaires) != 11:
        return False
    vu_depuis = connu[1]
    if coup_envoi - vu_depuis > SEUIL_OFFICIELLE:
        return coup_envoi - maintenant <= SEUIL_CONFIRMEE_PRECOCE
    return maintenant - vu_depuis >= DUREE_STABLE


# ── Orchestration ───────────────────────────────────────────────────────────


async def sync_avant_match(
    session: AsyncSession, client: Any, heures: int = 72
) -> tuple[int, int]:
    """Compos des matchs a venir. Rend (matchs interroges, compos ecrites).

    Fenetre de 72 h : Bzzoiro publie une compo probable jusqu'a deux jours
    avant le match, ce qui permet de pricer tot.
    """
    from app.models.bzzoiro import BzzEvent
    from app.models.fixtures import Fixture

    maintenant = datetime.now(UTC)
    # TOUS les matchs du calendrier (pas seulement les cinq grands) : Bzzoiro
    # publie probable puis officielle, avec identifiants, jusqu'en Parva Liga
    # ou en Ligue des champions CAF (sonde du 29/11 sur 12 championnats).
    # Le lien se fait par external_id, pas par une cle etrangere : convention
    # deja utilisee par sync_bzzoiro_lineups.
    paires = (await session.execute(
        select(BzzEvent, Fixture)
        .join(Fixture, Fixture.external_id == func.concat("bzz_", BzzEvent.api_id))
        .where(
            # Matchs commences depuis moins de 6 h : controle final du onze.
            BzzEvent.event_date > maintenant - FENETRE_APRES,
            BzzEvent.event_date <= maintenant + timedelta(hours=heures),
            or_(BzzEvent.status.is_(None), BzzEvent.status.notin_(STATUTS_SANS_COMPO)),
            Fixture.status.notin_(["postponed", "cancelled"]),
        )
    )).all()

    interroges = ecrites = 0
    for ev, fixture in paires:
        if not await doit_interroger(
            session, fixture.id, ev.event_date, maintenant,
            _DERNIERE_SANS_COMPO.get(fixture.id),
        ):
            continue

        interroges += 1
        brut = await fetch_lineups(client, ev.api_id)
        n = await ecrire_compos(
            session, fixture.id,
            {"home": fixture.home_team, "away": fixture.away_team},
            brut,
            ev.event_date,
        )
        ecrites += n
        if n:
            _DERNIERE_SANS_COMPO.pop(fixture.id, None)
        else:
            _DERNIERE_SANS_COMPO[fixture.id] = maintenant
    # Oubli des matchs passes.
    for fid, quand in list(_DERNIERE_SANS_COMPO.items()):
        if maintenant - quand > timedelta(days=4):
            del _DERNIERE_SANS_COMPO[fid]
    for cle, (_, vu) in list(_ONZE_CONFIRME.items()):
        if maintenant - vu > timedelta(days=4):
            del _ONZE_CONFIRME[cle]

    logger.info(
        "Compos avant match : %d matchs interroges, %d compos ecrites",
        interroges, ecrites,
    )
    return interroges, ecrites


# xG d'apres-match, tous championnats : un match termine reste dans la file
# tant qu'il n'a pas son xG, pendant 3 jours (Bzzoiro le publie parfois
# quelques heures apres le coup de sifflet). Au-dela, ~12 % des matchs n'en
# auront jamais (petits championnats) : on cesse de les reinterroger.
FENETRE_XG = timedelta(days=3)


async def sync_xg_apres_match(
    session: AsyncSession,
    client: Any,
    depuis: datetime | None = None,
    limite: int | None = None,
) -> tuple[int, int, int]:
    """xG du match pour TOUS les matchs termines sans xG. Rend (ecrits, absents, echecs).

    La liste v1 portait l'xG de chaque match ; la v2 ne le donne que dans
    `/api/v2/events/{id}/stats/`. `sync_apres_match` ne couvre que les cinq
    championnats de la fiche match : cette file couvre tous les autres.
    `depuis` elargit la fenetre (rattrapage d'une saison).
    """
    from app.models.bzzoiro import BzzEvent

    borne = depuis or (datetime.now(UTC) - FENETRE_XG)
    requete = select(BzzEvent).where(
        BzzEvent.status == "finished",
        BzzEvent.home_xg.is_(None),
        BzzEvent.event_date >= borne,
    ).order_by(BzzEvent.event_date.desc())
    if limite:
        requete = requete.limit(limite)
    evenements = (await session.execute(requete)).scalars().all()

    ecrits = absents = echecs = 0
    for i, ev in enumerate(evenements, 1):
        stats = await fetch_match_stats(client, ev.api_id)
        if stats is None:
            echecs += 1
            continue
        ecrire_xg_match(ev, stats)
        if ev.home_xg is None:
            absents += 1
        else:
            ecrits += 1
        if i % 200 == 0:
            await session.commit()

    await session.commit()
    logger.info(
        "xG apres match : %d ecrits / %d sans xG chez Bzzoiro / %d echecs",
        ecrits, absents, echecs,
    )
    return ecrits, absents, echecs


async def sync_apres_match(
    session: AsyncSession, client: Any, limite: int = 200
) -> tuple[int, int]:
    """Tirs et compos des matchs termines. Rend (traites tirs, sans tirs).

    Deux donnees independantes, deux files : un match dont la carte des tirs
    est deja prise peut rester en attente de sa compo, et reciproquement.
    Chacune connait les trois memes issues :
      - donnee presente -> ecrite ;
      - Bzzoiro ne l'a pas -> marque vide, le match sort de CETTE file ;
      - l'appel echoue -> laisse a null, il sera retente.

    La distinction compte : sans elle, les 6 200 matchs anterieurs a 2025 --
    pour lesquels Bzzoiro n'a aucun tir -- seraient reinterroges a chaque
    passage horaire, indefiniment.
    """
    from app.models.bzzoiro import BzzEvent

    evenements = (await session.execute(
        select(BzzEvent).where(
            BzzEvent.league_api_id.in_(LEAGUES_FICHE_MATCH),
            BzzEvent.status == "finished",
            or_(sans_donnees(), sans_compos()),
        ).order_by(BzzEvent.event_date.desc()).limit(limite)
    )).scalars().all()

    traites = sans_tirs = echecs = 0
    compos = sans_compo = echecs_compos = 0
    for ev in evenements:
        # JSONB null se relit en None cote Python : meme test que la clause SQL.
        if ev.shotmap is None:
            stats = await fetch_match_stats(client, ev.api_id)

            if stats is None:
                # L'appel a echoue : on laisse le match a null pour le retenter.
                echecs += 1
            else:
                ecrire_xg_match(ev, stats)
                if not stats.get("shotmap"):
                    # Bzzoiro connait le match mais n'a pas de tirs -- le cas
                    # de tous les matchs anterieurs a 2025. La liste vide
                    # marque "verifie, rien a prendre" et sort le match de la
                    # file.
                    ev.shotmap = []
                    sans_tirs += 1
                else:
                    ev.shotmap = stats.get("shotmap")
                    ev.momentum = stats.get("momentum")
                    ev.average_positions = stats.get("average_positions")

                    incidents = await fetch_incidents(client, ev.api_id)
                    if incidents:
                        ev.incidents = incidents

                    traites += 1

        if ev.lineups is None:
            brut = await fetch_lineups(client, ev.api_id)
            if brut is None:
                echecs_compos += 1
            elif not _a_des_titulaires(brut):
                ev.lineups = {}
                sans_compo += 1
            else:
                # On archive la reponse entiere, statut et horodatage compris,
                # et non le seul bloc "lineups" : sync_bzzoiro_lineups sait
                # deballer les deux formes.
                ev.lineups = brut
                compos += 1

    if traites or sans_tirs or compos or sans_compo:
        await session.commit()

    logger.info(
        "Apres match : tirs %d traites / %d sans tirs / %d echecs ; "
        "compos %d ecrites / %d absentes / %d echecs",
        traites, sans_tirs, echecs, compos, sans_compo, echecs_compos,
    )
    return traites, sans_tirs
