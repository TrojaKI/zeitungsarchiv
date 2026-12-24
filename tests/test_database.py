"""Tests for the database layer: FTS sanitizing, place updates, geocode markers."""

from pathlib import Path

import pytest

from app.db import database as db


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "test.db"
    db.init_db(path)
    return path


def _article(**overrides) -> dict:
    article = {
        "filename": "scan001.tif",
        "scan_date": "2026-07-05",
        "newspaper": "Kurier",
        "article_date": "2026-07-01",
        "page": "3",
        "headline": "Ein Heuriger in Wien",
        "summary": "Test",
        "category": "Lokales",
        "tags": ["wien"],
        "full_text": "Ein Heuriger in Wien mit Blick auf die Wachau.",
        "image_path": "scan001/image.webp",
        "thumb_path": "scan001/thumb.jpg",
        "ocr_confidence": 90.0,
        "needs_review": 0,
        "meta_source": "auto",
    }
    article.update(overrides)
    return article


class TestCountSearchResults:
    """count_search_results must match search_full's filtering exactly."""

    def _seed(self, db_path: Path, n: int = 25) -> None:
        for i in range(n):
            db.insert_article(_article(
                filename=f"s{i}.tif", headline=f"Artikel {i}",
                newspaper="Kurier" if i % 2 == 0 else "Presse",
                full_text=f"Meldung nummer {i} aus Wien",
                image_path=f"s{i}/i.webp", thumb_path=f"s{i}/t.jpg",
            ), db_path)

    def test_count_matches_unlimited_search(self, db_path: Path):
        self._seed(db_path, 25)
        # search_full is capped at 20 by default; count must see all 25
        assert db.count_search_results(db_path=db_path) == 25
        assert len(db.search_full(limit=1000, db_path=db_path)) == 25

    def test_count_respects_fts_query(self, db_path: Path):
        self._seed(db_path, 25)
        assert db.count_search_results(query="Wien", db_path=db_path) == 25
        assert db.count_search_results(query="nummer 7", db_path=db_path) == 1

    def test_count_respects_filters(self, db_path: Path):
        self._seed(db_path, 10)
        assert db.count_search_results(newspaper="Kurier", db_path=db_path) == 5
        assert db.count_search_results(newspaper="Nixzeitung", db_path=db_path) == 0

    def test_count_survives_fts_special_chars(self, db_path: Path):
        self._seed(db_path, 3)
        # must not raise, and must agree with the unlimited search result count
        count = db.count_search_results(query="(wien", db_path=db_path)
        assert count == len(db.search_full(query="(wien", limit=1000, db_path=db_path))


class TestUpdateArticleFtsSync:
    """Regression: updating FTS-indexed columns must not corrupt the FTS index.

    The articles_updated_at trigger issues a nested UPDATE; without the WHEN
    guard on articles_au this re-entered the FTS trigger and raised
    'database disk image is malformed'.
    """

    def test_update_full_text_reindexes_without_corruption(self, db_path: Path):
        aid = db.insert_article(_article(full_text="alter text ohne stichwort"), db_path)

        db.update_article(aid, {"full_text": "neuer text mit zwetschkenroester"}, db_path)

        assert db.count_search_results(query="zwetschkenroester", db_path=db_path) == 1
        assert db.count_search_results(query="stichwort", db_path=db_path) == 0

    def test_non_indexed_update_leaves_fts_intact(self, db_path: Path):
        aid = db.insert_article(_article(full_text="findbar kennwort", page="3"), db_path)

        # updating a non-FTS column must neither crash nor drop the article
        db.update_article(aid, {"page": "7"}, db_path)

        assert db.count_search_results(query="kennwort", db_path=db_path) == 1


class TestGetRelatedArticles:
    """Related = shared tags/locations, excluding the same multi-page group."""

    def test_shared_tag_is_related(self, db_path: Path):
        a1 = db.insert_article(_article(filename="a.tif", tags=["wein"], locations=[]), db_path)
        a2 = db.insert_article(_article(filename="b.tif", tags=["wein"], locations=[]), db_path)
        related_ids = [r["id"] for r in db.get_related_articles(a1, db_path=db_path)]
        assert a2 in related_ids

    def test_no_overlap_is_not_related(self, db_path: Path):
        a1 = db.insert_article(_article(filename="a.tif", tags=["wein"], locations=["Wien"]), db_path)
        db.insert_article(_article(filename="b.tif", tags=["sport"], locations=["Linz"]), db_path)
        assert db.get_related_articles(a1, db_path=db_path) == []

    def test_same_group_excluded(self, db_path: Path):
        a1 = db.insert_article(_article(
            filename="a.tif", tags=["wein"], locations=[],
            article_group="grp", page_number=1), db_path)
        db.insert_article(_article(
            filename="b.tif", tags=["wein"], locations=[],
            article_group="grp", page_number=2), db_path)
        assert db.get_related_articles(a1, db_path=db_path) == []

    def test_ordered_by_score(self, db_path: Path):
        a1 = db.insert_article(_article(filename="a.tif", tags=["wein"], locations=["Wien"]), db_path)
        weak = db.insert_article(_article(filename="w.tif", tags=["wein"], locations=[]), db_path)
        strong = db.insert_article(_article(filename="s.tif", tags=["wein"], locations=["Wien"]), db_path)
        ordered = [r["id"] for r in db.get_related_articles(a1, db_path=db_path)]
        assert ordered.index(strong) < ordered.index(weak)


class TestGetAdjacentArticles:
    """Chronological neighbours by (article_date, id)."""

    def test_prev_and_next(self, db_path: Path):
        a1 = db.insert_article(_article(filename="a.tif", article_date="2026-01-01"), db_path)
        a2 = db.insert_article(_article(filename="b.tif", article_date="2026-02-01"), db_path)
        a3 = db.insert_article(_article(filename="c.tif", article_date="2026-03-01"), db_path)
        adj = db.get_adjacent_articles(a2, db_path)
        assert adj["prev"]["id"] == a1
        assert adj["next"]["id"] == a3

    def test_edges_have_none(self, db_path: Path):
        a1 = db.insert_article(_article(filename="a.tif", article_date="2026-01-01"), db_path)
        a2 = db.insert_article(_article(filename="b.tif", article_date="2026-02-01"), db_path)
        assert db.get_adjacent_articles(a1, db_path)["prev"] is None
        assert db.get_adjacent_articles(a2, db_path)["next"] is None

    def test_missing_article_returns_empty(self, db_path: Path):
        assert db.get_adjacent_articles(999, db_path) == {"prev": None, "next": None}


class TestGetStatsByYear:
    """The stats dashboard groups articles by publication year."""

    def test_groups_and_orders_by_year(self, db_path: Path):
        for date in ("2024-05-01", "2024-11-02", "2026-01-03", "2025-06-04"):
            db.insert_article(_article(filename=f"{date}.tif", article_date=date), db_path)
        by_year = db.get_stats(db_path)["by_year"]
        assert by_year == [
            {"year": "2024", "cnt": 2},
            {"year": "2025", "cnt": 1},
            {"year": "2026", "cnt": 1},
        ]

    def test_ignores_missing_dates(self, db_path: Path):
        db.insert_article(_article(filename="a.tif", article_date="2026-01-01"), db_path)
        db.insert_article(_article(filename="b.tif", article_date=None), db_path)
        by_year = db.get_stats(db_path)["by_year"]
        assert by_year == [{"year": "2026", "cnt": 1}]


class TestGetNextReviewArticle:
    """The save-and-next flow needs the next flagged article, skipping the current."""

    def test_returns_other_flagged_article(self, db_path: Path):
        a1 = db.insert_article(_article(filename="a.tif", needs_review=1), db_path)
        a2 = db.insert_article(_article(filename="b.tif", needs_review=1), db_path)
        assert db.get_next_review_article(a1, db_path) == a2

    def test_excludes_current_article(self, db_path: Path):
        a1 = db.insert_article(_article(filename="a.tif", needs_review=1), db_path)
        # a1 is the only flagged article — excluding it leaves nothing
        assert db.get_next_review_article(a1, db_path) is None

    def test_ignores_non_flagged(self, db_path: Path):
        a1 = db.insert_article(_article(filename="a.tif", needs_review=1), db_path)
        db.insert_article(_article(filename="b.tif", needs_review=0), db_path)
        assert db.get_next_review_article(a1, db_path) is None


class TestFtsSanitize:
    """User input with FTS5 operators must never raise OperationalError."""

    @pytest.mark.parametrize("query", [
        "(wien", "wien AND", "haus*land-", '"unbalanced', "***", "NEAR(", "wien OR",
    ])
    def test_search_full_survives_fts_special_chars(self, db_path: Path, query: str):
        db.insert_article(_article(), db_path)
        results = db.search_full(query=query, db_path=db_path)
        assert isinstance(results, list)

    def test_search_full_finds_plain_term(self, db_path: Path):
        db.insert_article(_article(), db_path)
        results = db.search_full(query="Heuriger", db_path=db_path)
        assert len(results) == 1

    def test_search_full_preserves_prefix_operator(self, db_path: Path):
        db.insert_article(_article(), db_path)
        results = db.search_full(query="Heurig*", db_path=db_path)
        assert len(results) == 1


class TestGeocodeSourcePersistence:
    """geocode_source must survive the field whitelists (was silently dropped)."""

    def test_update_place_persists_geocode_source(self, db_path: Path):
        article_id = db.insert_article(_article(), db_path)
        db.insert_places(article_id, [{"name": "Gasthaus Test", "city": "Wien"}], db_path)
        pa_id = db.get_places(article_id, db_path)[0]["id"]

        db.update_place(pa_id, {"lat": 48.2, "lng": 16.3, "geocode_source": "manual"}, db_path)

        place = db.get_place(pa_id, db_path)
        assert place["geocode_source"] == "manual"

    def test_update_canonical_place_persists_geocode_source(self, db_path: Path):
        place_id = db.insert_manual_place({"name": "Café Test", "city": "Wien"}, db_path)

        db.update_canonical_place(
            place_id, {"lat": 48.2, "lng": 16.3, "geocode_source": "manual"}, db_path
        )

        place = db.get_manual_place(place_id, db_path)
        assert place["geocode_source"] == "manual"


class TestUpdateCanonicalPlaceKeys:
    """Partial updates must not wipe dedup keys or the NOT NULL name."""

    def test_city_only_update_keeps_name_key(self, db_path: Path):
        place_id = db.insert_manual_place({"name": "Café Prückel", "city": "Wien"}, db_path)

        db.update_canonical_place(place_id, {"city": "Linz"}, db_path)

        place = db.get_manual_place(place_id, db_path)
        assert place["name_key"] == "café prückel"
        assert place["city_key"] == "linz"

    def test_empty_name_does_not_overwrite_existing(self, db_path: Path):
        place_id = db.insert_manual_place({"name": "Bestand", "city": "Wien"}, db_path)

        db.update_canonical_place(place_id, {"name": None, "city": "Graz"}, db_path)

        place = db.get_manual_place(place_id, db_path)
        assert place["name"] == "Bestand"
        assert place["city"] == "Graz"

    def test_insert_manual_place_normalizes_apostrophes(self, db_path: Path):
        # Curly apostrophe (U+2019) must map to ASCII "'" like article places do
        place_id = db.insert_manual_place({"name": "L’Osteria", "city": "Wien"}, db_path)
        assert db.get_manual_place(place_id, db_path)["name_key"] == "l'osteria"


class TestUpdateCanonicalPlaceCoversArticlePlaces:
    """The places list edits both kinds of place, so the update must not be manual-only."""

    def _article_place_id(self, db_path: Path) -> int:
        article_id = db.insert_article(_article(), db_path)
        db.insert_places(article_id, [{"name": "Gasthaus Test", "city": "Wien"}], db_path)
        return db.get_places(article_id, db_path)[0]["place_id"]

    def test_article_sourced_place_can_be_updated(self, db_path: Path):
        place_id = self._article_place_id(db_path)

        db.update_canonical_place(place_id, {"phone": "01 234567"}, db_path)

        assert db.get_canonical_place(place_id, db_path)["phone"] == "01 234567"

    def test_article_sourced_rename_syncs_dedup_keys(self, db_path: Path):
        place_id = self._article_place_id(db_path)

        db.update_canonical_place(place_id, {"name": "Gasthaus Neu"}, db_path)

        place = db.get_canonical_place(place_id, db_path)
        assert place["name"] == "Gasthaus Neu"
        assert place["name_key"] == "gasthaus neu"

    def test_state_is_persisted(self, db_path: Path):
        # 'state' was missing from the field whitelist and would be dropped silently
        place_id = db.insert_manual_place({"name": "Café Test", "city": "Wien"}, db_path)

        db.update_canonical_place(place_id, {"state": "Wien"}, db_path)

        assert db.get_canonical_place(place_id, db_path)["state"] == "Wien"

    def test_get_canonical_place_returns_none_for_unknown_id(self, db_path: Path):
        assert db.get_canonical_place(999_999, db_path) is None


class TestUpdateArticlePlaceKeys:
    """The article form must keep the dedup keys in sync like the places list does."""

    def test_clearing_city_resets_city_key(self, db_path: Path):
        article_id = db.insert_article(_article(), db_path)
        extracted = {"name": "Gasthaus Test", "city": "Wien"}
        db.insert_places(article_id, [extracted], db_path)
        link = db.get_places(article_id, db_path)[0]

        db.update_place(link["id"], {"name": "Gasthaus Test", "city": None}, db_path)

        assert db.get_canonical_place(link["place_id"], db_path)["city_key"] == ""
        # A later mention without a city must reuse the place, not create a duplicate
        other_id = db.insert_article(_article(), db_path)
        db.insert_places(other_id, [{"name": "Gasthaus Test"}], db_path)
        assert db.get_places(other_id, db_path)[0]["place_id"] == link["place_id"]


class TestMergePlacesKeepsMasterData:
    """The source row is deleted, so its data must survive in the target."""

    def _merge(self, db_path: Path, target_fields: dict) -> dict:
        source_id = db.insert_manual_place({"name": "Café Alt", "city": "Wien"}, db_path)
        target_id = db.insert_manual_place({"name": "Café Neu", "city": "Wien"}, db_path)
        db.update_canonical_place(
            source_id, {"description": "Notiz", "state": "Wien"}, db_path
        )
        db.update_canonical_place(target_id, target_fields, db_path)
        db.merge_places(source_id, target_id, db_path)
        return db.get_canonical_place(target_id, db_path)

    def test_merge_fills_missing_description_and_state(self, db_path: Path):
        place = self._merge(db_path, {})
        assert (place["description"], place["state"]) == ("Notiz", "Wien")

    def test_merge_does_not_overwrite_target_description(self, db_path: Path):
        assert self._merge(db_path, {"description": "Ziel"})["description"] == "Ziel"


class TestMergePlacesCoordinates:
    """lat, lng and geocode_source describe one position and must move together."""

    def _merge(self, db_path: Path, source: dict, target: dict) -> tuple:
        source_id = db.insert_manual_place({"name": "Café Alt", "city": "Wien"}, db_path)
        target_id = db.insert_manual_place({"name": "Café Neu", "city": "Wien"}, db_path)
        db.update_canonical_place(source_id, source, db_path)
        db.update_canonical_place(target_id, target, db_path)
        db.merge_places(source_id, target_id, db_path)
        place = db.get_canonical_place(target_id, db_path)
        return place["lat"], place["lng"], place["geocode_source"]

    @pytest.mark.parametrize("target_source", [None, "failed"])
    def test_filled_coordinates_bring_their_source(
        self, db_path: Path, target_source: str | None
    ):
        source = {"lat": 48.2, "lng": 16.3, "geocode_source": "nominatim"}
        merged = self._merge(db_path, source, {"geocode_source": target_source})
        assert merged == (48.2, 16.3, "nominatim")

    def test_unverified_coordinates_stay_suspect(self, db_path: Path):
        source = {"lat": 48.2, "lng": 16.3, "geocode_source": None}
        merged = self._merge(db_path, source, {"geocode_source": "failed"})
        assert merged == (48.2, 16.3, None)

    def test_target_coordinates_and_source_are_kept(self, db_path: Path):
        source = {"lat": 48.2, "lng": 16.3, "geocode_source": "nominatim"}
        target = {"lat": 47.0, "lng": 15.4, "geocode_source": "manual"}
        assert self._merge(db_path, source, target) == (47.0, 15.4, "manual")

    def test_failed_marker_survives_without_any_coordinates(self, db_path: Path):
        assert self._merge(db_path, {}, {"geocode_source": "failed"}) == (None, None, "failed")


class TestGeocodedPlacesForMap:
    """The map can only pin places that have coordinates, whatever the filter says."""

    @pytest.mark.parametrize(
        ("geocoded", "expected"),
        [("", ["Mit"]), ("geocoded", ["Mit"]), ("not_geocoded", [])],
    )
    def test_never_returns_places_without_coordinates(
        self, db_path: Path, geocoded: str, expected: list[str]
    ):
        place_id = db.insert_manual_place({"name": "Mit", "city": "Wien"}, db_path)
        db.update_place_coords(place_id, 48.2, 16.3, db_path=db_path)
        db.insert_manual_place({"name": "Ohne", "city": "Wien"}, db_path)

        places = db.get_geocoded_places(geocoded=geocoded, db_path=db_path)

        assert [place["name"] for place in places] == expected


class TestGeocodeFailedMarker:
    """Places marked 'failed' are excluded from automatic retries only."""

    def _place_without_coords(self, db_path: Path) -> int:
        article_id = db.insert_article(_article(), db_path)
        db.insert_places(article_id, [{"name": "Unbekanntes Wirtshaus"}], db_path)
        return db.get_places(article_id, db_path)[0]["place_id"]

    def test_failed_place_excluded_from_auto_retry(self, db_path: Path):
        place_id = self._place_without_coords(db_path)

        db.mark_geocode_failed(place_id, db_path)

        assert db.get_places_without_coords(db_path, include_failed=False) == []

    def test_failed_place_still_listed_for_manual_retry(self, db_path: Path):
        place_id = self._place_without_coords(db_path)

        db.mark_geocode_failed(place_id, db_path)

        pending = db.get_places_without_coords(db_path, include_failed=True)
        assert [p["id"] for p in pending] == [place_id]

    def test_successful_geocode_clears_failed_marker(self, db_path: Path):
        place_id = self._place_without_coords(db_path)
        db.mark_geocode_failed(place_id, db_path)

        db.update_place_coords(place_id, 48.2, 16.3, source="nominatim", db_path=db_path)

        assert db.get_places_without_coords(db_path, include_failed=False) == []
        pending = db.get_places_without_coords(db_path, include_failed=True)
        assert pending == []
