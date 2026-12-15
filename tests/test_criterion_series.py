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


def test_the_series_assignment_keeps_the_values_of_the_admin(app):
    """The release fills only the empty fields of a series."""

    from app.criterion.criterion_catalog import (
        assign_criterion_series,
        criterion_series_lookup,
    )
    from app.models import TVSeries

    by_tv_id = criterion_series_lookup(
        [
            release(42, "Fishing", tmdb_tv_id=61820, criterion_film_id="580"),
            release(229, "Scenes", tmdb_tv_id=65170, criterion_film_id="710"),
            release(1, "Film", tmdb_id=1),
        ]
    )
    assert set(by_tv_id) == {61820, 65170}
    with app.app_context():
        # Unsaved records: the assignment only sets attributes
        new = TVSeries(title="Fishing", tmdb_id=61820)
        assert assign_criterion_series(new, by_tv_id) is True
        assert new.criterion_spine_number == 42
        assert new.criterion_film_id == "580"
        assert new.criterion_in_print is True
        assert new.criterion_disc_owned is False

        typed = TVSeries(
            title="Typed",
            tmdb_id=61820,
            criterion_spine_number=7,
            criterion_in_print=False,
            criterion_disc_owned=True,
        )
        assert assign_criterion_series(typed, by_tv_id) is True
        assert typed.criterion_spine_number == 7
        assert typed.criterion_in_print is False
        assert typed.criterion_disc_owned is True

        other = TVSeries(title="Other", tmdb_id=5, criterion_spine_number=9)
        assert assign_criterion_series(other, by_tv_id) is False
        assert other.criterion_spine_number == 9

        # A new match drops the spine of the old id, and not a typed one
        new.tmdb_id = 65170
        assign_criterion_series(new, by_tv_id, previous_tmdb_id=61820)
        assert (new.criterion_spine_number, new.criterion_film_id) == (229, "710")
        new.tmdb_id = 5
        assign_criterion_series(new, by_tv_id, previous_tmdb_id=65170)
        assert (new.criterion_spine_number, new.criterion_film_id) == (None, None)
        typed.tmdb_id = 5
        assign_criterion_series(typed, by_tv_id, previous_tmdb_id=61820)
        assert typed.criterion_spine_number == 7


def test_a_tmdb_refresh_gives_a_new_series_its_spine(app):
    """A new series has no TMDB id before its first refresh."""

    import zlib

    from app import db
    from app.metadata.tmdb_refresh import apply_tmdb_refresh
    from app.models import TVSeries
    from tests.factories import make_tv_series

    payload = zlib.compress(json.dumps({"id": 61820, "name": "Fishing"}).encode())
    with app.app_context():
        series = make_tv_series("Criterion Refresh Show")
        db.session.commit()
        series_id = series.id
        app.redis.set(
            CRITERION_CACHE_KEY, json.dumps([release(42, "Fishing", tmdb_tv_id=61820)])
        )
    try:
        assert apply_tmdb_refresh("TV Shows", series_id, tmdb_payload=payload) is True
        with app.app_context():
            assert db.session.get(TVSeries, series_id).criterion_spine_number == 42
    finally:
        app.redis.delete(CRITERION_CACHE_KEY)


def test_an_owned_series_stands_for_its_release(app, admin_client):
    """The admin marks the disc, and the series counts as owned and settled.

    The films of the set that have no file go into the tile of the
    series. The page of the series shows the spine and the Find link."""

    from app import db
    from app.models import RefQuality, TVSeries
    from tests.conftest import page_csrf_token
    from tests.factories import make_movie, make_tv_file, make_tv_series

    with app.app_context():
        series = make_tv_series("Criterion Owned Show", tmdb_id=990705)
        make_tv_file(series, 1, 1, "Bluray-1080p")
        member = make_movie("Criterion Member Film", 2020, tmdb_id=990771)
        db.session.commit()
        series_id, member_id = series.id, member.id
        quality_id = RefQuality.query.filter_by(quality_title="Bluray-1080p").first().id

    app.redis.set(
        CRITERION_CACHE_KEY,
        json.dumps(
            [
                release(1177, "Small Axe", 2020, tmdb_tv_id=990705),
                release(
                    1177,
                    "Criterion Member Film",
                    2020,
                    tmdb_id=990771,
                    set_title="Small Axe",
                ),
            ]
        ),
    )
    url = "/library/criterion-collection"
    try:
        page = admin_client.get(url).get_data(as_text=True)
        assert f'href="/tv/{series_id}"' in page
        assert f"/tv_card?series_id={series_id}" in page
        assert f'href="/movie/{member_id}"' not in page
        assert page.count("#1177 &ndash;") == 1
        assert f'href="/tv/{series_id}"' not in admin_client.get(
            f"{url}?filter=settled"
        ).get_data(as_text=True)

        response = admin_client.post(
            f"/tv/{series_id}/criterion",
            data={
                "csrf_token": page_csrf_token(admin_client, f"/tv/{series_id}"),
                "spine_number": "1177",
                "in_print": "y",
                "owned": "y",
                "quality": str(quality_id),
                "criterion_submit": "Update Criterion Info",
            },
        )
        assert response.status_code == 302
        with app.app_context():
            series = db.session.get(TVSeries, series_id)
            assert series.criterion_spine_number == 1177
            assert series.criterion_disc_owned is True
            assert series.criterion_quality_id == quality_id

        for name in ("library", "settled"):
            page = admin_client.get(f"{url}?filter={name}").get_data(as_text=True)
            assert f'href="/tv/{series_id}"' in page

        page = admin_client.get(f"/tv/{series_id}").get_data(as_text=True)
        assert "Criterion Collection spine #1177" in page
        assert "https://www.criterion.com/search?q=Criterion%20Owned%20Show" in page
        # The series is the set. Thus, its form asks for no set title.
        assert "Collector&#39;s Set Title" not in page
        assert 'name="set_title"' not in page
    finally:
        app.redis.delete(CRITERION_CACHE_KEY)


def test_only_an_admin_changes_the_criterion_details_of_a_series(app, user_client):
    """A user who is not an admin sees no form and changes nothing."""

    from app import db
    from app.models import TVSeries
    from tests.conftest import page_csrf_token
    from tests.factories import make_tv_series

    with app.app_context():
        series = make_tv_series("Criterion Guarded Show")
        db.session.commit()
        series_id = series.id
    page = user_client.get(f"/tv/{series_id}").get_data(as_text=True)
    assert f"/tv/{series_id}/criterion" not in page
    user_client.post(
        f"/tv/{series_id}/criterion",
        data={
            "csrf_token": page_csrf_token(user_client),
            "spine_number": "5",
            "criterion_submit": "Update Criterion Info",
        },
    )
    with app.app_context():
        assert db.session.get(TVSeries, series_id).criterion_spine_number is None


def test_the_format_of_the_release_lowers_the_target_of_a_series(app):
    """A WEBDL-720p series is complete for a 720p release, and not without one."""

    from app import db
    from app.main.helpers import series_upgradable
    from tests.factories import make_tv_file, make_tv_series, quality

    with app.app_context():
        series = make_tv_series("Criterion Target Show")
        make_tv_file(series, 1, 1, "WEBDL-720p")
        db.session.commit()
        preference = quality("WEBDL-720p").preference
        assert series_upgradable([series.id])[series.id] is True
        assert series_upgradable([series.id], {series.id: preference}) == {
            series.id: False
        }
