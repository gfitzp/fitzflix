"""Test the Criterion releases that are TV series."""

import json

from app.criterion.criterion_catalog import CRITERION_CACHE_KEY


def release(spine, title, year=None, **values):
    """Return 1 stored release. The values replace the empty defaults."""

    return {
        "spine_number": spine,
        "tmdb_id": None,
        "tmdb_tv_id": None,
        "title": title.upper(),
        "label": title,
        "year": year,
        "criterion_film_id": None,
        "set_title": None,
        **values,
    }


def binding(**values):
    """Return 1 SPARQL row with these values."""

    return {name: {"value": value} for name, value in values.items()}


def test_a_release_is_a_series_only_without_a_film_id():
    """Wikidata gives Macbeth a film id and a TV id. The film id wins."""

    from app.criterion.criterion_catalog import _parse_criterion_binding

    series = _parse_criterion_binding(
        binding(spine="42", filmLabel="Fishing with John", tmdbTvId="61820")
    )
    assert (series["tmdb_id"], series["tmdb_tv_id"]) == (None, 61820)

    film = _parse_criterion_binding(
        binding(spine="726", filmLabel="Macbeth", tmdbId="11316", tmdbTvId="39641")
    )
    assert (film["tmdb_id"], film["tmdb_tv_id"]) == (11316, None)


def test_a_failed_series_query_keeps_the_stored_details(app, monkeypatch):
    """The details come from TMDB, and an outage does not remove them."""

    from app.criterion.criterion_catalog import add_series_details

    answers = {
        "/tv/1": {
            "name": "One",
            "first_air_date": "1988-02-15",
            "poster_path": "/1.jpg",
        },
        "/tv/2": None,
        "/tv/3": None,
    }
    monkeypatch.setattr(
        "app.criterion.criterion_catalog.tmdb_json_or",
        lambda path, params, default: answers[path] or default,
    )
    monkeypatch.setitem(app.config, "TMDB_API_KEY", "key")
    held = {"name": "Two", "year": 1973, "poster_path": "/2.jpg"}
    releases = [release(n, f"Show {n}", tmdb_tv_id=n) for n in (1, 2, 3)]
    releases.append(release(4, "Film", tmdb_id=4))
    with app.app_context():
        add_series_details(
            releases, [release(2, "Show 2", tmdb_tv_id=2, series=held), release(9, "X")]
        )
    assert releases[0]["series"] == {
        "name": "One",
        "year": 1988,
        "poster_path": "/1.jpg",
    }
    assert releases[1]["series"] == held
    assert releases[2]["series"] is None
    assert "series" not in releases[3]


def test_the_members_without_a_film_id_go_into_the_series_row():
    """Tanner '88 is 1 series row. The Decalogue and Small Axe stay films."""

    from app.main.criterion_pages import catalog_rows_for

    releases = [
        release(258, "Tanner '88", tmdb_tv_id=1804, series={"name": "T", "year": 1988}),
        release(837, "The Decalogue", tmdb_tv_id=42699),
        release(946, "Eight Hours", 1972, tmdb_tv_id=39837),
        release(258, "For Real", 1988, set_title="Tanner '88"),
        release(258, "The Boiler Room", 1988, set_title="Tanner '88"),
        release(837, "Decalogue I", 1989, tmdb_id=1, set_title="The Decalogue"),
        release(837, "Decalogue II", 1989, tmdb_id=2, set_title="The Decalogue"),
        # A set that is not a series keeps its members
        release(88, "Ivan"),
        release(88, "Part III", 1988, set_title="Ivan"),
    ]
    rows = catalog_rows_for(releases, set(), set(), set())
    assert [(row["kind"], row["title"], row["year"]) for row in rows] == [
        ("series", "T", 1988),
        ("series", "Eight Hours", 1972),
        ("tmdb", "Decalogue I", 1989),
        ("tmdb", "Decalogue II", 1989),
        ("plain", "Part III", 1988),
    ]
    # A reader of tmdb_id takes it for a film
    assert rows[0]["tmdb_id"] is None and rows[0]["tmdb_tv_id"] == 1804


def test_the_page_shows_a_series_tile(app, admin_client):
    """The tile has the poster and the criterion.com link, and no film actions."""

    details = {"name": "Fishing with John", "year": 1991, "poster_path": "/fish.jpg"}
    app.redis.set(
        CRITERION_CACHE_KEY,
        json.dumps(
            [
                release(
                    42,
                    "Fishing with John",
                    1991,
                    tmdb_tv_id=61820,
                    criterion_film_id="580",
                    series=details,
                )
            ]
        ),
    )
    try:
        page = admin_client.get("/library/criterion-collection").get_data(as_text=True)
    finally:
        app.redis.delete(CRITERION_CACHE_KEY)
    tile = page[page.index("https://www.criterion.com/films/580") :]
    tile = tile[: tile.index("TV series")]
    assert "/w342/fish.jpg" in tile
    assert "#42 &ndash; Fishing with John (1991)" in tile
    assert "/tv_card?tmdb_id=61820" in tile
    assert "tmdb_id=61820" not in tile.replace("/tv_card?tmdb_id=61820", "")
