"""Reglement automatique des recommandations approuvees.

LES MINUTES GOUVERNENT. Pour chaque recommandation d'un match termine :

  1. minutes jouees == 0, ou joueur absent du groupe  -> ANNULE
  2. minutes > 0 et buts du match complets            -> GAGNE ou PERDU
  3. minutes > 0 mais buts pas encore ingeres          -> en attente
  4. aucune donnee de minutes                          -> en attente

Un pari "avec sub" (market_type supersub) est aussi GAGNE si le remplacant du
joueur marque : voir `remplacants`.

L'ordre compte : un remplacant jamais entre est ANNULE, jamais PERDU. Sa
mise est rendue. Trancher sur les buts avant de regarder les minutes
inscrivait au registre des pertes qui n'avaient pas eu lieu.

Les minutes viennent de `bzz_player_match_stats` (1 441 029 lignes, 99 % des
matchs termines) complete par `player_match_minutes` (470 lignes, prioritaire
la ou il existe, CHEMIN PAR NOM uniquement : cette table n'a pas
d'identifiant joueur, les recos portant un `player_id` ne la lisent pas). Les incidents de match ne peuvent pas les remplacer : un
joueur absent des incidents est soit un titulaire reste 90 minutes sans rien
faire, soit un remplacant non utilise -- deux verdicts opposes.

La couverture des buts doit etre EXACTE (nb d'events but == score) avant de
trancher gagne/perdu : regler sur des buts partiels marque PERDU des paris
gagnants, constate le 09/07/2026 sur 151 matchs a 40 % de couverture.
"""

import json
import logging
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func as sa_func
from sqlalchemy import or_, select
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from app.ingestion.bzzoiro.sync_incidents import SENTINEL_UNAVAILABLE_TYPE
from app.models.autopilot import AutopilotDecision
from app.models.bankroll import BankrollEntry
from app.models.fixtures import Fixture
from app.models.match_events import MatchEvent
from app.models.player_match_minutes import PlayerMatchMinutes
from app.models.recommendations import Recommendation
from app.models.settings import UserSettings

logger = logging.getLogger(__name__)


def _normalize_name(name: str) -> str:
    """Normalize a player name for fuzzy matching.

    Removes accents, hyphens, apostrophes, spaces, lowercases.
    Examples: 'Al-Tamari' == 'Al Tamari' == 'Altamari'
              "N'Diaye" == 'Ndiaye' == 'N Diaye'
              'Gueye' == 'Guey\u00e9'
    """
    normalized = unicodedata.normalize("NFKD", name.lower().strip())
    normalized = "".join(c for c in normalized if not unicodedata.combining(c))
    # Le point est retire comme les autres separateurs : il ne porte aucune
    # identite, et sans cela "H." faisait deux caracteres, donc n'etait pas
    # reconnu comme un prenom abrege (voir _names_match).
    for sep in ("-", "'", "\u2019", " ", "."):
        normalized = normalized.replace(sep, "")
    return normalized


def _names_match(a: str, b: str) -> bool:
    """Check if two player names refer to the same person.

    Handles cases where one source drops a middle name:
      'Idrissa Gueye' == 'Idrissa Gana Gueye'
      'N'Diaye' == 'Ndiaye'
    """
    na, nb = _normalize_name(a), _normalize_name(b)
    if na == nb:
        return True
    # One normalized form contains the other (covers suffix/prefix middle names)
    if na in nb or nb in na:
        return True
    # First name + last name match even if middle name differs
    a_words = [w for w in a.lower().split() if w]
    b_words = [w for w in b.lower().split() if w]
    if len(a_words) >= 2 and len(b_words) >= 2:
        if (
            _normalize_name(a_words[0]) == _normalize_name(b_words[0])
            and _normalize_name(a_words[-1]) == _normalize_name(b_words[-1])
        ):
            return True

        # Prenom abrege d'un cote, complet de l'autre : "H. Kane" ≡ "Harry Kane".
        #
        # Bzzoiro nomme les joueurs en abrege dans les incidents ("O. Dembele",
        # "L. Martinez") alors que les bookmakers donnent le nom complet.
        # Sans cette regle, 599 paris sur 7 509 ont ete marques PERDU le
        # 06/11/2026 alors que leur buteur figurait bien dans les evenements --
        # Harry Kane, Mohamed Salah, Lautaro Martinez, Takefusa Kubo.
        #
        # On exige le nom de famille identique ET l'initiale du prenom
        # identique. Deux joueurs d'un meme match partageant les deux est
        # possible mais rare ; l'appelant travaille de toute facon dans le
        # perimetre d'un seul match, ce qui borne le risque.
        if _normalize_name(a_words[-1]) == _normalize_name(b_words[-1]):
            initiale_a = _normalize_name(a_words[0])[:1]
            initiale_b = _normalize_name(b_words[0])[:1]
            abrege_a = len(_normalize_name(a_words[0])) == 1
            abrege_b = len(_normalize_name(b_words[0])) == 1
            # Au moins un cote doit etre abrege : sinon "Marco Silva" et
            # "Mateo Silva" se confondraient.
            if (abrege_a or abrege_b) and initiale_a == initiale_b:
                return True

    return False


async def _minutes_du_match(db: AsyncSession, fixture) -> dict[str, float] | None:
    """Minutes jouees par joueur sur ce match : {nom -> minutes}.

    Rend None quand AUCUNE donnee de minutes n'existe : on ne peut alors rien
    trancher, et surtout pas supposer qu'un joueur a joue.

    POURQUOI. Le reglement lisait `player_match_minutes`, qui compte 470
    lignes. `bzz_player_match_stats` en compte 1 441 029, couvre 1 718 des
    1 728 matchs termines des 30 derniers jours (99 %), et distingue
    explicitement 461 402 lignes a zero minute -- les joueurs du groupe qui ne
    sont jamais entres.

    Sans cette distinction, un remplacant jamais entre est marque PERDU au
    lieu d'ANNULE : une perte inscrite au registre alors que la mise aurait du
    etre rendue. Les incidents de match ne peuvent pas la fournir -- un joueur
    absent des incidents est soit un titulaire reste 90 minutes sans rien
    faire, soit un remplacant non utilise, deux verdicts opposes que rien ne
    separe.

    `player_match_minutes` est applique par-dessus : la ou il existe, il fait
    autorite.
    """
    minutes: dict[str, float] = {}

    ext = getattr(fixture, "external_id", None) or ""
    if ext.startswith("bzz_"):
        try:
            bzz_event_id = int(ext[len("bzz_"):])
        except ValueError:
            bzz_event_id = None
        if bzz_event_id is not None:
            rows = (await db.execute(
                sa_text("""
                    SELECT p.name, m.minutes_played
                    FROM bzz_player_match_stats m
                    JOIN bzz_players p ON p.api_id = m.player_api_id
                    WHERE m.event_api_id = :ev
                """),
                {"ev": bzz_event_id},
            )).all()
            for nom, mn in rows:
                if nom:
                    minutes[nom] = float(mn or 0)

    pmm_rows = (await db.execute(
        select(PlayerMatchMinutes).where(PlayerMatchMinutes.fixture_id == fixture.id)
    )).scalars().all()
    for pmm in pmm_rows:
        if pmm.player_name:
            minutes[pmm.player_name] = float(pmm.minutes_played or 0)

    return minutes or None


def _minutes_du_joueur(minutes: dict[str, float] | None, player_name: str) -> float | None:
    """Minutes d'un joueur, ou None si le match n'en dit rien.

    Rend 0.0 quand le match a des donnees mais que le joueur n'y figure pas :
    il n'etait pas dans le groupe, donc il n'a pas joue -- un ANNULE, pas un
    perdu.
    """
    if minutes is None:
        return None
    for nom, mn in minutes.items():
        if _names_match(nom, player_name):
            return mn
    return 0.0


async def _minutes_du_match_par_id(db: AsyncSession, fixture) -> dict[int, float] | None:
    """Minutes jouees par identifiant Bzzoiro : {player_api_id -> minutes}.

    Meme source que `_minutes_du_match` (`bzz_player_match_stats`), cle par
    identifiant au lieu du nom. Le complement `player_match_minutes` (noms
    seulement) n'est PAS applique ici. None quand le match n'a aucune donnee.
    """
    ext = getattr(fixture, "external_id", None) or ""
    if not ext.startswith("bzz_"):
        return None
    try:
        bzz_event_id = int(ext[len("bzz_"):])
    except ValueError:
        return None
    rows = (await db.execute(
        sa_text("""
            SELECT m.player_api_id, m.minutes_played
            FROM bzz_player_match_stats m
            WHERE m.event_api_id = :ev
        """),
        {"ev": bzz_event_id},
    )).all()
    minutes = {int(pid): float(mn or 0) for pid, mn in rows if pid is not None}
    return minutes or None


def _id_joueur(rec) -> int | None:
    """Identifiant Bzzoiro de la reco, ou None (anciennes recos : chemin par nom)."""
    pid = getattr(rec, "player_id", None)
    return pid if isinstance(pid, int) and not isinstance(pid, bool) else None


# Un 1N2 se regle sur le temps reglementaire. Le soir d'un match prolonge, la
# synchro peut capter le score apres prolongation, que Bzzoiro remplace ensuite
# par le score a 90' : on attend que le score soit stabilise. Le 12/10/2026,
# Belgique–Senegal (2-2 a 90', 3-2 a.p.) et Celje–Slovan (1-1, 1-2 a.p.)
# avaient ete regles gagnants a tort.
_H2H_SETTLE_DELAY = timedelta(hours=6)

# market_type → list of valid MatchEvent.event_type values
_MARKET_TO_EVENTS: dict[str, list[str]] = {
    "goalscorer": ["goal", "penalty_goal"],
    "anytime_score": ["goal", "penalty_goal"],
    "assist": ["assist"],
    "anytime_assist": ["assist"],
}

# bet_type → event types (for standard/supersub recs that use bet_type, not market_type)
_BET_TYPE_TO_EVENTS: dict[str, list[str]] = {
    "goal": ["goal", "penalty_goal"],
    "goalscorer": ["goal", "penalty_goal"],
    "assist": ["assist"],
}

# Avant cette date, une reco "supersub" pouvait porter une cote SANS
# remplacant (chaque cote produisait les deux recos) : on ne lui credite pas le
# but du remplacant.
_DEBUT_COTES_AVEC_SUB = datetime(2026, 11, 24, tzinfo=UTC)

# Delai laisse a Bzzoiro pour publier les changements d'un match. Passe ce
# delai, un pari "avec sub" dont le joueur n'a pas marque est regle sans eux.
ATTENTE_CHANGEMENTS = timedelta(hours=6)


@dataclass
class Changement:
    """Un changement : entrant et sortant, par identifiant et par nom."""

    entrant: str
    entrant_id: int | None
    sortant: str
    sortant_id: int | None


def _entier(v) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def remplacants(
    changements: list[Changement], pid: int | None, nom: str
) -> list[tuple[int | None, str]]:
    """Joueurs couverts par un pari "ou son remplacant" : (identifiant, nom).

    La chaine est suivie jusqu'au bout (remplacant du remplacant). Un sortant
    se reconnait a son identifiant ; a defaut (changements enregistres avant
    que l'identifiant du sortant soit garde) a son nom, a condition qu'un seul
    sortant du match y corresponde.
    """
    couverts: list[tuple[int | None, str]] = []
    a_suivre: list[tuple[int | None, str]] = [(pid, nom)]
    restants = list(changements)
    while a_suivre:
        cid, cnom = a_suivre.pop()
        trouves = [
            c for c in restants
            if cid is not None and c.sortant_id is not None and c.sortant_id == cid
        ]
        if not trouves:
            trouves = [
                c for c in restants
                if (cid is None or c.sortant_id is None) and _names_match(c.sortant, cnom)
            ]
            if len(trouves) > 1:
                continue  # homonymes : on ne credite pas au hasard
        for c in trouves:
            restants.remove(c)
            couverts.append((c.entrant_id, c.entrant))
            a_suivre.append((c.entrant_id, c.entrant))
    return couverts


@dataclass
class Verdict:
    """`resultat` : won / lost / void, ou None (en attente).

    `bloque` : l'attente vient d'une donnee manquante, a signaler si elle dure.
    """

    resultat: str | None
    motif: str = ""
    bloque: bool = False


class Regleur:
    """Seul juge du resultat d'une reco : reglement, historique, autopilot.

    Garde en memoire les donnees de chaque match ; a creer par passage.
    """

    def __init__(self, db: AsyncSession, maintenant: datetime | None = None):
        self.db = db
        self.maintenant = maintenant or datetime.now(UTC)
        self._minutes: dict[int, dict[str, float] | None] = {}
        self._minutes_id: dict[int, dict[int, float] | None] = {}
        self._couverture: dict[int, dict] = {}
        self._evenements: dict[tuple, list] = {}
        self._changements: dict[int, list[Changement]] = {}

    async def _couverture_du_match(self, fixture) -> dict:
        if fixture.id not in self._couverture:
            res = await self.db.execute(
                select(MatchEvent.event_type, sa_func.count())
                .where(MatchEvent.fixture_id == fixture.id)
                .group_by(MatchEvent.event_type)
            )
            counts = dict(res.all())
            self._couverture[fixture.id] = {
                "types": set(counts),
                "goals": sum(counts.get(t, 0) for t in ("goal", "own_goal", "penalty_goal")),
            }
        return self._couverture[fixture.id]

    async def _evenements_du_match(self, fixture, types: list[str]) -> list:
        cle = (fixture.id, tuple(types))
        if cle not in self._evenements:
            res = await self.db.execute(
                select(MatchEvent).where(
                    MatchEvent.fixture_id == fixture.id,
                    MatchEvent.event_type.in_(types),
                )
            )
            self._evenements[cle] = list(res.scalars().all())
        return self._evenements[cle]

    async def _changements_du_match(self, fixture) -> list[Changement]:
        if fixture.id not in self._changements:
            self._changements[fixture.id] = [
                Changement(
                    entrant=ev.player_name,
                    entrant_id=_entier(ev.player_id),
                    sortant=ev.related_player_name,
                    sortant_id=_entier(ev.related_player_id),
                )
                for ev in await self._evenements_du_match(fixture, ["substitution"])
                if ev.related_player_name
            ]
        return self._changements[fixture.id]

    async def verdict(self, rec, fixture) -> Verdict:
        market = rec.market_type.value if hasattr(rec.market_type, "value") else str(rec.market_type)
        if market == "h2h":
            return self._verdict_h2h(rec, fixture)

        if market in ("standard", "supersub"):
            bet = rec.bet_type.value if hasattr(rec.bet_type, "value") else str(rec.bet_type)
            types = _BET_TYPE_TO_EVENTS.get(bet, ["goal", "penalty_goal"])
        else:
            types = _MARKET_TO_EVENTS.get(market)
        if types is None:
            logger.warning("auto_settle: unknown market_type '%s' for rec %d", market, rec.id)
            return Verdict(None, "marche inconnu")

        # --- Minutes jouees : qui a joue, qui n'a pas joue ---
        # C'est la donnee qui separe un PERDU d'un ANNULE.
        pid = _id_joueur(rec)
        if pid is not None:
            # Reco avec identifiant : minutes cherchees par id, jamais par nom.
            if fixture.id not in self._minutes_id:
                self._minutes_id[fixture.id] = await _minutes_du_match_par_id(self.db, fixture)
            minutes_par_id = self._minutes_id[fixture.id]
            minutes_joueur = None if minutes_par_id is None else minutes_par_id.get(pid, 0.0)
        else:
            minutes_par_id = None
            if fixture.id not in self._minutes:
                self._minutes[fixture.id] = await _minutes_du_match(self.db, fixture)
            minutes_joueur = _minutes_du_joueur(self._minutes[fixture.id], rec.player_name)

        # Couverture complete = nb d'events "but" == score du match. Regler sur
        # des events partiels marque PERDU des paris gagnants (constate le
        # 09/07 : ~40% de couverture sur 151 fixtures).
        couverture = await self._couverture_du_match(fixture)
        complet = (
            fixture.home_score is not None
            and fixture.away_score is not None
            and couverture["goals"] == fixture.home_score + fixture.away_score
        )

        # Incidents definitivement indisponibles : resultat inverifiable.
        if not complet and SENTINEL_UNAVAILABLE_TYPE in couverture["types"]:
            return Verdict("void", "incidents indisponibles")

        # LES MINUTES GOUVERNENT, AVANT TOUTE LECTURE DES BUTS : un joueur qui
        # n'est pas entre (ou hors du groupe) n'a pas perdu, sa mise est rendue.
        if minutes_joueur is not None and minutes_joueur <= 0:
            return Verdict("void", "aucune minute jouee")

        # Buts pas encore la : on attend, plutot que de marquer PERDU un pari
        # peut-etre gagnant.
        if not complet:
            return Verdict(None, "buts pas encore ingeres", bloque=True)

        marqueurs = await self._evenements_du_match(fixture, types)
        if pid is not None:
            gagne = any(ev.player_id == pid for ev in marqueurs)
        else:
            gagne = any(_names_match(ev.player_name, rec.player_name) for ev in marqueurs)
        if gagne:
            return Verdict("won", "joueur")

        # --- Pari "ou son remplacant" : le but de l'entrant compte ---
        avec_sub = market == "supersub" and not (
            isinstance(rec.generated_utc, datetime)
            and rec.generated_utc < _DEBUT_COTES_AVEC_SUB
        )
        changements: list[Changement] = []
        if avec_sub and marqueurs:
            changements = await self._changements_du_match(fixture)
            for rid, rnom in remplacants(changements, pid, rec.player_name):
                for ev in marqueurs:
                    if rid is not None and ev.player_id is not None:
                        if ev.player_id == rid:
                            return Verdict("won", f"remplacant {rnom}")
                    elif _names_match(ev.player_name, rnom):
                        return Verdict("won", f"remplacant {rnom}")

        if pid is not None:
            # Impossible de conclure PERDU par id (evenement sans identifiant,
            # ou identifiant hors des minutes du match), et pas de repli
            # silencieux sur le nom.
            sans_id = any(ev.player_id is None for ev in marqueurs)
            hors_groupe = minutes_par_id is not None and any(
                ev.player_id is not None and ev.player_id not in minutes_par_id
                for ev in marqueurs
            )
            if sans_id or hors_groupe:
                return Verdict(None, "identifiant d'un marqueur inconnu", bloque=True)

        # Un but prouve la participation : GAGNE se tranche sans les minutes.
        # PERDU, non : il faut avoir etabli que le joueur a joue.
        if minutes_joueur is None:
            return Verdict(None, "minutes inconnues", bloque=True)

        # Aucun changement publie : son remplacant a peut-etre marque.
        if (
            avec_sub and marqueurs and not changements
            and isinstance(fixture.kickoff_utc, datetime)
            and self.maintenant < fixture.kickoff_utc + ATTENTE_CHANGEMENTS
        ):
            return Verdict(None, "changements pas encore publies")

        return Verdict("lost")

    def _verdict_h2h(self, rec, fixture) -> Verdict:
        if (
            fixture.kickoff_utc is not None
            and self.maintenant < fixture.kickoff_utc + _H2H_SETTLE_DELAY
        ):
            return Verdict(None, "score pas encore stabilise")
        hs, as_ = fixture.home_score, fixture.away_score
        if hs is None or as_ is None:
            return Verdict(None, "score inconnu", bloque=True)

        outcome = rec.player_name  # nom d'equipe ou "Nul"
        if _normalize_name(outcome) in ("nul", "draw", "x"):
            gagne = hs == as_
        elif _names_match(outcome, fixture.home_team or ""):
            gagne = hs > as_
        elif _names_match(outcome, fixture.away_team or ""):
            gagne = as_ > hs
        else:
            logger.warning(
                "auto_settle: h2h rec %d — cannot match outcome '%s' to '%s' vs '%s'",
                rec.id, outcome, fixture.home_team, fixture.away_team,
            )
            return Verdict(None, "issue non reconnue")
        return Verdict("won" if gagne else "lost", f"score {hs}-{as_}")


def pnl_du(resultat: str, cote: float, mise: float = 10.0) -> float:
    if resultat == "won":
        return round(mise * (cote - 1), 2)
    return -mise if resultat == "lost" else 0.0


async def settle_approved_recommendations(db: AsyncSession) -> dict:
    """Regle les recommandations approuvees des matchs termines.

    Rend un dict : settled, won, lost, void, stuck_fixture_ids.
    """
    stmt = (
        select(Recommendation, Fixture)
        .join(Fixture, Recommendation.fixture_id == Fixture.id)
        .where(
            Recommendation.status == "approved",
            Recommendation.result.is_(None),
            Fixture.status == "finished",
        )
    )
    rows = (await db.execute(stmt)).all()

    bilan = {"won": 0, "lost": 0, "void": 0}
    bloques: set[int] = set()
    regleur = Regleur(db)
    for rec, fixture in rows:
        v = await regleur.verdict(rec, fixture)
        if v.resultat is None:
            if v.bloque:
                bloques.add(fixture.id)
            logger.debug("auto_settle: reco %d en attente (%s)", rec.id, v.motif)
            continue
        rec.result = v.resultat
        rec.pnl = pnl_du(v.resultat, rec.best_odds)
        rec.settled_utc = datetime.now(UTC)
        bilan[v.resultat] += 1
        logger.info(
            "auto_settle: rec %d (%s %s) → %s %s pnl=%.2f",
            rec.id, rec.player_name, rec.market_type, v.resultat, v.motif, rec.pnl,
        )

    if rows:
        await db.commit()
    logger.info("auto_settle: %d recos lues, %s", len(rows), bilan)
    return {
        "settled": sum(bilan.values()),
        **bilan,
        "stuck_fixture_ids": list(bloques),
    }


# Cle posee dans user_settings une fois la reprise faite.
CLE_REPRISE = "settlement_reprise_perdus_v1"


async def reprendre_les_perdus(db: AsyncSession) -> dict | None:
    """Rejuge UNE FOIS les paris inscrits PERDU a tort.

    Jusqu'au 23/12/2026, le but du remplacant n'etait pas compte et l'autopilot
    inscrivait PERDU sur tout 1N2 et tout pari joueur (10 690 paris, 0 gagne).
    Ne touche que les PERDU, jamais un resultat saisi a la main (il a une ligne
    `bet_settled` au bankroll). None si la reprise a deja eu lieu.
    """
    fait = await db.execute(select(UserSettings).where(UserSettings.key == CLE_REPRISE))
    if fait.scalar_one_or_none() is not None:
        return None

    a_la_main = select(BankrollEntry.recommendation_id).where(
        BankrollEntry.entry_type == "bet_settled",
        BankrollEntry.recommendation_id.isnot(None),
    )
    decision_perdue = select(AutopilotDecision.recommendation_id).where(
        AutopilotDecision.result == "lost",
        AutopilotDecision.recommendation_id.isnot(None),
    )
    rows = (await db.execute(
        select(Recommendation, Fixture)
        .join(Fixture, Recommendation.fixture_id == Fixture.id)
        .where(
            Fixture.status == "finished",
            or_(Recommendation.result == "lost", Recommendation.id.in_(decision_perdue)),
            Recommendation.id.not_in(a_la_main),
        )
    )).all()

    decisions: dict[int, list] = {}
    for d in (await db.execute(
        select(AutopilotDecision).where(
            AutopilotDecision.result == "lost",
            AutopilotDecision.recommendation_id.isnot(None),
        )
    )).scalars().all():
        decisions.setdefault(d.recommendation_id, []).append(d)

    regleur = Regleur(db)
    bilan = {"relus": len(rows), "won": 0, "void": 0, "decisions": 0}
    for rec, fixture in rows:
        v = await regleur.verdict(rec, fixture)
        if v.resultat not in ("won", "void"):
            continue
        if rec.result == "lost":
            rec.result = v.resultat
            rec.pnl = pnl_du(v.resultat, rec.best_odds)
            bilan[v.resultat] += 1
        for d in decisions.get(rec.id, []):
            mise = d.stake or 0.0
            d.result = v.resultat
            d.pnl = pnl_du(v.resultat, d.best_odds or rec.best_odds or 1.0, mise)
            d.reward = d.pnl / 1000.0
            bilan["decisions"] += 1

    db.add(UserSettings(key=CLE_REPRISE, value=json.dumps(bilan)))
    await db.commit()
    logger.info("auto_settle: reprise des perdus %s", bilan)
    return bilan
