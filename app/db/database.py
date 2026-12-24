"""Database access layer for Zeitungsarchiv (SQLite + FTS5)."""

import sqlite3
import json
from pathlib import Path
from typing import Optional

# Countries and large regions used to split the locations dropdown.
# Values from articles.locations matching this set appear in the "Land/Region"
# filter; everything else appears in the "Ort" filter.
_GEO_REGIONS: frozenset[str] = frozenset({
    # Sovereign states
    "Österreich", "Deutschland", "Schweiz", "Frankreich", "Italien", "Spanien",
    "Portugal", "Niederlande", "Belgien", "Luxemburg", "Polen", "Tschechien",
    "Slowakei", "Ungarn", "Slowenien", "Kroatien", "Rumänien", "Bulgarien",
    "Griechenland", "Türkei", "Russland", "Ukraine", "Serbien", "Dänemark",
    "Schweden", "Norwegen", "Finnland", "Irland", "Großbritannien", "England",
    "USA", "Kanada", "Australien", "Japan", "China", "Indien", "Brasilien",
    "Chile", "Argentinien", "Mexiko", "Israel", "Iran", "Irak",
    # Large regions / federal states
    "Bayern", "Flandern", "Südtirol", "Europa",
    "Niederösterreich", "Oberösterreich", "Steiermark", "Tirol", "Salzburg",
    "Kärnten", "Burgenland", "Vorarlberg",
    # Common Austrian sub-regions
    "Innviertel", "Mühlviertel", "Waldviertel", "Weinviertel",
    "Hausruckviertel", "Traunviertel", "Sauwald", "Salzkammergut",
    "Wachau", "Kamptal", "Kremstal", "Eisacktal",
})

# Resolve schema and DB paths relative to this file
_SCHEMA_PATH = Path(__file__).parent / "schema.sql"
_DEFAULT_DB_PATH = Path(__file__).parent.parent.parent / "db" / "archive.db"


def get_connection(db_path: Path = _DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection with row_factory and WAL mode enabled."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    # Unicode-aware LOWER for German umlauts (SQLite built-in only handles ASCII)
    conn.create_function("unicode_lower", 1, lambda x: x.lower() if x else x)
    # WAL mode allows concurrent reads while writing
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _migrate_places_normalize(conn: sqlite3.Connection) -> None:
    """One-time migration: split old places table into places + place_articles.

    Called by init_db() when place_articles table does not yet exist.
    Deduplicates by (LOWER(TRIM(name)), LOWER(TRIM(city))) and picks the
    first non-NULL value for each place-level field across duplicate rows.
    """
    import logging
    log = logging.getLogger(__name__)

    existing_cols = {row[1] for row in conn.execute("PRAGMA table_info(places)")}
    if "article_id" not in existing_cols:
        # Already migrated or empty DB with new schema, nothing to do
        log.info("places migration: no old schema found, skipping")
        return

    log.info("Migrating places table to normalized schema...")
    conn.execute("ALTER TABLE places RENAME TO _places_old")

    # Create new normalized tables (executescript is not used here because it
    # commits any open transaction; use execute() to stay in the same transaction)
    conn.execute("""
        CREATE TABLE places (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL,
            address     TEXT,
            postal_code TEXT,
            city        TEXT,
            country     TEXT,
            phone       TEXT,
            hours       TEXT,
            url         TEXT,
            lat         REAL,
            lng         REAL,
            name_key    TEXT NOT NULL,
            city_key    TEXT NOT NULL
        )
    """)
    conn.execute(
        "CREATE UNIQUE INDEX places_dedup ON places (name_key, city_key)"
    )
    conn.execute("""
        CREATE TABLE place_articles (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            place_id    INTEGER NOT NULL REFERENCES places(id) ON DELETE CASCADE,
            article_id  INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
            description TEXT,
            rating      TEXT,
            UNIQUE (place_id, article_id)
        )
    """)
    conn.execute("CREATE INDEX place_articles_article ON place_articles (article_id)")
    conn.execute("CREATE INDEX place_articles_place   ON place_articles (place_id)")
    conn.execute("""
        CREATE TRIGGER place_articles_cleanup
        AFTER DELETE ON place_articles
        BEGIN
            DELETE FROM places WHERE id = OLD.place_id
              AND NOT EXISTS (SELECT 1 FROM place_articles WHERE place_id = OLD.place_id);
        END
    """)

    # Build canonical places (one per name+city combination, best non-NULL fields)
    conn.execute("""
        INSERT OR IGNORE INTO places
            (name, address, postal_code, city, country, phone, hours, url,
             lat, lng, name_key, city_key)
        SELECT
            name,
            (SELECT address     FROM _places_old o2
             WHERE LOWER(TRIM(o2.name)) = nk
               AND LOWER(TRIM(COALESCE(o2.city, ''))) = ck
               AND o2.address IS NOT NULL LIMIT 1),
            (SELECT postal_code FROM _places_old o2
             WHERE LOWER(TRIM(o2.name)) = nk
               AND LOWER(TRIM(COALESCE(o2.city, ''))) = ck
               AND o2.postal_code IS NOT NULL LIMIT 1),
            (SELECT city        FROM _places_old o2
             WHERE LOWER(TRIM(o2.name)) = nk
               AND LOWER(TRIM(COALESCE(o2.city, ''))) = ck
               AND o2.city IS NOT NULL LIMIT 1),
            (SELECT country     FROM _places_old o2
             WHERE LOWER(TRIM(o2.name)) = nk
               AND LOWER(TRIM(COALESCE(o2.city, ''))) = ck
               AND o2.country IS NOT NULL LIMIT 1),
            (SELECT phone       FROM _places_old o2
             WHERE LOWER(TRIM(o2.name)) = nk
               AND LOWER(TRIM(COALESCE(o2.city, ''))) = ck
               AND o2.phone IS NOT NULL LIMIT 1),
            (SELECT hours       FROM _places_old o2
             WHERE LOWER(TRIM(o2.name)) = nk
               AND LOWER(TRIM(COALESCE(o2.city, ''))) = ck
               AND o2.hours IS NOT NULL LIMIT 1),
            (SELECT url         FROM _places_old o2
             WHERE LOWER(TRIM(o2.name)) = nk
               AND LOWER(TRIM(COALESCE(o2.city, ''))) = ck
               AND o2.url IS NOT NULL LIMIT 1),
            (SELECT lat FROM _places_old o2
             WHERE LOWER(TRIM(o2.name)) = nk
               AND LOWER(TRIM(COALESCE(o2.city, ''))) = ck
               AND o2.lat IS NOT NULL LIMIT 1),
            (SELECT lng FROM _places_old o2
             WHERE LOWER(TRIM(o2.name)) = nk
               AND LOWER(TRIM(COALESCE(o2.city, ''))) = ck
               AND o2.lng IS NOT NULL LIMIT 1),
            nk, ck
        FROM (
            SELECT name,
                   LOWER(TRIM(name))                   AS nk,
                   LOWER(TRIM(COALESCE(city, '')))      AS ck
            FROM _places_old
            WHERE name IS NOT NULL AND TRIM(name) != ''
            GROUP BY nk, ck
        )
    """)

    # Create join rows (one per original row, preserving description + rating).
    # INSERT OR IGNORE handles the case where the same place appears more than
    # once in the same article (keeps the first occurrence).
    conn.execute("""
        INSERT OR IGNORE INTO place_articles (place_id, article_id, description, rating)
        SELECT p.id, op.article_id, op.description, op.rating
        FROM _places_old op
        JOIN places p
          ON p.name_key = LOWER(TRIM(op.name))
         AND p.city_key = LOWER(TRIM(COALESCE(op.city, '')))
        WHERE op.name IS NOT NULL AND TRIM(op.name) != ''
    """)

    conn.execute("DROP TABLE _places_old")

    place_count = conn.execute("SELECT COUNT(*) FROM places").fetchone()[0]
    pa_count    = conn.execute("SELECT COUNT(*) FROM place_articles").fetchone()[0]
    log.info("Migration done: %d canonical places, %d article links", place_count, pa_count)


def init_db(db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Create tables and FTS index from schema.sql if they do not exist."""
    schema = _SCHEMA_PATH.read_text()
    with get_connection(db_path) as conn:
        # Migrate places to normalized schema BEFORE running executescript so that
        # the rename happens first and the new schema creates fresh tables afterwards.
        db_tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        if "place_articles" not in db_tables:
            _migrate_places_normalize(conn)

        # Drop before executescript so the new schema can recreate it with the source-check
        conn.execute("DROP TRIGGER IF EXISTS place_articles_cleanup")
        # Recreate the FTS update trigger so existing DBs pick up the WHEN guard that
        # prevents FTS index corruption during article edits (see schema.sql).
        conn.execute("DROP TRIGGER IF EXISTS articles_au")
        conn.executescript(schema)
        # Migrate existing DBs: add columns introduced after initial schema
        existing = {row[1] for row in conn.execute("PRAGMA table_info(articles)")}
        migrations = [
            ("locations", "ALTER TABLE articles ADD COLUMN locations TEXT"),
            ("urls", "ALTER TABLE articles ADD COLUMN urls TEXT"),
            ("article_group", "ALTER TABLE articles ADD COLUMN article_group TEXT"),
            ("page_number", "ALTER TABLE articles ADD COLUMN page_number INTEGER"),
            ("section", "ALTER TABLE articles ADD COLUMN section TEXT"),
        ]
        for col, sql in migrations:
            if col not in existing:
                conn.execute(sql)
        # Migrate places table: add columns introduced after initial schema
        places_cols = {row[1] for row in conn.execute("PRAGMA table_info(places)")}
        if "geocode_source" not in places_cols:
            conn.execute("ALTER TABLE places ADD COLUMN geocode_source TEXT")
        if "is_active" not in places_cols:
            conn.execute("ALTER TABLE places ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")
        if "state" not in places_cols:
            conn.execute("ALTER TABLE places ADD COLUMN state TEXT")
        if "source" not in places_cols:
            conn.execute("ALTER TABLE places ADD COLUMN source TEXT NOT NULL DEFAULT 'article'")
        if "description" not in places_cols:
            conn.execute("ALTER TABLE places ADD COLUMN description TEXT")

        # Migrate: create books and recipes tables if not yet present
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS books (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                article_id  INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
                title       TEXT,
                author      TEXT,
                publisher   TEXT,
                year        TEXT,
                pages       TEXT,
                price       TEXT,
                isbn        TEXT,
                description TEXT
            );
            CREATE TABLE IF NOT EXISTS recipes (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                article_id   INTEGER NOT NULL REFERENCES articles(id) ON DELETE CASCADE,
                name         TEXT,
                category     TEXT,
                servings     TEXT,
                prep_time    TEXT,
                ingredients  TEXT,
                instructions TEXT
            );
        """)


def insert_article(article: dict, db_path: Path = _DEFAULT_DB_PATH) -> int:
    """Insert a new article and return its id."""
    sql = """
        INSERT INTO articles (
            filename, scan_date, newspaper, section, article_date, page,
            headline, summary, category, tags,
            full_text, image_path, thumb_path,
            ocr_confidence, needs_review, meta_source,
            locations, urls,
            article_group, page_number
        ) VALUES (
            :filename, :scan_date, :newspaper, :section, :article_date, :page,
            :headline, :summary, :category, :tags,
            :full_text, :image_path, :thumb_path,
            :ocr_confidence, :needs_review, :meta_source,
            :locations, :urls,
            :article_group, :page_number
        )
    """
    # Serialize tags list to JSON string if necessary
    data = dict(article)
    for field in ("tags", "locations", "urls"):
        if isinstance(data.get(field), list):
            data[field] = json.dumps(data[field], ensure_ascii=False)
    data.setdefault("section", None)
    data.setdefault("locations", None)
    data.setdefault("urls", None)
    data.setdefault("article_group", None)
    data.setdefault("page_number", None)

    with get_connection(db_path) as conn:
        cursor = conn.execute(sql, data)
        return cursor.lastrowid


def get_group_articles(group: str, db_path: Path = _DEFAULT_DB_PATH) -> list[dict]:
    """Return all articles belonging to the same article_group, ordered by page_number."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM articles WHERE article_group = ? ORDER BY page_number",
            (group,),
        ).fetchall()
    return [dict(r) for r in rows]


def update_article(article_id: int, fields: dict, db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Update specific fields of an existing article."""
    if not fields:
        return
    for field in ("tags", "locations", "urls"):
        if isinstance(fields.get(field), list):
            fields[field] = json.dumps(fields[field], ensure_ascii=False)

    set_clause = ", ".join(f"{k} = :{k}" for k in fields)
    fields["_id"] = article_id
    with get_connection(db_path) as conn:
        conn.execute(f"UPDATE articles SET {set_clause} WHERE id = :_id", fields)


def get_article(article_id: int, db_path: Path = _DEFAULT_DB_PATH) -> Optional[dict]:
    """Fetch a single article by id, or None if not found."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,)).fetchone()
    return dict(row) if row else None


def delete_article(article_id: int, db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Delete an article; related books/recipes/places cascade via FK."""
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM articles WHERE id = ?", (article_id,))


def get_related_articles(
    article_id: int, limit: int = 5, db_path: Path = _DEFAULT_DB_PATH
) -> list[dict]:
    """Return articles sharing tags or locations with the given article.

    Score = number of shared tags + number of shared location entries, compared
    via json_each over the JSON-array columns. Articles from the same multi-page
    group are excluded (they are already linked via the page navigation).
    """
    sql = """
        SELECT id, headline, thumb_path, article_date, newspaper, score FROM (
            SELECT a.id, a.headline, a.thumb_path, a.article_date, a.newspaper,
                   (SELECT COUNT(*) FROM json_each(COALESCE(a.tags, '[]')) je
                    WHERE je.value IN (
                        SELECT value FROM json_each(
                            COALESCE((SELECT tags FROM articles WHERE id = :id), '[]'))))
                 + (SELECT COUNT(*) FROM json_each(COALESCE(a.locations, '[]')) je
                    WHERE je.value IN (
                        SELECT value FROM json_each(
                            COALESCE((SELECT locations FROM articles WHERE id = :id), '[]'))))
                   AS score
            FROM articles a
            WHERE a.id != :id
              AND (a.article_group IS NULL
                   OR a.article_group != COALESCE(
                       (SELECT article_group FROM articles WHERE id = :id), ''))
        )
        WHERE score > 0
        ORDER BY score DESC, article_date DESC
        LIMIT :limit
    """
    with get_connection(db_path) as conn:
        rows = conn.execute(sql, {"id": article_id, "limit": limit}).fetchall()
    return [dict(r) for r in rows]


def get_adjacent_articles(article_id: int, db_path: Path = _DEFAULT_DB_PATH) -> dict:
    """Return the chronologically previous/next article as {'prev': …, 'next': …}.

    Ordering is by (article_date, id); each value is {'id', 'headline'} or None.
    'prev' is the older neighbour, 'next' the newer one.
    """
    with get_connection(db_path) as conn:
        current = conn.execute(
            "SELECT article_date, id FROM articles WHERE id = ?", (article_id,)
        ).fetchone()
        if current is None:
            return {"prev": None, "next": None}
        # COALESCE keeps NULL article_date articles sortable (treated as empty string)
        key = (current["article_date"] or "", current["id"])
        prev = conn.execute(
            """SELECT id, headline FROM articles
               WHERE (COALESCE(article_date, ''), id) < (?, ?)
               ORDER BY COALESCE(article_date, '') DESC, id DESC LIMIT 1""",
            key,
        ).fetchone()
        nxt = conn.execute(
            """SELECT id, headline FROM articles
               WHERE (COALESCE(article_date, ''), id) > (?, ?)
               ORDER BY COALESCE(article_date, '') ASC, id ASC LIMIT 1""",
            key,
        ).fetchone()
    return {
        "prev": dict(prev) if prev else None,
        "next": dict(nxt) if nxt else None,
    }


def _fts_sanitize(query: str) -> str:
    """Quote each token so FTS5 operators in user input cannot raise syntax errors.

    Unbalanced quotes, parentheses, AND/OR/NEAR, or stray '-' would otherwise
    crash MATCH with sqlite3.OperationalError. A trailing '*' is preserved as
    prefix operator (useful for German compound words).
    """
    quoted = []
    for t in query.replace('"', " ").split():
        core = t.rstrip("*")
        if not core:
            continue
        suffix = "*" if t.endswith("*") else ""
        quoted.append(f'"{core}"{suffix}')
    return " ".join(quoted)


def _build_search_from_where(
    query: str, newspaper: str, category: str, section: str,
    date_from: str, date_to: str, location: str, country: str,
    needs_review: Optional[bool],
) -> tuple[str, list, bool]:
    """Build the shared 'FROM … WHERE …' clause + params for search and count.

    Both articles (non-FTS) and articles_fts join use the alias `a`, so filter
    columns are always prefixed 'a.'. Returns (clause, params, has_fts).
    """
    params: list = []
    q = _fts_sanitize(query)

    if q:
        from_where = (
            "FROM articles_fts "
            "JOIN articles a ON articles_fts.rowid = a.id "
            "WHERE articles_fts MATCH ?"
        )
        params.append(q)
    else:
        from_where = "FROM articles a WHERE 1=1"

    if newspaper:
        from_where += " AND a.newspaper = ?"
        params.append(newspaper)
    if category:
        from_where += " AND a.category = ?"
        params.append(category)
    if section:
        from_where += " AND a.section = ?"
        params.append(section)
    if date_from:
        from_where += " AND a.article_date >= ?"
        params.append(date_from)
    if date_to:
        from_where += " AND a.article_date <= ?"
        params.append(date_to)
    if needs_review is not None:
        from_where += " AND a.needs_review = ?"
        params.append(1 if needs_review else 0)
    if location:
        # Locations stored as JSON array — match exact entry via JSON quoting
        from_where += " AND a.locations LIKE ?"
        params.append(f'%"{location}"%')
    if country:
        from_where += " AND a.locations LIKE ?"
        params.append(f'%"{country}"%')

    return from_where, params, bool(q)


_SEARCH_SORT_MAP = {
    "date_desc":    ("a.article_date", "DESC"),
    "date_asc":     ("a.article_date", "ASC"),
    "headline_asc": ("a.headline",     "ASC"),
    "id_desc":      ("a.id",           "DESC"),
}


def search_full(
    query: str = "",
    newspaper: str = "",
    category: str = "",
    section: str = "",
    date_from: str = "",
    date_to: str = "",
    location: str = "",
    country: str = "",
    needs_review: Optional[bool] = None,
    sort: str = "date_desc",
    limit: int = 20,
    offset: int = 0,
    db_path: Path = _DEFAULT_DB_PATH,
) -> list[dict]:
    """
    Full-text search with snippet highlighting and all filter options.

    Uses FTS5 snippet() for search terms; falls back to plain SELECT otherwise.
    """
    from_where, params, has_fts = _build_search_from_where(
        query, newspaper, category, section, date_from, date_to,
        location, country, needs_review,
    )
    snippet = (
        "snippet(articles_fts, 2, '<mark>', '</mark>', '…', 20)" if has_fts else "''"
    )
    order_col, direction = _SEARCH_SORT_MAP.get(sort, _SEARCH_SORT_MAP["date_desc"])
    sql = (
        f"SELECT a.*, {snippet} AS snippet {from_where} "
        f"ORDER BY {order_col} {direction} LIMIT ? OFFSET ?"
    )
    with get_connection(db_path) as conn:
        rows = conn.execute(sql, params + [limit, offset]).fetchall()
    return [dict(r) for r in rows]


def count_search_results(
    query: str = "",
    newspaper: str = "",
    category: str = "",
    section: str = "",
    date_from: str = "",
    date_to: str = "",
    location: str = "",
    country: str = "",
    needs_review: Optional[bool] = None,
    db_path: Path = _DEFAULT_DB_PATH,
) -> int:
    """Total number of articles matching the same filters as search_full()."""
    from_where, params, _ = _build_search_from_where(
        query, newspaper, category, section, date_from, date_to,
        location, country, needs_review,
    )
    with get_connection(db_path) as conn:
        return conn.execute(f"SELECT COUNT(*) {from_where}", params).fetchone()[0]


_PLACE_FIELDS = frozenset({
    "name", "address", "postal_code", "city", "country",
    "phone", "hours", "url", "lat", "lng", "is_active", "state", "geocode_source"
})
_PA_FIELDS = frozenset({"description", "rating"})

# Unicode apostrophe variants produced by OCR (curly quotes, prime, etc.)
_APOSTROPHE_VARIANTS = str.maketrans("\u2019\u2018\u201b\u02bc\u0060", "'''''")


def _make_key(s: str) -> str:
    """Normalize a place name or city to a deduplication key.

    Lowercases and collapses Unicode apostrophe variants to the standard
    ASCII apostrophe so that OCR artefacts (e.g. U+2019) do not prevent
    matching identical names.
    """
    return s.strip().lower().translate(_APOSTROPHE_VARIANTS)


def update_place(pa_id: int, fields: dict, db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Update place fields by place_articles.id.

    Fields in _PLACE_FIELDS update the canonical places row (shared across
    all articles). Fields in _PA_FIELDS update only the place_articles row
    (article-specific description and rating).
    """
    if not fields:
        return
    place_fields = {k: v for k, v in fields.items() if k in _PLACE_FIELDS}
    pa_fields    = {k: v for k, v in fields.items() if k in _PA_FIELDS}
    with get_connection(db_path) as conn:
        if pa_fields:
            set_clause = ", ".join(f"{k} = :{k}" for k in pa_fields)
            pa_fields["_id"] = pa_id
            conn.execute(f"UPDATE place_articles SET {set_clause} WHERE id = :_id", pa_fields)
        if place_fields:
            row = conn.execute(
                "SELECT place_id FROM place_articles WHERE id = ?", (pa_id,)
            ).fetchone()
            if not row:
                return
            place_id = row["place_id"]
            # Keep name_key/city_key in sync when name or city changes
            if "name" in place_fields or "city" in place_fields:
                existing = conn.execute(
                    "SELECT name, city FROM places WHERE id = ?", (place_id,)
                ).fetchone()
                new_name = (place_fields.get("name") or existing["name"] or "")
                new_city = (place_fields.get("city") or existing["city"] or "")
                place_fields["name_key"] = _make_key(new_name)
                place_fields["city_key"]  = _make_key(new_city)
            set_clause = ", ".join(f"{k} = :{k}" for k in place_fields)
            place_fields["_id"] = place_id
            conn.execute(f"UPDATE places SET {set_clause} WHERE id = :_id", place_fields)


def update_place_coords(place_id: int, lat: float, lng: float,
                        source: str = "nominatim",
                        state: str | None = None,
                        db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Store geocoded coordinates for a canonical place (places.id).

    state is only written when provided — COALESCE keeps any manually set value.
    """
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE places SET lat = ?, lng = ?, geocode_source = ?,"
            " state = COALESCE(?, state) WHERE id = ?",
            (lat, lng, source, state, place_id),
        )


def get_places_without_coords(
    db_path: Path = _DEFAULT_DB_PATH, include_failed: bool = True
) -> list[dict]:
    """Return canonical places missing coordinates with a representative article link.

    include_failed=False skips places already marked geocode_source='failed' —
    used by automatic ingestion so unresolvable places are not retried on every scan.
    """
    failed_filter = "" if include_failed else " AND (p.geocode_source IS NULL OR p.geocode_source != 'failed')"
    with get_connection(db_path) as conn:
        rows = conn.execute(
            f"""SELECT p.id, p.name, p.address, p.postal_code, p.city, p.country,
                      (SELECT pa.article_id FROM place_articles pa WHERE pa.place_id = p.id
                       ORDER BY pa.id ASC LIMIT 1) AS article_id,
                      (SELECT a.headline FROM articles a
                       JOIN place_articles pa ON pa.article_id = a.id
                       WHERE pa.place_id = p.id ORDER BY pa.id ASC LIMIT 1) AS headline
               FROM places p WHERE p.lat IS NULL{failed_filter} ORDER BY p.name"""
        ).fetchall()
    return [dict(r) for r in rows]


def mark_geocode_failed(place_id: int, db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Mark a place as not geocodable so automatic ingestion stops retrying it.

    A later successful geocode (manual button/CLI) overwrites the marker via
    update_place_coords.
    """
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE places SET geocode_source = 'failed' WHERE id = ?", (place_id,)
        )


def confirm_place_coords(place_id: int, db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Mark a place's existing coordinates as manually confirmed."""
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE places SET geocode_source = 'manual' WHERE id = ?",
            (place_id,),
        )


def get_places_with_suspect_coords(db_path: Path = _DEFAULT_DB_PATH) -> list[dict]:
    """Return places that have coordinates but no known geocode source.

    These are candidates for re-geocoding: coordinates were likely assigned
    by the old country-only fallback query (e.g. Austria centroid).
    """
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """SELECT p.id, p.name, p.address, p.postal_code, p.city, p.country,
                      p.lat, p.lng,
                      (SELECT pa.article_id FROM place_articles pa WHERE pa.place_id = p.id
                       ORDER BY pa.id ASC LIMIT 1) AS article_id,
                      (SELECT a.headline FROM articles a
                       JOIN place_articles pa ON pa.article_id = a.id
                       WHERE pa.place_id = p.id ORDER BY pa.id ASC LIMIT 1) AS headline
               FROM places p
               WHERE p.lat IS NOT NULL AND p.geocode_source IS NULL
               ORDER BY p.name"""
        ).fetchall()
    return [dict(r) for r in rows]


def get_geocoded_places(
    query: str = "",
    city: str = "",
    country: str = "",
    state: str = "",
    geocoded: str = "",
    db_path: Path = _DEFAULT_DB_PATH,
) -> list[dict]:
    """Return geocoded places with article info.

    Returns one row per article mention so the map JS can group by place.id
    and build multi-article popups for places referenced in several articles.
    Only active places (is_active=1) are included — closed venues are hidden from map.
    """
    params: list = []
    if geocoded == "not_geocoded":
        geo_condition = "(p.lat IS NULL OR p.lng IS NULL)"
    else:
        # default ("" or "geocoded"): only show places that can be pinned on the map
        geo_condition = "p.lat IS NOT NULL AND p.lng IS NOT NULL"
    sql = f"""
        SELECT p.id, p.name, p.city, p.country, p.lat, p.lng, p.source,
               pa.description, pa.rating, pa.article_id, a.headline
        FROM places p
        LEFT JOIN place_articles pa ON pa.place_id = p.id
        LEFT JOIN articles a ON a.id = pa.article_id
        WHERE {geo_condition} AND p.is_active = 1
    """
    if query:
        q = f"%{query.lower()}%"
        sql += """ AND (unicode_lower(p.name)    LIKE ?
                     OR unicode_lower(p.city)    LIKE ?
                     OR unicode_lower(p.address) LIKE ?
                     OR unicode_lower(p.country) LIKE ?)"""
        params.extend([q, q, q, q])
    if city:
        sql += " AND unicode_lower(p.city) LIKE ?"
        params.append(f"%{city.lower()}%")
    if country == "__none__":
        sql += " AND (p.country IS NULL OR p.country = '')"
    elif country:
        sql += " AND unicode_lower(p.country) = ?"
        params.append(country.lower())
    if state:
        sql += " AND unicode_lower(p.state) = ?"
        params.append(state.lower())
    sql += " ORDER BY p.name"
    with get_connection(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def delete_place(pa_id: int, db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Delete a place_articles row by id.

    If this was the last article referencing the canonical place, the orphan
    cleanup trigger in the schema removes the places row automatically.
    """
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM place_articles WHERE id = ?", (pa_id,))


# ---------------------------------------------------------------------------
# Manual place CRUD (no place_articles link, source='manual')
# ---------------------------------------------------------------------------

_CANONICAL_PLACE_FIELDS = (
    "name", "description", "address", "postal_code", "city",
    "country", "phone", "hours", "url", "is_active", "lat", "lng",
    "geocode_source", "state",
)


def insert_manual_place(fields: dict, db_path: Path = _DEFAULT_DB_PATH) -> int:
    """Insert a manually entered place (no article link). Returns places.id."""
    name = (fields.get("name") or "").strip()
    if not name:
        raise ValueError("name is required")
    city = (fields.get("city") or "").strip()
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """INSERT INTO places
               (name, description, address, postal_code, city, country, phone, hours, url,
                source, name_key, city_key)
               VALUES (:name, :description, :address, :postal_code, :city, :country,
                       :phone, :hours, :url, 'manual', :name_key, :city_key)""",
            {
                "name": name,
                "description": fields.get("description") or None,
                "address": fields.get("address") or None,
                "postal_code": fields.get("postal_code") or None,
                "city": city or None,
                "country": fields.get("country") or None,
                "phone": fields.get("phone") or None,
                "hours": fields.get("hours") or None,
                "url": fields.get("url") or None,
                "name_key": _make_key(name),
                "city_key": _make_key(city),
            },
        )
        return cursor.lastrowid  # type: ignore[return-value]


def get_manual_place(place_id: int, db_path: Path = _DEFAULT_DB_PATH) -> dict | None:
    """Return a manual place by places.id, or None if not found / not manual."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM places WHERE id = ? AND source = 'manual'", (place_id,)
        ).fetchone()
    return dict(row) if row else None


def update_canonical_place(place_id: int, fields: dict,
                           db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Update canonical fields of a place by places.id, regardless of its source.

    Used by the places list, which edits manual and article-sourced places alike.
    Article-specific description and rating live in place_articles and are not
    touched here — use update_place() for those.
    """
    updates = {k: v for k, v in fields.items() if k in _CANONICAL_PLACE_FIELDS}
    if not updates:
        return
    # name is NOT NULL — never overwrite it with None/empty
    if "name" in updates and not (updates["name"] or "").strip():
        del updates["name"]
        if not updates:
            return
    with get_connection(db_path) as conn:
        # Keep name_key/city_key in sync when name or city changes
        if "name" in updates or "city" in updates:
            existing = conn.execute(
                "SELECT name, city FROM places WHERE id = ?", (place_id,)
            ).fetchone()
            if not existing:
                return
            new_name = updates.get("name") or existing["name"] or ""
            new_city = updates["city"] if "city" in updates else existing["city"]
            updates["name_key"] = _make_key(new_name)
            updates["city_key"] = _make_key(new_city or "")
        set_clause = ", ".join(f"{k} = :{k}" for k in updates)
        updates["_id"] = place_id
        conn.execute(f"UPDATE places SET {set_clause} WHERE id = :_id", updates)


def get_canonical_place(place_id: int, db_path: Path = _DEFAULT_DB_PATH) -> dict | None:
    """Return a place by places.id regardless of source, or None if not found."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM places WHERE id = ?", (place_id,)).fetchone()
    return dict(row) if row else None


def delete_manual_place(place_id: int, db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Delete a manually entered place by places.id."""
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM places WHERE id = ? AND source = 'manual'", (place_id,))


def get_place(pa_id: int, db_path: Path = _DEFAULT_DB_PATH) -> dict | None:
    """Return canonical place fields for a given place_articles.id, or None."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            """SELECT p.*, pa.id AS pa_id, pa.place_id
               FROM place_articles pa JOIN places p ON p.id = pa.place_id
               WHERE pa.id = ?""",
            (pa_id,),
        ).fetchone()
    return dict(row) if row else None


def get_all_places(
    query: str = "",
    city: str = "",
    country: str = "",
    state: str = "",
    is_active: str = "active",
    sort: str = "country_asc",
    geocoded: str = "",
    db_path: Path = _DEFAULT_DB_PATH,
) -> list[dict]:
    """Return all canonical places with article count, optionally filtered and sorted."""
    _sort_map = {
        "name_asc":    "p.name ASC",
        "name_desc":   "p.name DESC",
        "city_asc":    "p.city ASC, p.name ASC",
        "city_desc":   "p.city DESC, p.name ASC",
        "country_asc": "p.country ASC, p.city ASC, p.name ASC",
        "country_desc":"p.country DESC, p.city ASC, p.name ASC",
    }
    order = _sort_map.get(sort, _sort_map["country_asc"])
    params: list = []
    sql = """
        SELECT p.*,
               COUNT(pa.id) AS article_count,
               json_group_array(
                   json_object('id', pa.article_id, 'headline', a.headline)
               ) AS articles_json
        FROM places p
        LEFT JOIN place_articles pa ON pa.place_id = p.id
        LEFT JOIN articles a ON a.id = pa.article_id
        WHERE 1=1
    """
    if query:
        q = f"%{query.lower()}%"
        sql += """ AND (unicode_lower(p.name)    LIKE ?
                     OR unicode_lower(p.city)    LIKE ?
                     OR unicode_lower(p.address) LIKE ?
                     OR unicode_lower(p.country) LIKE ?)"""
        params.extend([q, q, q, q])
    if city:
        sql += " AND unicode_lower(p.city) LIKE ?"
        params.append(f"%{city.lower()}%")
    if country == "__none__":
        sql += " AND (p.country IS NULL OR p.country = '')"
    elif country:
        sql += " AND unicode_lower(p.country) = ?"
        params.append(country.lower())
    if geocoded == "geocoded":
        sql += " AND p.lat IS NOT NULL AND p.lng IS NOT NULL"
    elif geocoded == "not_geocoded":
        sql += " AND (p.lat IS NULL OR p.lng IS NULL)"
    if is_active == "active":
        sql += " AND p.is_active = 1"
    elif is_active == "inactive":
        sql += " AND p.is_active = 0"
    if state:
        sql += " AND unicode_lower(p.state) = ?"
        params.append(state.lower())
    sql += f" GROUP BY p.id ORDER BY {order}"
    with get_connection(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    result = []
    for r in rows:
        row = dict(r)
        raw = json.loads(row.pop("articles_json", "[]"))
        row["articles"] = [a for a in raw if a.get("id") is not None]
        result.append(row)
    return result


def merge_places(source_id: int, target_id: int, db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Merge source canonical place into target, then delete source.

    All place_articles rows from source are reassigned to target.
    If an article already references target (UNIQUE conflict), the source row
    is dropped (keeping the target's description/rating).
    Missing place-level fields in target are filled from source.
    """
    if source_id == target_id:
        return
    with get_connection(db_path) as conn:
        # Fill in missing fields in target from source (never overwrite)
        for field in ("address", "postal_code", "city", "country", "phone", "hours", "url",
                      "description", "state"):
            conn.execute(
                f"UPDATE places SET {field} = (SELECT {field} FROM places WHERE id = ?) "
                f"WHERE id = ? AND {field} IS NULL",
                (source_id, target_id),
            )
        # Coordinates and their source belong together: copy them as one unit
        conn.execute(
            """UPDATE places
               SET (lat, lng, geocode_source) =
                   (SELECT lat, lng, geocode_source FROM places WHERE id = :source)
               WHERE id = :target AND (lat IS NULL OR lng IS NULL)
                 AND EXISTS (SELECT 1 FROM places WHERE id = :source
                             AND lat IS NOT NULL AND lng IS NOT NULL)""",
            {"source": source_id, "target": target_id},
        )
        # Keep name_key/city_key in sync after potential city fill-in
        row = conn.execute("SELECT name, city FROM places WHERE id = ?", (target_id,)).fetchone()
        if row:
            conn.execute(
                "UPDATE places SET name_key = ?, city_key = ? WHERE id = ?",
                (_make_key(row["name"] or ""), _make_key(row["city"] or ""), target_id),
            )
        # Reassign article links; conflicts (same article already in target) are ignored
        conn.execute(
            "UPDATE OR IGNORE place_articles SET place_id = ? WHERE place_id = ?",
            (target_id, source_id),
        )
        # Drop any remaining source rows that conflicted (article already in target)
        conn.execute("DELETE FROM place_articles WHERE place_id = ?", (source_id,))
        # Delete the now-orphaned source canonical place
        conn.execute("DELETE FROM places WHERE id = ?", (source_id,))


def get_place_filter_options(country: str = "", db_path: Path = _DEFAULT_DB_PATH) -> dict:
    """Return distinct countries, cities, and states for place filter dropdowns.

    If country is given, cities are restricted to that country.
    States are always returned as a global list (no cascade needed).
    """
    with get_connection(db_path) as conn:
        countries = [r[0] for r in conn.execute(
            "SELECT DISTINCT country FROM places WHERE country IS NOT NULL ORDER BY country"
        ).fetchall()]
        if country == "__none__":
            cities = [r[0] for r in conn.execute(
                "SELECT DISTINCT city FROM places WHERE city IS NOT NULL"
                " AND (country IS NULL OR country = '') ORDER BY city",
            ).fetchall()]
        elif country:
            cities = [r[0] for r in conn.execute(
                "SELECT DISTINCT city FROM places WHERE city IS NOT NULL AND country = ? ORDER BY city",
                (country,),
            ).fetchall()]
        else:
            cities = [r[0] for r in conn.execute(
                "SELECT DISTINCT city FROM places WHERE city IS NOT NULL ORDER BY city"
            ).fetchall()]
        states = [r[0] for r in conn.execute(
            "SELECT DISTINCT state FROM places WHERE state IS NOT NULL ORDER BY state"
        ).fetchall()]
    return {"countries": countries, "cities": cities, "states": states}


def get_review_count(db_path: Path = _DEFAULT_DB_PATH) -> int:
    """Return the number of articles flagged for manual review."""
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) FROM articles WHERE needs_review = 1").fetchone()
    return row[0] if row else 0


def get_next_review_article(exclude_id: int, db_path: Path = _DEFAULT_DB_PATH) -> Optional[int]:
    """Return the id of the next article still flagged for review, or None.

    Used by the "save & next review" flow to jump straight to the next item.
    """
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT id FROM articles WHERE needs_review = 1 AND id != ? ORDER BY id LIMIT 1",
            (exclude_id,),
        ).fetchone()
    return row[0] if row else None


def get_stats(db_path: Path = _DEFAULT_DB_PATH) -> dict:
    """Return aggregate statistics for the archive."""
    with get_connection(db_path) as conn:
        total = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
        review = conn.execute(
            "SELECT COUNT(*) FROM articles WHERE needs_review = 1"
        ).fetchone()[0]
        by_newspaper = conn.execute(
            "SELECT newspaper, COUNT(*) AS cnt FROM articles "
            "WHERE newspaper IS NOT NULL GROUP BY newspaper ORDER BY cnt DESC"
        ).fetchall()
        by_category = conn.execute(
            "SELECT category, COUNT(*) AS cnt FROM articles "
            "WHERE category IS NOT NULL GROUP BY category ORDER BY cnt DESC"
        ).fetchall()
        # Publication year timeline (first 4 chars of the ISO article_date)
        by_year = conn.execute(
            "SELECT substr(article_date, 1, 4) AS year, COUNT(*) AS cnt FROM articles "
            "WHERE article_date IS NOT NULL AND article_date != '' "
            "GROUP BY year ORDER BY year"
        ).fetchall()
    return {
        "total": total,
        "needs_review": review,
        "by_newspaper": [dict(r) for r in by_newspaper],
        "by_category": [dict(r) for r in by_category],
        "by_year": [dict(r) for r in by_year],
    }


def insert_places(article_id: int, places: list[dict],
                  db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Match-or-insert canonical places and link them to the article.

    For each place dict: if a place with the same (name, city) already exists,
    the canonical row is reused and any missing place-level fields are filled in.
    A new place_articles row is created for the article link (description, rating).
    """
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM place_articles WHERE article_id = ?", (article_id,))
        for p in places:
            name = (p.get("name") or "").strip()
            if not name:
                continue
            city  = (p.get("city") or "").strip()
            name_key = _make_key(name)
            city_key = _make_key(city)

            row = conn.execute(
                "SELECT id FROM places WHERE name_key = ? AND city_key = ?",
                (name_key, city_key),
            ).fetchone()

            if row:
                place_id = row["id"]
                # Fill in missing place-level fields only; never overwrite existing values
                for field in ("address", "postal_code", "city", "country",
                              "phone", "hours", "url"):
                    if p.get(field):
                        conn.execute(
                            f"UPDATE places SET {field} = ? WHERE id = ? AND {field} IS NULL",
                            (p[field], place_id),
                        )
            else:
                cur = conn.execute(
                    """INSERT INTO places
                       (name, address, postal_code, city, country,
                        phone, hours, url, name_key, city_key)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (name, p.get("address"), p.get("postal_code"), city or None,
                     p.get("country"), p.get("phone"), p.get("hours"), p.get("url"),
                     name_key, city_key),
                )
                place_id = cur.lastrowid

            conn.execute(
                "INSERT OR IGNORE INTO place_articles "
                "(place_id, article_id, description, rating) VALUES (?, ?, ?, ?)",
                (place_id, article_id, p.get("description"), p.get("rating")),
            )


def add_place_to_article(
    article_id: int,
    place: dict,
    db_path: Path = _DEFAULT_DB_PATH,
) -> None:
    """Match-or-insert a single canonical place and link it to the article.

    Unlike insert_places(), this does NOT delete existing place links first.
    """
    with get_connection(db_path) as conn:
        name = (place.get("name") or "").strip()
        if not name:
            raise ValueError("Place name is required")
        city = (place.get("city") or "").strip()
        name_key = _make_key(name)
        city_key = _make_key(city)

        row = conn.execute(
            "SELECT id FROM places WHERE name_key = ? AND city_key = ?",
            (name_key, city_key),
        ).fetchone()

        if row:
            place_id = row["id"]
            for field in ("address", "postal_code", "city", "country", "phone", "hours", "url"):
                if place.get(field):
                    conn.execute(
                        f"UPDATE places SET {field} = ? WHERE id = ? AND {field} IS NULL",
                        (place[field], place_id),
                    )
        else:
            cur = conn.execute(
                """INSERT INTO places
                   (name, address, postal_code, city, country,
                    phone, hours, url, name_key, city_key)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (name, place.get("address"), place.get("postal_code"), city or None,
                 place.get("country"), place.get("phone"), place.get("hours"),
                 place.get("url"), name_key, city_key),
            )
            place_id = cur.lastrowid

        conn.execute(
            "INSERT OR IGNORE INTO place_articles "
            "(place_id, article_id, description, rating) VALUES (?, ?, ?, ?)",
            (place_id, article_id, place.get("description"), place.get("rating") or None),
        )


def get_places(article_id: int, db_path: Path = _DEFAULT_DB_PATH) -> list[dict]:
    """Return all places linked to an article.

    Returns pa.id aliased as 'id' so existing templates and routes can use
    p.id as the form target without changes. Also exposes p.id as 'place_id'
    for the shared-place notice in the edit template.
    """
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """SELECT pa.id,
                      pa.article_id,
                      p.id AS place_id,
                      p.name, p.address, p.postal_code, p.city, p.country,
                      p.phone, p.hours, p.url, p.lat, p.lng,
                      p.is_active, p.state,
                      pa.description, pa.rating
               FROM place_articles pa
               JOIN places p ON p.id = pa.place_id
               WHERE pa.article_id = ?
               ORDER BY p.name""",
            (article_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def insert_books(article_id: int, books: list[dict],
                 db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Delete existing books for the article and insert the new list."""
    sql = """INSERT INTO books
             (article_id, title, author, publisher, year, pages, price, isbn, description, url)
             VALUES (:article_id, :title, :author, :publisher, :year, :pages, :price, :isbn, :description, :url)"""
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM books WHERE article_id = ?", (article_id,))
        for b in books:
            conn.execute(sql, {"article_id": article_id, **b})


def get_books(article_id: int, db_path: Path = _DEFAULT_DB_PATH) -> list[dict]:
    """Return all books linked to an article."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM books WHERE article_id = ? ORDER BY id", (article_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def update_book(book_id: int, fields: dict, db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Update specific fields of a book entry."""
    if not fields:
        return
    set_clause = ", ".join(f"{k} = :{k}" for k in fields)
    fields["_id"] = book_id
    with get_connection(db_path) as conn:
        conn.execute(f"UPDATE books SET {set_clause} WHERE id = :_id", fields)


def delete_book(book_id: int, db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Delete a single book entry."""
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM books WHERE id = ?", (book_id,))


def insert_recipes(article_id: int, recipes: list[dict],
                   db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Delete existing recipes for the article and insert the new list."""
    sql = """INSERT INTO recipes
             (article_id, name, category, servings, prep_time, ingredients, instructions)
             VALUES (:article_id, :name, :category, :servings, :prep_time, :ingredients, :instructions)"""
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM recipes WHERE article_id = ?", (article_id,))
        for r in recipes:
            conn.execute(sql, {"article_id": article_id, **r})


def get_recipes(article_id: int, db_path: Path = _DEFAULT_DB_PATH) -> list[dict]:
    """Return all recipes linked to an article."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM recipes WHERE article_id = ? ORDER BY id", (article_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def update_recipe(recipe_id: int, fields: dict, db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Update specific fields of a recipe entry."""
    if not fields:
        return
    set_clause = ", ".join(f"{k} = :{k}" for k in fields)
    fields["_id"] = recipe_id
    with get_connection(db_path) as conn:
        conn.execute(f"UPDATE recipes SET {set_clause} WHERE id = :_id", fields)


def delete_recipe(recipe_id: int, db_path: Path = _DEFAULT_DB_PATH) -> None:
    """Delete a single recipe entry."""
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM recipes WHERE id = ?", (recipe_id,))


def get_all_books(
    query: str = "",
    sort: str = "author_asc",
    db_path: Path = _DEFAULT_DB_PATH,
) -> list[dict]:
    """Return all books with article info, optionally filtered and sorted."""
    _sort_map = {
        "author_asc":  "b.author ASC, b.title ASC",
        "author_desc": "b.author DESC, b.title ASC",
        "title_asc":   "b.title ASC",
        "title_desc":  "b.title DESC",
        "year_asc":    "CAST(b.year AS INTEGER) ASC NULLS LAST, b.title ASC",
        "year_desc":   "CAST(b.year AS INTEGER) DESC NULLS LAST, b.title ASC",
    }
    order = _sort_map.get(sort, _sort_map["author_asc"])
    params: list = []
    sql = """
        SELECT b.*, a.id AS article_id, a.headline, a.article_date, a.newspaper
        FROM books b JOIN articles a ON a.id = b.article_id
        WHERE 1=1
    """
    if query:
        sql += " AND (b.title LIKE ? OR b.author LIKE ? OR b.publisher LIKE ?)"
        q = f"%{query}%"
        params.extend([q, q, q])
    sql += f" ORDER BY {order}"
    with get_connection(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_all_recipes(
    query: str = "",
    sort: str = "category_asc",
    db_path: Path = _DEFAULT_DB_PATH,
) -> list[dict]:
    """Return all recipes with article info, optionally filtered and sorted."""
    _sort_map = {
        "category_asc":  "r.category ASC, r.name ASC",
        "category_desc": "r.category DESC, r.name ASC",
        "name_asc":      "r.name ASC",
        "name_desc":     "r.name DESC",
    }
    order = _sort_map.get(sort, _sort_map["category_asc"])
    params: list = []
    sql = """
        SELECT r.*, a.id AS article_id, a.headline, a.article_date, a.newspaper
        FROM recipes r JOIN articles a ON a.id = r.article_id
        WHERE 1=1
    """
    if query:
        sql += " AND (r.name LIKE ? OR r.category LIKE ?)"
        q = f"%{query}%"
        params.extend([q, q])
    sql += f" ORDER BY {order}"
    with get_connection(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def sync_locations_from_places(article_id: int, db_path: Path = _DEFAULT_DB_PATH) -> list[str]:
    """Merge place cities into article.locations and return the updated list."""
    with get_connection(db_path) as conn:
        city_rows = conn.execute(
            """SELECT p.city FROM place_articles pa
               JOIN places p ON p.id = pa.place_id
               WHERE pa.article_id = ? AND p.city IS NOT NULL""",
            (article_id,),
        ).fetchall()
        existing_raw = conn.execute(
            "SELECT locations FROM articles WHERE id = ?", (article_id,)
        ).fetchone()

    cities = [r[0] for r in city_rows]
    existing: list[str] = []
    if existing_raw and existing_raw[0]:
        try:
            existing = json.loads(existing_raw[0])
        except (json.JSONDecodeError, TypeError):
            pass

    merged = list(dict.fromkeys(existing + cities))
    update_article(article_id, {"locations": merged}, db_path)
    return merged


def search_places(query: str, db_path: Path = _DEFAULT_DB_PATH) -> list[dict]:
    """Search canonical places by name, city, address, etc. (unicode case-insensitive)."""
    q = f"%{query.lower()}%"
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """SELECT p.*,
                      pa.id AS pa_id, pa.description, pa.rating, pa.article_id,
                      a.headline, a.article_date, a.newspaper
               FROM places p
               JOIN place_articles pa ON pa.place_id = p.id
               JOIN articles a ON a.id = pa.article_id
               WHERE unicode_lower(p.name)        LIKE ?
                  OR unicode_lower(p.city)        LIKE ?
                  OR unicode_lower(p.address)     LIKE ?
                  OR unicode_lower(p.postal_code) LIKE ?
                  OR unicode_lower(p.country)     LIKE ?
               ORDER BY p.city, p.name""",
            (q, q, q, q, q),
        ).fetchall()
    return [dict(r) for r in rows]


def get_filter_options(db_path: Path = _DEFAULT_DB_PATH) -> dict:
    """Return distinct values for filter dropdowns (newspapers, categories, locations)."""
    with get_connection(db_path) as conn:
        newspapers = [
            r[0] for r in conn.execute(
                "SELECT DISTINCT newspaper FROM articles "
                "WHERE newspaper IS NOT NULL ORDER BY newspaper"
            ).fetchall()
        ]
        categories = [
            r[0] for r in conn.execute(
                "SELECT DISTINCT category FROM articles "
                "WHERE category IS NOT NULL ORDER BY category"
            ).fetchall()
        ]
        sections = [
            r[0] for r in conn.execute(
                "SELECT DISTINCT section FROM articles "
                "WHERE section IS NOT NULL ORDER BY section"
            ).fetchall()
        ]
        # Parse all locations JSON arrays and collect distinct values
        raw_locs = conn.execute(
            "SELECT locations FROM articles WHERE locations IS NOT NULL AND locations != '[]'"
        ).fetchall()

    all_locations: set[str] = set()
    for row in raw_locs:
        try:
            locs = json.loads(row[0])
            all_locations.update(locs)
        except (json.JSONDecodeError, TypeError):
            pass

    # Split into countries/regions and specific places (cities, landmarks, etc.)
    geo_regions = sorted(v for v in all_locations if v in _GEO_REGIONS)
    locations = sorted(v for v in all_locations if v not in _GEO_REGIONS)

    return {
        "newspapers": newspapers,
        "categories": categories,
        "sections": sections,
        "locations": locations,
        "geo_regions": geo_regions,
    }
