"""Smoke tests for web routes — verify all GET endpoints return HTTP 200.

Regression test for Starlette 0.36+ API change: TemplateResponse signature
changed from (name, context) to (request, name, context). A wrong call order
causes either:
  - HTTP 500 "unhashable type: 'dict'" (strict Starlette versions, e.g. in Docker)
  - DeprecationWarning + silent wrong behavior (backwards-compat Starlette versions)

Both cases are caught here: filterwarnings turns Starlette DeprecationWarnings
into errors so the test fails even when the local Starlette is still lenient.
"""

import html
import re
import warnings
from contextlib import contextmanager
from pathlib import Path
from typing import Generator
from urllib.parse import parse_qs

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from app.db import database as db_module
from app.db.database import init_db
from app.web.routes import admin, articles, books, places, recipes, review, search


@pytest.fixture
def test_db(tmp_path: Path) -> Path:
    """Minimal SQLite DB with schema applied."""
    db = tmp_path / "test.db"
    init_db(db)
    return db


@pytest.fixture
def client(test_db: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    """TestClient with all route _DB vars pointing to the test DB.

    Uses a fresh FastAPI app without StaticFiles mounts so no archive/static
    directories need to exist on disk.
    """
    for mod in (search, articles, places, books, recipes, review, admin):
        monkeypatch.setattr(mod, "_DB", test_db)

    test_app = FastAPI()
    test_app.include_router(search.router)
    test_app.include_router(articles.router)
    test_app.include_router(places.router)
    test_app.include_router(books.router)
    test_app.include_router(recipes.router)
    test_app.include_router(review.router)
    test_app.include_router(admin.router)

    return TestClient(test_app, raise_server_exceptions=True)


@contextmanager
def strict_template_response() -> Generator[None, None, None]:
    """Treat Starlette TemplateResponse deprecation warnings as errors.

    Starlette 0.36+ deprecated the old (name, context) signature in favour of
    (request, name, context).  Some Starlette versions only warn; others raise
    a TypeError. This context manager makes both cases fail the test.
    """
    with warnings.catch_warnings():
        warnings.filterwarnings("error", category=DeprecationWarning, module="starlette")
        yield


class TestRoutesSmokeTest:
    """Every GET route that renders a template must return HTTP 200.

    All requests are wrapped in strict_template_response() so that any
    TemplateResponse call with the old (name, context) signature fails the test,
    regardless of whether the current Starlette version raises or only warns.
    """

    def test_index(self, client: TestClient) -> None:
        with strict_template_response():
            assert client.get("/").status_code == 200

    def test_search_empty(self, client: TestClient) -> None:
        with strict_template_response():
            assert client.get("/search").status_code == 200

    def test_search_with_query(self, client: TestClient) -> None:
        with strict_template_response():
            assert client.get("/search?q=test").status_code == 200

    def test_search_htmx_returns_partial(self, client: TestClient) -> None:
        with strict_template_response():
            response = client.get("/search", headers={"hx-request": "true"})
        assert response.status_code == 200

    def test_places(self, client: TestClient) -> None:
        with strict_template_response():
            assert client.get("/places").status_code == 200

    def test_places_htmx_returns_partial(self, client: TestClient) -> None:
        with strict_template_response():
            response = client.get("/places", headers={"hx-request": "true"})
        assert response.status_code == 200

    def test_books(self, client: TestClient) -> None:
        with strict_template_response():
            assert client.get("/books").status_code == 200

    def test_books_htmx_returns_partial(self, client: TestClient) -> None:
        with strict_template_response():
            response = client.get("/books", headers={"hx-request": "true"})
        assert response.status_code == 200

    def test_recipes(self, client: TestClient) -> None:
        with strict_template_response():
            assert client.get("/recipes").status_code == 200

    def test_recipes_htmx_returns_partial(self, client: TestClient) -> None:
        with strict_template_response():
            response = client.get("/recipes", headers={"hx-request": "true"})
        assert response.status_code == 200

    def test_review_queue(self, client: TestClient) -> None:
        with strict_template_response():
            assert client.get("/review").status_code == 200

    def test_stats(self, client: TestClient) -> None:
        with strict_template_response():
            assert client.get("/stats").status_code == 200

    def test_article_detail_not_found(self, client: TestClient) -> None:
        """Non-existent article returns 404, not 500."""
        assert client.get("/articles/999").status_code == 404

    def test_article_edit_not_found(self, client: TestClient) -> None:
        """Non-existent article edit returns 404, not 500."""
        assert client.get("/articles/999/edit").status_code == 404


class TestPlacesFilterState:
    """The filters live in the URL so that a reload after saving keeps them."""

    def test_fragment_and_page_are_cached_separately(self, client: TestClient) -> None:
        """Both share one URL; without Vary, 'back' could show the bare fragment."""
        assert client.get("/places").headers["vary"] == "HX-Request"
        fragment = client.get("/places", headers={"hx-request": "true"})
        assert fragment.headers["vary"] == "HX-Request"

    def test_sort_links_keep_all_filters(self, client: TestClient, test_db: Path) -> None:
        db_module.insert_manual_place({"name": "Müller & Sohn", "city": "Wien"}, test_db)

        response = client.get(
            "/places", params={"q": "Müller & Sohn", "geocoded": "not_geocoded"}
        )

        link = re.search(r'href="/places\?([^"]*sort=name_asc)"', response.text)
        query = parse_qs(html.unescape(link.group(1)))
        assert query["q"] == ["Müller & Sohn"]
        assert query["geocoded"] == ["not_geocoded"]

    def test_delete_refreshes_the_page(self, client: TestClient, test_db: Path) -> None:
        place_id = db_module.insert_manual_place({"name": "Alt", "city": "Wien"}, test_db)

        response = client.post(f"/places/manual/{place_id}/delete", follow_redirects=False)

        assert response.headers.get("hx-refresh") == "true"
        assert db_module.get_canonical_place(place_id, test_db) is None


class TestPlaceEditing:
    """Both manual and article-sourced places must be editable from the places list.

    Before this, manual places had no edit form at all: once created via
    "+ Ort hinzufügen" they could only be deleted and re-entered.
    """

    def _manual_place(self, test_db: Path, name: str = "Café Prückel",
                      city: str = "Wien") -> int:
        return db_module.insert_manual_place({"name": name, "city": city}, test_db)

    def _article_place(self, test_db: Path) -> int:
        article_id = db_module.insert_article(
            {
                "filename": "scan001.tif", "scan_date": "2026-07-05",
                "newspaper": "Kurier", "article_date": "2026-07-01", "page": "3",
                "headline": "Ein Heuriger", "summary": "Test", "category": "Lokales",
                "tags": [], "full_text": "Text", "image_path": "s/i.webp",
                "thumb_path": "s/t.jpg", "ocr_confidence": 90.0, "needs_review": 0,
                "meta_source": "auto",
            },
            test_db,
        )
        db_module.insert_places(article_id, [{"name": "Gasthaus Test", "city": "Graz"}], test_db)
        return db_module.get_places(article_id, test_db)[0]["place_id"]

    def test_edit_form_is_prefilled_for_manual_place(
        self, client: TestClient, test_db: Path
    ) -> None:
        place_id = self._manual_place(test_db)

        with strict_template_response():
            response = client.get(f"/places/canonical/{place_id}/edit-form")

        assert response.status_code == 200
        assert 'value="Café Prückel"' in response.text

    def test_edit_form_for_article_place_points_to_the_article(
        self, client: TestClient, test_db: Path
    ) -> None:
        """Description and rating are per-article — the form must say so, not offer them."""
        place_id = self._article_place(test_db)

        with strict_template_response():
            response = client.get(f"/places/canonical/{place_id}/edit-form")

        assert response.status_code == 200
        assert "im jeweiligen Artikel" in response.text

    def test_edit_form_unknown_place_returns_404(self, client: TestClient) -> None:
        assert client.get("/places/canonical/999999/edit-form").status_code == 404

    def test_update_manual_place_persists_and_refreshes(
        self, client: TestClient, test_db: Path
    ) -> None:
        place_id = self._manual_place(test_db)

        response = client.post(
            f"/places/canonical/{place_id}/update",
            data={"name": "Café Central", "city": "Wien"},
        )

        assert response.headers.get("hx-refresh") == "true"
        assert db_module.get_canonical_place(place_id, test_db)["name"] == "Café Central"

    def test_update_article_place_persists(self, client: TestClient, test_db: Path) -> None:
        """Article-sourced places were previously blocked by a source='manual' filter."""
        place_id = self._article_place(test_db)

        client.post(
            f"/places/canonical/{place_id}/update",
            data={"name": "Gasthaus Test", "city": "Graz", "phone": "0316 123"},
        )

        assert db_module.get_canonical_place(place_id, test_db)["phone"] == "0316 123"

    def test_update_persists_state_and_coordinates(
        self, client: TestClient, test_db: Path
    ) -> None:
        place_id = self._manual_place(test_db)

        client.post(
            f"/places/canonical/{place_id}/update",
            data={"name": "Café Prückel", "city": "Wien", "state": "Wien",
                  "lat": "48.2", "lng": "16.38"},
        )

        place = db_module.get_canonical_place(place_id, test_db)
        assert place["state"] == "Wien"
        assert place["lat"] == 48.2
        assert place["geocode_source"] == "manual"

    def test_duplicate_rename_shows_error_instead_of_500(
        self, client: TestClient, test_db: Path
    ) -> None:
        """places_dedup is UNIQUE(name_key, city_key) — a clash must not blow up."""
        self._manual_place(test_db, name="Café Central", city="Wien")
        place_id = self._manual_place(test_db, name="Café Prückel", city="Wien")

        with strict_template_response():
            response = client.post(
                f"/places/canonical/{place_id}/update",
                data={"name": "Café Central", "city": "Wien"},
            )

        assert response.status_code == 200
        assert "existiert bereits" in response.text
        assert db_module.get_canonical_place(place_id, test_db)["name"] == "Café Prückel"

    def test_empty_name_shows_error(self, client: TestClient, test_db: Path) -> None:
        place_id = self._manual_place(test_db)

        response = client.post(
            f"/places/canonical/{place_id}/update", data={"name": "  ", "city": "Wien"}
        )

        assert response.status_code == 200
        assert "Pflichtfeld" in response.text
        assert db_module.get_canonical_place(place_id, test_db)["name"] == "Café Prückel"

    def test_create_duplicate_shows_error_in_form(
        self, client: TestClient, test_db: Path
    ) -> None:
        """The create path shares the form, so its errors must be swappable HTML too."""
        self._manual_place(test_db, name="Café Central", city="Wien")

        with strict_template_response():
            response = client.post(
                "/places/create", data={"name": "Café Central", "city": "Wien"}
            )

        assert response.status_code == 200
        assert "existiert bereits" in response.text

    def test_create_succeeds_and_refreshes(self, client: TestClient, test_db: Path) -> None:
        response = client.post("/places/create", data={"name": "Neu", "city": "Linz"})

        assert response.headers.get("hx-refresh") == "true"
        assert [p["name"] for p in db_module.get_all_places(db_path=test_db)] == ["Neu"]

    def _place_with_coords(self, test_db: Path, source: str | None) -> int:
        place_id = self._manual_place(test_db)
        db_module.update_canonical_place(
            place_id, {"lat": 48.2, "lng": 16.38, "geocode_source": source}, test_db
        )
        return place_id

    @pytest.mark.parametrize("source", [None, "nominatim"])
    def test_unchanged_coordinates_keep_geocode_source(
        self, client: TestClient, test_db: Path, source: str | None
    ) -> None:
        """The form always submits lat/lng; saving a phone number confirms no location."""
        place_id = self._place_with_coords(test_db, source)

        client.post(
            f"/places/canonical/{place_id}/update",
            data={"name": "Café Prückel", "phone": "01 1", "lat": "48.2", "lng": "16.38"},
        )

        place = db_module.get_canonical_place(place_id, test_db)
        assert place["phone"] == "01 1"
        assert place["geocode_source"] == source

    def test_changed_coordinates_count_as_manual(
        self, client: TestClient, test_db: Path
    ) -> None:
        place_id = self._place_with_coords(test_db, "nominatim")

        client.post(
            f"/places/canonical/{place_id}/update",
            data={"name": "Café Prückel", "lat": "48.3", "lng": "16.38"},
        )

        place = db_module.get_canonical_place(place_id, test_db)
        assert (place["lat"], place["geocode_source"]) == (48.3, "manual")

    def test_cleared_coordinates_are_removed(self, client: TestClient, test_db: Path) -> None:
        place_id = self._place_with_coords(test_db, "manual")

        client.post(
            f"/places/canonical/{place_id}/update",
            data={"name": "Café Prückel", "lat": "", "lng": ""},
        )

        place = db_module.get_canonical_place(place_id, test_db)
        assert (place["lat"], place["lng"], place["geocode_source"]) == (None, None, None)

    def test_empty_coordinates_keep_failed_marker(
        self, client: TestClient, test_db: Path
    ) -> None:
        """'failed' stops automatic geocoding retries; an unrelated edit must not reset it."""
        place_id = self._manual_place(test_db)
        db_module.mark_geocode_failed(place_id, test_db)

        client.post(
            f"/places/canonical/{place_id}/update",
            data={"name": "Café Prückel", "phone": "01 1", "lat": "", "lng": ""},
        )

        assert db_module.get_canonical_place(place_id, test_db)["geocode_source"] == "failed"

    @pytest.mark.parametrize(
        ("lat", "lng"), [("48.3", ""), ("48,3", "16.38"), ("91", "16.38"), ("nan", "16.38")]
    )
    def test_invalid_coordinates_show_error_and_save_nothing(
        self, client: TestClient, test_db: Path, lat: str, lng: str
    ) -> None:
        place_id = self._place_with_coords(test_db, "nominatim")

        with strict_template_response():
            response = client.post(
                f"/places/canonical/{place_id}/update",
                data={"name": "Neu", "lat": lat, "lng": lng},
            )

        assert "Koordinaten" in response.text
        assert f'value="{lat}"' in response.text
        place = db_module.get_canonical_place(place_id, test_db)
        assert (place["name"], place["lat"]) == ("Café Prückel", 48.2)

    def test_article_form_keeps_geocode_source(
        self, client: TestClient, test_db: Path
    ) -> None:
        place_id = self._article_place(test_db)
        db_module.update_place_coords(place_id, 47.07, 15.44, db_path=test_db)
        link = db_module.get_places(1, test_db)[0]

        response = client.post(
            f"/places/{link['id']}",
            data={"article_id": 1, "name": "Gasthaus Test", "city": "Graz",
                  "phone": "0316 1", "lat": "47.07", "lng": "15.44"},
            follow_redirects=False,
        )

        assert response.status_code == 303
        place = db_module.get_canonical_place(place_id, test_db)
        assert (place["phone"], place["geocode_source"]) == ("0316 1", "nominatim")

    def test_article_form_empty_name_is_not_reported_as_duplicate(
        self, client: TestClient, test_db: Path
    ) -> None:
        self._article_place(test_db)
        link = db_module.get_places(1, test_db)[0]

        response = client.post(
            f"/places/{link['id']}",
            data={"article_id": 1, "name": " ", "city": "Graz"},
            follow_redirects=False,
        )

        assert response.status_code == 400
        assert "Pflichtfeld" in response.text

    def test_article_form_rejects_invalid_coordinates(
        self, client: TestClient, test_db: Path
    ) -> None:
        self._article_place(test_db)
        link = db_module.get_places(1, test_db)[0]

        response = client.post(
            f"/places/{link['id']}",
            data={"article_id": 1, "name": "Gasthaus Test", "lat": "91", "lng": "15"},
            follow_redirects=False,
        )

        assert response.status_code == 400
