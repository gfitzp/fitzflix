"""Test that the TMDB apply methods put the payload fields into mapped columns.

This file holds the regression tests for 2 bugs. In the tvdb_id persist
bug, tmdb_tv_apply wrote the TheTVDB cross-reference to an unmapped
attribute, and the value never persisted. The #251 empty-payload guard
covers a glitched TMDB payload with no genres or keywords. Such a
payload must not delete the rows that a record already has.
"""

from app import db
from app.models import Movie, TMDBGenre, TMDBKeyword, TVSeries

from tests.factories import make_movie, make_tv_series


def _movie_with_associations(title, year):
    movie = make_movie(title, year, tmdb_id=990001)
    movie.genres.append(TMDBGenre(id=35, name="Comedy"))
    movie.keywords.append(TMDBKeyword(id=4344, name="musical"))
    db.session.commit()
    return movie


def test_movie_apply_empty_genre_list_keeps_stored_rows(app):
    """Test that an empty genre list keeps the stored rows.

    From 2026-08-07 to 2026-08-13, a TMDB glitch served details payloads
    with an empty genre list. The delete-then-rewrite apply then erased
    the genres of 943 films permanently (#251). An empty incoming list
    keeps the stored rows. A populated list still replaces them."""

    with app.app_context():
        movie = _movie_with_associations("Glitch Victim", 1983)
        movie.tmdb_movie_apply(
            {"id": 990001, "genres": [], "keywords": {"keywords": []}}
        )
        db.session.commit()

        stored = db.session.get(Movie, movie.id)
        assert [g.name for g in stored.genres] == ["Comedy"]
        assert [k.name for k in stored.keywords] == ["musical"]


def test_movie_apply_populated_lists_still_replace(app):
    with app.app_context():
        movie = _movie_with_associations("Full Payload", 1984)
        movie.tmdb_movie_apply(
            {
                "id": 990001,
                "genres": [{"id": 18, "name": "Drama"}],
                "keywords": {"keywords": [{"id": 9714, "name": "remake"}]},
            }
        )
        db.session.commit()

        stored = db.session.get(Movie, movie.id)
        assert [g.name for g in stored.genres] == ["Drama"]
        assert [k.name for k in stored.keywords] == ["remake"]


def test_tv_apply_empty_genre_list_keeps_stored_rows(app):
    """Test the same guard on the TV side (#251).

    TV keywords come in "results", not in "keywords"."""

    with app.app_context():
        series = make_tv_series("Glitched Series")
        series.genres.append(TMDBGenre(id=10765, name="Sci-Fi & Fantasy"))
        series.keywords.append(TMDBKeyword(id=310, name="time travel"))
        db.session.commit()

        series.tmdb_tv_apply({"id": 990002, "genres": [], "keywords": {"results": []}})
        db.session.commit()

        stored = db.session.get(TVSeries, series.id)
        assert [g.name for g in stored.genres] == ["Sci-Fi & Fantasy"]
        assert [k.name for k in stored.keywords] == ["time travel"]


def test_tv_apply_stores_the_us_content_rating(app):
    """Test that the TV apply stores the US content rating.

    The appended content_ratings block puts its US rating on the series.
    A payload with no US entry keeps the stored rating, like the
    empty-list guards (#251)."""

    with app.app_context():
        series = make_tv_series("Rated Series")
        series.tmdb_tv_apply(
            {
                "id": 990005,
                "content_ratings": {
                    "results": [
                        {"iso_3166_1": "DE", "rating": "12"},
                        {"iso_3166_1": "US", "rating": "TV-MA"},
                    ]
                },
            }
        )
        db.session.commit()
        assert db.session.get(TVSeries, series.id).tmdb_content_rating == "TV-MA"

        series.tmdb_tv_apply({"id": 990005, "content_ratings": {"results": []}})
        db.session.commit()
        assert db.session.get(TVSeries, series.id).tmdb_content_rating == "TV-MA"


def test_tv_apply_persists_external_ids(app):
    with app.app_context():
        series = make_tv_series("Doctor Who")
        series.tmdb_tv_apply(
            {
                "id": 57243,
                "name": "Doctor Who",
                "external_ids": {"imdb_id": "tt0436992", "tvdb_id": 78804},
            }
        )
        db.session.commit()
        db.session.expire_all()

        stored = db.session.get(TVSeries, series.id)
        assert stored.tvdb_id == 78804
        assert stored.imdb_id == "tt0436992"
        assert stored.tmdb_id == 57243


def test_movie_apply_empty_credits_keeps_stored_cast(app):
    """Test that empty credits keep the stored cast (#252).

    The bulk delete of the cast and crew ran before any payload check
    in the past. Thus, a glitched payload with an empty credits section
    deleted the cast of a film permanently. Empty incoming lists keep
    the stored rows. Populated lists still replace them."""

    from app.models import MovieCast, TMDBCredit

    with app.app_context():
        movie = make_movie("Cast Victim", 1957, tmdb_id=990003)
        credit = TMDBCredit(id=7001, name="Lead Actor")
        db.session.add(credit)
        db.session.add(MovieCast(movie_id=movie.id, credit_id=7001, character="Hero"))
        db.session.commit()

        movie.tmdb_movie_apply({"id": 990003, "credits": {"cast": [], "crew": []}})
        db.session.commit()
        assert MovieCast.query.filter_by(movie_id=movie.id).count() == 1

        movie.tmdb_movie_apply(
            {
                "id": 990003,
                "credits": {
                    "cast": [{"id": 7002, "name": "New Lead", "character": "Villain"}],
                    "crew": [],
                },
            }
        )
        db.session.commit()
        rows = MovieCast.query.filter_by(movie_id=movie.id).all()
        assert [r.credit_id for r in rows] == [7002]


def test_movie_apply_absent_scalar_keys_keep_stored_values(app):
    """Test that absent scalar keys keep the stored values (#252).

    A partial payload (the key is missing) must not null a populated
    column. A key that is present with null still clears the column,
    because that is TMDB that removes real data."""

    with app.app_context():
        movie = make_movie("Scalar Victim", 1960, tmdb_id=990004)
        movie.tmdb_overview = "A stored overview."
        movie.tmdb_runtime = 96
        movie.tmdb_poster_path = "/stored.jpg"
        db.session.commit()

        movie.tmdb_movie_apply({"id": 990004, "poster_path": None})
        db.session.commit()

        assert movie.tmdb_overview == "A stored overview."
        assert movie.tmdb_runtime == 96
        assert movie.tmdb_poster_path is None


def test_tv_apply_empty_aggregate_cast_keeps_stored_rows(app):
    """Test the #252 guard on the TV side.

    An aggregate_credits section that is present with empty cast and
    crew lists keeps the stored rows."""

    from app.models import TMDBCredit, TVCast

    with app.app_context():
        series = make_tv_series("Cast Series")
        db.session.add(TMDBCredit(id=7003, name="Series Lead"))
        db.session.add(TVCast(tv_id=series.id, credit_id=7003, character="Captain"))
        db.session.commit()

        series.tmdb_tv_apply(
            {"id": 990005, "aggregate_credits": {"cast": [], "crew": []}}
        )
        db.session.commit()
        assert TVCast.query.filter_by(tv_id=series.id).count() == 1


def _count_queries(work):
    """Run work and return the number of SQL statements that it sent."""

    from sqlalchemy import event

    statements = []

    def record(conn, cursor, statement, *args):
        statements.append(statement)

    engine = db.engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        work()
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return len(statements)


def test_the_clear_out_does_not_scan_unrelated_rows(app):
    """The clear-out goes through the links of the film only (#295).

    The old clear-out sent 1 query for each keyword of the whole library.
    Thus, the query count of an apply must not grow with unrelated rows."""

    from app.models import TMDBProductionCompany

    payload = {
        "id": 990001,
        "genres": [{"id": 18, "name": "Drama"}],
        "keywords": {"keywords": [{"id": 9714, "name": "remake"}]},
    }
    with app.app_context():
        movie = _movie_with_associations("Few Rows", 1990)
        before = _count_queries(lambda: movie.tmdb_movie_apply(payload))
        db.session.commit()

        for n in range(300):
            db.session.add(TMDBKeyword(id=500000 + n, name=f"unrelated {n}"))
            db.session.add(TMDBProductionCompany(id=500000 + n, name=f"studio {n}"))
        db.session.commit()

        after = _count_queries(lambda: movie.tmdb_movie_apply(payload))
        db.session.commit()
        assert after <= before + 5

        stored = db.session.get(Movie, movie.id)
        assert [g.name for g in stored.genres] == ["Drama"]
        assert [k.name for k in stored.keywords] == ["remake"]


def test_a_namesake_with_another_tmdb_id_is_not_adopted(app):
    """A review or a watchlist row must never go to a different film."""

    from app.metadata.tmdb_refresh import find_or_create_tmdb_movie

    with app.app_context():
        namesake = make_movie("Same Name", 1999, tmdb_id=501)
        unmatched = make_movie("Unmatched Name", 1999)
        db.session.commit()

        assert find_or_create_tmdb_movie(502, "Same Name", 1999) == (None, False)
        assert namesake.tmdb_id == 501

        movie, created = find_or_create_tmdb_movie(503, "Unmatched Name", 1999)
        assert (movie, created) == (unmatched, False)
        assert movie.tmdb_id == 503


def test_a_film_with_no_year_gets_no_record(app, caplog):
    """A record needs a year. A film with no year and no record is refused (#760)."""

    from app.metadata.tmdb_refresh import find_or_create_tmdb_movie

    with app.app_context():
        held = make_movie("Held Film", 2001, tmdb_id=601)
        db.session.commit()

        with caplog.at_level("INFO"):
            assert find_or_create_tmdb_movie(602, "Announced Sequel", None) == (
                None,
                False,
            )
        assert Movie.query.filter_by(tmdb_id=602).first() is None
        assert any("TMDB 602" in record.getMessage() for record in caplog.records)

        # A film that has a record for the tmdb id needs no year.
        assert find_or_create_tmdb_movie(601, "Held Film", None) == (held, False)


def test_a_movie_delete_keeps_the_shared_tmdb_rows(app):
    """A delete removes only the link rows of the film, never a shared genre."""

    with app.app_context():
        drama = TMDBGenre(id=18, name="Drama")
        doomed = make_movie("Doomed", 2001)
        kept = make_movie("Kept", 2002)
        series = make_tv_series("Kept Series")
        db.session.add(drama)
        doomed.genres.append(drama)
        kept.genres.append(drama)
        series.genres.append(drama)
        db.session.commit()
        kept_id, series_id = kept.id, series.id

        db.session.delete(doomed)
        db.session.commit()

        assert db.session.get(TMDBGenre, 18) is not None
        assert db.session.get(Movie, kept_id).genres.all() == [drama]
        assert db.session.get(TVSeries, series_id).genres.all() == [drama]


def test_a_merge_moves_the_watchlist_status_and_award_rows(app):
    """The survivor keeps the user rows of the merged record."""

    from app.models import (
        ArchivedOriginal,
        MovieAward,
        User,
        UserMovieStatus,
        UserWatchlist,
    )
    from app.metadata.tmdb_refresh import move_movie_rows

    with app.app_context():
        user = User.query.first()
        old = make_movie("Old Record", 2003)
        new = make_movie("New Record", 2003, tmdb_id=900)
        db.session.add_all(
            [
                ArchivedOriginal(
                    media_library="Movies",
                    movie_id=old.id,
                    quality_title="Bluray-2160p",
                    untouched_basename="Old Record (2003) - [Bluray-2160p].mkv",
                    aws_key="untouched/Old Record (2003) - [Bluray-2160p].mkv",
                    reason="archive only",
                ),
                UserWatchlist(user_id=user.id, movie_id=old.id),
                UserWatchlist(user_id=user.id, movie_id=new.id),
                UserMovieStatus(
                    user_id=user.id, movie_id=old.id, kind="not_interested"
                ),
                MovieAward(movie_id=old.id, award_id="oscar", win=True, year=2004),
            ]
        )
        db.session.commit()

        move_movie_rows(old.id, new.id)
        db.session.flush()

        assert UserWatchlist.query.filter_by(movie_id=new.id).count() == 1
        assert UserMovieStatus.query.filter_by(movie_id=new.id).count() == 1
        assert MovieAward.query.filter_by(movie_id=new.id).count() == 1
        db.session.delete(old)
        db.session.commit()
        assert UserWatchlist.query.filter_by(movie_id=new.id).count() == 1
        assert UserMovieStatus.query.filter_by(movie_id=new.id).count() == 1
        assert ArchivedOriginal.query.filter_by(movie_id=new.id).count() == 1


def test_a_refresh_that_tmdb_answers_with_nothing_says_so(app, monkeypatch):
    """The page must not report a match when TMDB sent no data."""

    from app.models import Movie
    from app.metadata.tmdb_refresh import TMDB_NO_MATCH, refresh_tmdb_info

    with app.app_context():
        movie = make_movie("No Such Film", 1999)
        db.session.commit()
        movie_id = movie.id

    monkeypatch.setattr(Movie, "tmdb_movie_fetch", lambda self, tmdb_id=None: None)
    assert refresh_tmdb_info("Movies", movie_id, 999999, apply_at_front=True) == (
        TMDB_NO_MATCH
    )
    with app.app_context():
        (apply_job,) = [
            job
            for job in app.sql_queue.jobs
            if job.func_name == "app.metadata.tmdb_refresh.apply_tmdb_refresh"
        ]
        assert apply_job.kwargs["tmdb_payload"] is None


def test_movie_apply_skips_the_blank_premiere_certification(app):
    """The premiere entry of a country usually has a blank certification (#303)."""

    from app.models import RefTMDBCertification

    with app.app_context():
        db.session.add(RefTMDBCertification(country="US", certification="PG-13"))
        db.session.add(RefTMDBCertification(country="US", certification="R"))
        db.session.add(RefTMDBCertification(country="GB", certification="15"))
        movie = make_movie("Premiere First", 2012, tmdb_id=990010)
        db.session.commit()
        movie.tmdb_movie_apply(
            {
                "id": 990010,
                "release_dates": {
                    "results": [
                        {
                            "iso_3166_1": "US",
                            "release_dates": [
                                {"type": 1, "certification": ""},
                                {"type": 4, "certification": "R"},
                                {"type": 3, "certification": "PG-13"},
                            ],
                        },
                        {
                            "iso_3166_1": "GB",
                            "release_dates": [
                                {"type": 1, "certification": ""},
                                {"type": 5, "certification": "15"},
                            ],
                        },
                        {
                            "iso_3166_1": "FR",
                            "release_dates": [{"type": 1, "certification": ""}],
                        },
                    ]
                },
            }
        )
        db.session.commit()

        stored = db.session.get(Movie, movie.id)
        assert sorted((c.country, c.certification) for c in stored.certifications) == [
            ("GB", "15"),
            ("US", "PG-13"),
        ]


def test_the_certification_sync_adds_the_missing_values(app, monkeypatch):
    """The 1-time seed had no US "NR". An NR film showed no rating (#303)."""

    import app.metadata.tmdb_refresh as tmdb_refresh
    from app.models import RefTMDBCertification

    class Answer:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "certifications": {
                    "US": [
                        {"certification": "NR", "meaning": "Not rated", "order": 0},
                        {"certification": "R", "meaning": "Restricted", "order": 4},
                    ],
                    "GB": [{"certification": "12A", "meaning": "", "order": 3}],
                }
            }

    monkeypatch.setitem(app.config, "TMDB_API_KEY", "test-key")
    monkeypatch.setattr(
        "app.metadata.tmdb_apply.tmdb_get", lambda url, **kwargs: Answer()
    )
    with app.app_context():
        db.session.add(RefTMDBCertification(country="US", certification="R"))
        movie = make_movie("Unrated Classic", 1951, tmdb_id=990030)
        db.session.commit()

        assert tmdb_refresh.sync_certification_list() is True
        assert tmdb_refresh.sync_certification_list() is True
        rows = {
            (c.country, c.certification): c.order
            for c in RefTMDBCertification.query.all()
        }
        assert rows == {("US", "NR"): 0, ("US", "R"): 4, ("GB", "12A"): 3}

        movie.tmdb_movie_apply(
            {
                "id": 990030,
                "release_dates": {
                    "results": [
                        {
                            "iso_3166_1": "US",
                            "release_dates": [
                                {"type": 1, "certification": ""},
                                {"type": 3, "certification": "NR"},
                            ],
                        }
                    ]
                },
            }
        )
        db.session.commit()
        assert [c.certification for c in movie.certifications] == ["NR"]


def test_tmdb_strings_fit_their_columns(app):
    """Test that a TMDB value longer than its VARCHAR column fits (#328).

    MariaDB in strict mode refuses the commit of a value that is too long.
    SQLite does not. Thus, the test checks the values against the column
    lengths. A link that is too long is not stored. Text is shortened."""

    long_link = "https://www.peacocktv.com/" + "a" * 200
    with app.app_context():
        movie = make_movie("Long Links", 1985, tmdb_id=990011)
        movie.tmdb_movie_apply(
            {
                "id": 990011,
                "homepage": long_link,
                "tagline": "t" * 500,
                "original_title": "Long Links",
            }
        )
        db.session.commit()
        stored = db.session.get(Movie, movie.id)
        assert stored.tmdb_homepage is None
        assert stored.tmdb_tagline == "t" * Movie.__table__.c.tmdb_tagline.type.length
        assert stored.tmdb_original_title == "Long Links"

        series = make_tv_series("Long Series")
        series.tmdb_tv_apply({"id": 990012, "homepage": long_link, "type": "x" * 40})
        db.session.commit()
        stored = db.session.get(TVSeries, series.id)
        assert stored.tmdb_homepage is None
        assert stored.tmdb_type == "x" * 32

        # A link that fits is stored as it is

        series.tmdb_tv_apply({"id": 990012, "homepage": "https://example.com/show"})
        db.session.commit()
        assert db.session.get(TVSeries, series.id).tmdb_homepage == (
            "https://example.com/show"
        )


def test_a_long_tmdb_title_fits_the_record_title(app):
    """Movie.title is 220 wide, tmdb_title 256 (#383).

    MariaDB in strict mode refuses the commit of a 240-character title.
    SQLite does not. Thus, the test checks the value against the MySQL
    column type."""

    from sqlalchemy.dialects import mysql

    title_type = Movie.__table__.c.title.type
    assert title_type.compile(dialect=mysql.dialect()) == "VARCHAR(220)"
    long_title = "A Very Long Title " * 13 + "End"
    assert len(long_title) == 237
    with app.app_context():
        movie = make_movie("Short Title", 1985, tmdb_id=990013)
        movie.tmdb_movie_apply(
            {"id": 990013, "title": long_title, "release_date": "1985-03-01"}
        )
        db.session.commit()
        stored = db.session.get(Movie, movie.id)
        assert stored.tmdb_title == long_title
        assert len(stored.title) <= title_type.length
        assert long_title.startswith(stored.title)


class _ErrorAnswer:
    """A TMDB response whose raise_for_status raises for its status."""

    def __init__(self, status):
        import requests

        self.status_code = status
        self.response = requests.Response()
        self.response.status_code = status

    def raise_for_status(self):
        import requests

        raise requests.exceptions.HTTPError(
            f"{self.status_code} error", response=self.response
        )


def test_a_tmdb_outage_sends_no_not_found_email(app, monkeypatch):
    """Test a 503 from TMDB during a refresh (#342).

    Only a 404 means that the id does not exist. A 503 must not send the
    "TMDB ID not found" email, and the refresh queues no apply."""

    from app.metadata.tmdb_refresh import refresh_tmdb_info

    sent = []
    monkeypatch.setitem(app.config, "TMDB_API_KEY", "key")
    monkeypatch.setattr("app.email.send_email", lambda *a, **k: sent.append(a))
    monkeypatch.setattr("app.email.render_template", lambda *a, **k: "")
    monkeypatch.setattr(
        "app.metadata.tmdb_apply.tmdb_get", lambda url, **k: _ErrorAnswer(503)
    )
    with app.app_context():
        movie = make_movie("Outage Film", 1999, tmdb_id=990021)
        db.session.commit()
        movie_id = movie.id

    assert refresh_tmdb_info("Movies", movie_id, 990021) is False
    assert sent == []
    assert [
        job
        for job in app.sql_queue.jobs
        if job.func_name == "app.metadata.tmdb_refresh.apply_tmdb_refresh"
    ] == []

    # A 404 still sends the email

    monkeypatch.setattr(
        "app.metadata.tmdb_apply.tmdb_get", lambda url, **k: _ErrorAnswer(404)
    )
    with app.app_context():
        assert db.session.get(Movie, movie_id).tmdb_movie_fetch(990021) is None
    assert len(sent) == 1


def test_a_tv_outage_raises_and_sends_no_not_found_email(app, monkeypatch):
    """The TV fetch treats a 503 as an outage, not as a missing id (#342).

    This is the own hunk of the fix on the TV side. The email path
    without an admin is a test of app/email.py, in test_admin_email."""

    import pytest

    from app.metadata.tmdb_apply import TMDBUnavailable

    sent = []
    monkeypatch.setitem(app.config, "TMDB_API_KEY", "key")
    monkeypatch.setattr("app.email.send_email", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(
        "app.metadata.tmdb_apply.tmdb_get", lambda url, **k: _ErrorAnswer(503)
    )
    with app.app_context():
        series = make_tv_series("Outage Series")
        db.session.commit()
        with pytest.raises(TMDBUnavailable, match="503"):
            series.tmdb_tv_fetch(990023)
    assert sent == []


def _no_answer(failures, error):
    """Return a tmdb_get that raises the error and counts its calls."""

    def get(url, **kwargs):
        failures.append(url)
        raise error

    return get


def test_a_dropped_connection_is_an_outage_with_one_new_try(app, monkeypatch, caplog):
    """A request that gets no answer from TMDB is an outage, not an error.

    The refresh writes 1 warning that names the film and the id. It
    writes no ERROR, sends no email, and queues no apply. A connection
    that drops gets 1 new try."""

    import logging

    import requests

    from app.metadata.tmdb_refresh import refresh_tmdb_info

    sent, calls, waits = [], [], []
    monkeypatch.setitem(app.config, "TMDB_API_KEY", "key")
    monkeypatch.setattr("app.email.send_email", lambda *a, **k: sent.append(a))
    monkeypatch.setattr("app.metadata.tmdb_apply.sleep", waits.append)
    monkeypatch.setattr(
        "app.metadata.tmdb_apply.tmdb_get",
        _no_answer(calls, requests.exceptions.ConnectionError("reset by peer")),
    )
    with app.app_context():
        movie = make_movie("Reset Film", 1999, tmdb_id=990031)
        db.session.commit()
        movie_id = movie.id

    with caplog.at_level(logging.WARNING):
        assert refresh_tmdb_info("Movies", movie_id, 990031) is False

    assert len(calls) == 2 and len(waits) == 1
    assert sent == []
    assert [r.levelname for r in caplog.records] == ["WARNING"]
    text = caplog.records[0].getMessage()
    assert "Reset Film" in text and "id 990031" in text
    assert "ConnectionError" in text
    assert [
        job
        for job in app.sql_queue.jobs
        if job.func_name == "app.metadata.tmdb_refresh.apply_tmdb_refresh"
    ] == []


def test_a_second_try_that_gets_the_answer_gives_the_payload(app, monkeypatch):
    """The new try after a dropped connection returns the body of TMDB."""

    import requests

    class _Answer:
        def raise_for_status(self):
            pass

        def json(self):
            return {"id": 990032, "title": "Second Try"}

    calls = []

    def get(url, **kwargs):
        calls.append(url)
        if len(calls) == 1:
            raise requests.exceptions.ConnectionError("reset by peer")
        return _Answer()

    monkeypatch.setitem(app.config, "TMDB_API_KEY", "key")
    monkeypatch.setattr("app.metadata.tmdb_apply.sleep", lambda seconds: None)
    monkeypatch.setattr("app.metadata.tmdb_apply.tmdb_get", get)
    with app.app_context():
        movie = make_movie("Second Try", 1999, tmdb_id=990032)
        db.session.commit()
        assert movie.tmdb_movie_fetch(990032)["title"] == "Second Try"
    assert len(calls) == 2


def test_a_timeout_is_an_outage_with_no_new_try(app, monkeypatch, caplog):
    """A timeout of the film fetch and of the series fetch raises the outage.

    The request waited already, so it gets no new try. A title search
    that fails is the same outage."""

    import logging

    import pytest
    import requests

    from app.metadata.tmdb_apply import TMDBUnavailable

    sent, calls, waits = [], [], []
    monkeypatch.setitem(app.config, "TMDB_API_KEY", "key")
    monkeypatch.setattr("app.email.send_email", lambda *a, **k: sent.append(a))
    monkeypatch.setattr("app.metadata.tmdb_apply.sleep", waits.append)
    monkeypatch.setattr(
        "app.metadata.tmdb_apply.tmdb_get",
        _no_answer(calls, requests.exceptions.ConnectTimeout("timed out")),
    )
    with app.app_context():
        movie = make_movie("Slow Film", 1999)
        series = make_tv_series("Slow Series")
        db.session.commit()
        with caplog.at_level(logging.WARNING):
            with pytest.raises(TMDBUnavailable, match="id 990033"):
                movie.tmdb_movie_fetch(990033)
            with pytest.raises(TMDBUnavailable, match="id 990034"):
                series.tmdb_tv_fetch(990034)
            with pytest.raises(TMDBUnavailable, match="the title search"):
                movie.tmdb_movie_fetch()
            with pytest.raises(TMDBUnavailable, match="the title search"):
                series.tmdb_tv_fetch()
    assert len(calls) == 4 and waits == []
    assert sent == []
    assert [r.levelname for r in caplog.records] == ["WARNING"] * 4


def test_tv_apply_absent_scalar_keys_keep_stored_values(app):
    """Test that absent scalar keys keep the stored values on the TV side (#252).

    A partial payload must not null a populated column. The id is a
    scalar too: before the fix, tmdb_tv_apply set tmdb_id from the
    payload without a default, so a payload without an id nulled it."""

    with app.app_context():
        series = make_tv_series("Scalar Series", tmdb_id=990006)
        series.tmdb_overview = "A stored overview."
        series.tmdb_poster_path = "/stored.jpg"
        db.session.commit()

        series.tmdb_tv_apply({"poster_path": None})
        db.session.commit()

        assert series.tmdb_id == 990006
        assert series.tmdb_overview == "A stored overview."
        assert series.tmdb_poster_path is None


def test_tv_series_declares_each_column_once():
    """TVSeries declared tmdb_poster_path 2 times. The second one won silently."""

    import inspect
    import re

    source = inspect.getsource(TVSeries)
    names = re.findall(r"^    (\w+) = db\.Column\(", source, re.M)
    assert len(names) == len(set(names)), [n for n in names if names.count(n) > 1]


def test_a_refresh_stamps_date_updated(app):
    """The record pages show "last updated" from date_updated (#465)."""

    with app.app_context():
        movie = make_movie("Stamped Film", 2010)
        series = make_tv_series("Stamped Series")
        db.session.commit()
        assert movie.date_updated is None and series.date_updated is None

        movie.tmdb_movie_apply(
            {"id": 465001, "title": "Stamped Film", "release_date": "2010-05-05"}
        )
        series.tmdb_tv_apply({"id": 465002})
        db.session.commit()
        assert db.session.get(Movie, movie.id).date_updated is not None
        assert db.session.get(TVSeries, series.id).date_updated is not None


def test_a_merge_stamps_the_survivor(app):
    """A merge into an older record changes the survivor (#465)."""

    import json
    import zlib

    from app.metadata.tmdb_refresh import apply_tmdb_refresh
    from tests.factories import make_movie_file

    with app.app_context():
        older = make_movie("Merge Stamp", 2011, tmdb_id=465003)
        newer = make_movie("Merge Stamp Copy", 2011)
        file = make_movie_file(newer, "DVD")
        file.untouched_basename = file.basename
        db.session.commit()
        older_id, newer_id = older.id, newer.id

    payload = zlib.compress(
        json.dumps(
            {"id": 465003, "title": "Merge Stamp", "release_date": "2011-01-01"}
        ).encode("utf-8")
    )
    assert (
        apply_tmdb_refresh("Movies", newer_id, tmdb_id=465003, tmdb_payload=payload)
        is True
    )
    with app.app_context():
        assert db.session.get(Movie, newer_id) is None
        assert db.session.get(Movie, older_id).date_updated is not None


def _payload(tmdb_id, title, date):
    import json
    import zlib

    return zlib.compress(
        json.dumps({"id": tmdb_id, "title": title, "release_date": date}).encode()
    )


def test_a_queued_refresh_does_not_put_an_old_tmdb_id_back(app, monkeypatch):
    """A bulk refresh carries the id that the record had when it was queued (#735).

    A person gave the record an other id before the job ran. The older
    job must not match the film back. Neither the fetch nor the apply
    of the old id runs."""

    from app.models import MOVIES
    from app.metadata.tmdb_refresh import apply_tmdb_refresh, refresh_tmdb_info

    fetched = []
    monkeypatch.setattr(
        Movie, "tmdb_movie_fetch", lambda self, tmdb_id=None: fetched.append(tmdb_id)
    )
    with app.app_context():
        movie = make_movie("Rematched Film", 2016, tmdb_id=735002)
        db.session.commit()
        movie_id = movie.id

    assert refresh_tmdb_info(MOVIES, movie_id, 735001) is False
    assert fetched == []
    assert (
        apply_tmdb_refresh(
            MOVIES,
            movie_id,
            tmdb_id=735001,
            tmdb_payload=_payload(735001, "Wrong Film", "2016-03-03"),
        )
        is False
    )
    with app.app_context():
        movie = db.session.get(Movie, movie_id)
        assert movie.tmdb_id == 735002
        assert movie.title == "Rematched Film"


def test_a_queued_title_search_does_not_replace_an_id_that_came_later(app, monkeypatch):
    """A job for a record with no id searches by the title (#735).

    The record got an id from a person before the job ran. The search
    must not put its first hit there."""

    from app.models import MOVIES
    from app.metadata.tmdb_refresh import apply_tmdb_refresh, refresh_tmdb_info

    fetched = []
    monkeypatch.setattr(
        Movie, "tmdb_movie_fetch", lambda self, tmdb_id=None: fetched.append(tmdb_id)
    )
    with app.app_context():
        movie = make_movie("Matched By Hand", 2018, tmdb_id=735007)
        db.session.commit()
        movie_id = movie.id

    assert refresh_tmdb_info(MOVIES, movie_id, None) is False
    assert fetched == []
    assert (
        apply_tmdb_refresh(
            MOVIES,
            movie_id,
            tmdb_id=None,
            tmdb_payload=_payload(735008, "First Hit", "2018-05-05"),
        )
        is False
    )
    with app.app_context():
        assert db.session.get(Movie, movie_id).tmdb_id == 735007


def test_an_id_that_a_person_typed_still_changes_the_record(app):
    """A rematch is the 1 refresh that gives a record an other TMDB id (#735)."""

    from app.models import MOVIES
    from app.metadata.tmdb_refresh import apply_tmdb_refresh

    with app.app_context():
        movie = make_movie("Wrong Match Film", 2017, tmdb_id=735003)
        db.session.commit()
        movie_id = movie.id

    assert (
        apply_tmdb_refresh(
            MOVIES,
            movie_id,
            tmdb_id=735004,
            tmdb_payload=_payload(735004, "Right Match Film", "2017-04-04"),
            rematch=True,
        )
        is True
    )
    with app.app_context():
        assert db.session.get(Movie, movie_id).tmdb_id == 735004


def test_a_queued_series_refresh_does_not_put_an_old_tmdb_id_back(app):
    """The rule of #735 for a TV series."""

    import json
    import zlib

    from app.models import TV_SHOWS
    from app.metadata.tmdb_refresh import apply_tmdb_refresh

    with app.app_context():
        series = make_tv_series("Rematched Series", tmdb_id=735006)
        db.session.commit()
        series_id = series.id

    payload = zlib.compress(json.dumps({"id": 735005, "name": "Wrong"}).encode())
    assert (
        apply_tmdb_refresh(TV_SHOWS, series_id, tmdb_id=735005, tmdb_payload=payload)
        is False
    )
    with app.app_context():
        assert db.session.get(TVSeries, series_id).tmdb_id == 735006


def test_a_merge_keeps_the_values_that_a_person_set(app):
    """The record that goes has values that the owner typed (#719).

    The survivor takes each value that it does not have. A value of the
    survivor stays."""

    from app.models import RefQuality
    from app.metadata.tmdb_refresh import move_movie_rows

    with app.app_context():
        quality = RefQuality.query.filter_by(quality_title="Bluray-1080p").one()
        old = make_movie(
            "Typed Record",
            2004,
            criterion_disc_owned=True,
            criterion_quality_id=quality.id,
            criterion_set_title="A Box Set",
            criterion_in_print=True,
            shopping_list_exclude=True,
            shopping_cart_priority=3,
        )
        # The Wikidata task writes False for a disc that nobody marked.
        new = make_movie(
            "Older Record",
            2004,
            tmdb_id=901,
            criterion_disc_owned=False,
            criterion_spine_number=77,
            shopping_cart_priority=5,
        )
        db.session.commit()

        move_movie_rows(old.id, new.id)
        db.session.delete(old)
        db.session.commit()

        assert new.criterion_disc_owned is True
        assert new.criterion_quality_id == quality.id
        assert new.criterion_set_title == "A Box Set"
        assert new.criterion_in_print is True
        assert new.shopping_list_exclude is True
        assert new.criterion_spine_number == 77
        assert new.shopping_cart_priority == 5


def test_each_column_of_a_film_has_a_merge_rule():
    """A new column of the Movie record must say what a merge does with it (#719).

    TMDB writes each other tmdb_ column again. The merge carries the
    columns of PERSON_SET_COLUMNS. The columns of NOT_CARRIED belong to
    the record itself, or another step moves them."""

    from app.models import Movie
    from app.metadata.tmdb_refresh import NOT_CARRIED, PERSON_SET_COLUMNS

    # tmdb_ignored is a choice of a person, not a value of TMDB.

    columns = {
        column.name
        for column in Movie.__table__.columns
        if not column.name.startswith("tmdb_") or column.name == "tmdb_ignored"
    }
    assert set(PERSON_SET_COLUMNS) | set(NOT_CARRIED) == columns
    assert not set(PERSON_SET_COLUMNS) & set(NOT_CARRIED)


def test_a_merge_after_a_new_tmdb_id_leaves_the_catalog_values_behind(app):
    """The record that goes was matched to a different film, a Criterion one (#719).

    Its spine, its film id, its set title and its in-print value came
    from the catalog entry of that other film. They do not go to the
    survivor. The values of the disc do."""

    from app.models import RefQuality
    from app.metadata.tmdb_refresh import move_movie_rows

    with app.app_context():
        quality = RefQuality.query.filter_by(quality_title="Bluray-1080p").one()
        old = make_movie(
            "Wrong Match",
            2005,
            criterion_spine_number=55,
            criterion_film_id="Q55",
            criterion_set_title="A Set Of The Other Film",
            criterion_in_print=True,
            criterion_disc_owned=True,
            criterion_quality_id=quality.id,
        )
        new = make_movie("Right Film", 2005, tmdb_id=902)
        db.session.commit()

        move_movie_rows(old.id, new.id)
        db.session.delete(old)
        db.session.commit()

        assert new.criterion_spine_number is None
        assert new.criterion_film_id is None
        assert new.criterion_set_title is None
        assert new.criterion_in_print is None
        assert new.criterion_disc_owned is True
        assert new.criterion_quality_id == quality.id


def test_a_merge_after_a_new_tmdb_id_keeps_a_typed_set_title(app):
    """The record that goes has no catalog entry. A person typed its set title (#719)."""

    from app.metadata.tmdb_refresh import move_movie_rows

    with app.app_context():
        old = make_movie("Bonus Film", 2006, criterion_set_title="A Typed Box Set")
        new = make_movie("Bonus Film Again", 2006, tmdb_id=903)
        db.session.commit()

        move_movie_rows(old.id, new.id)
        db.session.delete(old)
        db.session.commit()

        assert new.criterion_set_title == "A Typed Box Set"


def test_a_refresh_merge_leaves_a_title_and_year_match_of_the_catalog_behind(app):
    """A record with no TMDB id can have the catalog entry of an other film (#729).

    The Wikidata task matches such a record by its title and year. The
    title came from a file name, and a Criterion film has the same one.
    Then a refresh finds the TMDB id, and an older record has that id.
    The spine of the other film must not go to the survivor. This test
    goes through the refresh, which decides what the merge may carry."""

    import json
    import zlib

    from app.metadata.tmdb_refresh import apply_tmdb_refresh

    with app.app_context():
        older = make_movie("Film Of The Id", 2012, tmdb_id=729001)
        newer = make_movie(
            "Name Of A Criterion Film",
            2012,
            criterion_spine_number=729,
            criterion_film_id="Q729",
            criterion_set_title="A Set Of The Other Film",
            criterion_in_print=True,
            criterion_disc_owned=True,
        )
        db.session.commit()
        older_id, newer_id = older.id, newer.id

    payload = zlib.compress(
        json.dumps(
            {"id": 729001, "title": "Film Of The Id", "release_date": "2012-01-01"}
        ).encode("utf-8")
    )
    assert (
        apply_tmdb_refresh("Movies", newer_id, tmdb_id=729001, tmdb_payload=payload)
        is True
    )
    with app.app_context():
        assert db.session.get(Movie, newer_id) is None
        survivor = db.session.get(Movie, older_id)
        assert survivor.criterion_spine_number is None
        assert survivor.criterion_film_id is None
        assert survivor.criterion_set_title is None
        assert survivor.criterion_in_print is None
        assert survivor.criterion_disc_owned is True


def _store_catalog(app, *releases):
    """Put releases with no film id into the stored Criterion catalog."""

    import json

    from app.criterion.criterion_catalog import CRITERION_CACHE_KEY

    app.redis.set(
        CRITERION_CACHE_KEY,
        json.dumps(
            [
                {
                    "spine_number": spine,
                    "tmdb_id": None,
                    "title": title.upper(),
                    "label": title,
                    "year": year,
                    "criterion_film_id": None,
                    "set_title": None,
                }
                for title, year, spine in releases
            ]
        ),
    )


def test_a_merge_carries_a_typed_spine_of_a_record_with_no_tmdb_id(app):
    """The stored catalog gives the title an other spine, or no spine (#729).

    Then a person typed the spine of the record, and it goes to the
    survivor."""

    from app.metadata.tmdb_refresh import move_movie_rows

    with app.app_context():
        _store_catalog(app, ("Typed Spine", 2013, 55), ("An Other Film", 2013, 1200))
        old = make_movie("Typed Spine", 2013, criterion_spine_number=1200)
        new = make_movie("Typed Spine Again", 2013, tmdb_id=729002)
        db.session.commit()

        move_movie_rows(old.id, new.id)
        db.session.delete(old)
        db.session.commit()

        assert new.criterion_spine_number == 1200


def test_a_merge_leaves_a_title_and_year_match_with_no_film_id_behind(app):
    """Some releases of the catalog have no film id (#729).

    A record with no TMDB id got its spine from such a release by its
    title and year. The spine is the spine of the stored catalog. It
    stays behind, as a match with a film id does. A typed set title of
    the record stays behind with it, because it names that release."""

    from app.metadata.tmdb_refresh import move_movie_rows

    with app.app_context():
        _store_catalog(app, ("Catalog Name", 2015, 640))
        old = make_movie(
            "Catalog Name",
            2015,
            criterion_spine_number=640,
            criterion_in_print=True,
            criterion_disc_owned=True,
        )
        new = make_movie("Film Of The Id", 2015, tmdb_id=729005)
        db.session.commit()

        move_movie_rows(old.id, new.id)
        db.session.delete(old)
        db.session.commit()

        assert new.criterion_spine_number is None
        assert new.criterion_in_print is None
        assert new.criterion_disc_owned is True


def test_a_merge_leaves_the_spine_of_an_other_tmdb_id_behind(app):
    """The catalog entry of an other TMDB id can have no film id (#729)."""

    from app.metadata.tmdb_refresh import move_movie_rows

    with app.app_context():
        old = make_movie("Other Id", 2014, tmdb_id=729003, criterion_spine_number=88)
        new = make_movie("Right Id", 2014, tmdb_id=729004)
        db.session.commit()

        move_movie_rows(old.id, new.id)
        db.session.delete(old)
        db.session.commit()

        assert new.criterion_spine_number is None


def test_a_merge_keeps_a_false_that_a_person_set_on_the_survivor(app):
    """Out of print and "not excluded" are values of a person (#719).

    Only the disc-owned False of the Wikidata task gives way."""

    from app.metadata.tmdb_refresh import move_movie_rows

    with app.app_context():
        old = make_movie(
            "Newer Twin",
            2007,
            criterion_in_print=True,
            shopping_list_exclude=True,
            criterion_disc_owned=True,
        )
        new = make_movie(
            "Older Twin",
            2007,
            tmdb_id=904,
            criterion_in_print=False,
            shopping_list_exclude=False,
            criterion_disc_owned=False,
        )
        db.session.commit()

        move_movie_rows(old.id, new.id)
        db.session.delete(old)
        db.session.commit()

        assert new.criterion_in_print is False
        assert new.shopping_list_exclude is False
        assert new.criterion_disc_owned is True


def _series_of_an_old_id(title, tmdb_id):
    """Return a series that has the cast, the links and the fields of a TMDB id."""

    from datetime import date

    from app.models import TMDBCredit, TMDBNetwork, TVCast

    series = make_tv_series(title, tmdb_id=tmdb_id)
    series.tmdb_content_rating = "TV-Y"
    series.tmdb_first_air_date = date(1993, 9, 11)
    series.tvdb_id = 77976
    series.genres.append(TMDBGenre(id=tmdb_id + 10, name="Animation"))
    series.networks.append(TMDBNetwork(id=tmdb_id + 20, name="FOX"))
    db.session.add(TMDBCredit(id=tmdb_id + 30, name="Voice Of The Old Series"))
    db.session.add(TVCast(tv_id=series.id, credit_id=tmdb_id + 30, character="Dog"))
    db.session.commit()
    return series


def test_a_series_with_a_new_tmdb_id_keeps_no_data_of_the_old_id(app):
    """The data of a record comes from the TMDB id that the record has (#780).

    The entry of the new id has no cast, no networks, no rating and no
    date. Thus, an apply that keeps a stored value keeps a value of the
    old series."""

    from app.models import TVCast

    with app.app_context():
        series = _series_of_an_old_id("Rematched Shorts", 780001)
        series.tmdb_tv_apply(
            {
                "id": 780002,
                "name": "Rematched Shorts",
                "genres": [{"id": 780016, "name": "Comedy"}],
                "networks": [],
                "aggregate_credits": {"cast": [], "crew": []},
                "content_ratings": {"results": []},
                "external_ids": {"imdb_id": "tt7800002"},
            }
        )
        db.session.commit()

        stored = db.session.get(TVSeries, series.id)
        assert stored.tmdb_id == 780002
        assert TVCast.query.filter_by(tv_id=stored.id).count() == 0
        assert stored.networks.count() == 0
        assert [genre.name for genre in stored.genres] == ["Comedy"]
        assert stored.tmdb_content_rating is None
        assert stored.tmdb_first_air_date is None
        assert stored.tvdb_id is None
        assert stored.imdb_id == "tt7800002"
        assert stored.tmdb_ignored is False


def test_a_series_refresh_of_the_same_id_keeps_the_stored_rows(app):
    """An empty list of the same TMDB id deletes nothing (#780).

    The rule for a new id must not end the rule for a bad answer."""

    from app.models import TVCast

    with app.app_context():
        series = _series_of_an_old_id("Refreshed Series", 780101)
        series.tmdb_tv_apply(
            {
                "id": 780101,
                "name": "Refreshed Series",
                "genres": [],
                "networks": [],
                "aggregate_credits": {"cast": [], "crew": []},
                "content_ratings": {"results": []},
            }
        )
        db.session.commit()

        stored = db.session.get(TVSeries, series.id)
        assert TVCast.query.filter_by(tv_id=stored.id).count() == 1
        assert [network.name for network in stored.networks] == ["FOX"]
        assert [genre.name for genre in stored.genres] == ["Animation"]
        assert stored.tmdb_content_rating == "TV-Y"
        assert stored.tmdb_first_air_date is not None


def test_a_film_with_a_new_tmdb_id_keeps_no_data_of_the_old_id(app):
    """The rule of #780 for a film.

    The entry of the new id has no keywords, no credits and no release
    date."""

    from datetime import date

    from app.models import MovieCast, TMDBCredit

    with app.app_context():
        movie = make_movie("Wrong Film", 1993, tmdb_id=780201)
        movie.tmdb_release_date = date(1993, 9, 11)
        movie.genres.append(TMDBGenre(id=780211, name="Western"))
        movie.keywords.append(TMDBKeyword(id=780212, name="old keyword"))
        db.session.add(TMDBCredit(id=780213, name="Star Of The Old Film"))
        db.session.add(MovieCast(movie_id=movie.id, credit_id=780213, character="Hero"))
        db.session.commit()

        movie.tmdb_movie_apply(
            {
                "id": 780202,
                "title": "Right Film",
                "genres": [{"id": 780214, "name": "Drama"}],
                "keywords": {"keywords": []},
                "credits": {"cast": [], "crew": []},
            }
        )
        db.session.commit()

        stored = db.session.get(Movie, movie.id)
        assert stored.tmdb_id == 780202
        assert stored.tmdb_title == "Right Film"
        assert MovieCast.query.filter_by(movie_id=stored.id).count() == 0
        assert stored.keywords.count() == 0
        assert [genre.name for genre in stored.genres] == ["Drama"]
        assert stored.tmdb_release_date is None
        assert stored.tmdb_ignored is False


def test_a_typed_id_gives_a_series_only_the_data_of_that_id(app):
    """The refresh task applies the rule of #780 for an id that a person typed."""

    import json
    import zlib

    from app.models import TV_SHOWS, TVCast
    from app.metadata.tmdb_refresh import apply_tmdb_refresh

    with app.app_context():
        series_id = _series_of_an_old_id("Typed Id Series", 780301).id

    payload = zlib.compress(
        json.dumps(
            {
                "id": 780302,
                "name": "Typed Id Series",
                "networks": [],
                "aggregate_credits": {"cast": [], "crew": []},
            }
        ).encode()
    )
    assert (
        apply_tmdb_refresh(
            TV_SHOWS, series_id, tmdb_id=780302, tmdb_payload=payload, rematch=True
        )
        is True
    )
    with app.app_context():
        stored = db.session.get(TVSeries, series_id)
        assert stored.tmdb_id == 780302
        assert TVCast.query.filter_by(tv_id=series_id).count() == 0
        assert stored.networks.count() == 0
        assert stored.tmdb_ignored is False


def _creator_payload(tmdb_id, creators, crew):
    """Return a series payload with a creator list and a crew list."""

    return {
        "id": tmdb_id,
        "name": "Created Series",
        "created_by": [
            {"id": person_id, "name": name, "profile_path": f"/{person_id}.jpg"}
            for person_id, name in creators
        ],
        "aggregate_credits": {
            "cast": [],
            "crew": [
                {
                    "id": person_id,
                    "name": name,
                    "department": department,
                    "jobs": [{"job": job, "episode_count": 3}],
                }
                for person_id, name, department, job in crew
            ],
        },
    }


def _crew_rows(series_id):
    from app.models import TVCrew

    return sorted(
        (row.credit_id, row.department, row.job)
        for row in TVCrew.query.filter_by(tv_id=series_id)
    )


def test_a_series_apply_stores_the_creators(app):
    """The creators of a series come from the created_by list of TMDB.

    TMDB does not list a creator in the crew of the series. Thus, a
    creator gets a crew row of the department Creator. A person in
    the list 2 times gets 1 row."""

    from app.models import TMDBCredit

    with app.app_context():
        series = make_tv_series("Created Series", tmdb_id=790001)
        db.session.commit()
        series.tmdb_tv_apply(
            _creator_payload(
                790001,
                [(790011, "First Creator"), (790011, "First Creator")],
                [(790012, "Staff Writer", "Writing", "Writer")],
            )
        )
        db.session.commit()

        assert _crew_rows(series.id) == [
            (790011, "Creator", "Creator"),
            (790012, "Writing", "Writer"),
        ]
        assert db.session.get(TMDBCredit, 790011).name == "First Creator"


def test_a_new_creator_list_replaces_the_stored_creators(app):
    """A list with entries replaces the creators and keeps the other crew rows."""

    with app.app_context():
        series = make_tv_series("Recreated Series", tmdb_id=790101)
        db.session.commit()
        crew = [(790112, "Staff Writer", "Writing", "Writer")]
        series.tmdb_tv_apply(_creator_payload(790101, [(790111, "Old Creator")], crew))
        db.session.commit()
        series.tmdb_tv_apply(_creator_payload(790101, [(790113, "New Creator")], crew))
        db.session.commit()

        assert _crew_rows(series.id) == [
            (790112, "Writing", "Writer"),
            (790113, "Creator", "Creator"),
        ]


def test_an_empty_creator_list_keeps_the_stored_creators(app):
    """The creators have the rule of each list: an empty list deletes nothing.

    The crew of the same payload is replaced. The creators stay. A
    payload with no created_by key keeps them too."""

    with app.app_context():
        series = make_tv_series("Glitched Creators", tmdb_id=790201)
        db.session.commit()
        series.tmdb_tv_apply(
            _creator_payload(
                790201,
                [(790211, "Kept Creator")],
                [(790212, "Old Writer", "Writing", "Writer")],
            )
        )
        db.session.commit()

        series.tmdb_tv_apply(
            _creator_payload(790201, [], [(790213, "New Writer", "Writing", "Writer")])
        )
        db.session.commit()
        assert _crew_rows(series.id) == [
            (790211, "Creator", "Creator"),
            (790213, "Writing", "Writer"),
        ]

        partial = _creator_payload(790201, [], [])
        del partial["created_by"]
        series.tmdb_tv_apply(partial)
        db.session.commit()
        assert (790211, "Creator", "Creator") in _crew_rows(series.id)


def test_an_empty_crew_list_keeps_the_crew_and_takes_the_new_creators(app):
    """The crew rule does not count the creators, and it does not delete them.

    A series with creators and no other crew still takes a crew list.
    An empty crew list keeps the stored crew, and the creators of the
    same payload still replace the stored creators."""

    with app.app_context():
        series = make_tv_series("Creators First", tmdb_id=790301)
        db.session.commit()
        series.tmdb_tv_apply(_creator_payload(790301, [(790311, "Creator A")], []))
        db.session.commit()
        assert _crew_rows(series.id) == [(790311, "Creator", "Creator")]

        series.tmdb_tv_apply(
            _creator_payload(
                790301,
                [(790311, "Creator A")],
                [(790312, "Staff Writer", "Writing", "Writer")],
            )
        )
        db.session.commit()
        series.tmdb_tv_apply(_creator_payload(790301, [(790313, "Creator B")], []))
        db.session.commit()
        assert _crew_rows(series.id) == [
            (790312, "Writing", "Writer"),
            (790313, "Creator", "Creator"),
        ]


def test_a_creator_write_invalidates_the_people_ranking(app):
    """The people ranking counts the creators. Thus, a new list clears it."""

    from app.metadata.tmdb_apply import PEOPLE_RANKING_KEY

    with app.app_context():
        series = make_tv_series("Ranked Creators", tmdb_id=790401)
        db.session.commit()
        for role in ("cast", "crew", "all"):
            app.redis.set(PEOPLE_RANKING_KEY.format(role=role), "[]")
        payload = _creator_payload(790401, [(790411, "Ranked Creator")], [])
        del payload["aggregate_credits"]
        series.tmdb_tv_apply(payload)
        db.session.commit()
        assert _crew_rows(series.id) == [(790411, "Creator", "Creator")]

    for role in ("cast", "crew", "all"):
        assert app.redis.get(PEOPLE_RANKING_KEY.format(role=role)) is None
