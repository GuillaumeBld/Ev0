# backend/tests/test_unibet_lvs_scraper.py
"""Tests for Unibet LVS scraper (new post-PSEL-merger site)."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.ingestion.unibet_lvs_scraper import (
    UnibetLVSScraper,
    _parse_price,
    _parse_start,
    scrape_all_unibet,
)


class TestParsePrice:
    def test_french_decimal(self):
        assert _parse_price("3,05") == pytest.approx(3.05)

    def test_integer_string(self):
        assert _parse_price("2") == pytest.approx(2.0)

    def test_none_returns_none(self):
        assert _parse_price(None) is None

    def test_null_string_returns_none(self):
        assert _parse_price("null") is None

    def test_below_one_returns_none(self):
        assert _parse_price("0,95") is None

    def test_above_max_returns_none(self):
        assert _parse_price("1001") is None

    def test_empty_string_returns_none(self):
        assert _parse_price("") is None


class TestParseStart:
    def test_valid_format(self):
        # "2604051930" → 2026-04-05 19:30 UTC
        dt = _parse_start("2604051930")
        assert dt is not None
        assert dt.year == 2026
        assert dt.month == 4
        assert dt.day == 5
        assert dt.hour == 19
        assert dt.minute == 30

    def test_invalid_returns_none(self):
        assert _parse_start("") is None
        assert _parse_start(None) is None
        assert _parse_start("abc") is None

    def test_non_numeric_ten_chars_returns_none(self):
        # 10 chars but non-numeric → ValueError branch
        assert _parse_start("260405193X") is None

    def test_short_string_returns_none(self):
        assert _parse_start("26040519") is None  # 8 chars


class TestParseMatchItems:
    """Tests for _parse_match_items: extracts MatchScrapeResult from LVS /ff/ response."""

    SAMPLE_ITEMS = {
        "e100": {"a": "PSG", "b": "Marseille", "start": "2604051930"},
        # markettypeId=31 : buteur anytime
        "m200": {"parent": "e100", "markettypeId": 31, "desc": "Buteur"},
        # markettypeId=100001899 : nbre de passes décisives (format actuel Unibet)
        "m201": {"parent": "e100", "markettypeId": 100001899, "desc": "Nbre de passes décisives"},
        # markettypeId=4 : 1er buteur (autre pari : jamais lu)
        "m202": {"parent": "e100", "markettypeId": 4, "desc": "1er Buteur"},
        # Outcomes buteur anytime
        "o300": {"parent": "m200", "desc": "Mbappé", "price": "2,75"},
        "o301": {"parent": "m200", "desc": "Neymar", "price": "3,50"},
        # Outcomes passes décisives — seuils "1+"/"2+", le parseur garde le 1+
        "o302": {"parent": "m201", "desc": "Mbappé 1+", "price": "3,20"},
        "o302b": {"parent": "m201", "desc": "Mbappé 2+", "price": "9,00"},
        # Outcome 1er buteur pour Mbappé — doit être ignoré au profit de o300 (anytime)
        "o303": {"parent": "m202", "desc": "Mbappé", "price": "4,00"},
        # Outcome suspendu (price=None) — doit être ignoré
        "o304": {"parent": "m200", "desc": "Giroud", "price": None},
    }

    def _scraper(self):
        return UnibetLVSScraper(httpx.AsyncClient())

    def test_extracts_goalscorer_selections(self):
        result = self._scraper()._parse_match_items(self.SAMPLE_ITEMS, "ligue_1")
        assert result is not None
        names = [s.player_name for s in result.goalscorer]
        assert "Mbappé" in names
        assert "Neymar" in names

    def test_extracts_assist_selections(self):
        result = self._scraper()._parse_match_items(self.SAMPLE_ITEMS, "ligue_1")
        assert len(result.assist) == 1
        assert result.assist[0].player_name == "Mbappé"
        assert result.assist[0].odds == pytest.approx(3.20)

    def test_deduplicates_anytime_over_first_scorer(self):
        """Le 1er buteur (markettypeId=4) n'est jamais lu : seul le buteur compte."""
        result = self._scraper()._parse_match_items(self.SAMPLE_ITEMS, "ligue_1")
        mbappe_goals = [s for s in result.goalscorer if s.player_name == "Mbappé"]
        # Un seul Mbappé goalscorer, avec les cotes anytime (2.75) pas first scorer (4.00)
        assert len(mbappe_goals) == 1
        assert mbappe_goals[0].odds == pytest.approx(2.75)

    def test_premier_buteur_seul_ne_donne_aucune_cote_buteur(self):
        """Le 1er buteur n'est pas le même pari : il ne sert plus de repli."""
        items = {
            "e100": {"a": "PSG", "b": "Marseille", "start": "2604051930"},
            "m1": {"parent": "e100", "markettypeId": 1, "desc": "1N2"},
            "o1": {"parent": "m1", "desc": "PSG", "price": "1,50"},
            "m202": {"parent": "e100", "markettypeId": 4, "desc": "1er Buteur"},
            "o303": {"parent": "m202", "desc": "Mbappé", "price": "4,00"},
        }
        result = self._scraper()._parse_match_items(items, "ligue_1")
        assert result is None or result.goalscorer == []

    def test_buteur_avec_remplacant_prioritaire_sans_sub_en_second_recours(self):
        """Coaching gagnant (100002264) = avec sub, pris d'abord ; le buteur
        simple (31) ne reste que pour un joueur absent du marché avec sub."""
        items = {
            **self.SAMPLE_ITEMS,
            "m203": {"parent": "e100", "markettypeId": 100002264,
                     "desc": "Buteur ou son remplaçant marque"},
            "o400": {"parent": "m203", "desc": "Mbappé", "price": "2,50"},
        }
        result = self._scraper()._parse_match_items(items, "ligue_1")
        par_nom = {s.player_name: (s.odds, s.variant) for s in result.goalscorer}
        assert par_nom["Mbappé"] == (pytest.approx(2.50), "avec_sub")
        assert par_nom["Neymar"] == (pytest.approx(3.50), "sans_sub")
        assert len(result.goalscorer) == 2

    def test_passeur_toujours_sans_sub(self):
        """Unibet n'a pas de marché passeur avec remplaçant."""
        result = self._scraper()._parse_match_items(self.SAMPLE_ITEMS, "ligue_1")
        assert [s.variant for s in result.assist] == ["sans_sub"]

    def test_skips_null_price(self):
        """Outcomes avec price=None (marché suspendu) sont ignorés."""
        result = self._scraper()._parse_match_items(self.SAMPLE_ITEMS, "ligue_1")
        # Giroud a price=None → ne doit pas apparaître
        goal_names = [s.player_name for s in result.goalscorer]
        assert "Giroud" not in goal_names
        # Exactement 2 buteurs (Mbappé + Neymar)
        assert len(result.goalscorer) == 2

    def test_correct_teams_and_league(self):
        result = self._scraper()._parse_match_items(self.SAMPLE_ITEMS, "ligue_1")
        assert result.home_team == "PSG"
        assert result.away_team == "Marseille"
        assert result.league == "ligue_1"

    def test_returns_none_when_no_event(self):
        assert self._scraper()._parse_match_items({}, "ligue_1") is None

    def test_returns_none_when_no_target_markets(self):
        items = {
            "e100": {"a": "PSG", "b": "Marseille", "start": "2604051930"},
            # Seul un marché non ciblé (markettypeId=999)
            "m200": {"parent": "e100", "markettypeId": 999, "desc": "Unknown"},
            "o300": {"parent": "m200", "desc": "PSG", "price": "1,80"},
        }
        assert self._scraper()._parse_match_items(items, "ligue_1") is None

    def test_bookmaker_is_unibet(self):
        result = self._scraper()._parse_match_items(self.SAMPLE_ITEMS, "ligue_1")
        assert result.bookmaker == "unibet"


class TestParseMatchItemsMatchOdds:
    """_parse_match_items extracts h2h + totals + btts when present."""

    SAMPLE_ITEMS_FULL = {
        "e100": {"a": "PSG", "b": "Lyon", "start": "2605011900"},
        # h2h
        "m1": {"markettypeId": 1, "parent": "e100", "desc": "1X2"},
        "o1": {"parent": "m1", "desc": "PSG", "price": "2,10"},
        "o2": {"parent": "m1", "desc": "Match nul", "price": "3,40"},
        "o3": {"parent": "m1", "desc": "Lyon", "price": "3,60"},
        # totals — markettypeId=994001025, un marché par seuil X.5
        "m2": {"markettypeId": 994001025, "parent": "e100", "desc": "Plus / Moins 2,5 But(s)"},
        "o4": {"parent": "m2", "desc": "Plus de 2,5", "price": "1,80"},
        "o5": {"parent": "m2", "desc": "Moins de 2,5", "price": "2,00"},
        # btts
        "m3": {"markettypeId": 350, "parent": "e100", "desc": "BTTS"},
        "o6": {"parent": "m3", "desc": "Oui", "price": "1,75"},
        "o7": {"parent": "m3", "desc": "Non", "price": "2,10"},
        # goalscorer
        "m4": {"markettypeId": 31, "parent": "e100", "desc": "Buteur"},
        "o8": {"parent": "m4", "desc": "Mbappé", "price": "2,75"},
    }

    def test_returns_match_scrape_result(self):
        from app.ingestion.scrape_result import MatchScrapeResult
        scraper = UnibetLVSScraper.__new__(UnibetLVSScraper)
        result = scraper._parse_match_items(self.SAMPLE_ITEMS_FULL, "ligue_1")
        assert isinstance(result, MatchScrapeResult)
        assert result.bookmaker == "unibet"

    def test_h2h_extracted(self):
        scraper = UnibetLVSScraper.__new__(UnibetLVSScraper)
        result = scraper._parse_match_items(self.SAMPLE_ITEMS_FULL, "ligue_1")
        assert result is not None
        assert result.h2h == {"home": pytest.approx(2.10), "draw": pytest.approx(3.40), "away": pytest.approx(3.60)}

    def test_totals_extracted(self):
        scraper = UnibetLVSScraper.__new__(UnibetLVSScraper)
        result = scraper._parse_match_items(self.SAMPLE_ITEMS_FULL, "ligue_1")
        assert result is not None
        assert result.totals is not None
        assert "over_2.5" in result.totals
        assert "under_2.5" in result.totals
        assert result.totals["over_2.5"] == pytest.approx(1.80)

    def test_btts_extracted(self):
        scraper = UnibetLVSScraper.__new__(UnibetLVSScraper)
        result = scraper._parse_match_items(self.SAMPLE_ITEMS_FULL, "ligue_1")
        assert result is not None
        assert result.btts == {"yes": pytest.approx(1.75), "no": pytest.approx(2.10)}

    def test_goalscorer_still_works(self):
        scraper = UnibetLVSScraper.__new__(UnibetLVSScraper)
        result = scraper._parse_match_items(self.SAMPLE_ITEMS_FULL, "ligue_1")
        assert result is not None
        assert len(result.goalscorer) == 1
        assert result.goalscorer[0].player_name == "Mbappé"


class TestFetchEventIds:
    """Tests for fetch_event_ids: appel /next/ et filtrage des matchs passés."""

    SAMPLE_NEXT_RESPONSE = {
        "items": {
            "e1001": {"a": "PSG", "b": "Lyon", "start": "9012311930"},      # futur (2090)
            "e1002": {"a": "Monaco", "b": "Nice", "start": "2001011200"},   # passé (2020)
            "e1003": {"a": "Lens", "b": "Lille", "start": "9012251500"},    # futur (2090)
            "m9999": {"parent": "e1001", "markettypeId": 31},               # marché ignoré
        }
    }

    @pytest.mark.asyncio
    async def test_returns_only_future_events(self):
        scraper = UnibetLVSScraper(httpx.AsyncClient())
        scraper._token = "fake-token"

        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = self.SAMPLE_NEXT_RESPONSE

        with patch.object(scraper._client, "get", new=AsyncMock(return_value=mock_response)):
            events = await scraper.fetch_event_ids("ligue_1")

        # Monaco vs Nice (passé) doit être exclu
        event_ids = [e[0] for e in events]
        assert 1001 in event_ids
        assert 1003 in event_ids
        assert 1002 not in event_ids

    @pytest.mark.asyncio
    async def test_ignores_non_event_items(self):
        scraper = UnibetLVSScraper(httpx.AsyncClient())
        scraper._token = "fake-token"

        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.return_value = self.SAMPLE_NEXT_RESPONSE

        with patch.object(scraper._client, "get", new=AsyncMock(return_value=mock_response)):
            events = await scraper.fetch_event_ids("ligue_1")

        # m9999 ne doit pas apparaître comme événement
        event_ids = [e[0] for e in events]
        assert 9999 not in event_ids

    @pytest.mark.asyncio
    async def test_returns_empty_on_http_error(self):
        scraper = UnibetLVSScraper(httpx.AsyncClient())
        scraper._token = "fake-token"

        with patch.object(
            scraper._client, "get", new=AsyncMock(side_effect=httpx.ConnectError("refused"))
        ):
            events = await scraper.fetch_event_ids("ligue_1")

        assert events == []

    @pytest.mark.asyncio
    async def test_unknown_league_returns_empty(self):
        scraper = UnibetLVSScraper(httpx.AsyncClient())
        events = await scraper.fetch_event_ids("ligue_inconnue")
        assert events == []


class TestScrapeAllUnibet:
    """Tests for scrape_all_unibet: token acquisition + multi-league aggregation."""

    @pytest.mark.asyncio
    async def test_auth_failure_returns_empty(self):
        """If _get_token raises, scrape_all_unibet returns []."""
        with patch.object(
            UnibetLVSScraper,
            "_get_token",
            new=AsyncMock(side_effect=httpx.ConnectError("refused")),
        ):
            result = await scrape_all_unibet(["ligue_1"])

        assert result == []

    @pytest.mark.asyncio
    async def test_aggregates_results(self):
        """Results from each league are concatenated into a single list."""
        ligue_1_matches = [MagicMock(), MagicMock()]
        premier_league_matches = [MagicMock(), MagicMock(), MagicMock()]

        async def fake_scrape_league(self, league: str, *_args):
            if league == "ligue_1":
                return ligue_1_matches
            if league == "premier_league":
                return premier_league_matches
            return []

        with patch.object(UnibetLVSScraper, "_get_token", new=AsyncMock(return_value="tok")):
            with patch.object(UnibetLVSScraper, "scrape_league", new=fake_scrape_league):
                result = await scrape_all_unibet(["ligue_1", "premier_league"])

        assert len(result) == len(ligue_1_matches) + len(premier_league_matches)


# ── Lecture par identifiant, reprises de la liste ────────────────────────────

@pytest.fixture(autouse=True)
def _reprises_sans_attente(monkeypatch):
    import app.ingestion.unibet_lvs_scraper as u

    monkeypatch.setattr(u, "_LIST_RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(u, "_EVENT_SLEEP", 0)


def _reponse(status: int, items: dict | None = None):
    r = MagicMock()
    r.status_code = status
    r.json.return_value = {"items": items or {}}
    if status >= 400:
        r.raise_for_status.side_effect = httpx.HTTPStatusError("refus", request=MagicMock(), response=r)
    return r


_LISTE = {
    "e1": {"a": "PSG", "b": "Marseille", "start": "3011301945"},
    "e2": {"a": "Lyon", "b": "Nice", "start": "3011301500"},
    "e3": {"a": "Lille", "b": "Lens", "start": "3012062000"},
}
_MATCH = {
    "e1": {"a": "PSG", "b": "Marseille", "start": "3011301945"},
    "m1": {"parent": "e1", "markettypeId": 31, "desc": "Buteur"},
    "o1": {"parent": "m1", "desc": "Mbappé", "price": "2,75"},
}


class TestRepriseEtIdentifiant:
    def _scraper(self, reponses):
        client = MagicMock()
        client.get = AsyncMock(side_effect=reponses)
        s = UnibetLVSScraper(client)
        s._token = "tok"
        return s, client

    @pytest.mark.asyncio
    async def test_liste_refusee_puis_acceptee_a_la_reprise(self):
        s, client = self._scraper([_reponse(403), _reponse(200, _LISTE)])
        events = await s._fetch_event_list("ligue_1")
        assert [e[0] for e in events] == [1, 2, 3]
        assert client.get.await_count == 2

    @pytest.mark.asyncio
    async def test_liste_refusee_trois_fois_signalee_pas_prise_pour_aucun_match(self):
        from app.ingestion.unibet_lvs_scraper import UnibetReport

        s, client = self._scraper([_reponse(403), _reponse(403), _reponse(403)])
        report = UnibetReport()
        assert await s.scrape_league("ligue_1", None, report) == []
        assert report.failed_leagues == {"ligue_1"}
        assert client.get.await_count == 3

    @pytest.mark.asyncio
    async def test_seuls_les_matchs_attendus_sont_lus(self):
        """Un match à rafraîchir : une lecture, pas tout le championnat."""
        s, client = self._scraper([_reponse(200, _LISTE), _reponse(200, _MATCH)])
        ko = datetime(2030, 11, 30, 19, 45, tzinfo=timezone.utc)
        out = await s.scrape_league("ligue_1", [ko], None)
        assert client.get.await_count == 2  # la liste + PSG-Marseille ; Lyon (15 h) et Lille (autre jour) ne sont pas lus
        assert [(r.home_team, r.book_event_id) for r in out] == [("PSG", 1)]

    @pytest.mark.asyncio
    async def test_match_accroche_relu_sans_liste_avec_son_fixture(self):
        from app.ingestion.unibet_lvs_scraper import UnibetReport

        s, client = self._scraper([_reponse(200, _MATCH)])
        report = UnibetReport()
        out = await s.scrape_known_events({1: (42, "ligue_1")}, report)
        assert client.get.await_count == 1
        assert "/ff/e1?" in client.get.await_args.args[0]
        assert [(r.fixture_id, r.book_event_id, r.goalscorer[0].player_name) for r in out] == [(42, 1, "Mbappé")]
        assert not report.failed_events and not report.gone_events

    @pytest.mark.asyncio
    async def test_match_disparu_panne_et_marches_fermes_distingues(self):
        from app.ingestion.unibet_lvs_scraper import UnibetReport

        autre_match = {"e99": {"a": "X", "b": "Y", "start": "3011301945"}}
        sans_marche = {"e5": {"a": "PSG", "b": "Marseille", "start": "3011301945"}}
        s, _ = self._scraper([
            _reponse(404), _reponse(403), _reponse(200, {}),
            _reponse(200, autre_match), _reponse(200, sans_marche),
        ])
        report = UnibetReport()
        out = await s.scrape_known_events(
            {n: (40 + n, "ligue_1") for n in (1, 2, 3, 4, 5)}, report,
        )
        assert out == []
        assert report.gone_events == {1, 4}     # introuvable / réponse sans ce match
        assert report.failed_events == {2, 3}   # refus ou réponse vide : à réessayer
        # e5 : le match est là, ses marchés pas encore — on garde l'accrochage.

    @pytest.mark.asyncio
    async def test_match_deja_accroche_pas_relu_par_la_liste(self):
        s, client = self._scraper([_reponse(200, _LISTE), _reponse(200, _MATCH)])
        ko = datetime(2030, 11, 30, 19, 45, tzinfo=timezone.utc)
        out = await s.scrape_league("ligue_1", [ko], None, {1})
        assert out == [] and client.get.await_count == 1   # la liste seule


@pytest.mark.asyncio
async def test_coupe_circuit_une_liste_refusee_arrete_le_passage():
    """Unibet bloque le serveur : on ne redemande pas les 40 autres listes."""
    from app.ingestion.unibet_lvs_scraper import UnibetReport

    demandes: list[str] = []

    async def fake_list(self, league):
        demandes.append(league)
        return None if league == "premier_league" else []

    report = UnibetReport()
    with patch.object(UnibetLVSScraper, "_get_token", new=AsyncMock(return_value="tok")), \
            patch.object(UnibetLVSScraper, "_fetch_event_list", new=fake_list):
        await scrape_all_unibet(
            ["ligue_1", "premier_league", "comp_18", "comp_15"], report=report,
        )
    assert demandes == ["ligue_1", "premier_league"]
    assert report.failed_leagues == {"premier_league", "comp_18", "comp_15"}   # tous repris plus tard
