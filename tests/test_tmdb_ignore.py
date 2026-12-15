"""Test how Fitzflix detaches a record from TMDB (#207).

A NULL tmdb_id means "not matched yet". Each refresh path answers it
with a title search. tmdb_ignored means "TMDB has nothing to match".
Each refresh path must leave that record alone. These tests pin both
halves. The clear methods empty the record. Afterwards, the refresh
pair, the nightly sweep, and the bulk refresh all decline the record.
"""

from datetime import datetime

from app import db
from app.models import (
    Movie,
    MovieCast,
    MovieCrew,
    TMDBCredit,
    TMDBGenre,
    TVCast,
    TVSeries,
)

from tests.factories import make_movie, make_movie_file, make_tv_series
from tests.conftest import csrf_token_from


def enriched_movie():
    """Return a film with the full set of TMDB enrichment."""

    movie = make_movie(
        "Pompeii The Last Day",
        2003,
        tmdb_id=40222,
        imdb_id="tt0369838",
        tmdb_title="Pompeii: The Last Day",
        tmdb_overview="A dramatization.",
        tmdb_poster_path="/poster.jpg",
        tmdb_runtime=49,
        tmdb_status="Released",
        tmdb_vote_average=6.5,
        tmdb_data_as_of=datetime(2020, 9, 25),
    )
    credit = TMDBCredit(id=99001, name="Tim Pigott-Smith")
    genre = TMDBGenre(id=99, name="Docudrama")
    db.session.add_all([credit, genre])
    db.session.flush()
    db.session.add(
        MovieCast(movie_id=movie.id, credit_id=credit.id, character="Narrator")
    )
    db.session.add(
        MovieCrew(
            movie_id=movie.id,
            credit_id=credit.id,
            department="Directing",
            job="Director",
        )
    )
    movie.genres.append(genre)
    db.session.flush()
    return movie


def enriched_series():
    """Return a series with TMDB enrichment, cast, and stored episodes."""

    series = make_tv_series(
        "Rifftrax",
        tmdb_id=110230,
        imdb_id="tt1234567",
        tvdb_id=4242,
        tmdb_name="Rifftrax",
        tmdb_overview="Riffing.",
        tmdb_in_production=True,
        tmdb_status="Returning Series",
        tmdb_content_rating="TV-14",
        tmdb_data_as_of=datetime(2020, 9, 25),
    )
    credit = TMDBCredit(id=99002, name="Michael J. Nelson")
    db.session.add(credit)
    db.session.flush()
    db.session.add(TVCast(tv_id=series.id, credit_id=credit.id, character="Himself"))
    db.session.flush()
    return series


def test_movie_clear_empties_every_tmdb_field_and_association(app):
    with app.app_context():
        movie = enriched_movie()
        movie_id = movie.id
        movie.tmdb_movie_clear()
        db.session.commit()
        db.session.expire_all()

        stored = db.session.get(Movie, movie_id)
        assert stored.tmdb_id is None
        assert stored.imdb_id is None
        assert stored.tmdb_title is None
        assert stored.tmdb_overview is None
        assert stored.tmdb_poster_path is None
        assert stored.tmdb_runtime is None
        assert stored.tmdb_status is None
        assert stored.tmdb_vote_average is None
        assert stored.tmdb_data_as_of is None
        assert stored.tmdb_ignored is True

        assert stored.genres.count() == 0
        assert MovieCast.query.filter_by(movie_id=movie_id).count() == 0
        assert MovieCrew.query.filter_by(movie_id=movie_id).count() == 0

        # TMDB cannot take away the library identity of the film

        assert stored.title == "Pompeii The Last Day"
        assert stored.year == 2003


def test_tv_clear_empties_fields_cast_and_episodes(app):
    with app.app_context():
        series = enriched_series()
        series_id = series.id
        series.tmdb_tv_clear()
        db.session.commit()
        db.session.expire_all()

        stored = db.session.get(TVSeries, series_id)
        assert stored.tmdb_id is None
        assert stored.imdb_id is None
        assert stored.tvdb_id is None
        assert stored.tmdb_name is None
        assert stored.tmdb_overview is None
        assert stored.tmdb_in_production is None
        assert stored.tmdb_status is None
        assert stored.tmdb_content_rating is None
        assert stored.tmdb_data_as_of is None
        assert stored.tmdb_ignored is True

        assert TVCast.query.filter_by(tv_id=series_id).count() == 0
        assert stored.title == "Rifftrax"


def test_refresh_declines_an_ignored_movie(app):
    from app.metadata.tmdb_refresh import refresh_tmdb_info

    with app.app_context():
        movie = make_movie("1982 Glenn", 1982, tmdb_ignored=True)
        db.session.commit()
        movie_id = movie.id

    assert refresh_tmdb_info("Movies", movie_id) is False
    assert app.sql_queue.count == 0


def test_refresh_declines_an_ignored_series(app):
    from app.metadata.tmdb_refresh import refresh_tmdb_info

    with app.app_context():
        series = make_tv_series("Baltimore Orioles", tmdb_ignored=True)
        db.session.commit()
        series_id = series.id

    assert refresh_tmdb_info("TV Shows", series_id) is False
    assert app.sql_queue.count == 0


def test_apply_discards_a_payload_for_a_record_ignored_since_the_fetch(app):
    """Discard the payload of a refresh that was in flight during the detach.

    The refresh must not write the payload that it fetched."""

    import json
    import zlib

    from app.metadata.tmdb_refresh import apply_tmdb_refresh

    with app.app_context():
        series = make_tv_series("Comedy Central Stand Up Specials")
        series_id = series.id
        db.session.commit()

    payload = zlib.compress(
        json.dumps({"id": 53361, "name": "Some Other Show"}).encode("utf-8")
    )

    with app.app_context():
        db.session.get(TVSeries, series_id).tmdb_ignored = True
        db.session.commit()

    assert (
        apply_tmdb_refresh(
            library="TV Shows", id=series_id, tmdb_id=53361, tmdb_payload=payload
        )
        is False
    )

    with app.app_context():
        stored = db.session.get(TVSeries, series_id)
        assert stored.tmdb_id is None
        assert stored.tmdb_name is None


def test_nightly_sweep_skips_ignored_series(app):
    from app.metadata.tmdb_refresh import refresh_in_production_tv

    with app.app_context():
        make_tv_series("Star Trek", tmdb_id=253, tmdb_in_production=True)

        # The sweep excludes an ignored series that still has an id. It
        # uses the flag alone, not only the NULL

        make_tv_series(
            "Private Snafu", tmdb_id=999999, tmdb_in_production=True, tmdb_ignored=True
        )
        db.session.commit()

    assert refresh_in_production_tv() == 1
    assert [job.args[2] for job in app.request_queue.jobs] == [253]


def test_bulk_refresh_leaves_ignored_records_alone(app, admin_client):
    with app.app_context():
        make_movie("Jaws", 1975, tmdb_id=578)
        make_movie("1984 Wisconsin", 1984, tmdb_ignored=True)
        make_tv_series("Star Trek", tmdb_id=253)
        make_tv_series("Washington Capitals", tmdb_ignored=True)
        db.session.commit()

    page = admin_client.get("/maintenance").get_data(as_text=True)
    admin_client.post(
        "/maintenance",
        data={
            "csrf_token": csrf_token_from(page),
            "tmdb_refresh": "Refresh TMDB Info",
        },
        follow_redirects=True,
    )

    queued = [
        job.args
        for job in app.request_queue.jobs
        if job.func_name == "app.metadata.tmdb_refresh.refresh_tmdb_info"
    ]
    assert sorted(job[0] for job in queued) == ["Movies", "TV Shows"]
    assert {job[2] for job in queued} == {578, 253}


def test_blank_lookup_on_a_matched_series_is_refused(app, admin_client):
    """Refuse a blank lookup on a matched series.

    This is the #207 report. A cleared id field ran a title search. It
    pointed the series at the first result."""

    with app.app_context():
        series = make_tv_series("Rifftrax", tmdb_id=110230)
        db.session.commit()
        series_id = series.id

    page = admin_client.get(f"/tv/{series_id}").get_data(as_text=True)
    response = admin_client.post(
        f"/tv/{series_id}/tmdb",
        data={
            "csrf_token": csrf_token_from(page),
            "tmdb_id": "",
            "lookup_submit": "Refresh TMDB Data",
        },
        follow_redirects=True,
    )

    assert "Remove TMDB ID" in response.get_data(as_text=True)
    assert app.sql_queue.count == 0

    with app.app_context():
        assert db.session.get(TVSeries, series_id).tmdb_id == 110230


def test_remove_button_detaches_the_series(app, admin_client):
    with app.app_context():
        series = enriched_series()
        db.session.commit()
        series_id = series.id

    page = admin_client.get(f"/tv/{series_id}").get_data(as_text=True)
    response = admin_client.post(
        f"/tv/{series_id}/tmdb",
        data={
            "csrf_token": csrf_token_from(page),
            "remove_submit": "Remove TMDB ID",
        },
        follow_redirects=True,
    )

    assert "Removed the TMDB ID" in response.get_data(as_text=True)

    with app.app_context():
        stored = db.session.get(TVSeries, series_id)
        assert stored.tmdb_id is None
        assert stored.tmdb_ignored is True


def test_entering_an_id_by_hand_reattaches_an_ignored_series(
    app, admin_client, monkeypatch
):
    from app.main import movie_pages

    # The route waits 10 seconds for the refresh job. No worker runs in
    # the suite. Thus, the job never completes.

    monkeypatch.setattr(movie_pages.time, "sleep", lambda seconds: None)

    with app.app_context():
        series = make_tv_series("Rifftrax", tmdb_ignored=True)
        db.session.commit()
        series_id = series.id

    page = admin_client.get(f"/tv/{series_id}").get_data(as_text=True)
    admin_client.post(
        f"/tv/{series_id}/tmdb",
        data={
            "csrf_token": csrf_token_from(page),
            "tmdb_id": "110230",
            "lookup_submit": "Refresh TMDB Data",
        },
        follow_redirects=True,
    )

    # The flag stays until a payload for the id applies (#514)

    with app.app_context():
        assert db.session.get(TVSeries, series_id).tmdb_ignored is True

    jobs = [
        job
        for job in app.sql_queue.jobs
        if job.func_name == "app.metadata.tmdb_refresh.refresh_tmdb_info"
    ]
    assert jobs and jobs[0].args == ("TV Shows", series_id, 110230)
    assert jobs[0].kwargs["rematch"] is True


def _run_rematch(app, monkeypatch, series_id, payload):
    """Run both phases of a hand-entered id refresh with a fake fetch."""

    from app.models import TVSeries as Series
    from app.metadata.tmdb_refresh import apply_tmdb_refresh, refresh_tmdb_info

    monkeypatch.setattr(Series, "tmdb_tv_fetch", lambda self, tmdb_id=None: payload)
    result = refresh_tmdb_info("TV Shows", series_id, 110230, rematch=True)
    applies = [
        job
        for job in app.sql_queue.jobs
        if job.func_name == "app.metadata.tmdb_refresh.apply_tmdb_refresh"
    ]
    assert len(applies) == 1
    apply_tmdb_refresh(**applies[0].kwargs)
    return result


def test_a_hand_entered_id_with_data_reattaches_the_series(app, monkeypatch):
    """The apply of a payload clears the detachment (#514)."""

    with app.app_context():
        series = make_tv_series("Rifftrax", tmdb_ignored=True)
        db.session.commit()
        series_id = series.id

    payload = {"id": 110230, "name": "RiffTrax", "status": "Returning Series"}
    assert _run_rematch(app, monkeypatch, series_id, payload) is True
    with app.app_context():
        stored = db.session.get(TVSeries, series_id)
        assert stored.tmdb_ignored is False
        assert stored.tmdb_id == 110230


def test_a_hand_entered_id_with_no_match_stays_detached(app, monkeypatch):
    """A mistyped id leaves the detachment in place (#514).

    Before, the route cleared the flag before the fetch. Then the triage
    page and a later blank refresh treated the record as unmatched."""

    from app.metadata.tmdb_refresh import TMDB_NO_MATCH

    with app.app_context():
        series = make_tv_series("Rifftrax", tmdb_ignored=True)
        db.session.commit()
        series_id = series.id

    assert _run_rematch(app, monkeypatch, series_id, None) == TMDB_NO_MATCH
    with app.app_context():
        stored = db.session.get(TVSeries, series_id)
        assert stored.tmdb_ignored is True
        assert stored.tmdb_id is None


def test_a_failed_interactive_fetch_flashes_a_failure(app, admin_client, monkeypatch):
    """A fetch that returns False is a failure, not a refresh in flight (#514)."""

    from app.main import movie_pages

    monkeypatch.setattr(movie_pages, "_wait_for_refresh", lambda job: False)
    with app.app_context():
        series = make_tv_series("Rifftrax", tmdb_id=110230)
        db.session.commit()
        series_id = series.id

    page = admin_client.get(f"/tv/{series_id}").get_data(as_text=True)
    response = admin_client.post(
        f"/tv/{series_id}/tmdb",
        data={
            "csrf_token": csrf_token_from(page),
            "tmdb_id": "110230",
            "lookup_submit": "Refresh TMDB Data",
        },
        follow_redirects=True,
    )
    text = response.get_data(as_text=True)
    assert "could not get TMDB data for &#39;Rifftrax&#39;" in text
    assert "is refreshing TMDB data" not in text


def test_the_wait_reads_a_failed_job_as_false(app):
    """A refresh job that raised returns False at once (#514)."""

    from app.main.movie_pages import _wait_for_refresh

    class FailedJob:
        def get_status(self, refresh=True):
            return "failed"

        def return_value(self, refresh=False):
            raise AssertionError("a failed job has no return value")

    assert _wait_for_refresh(FailedJob()) is False


def test_tv_clear_invalidates_the_people_ranking(app):
    """Invalidate the /people ranking when a series is detached.

    The detach deletes the TVCast and TVCrew rows of the series. The
    /people rankings aggregate the TV credits too. Thus, the cached
    rankings must go. The movie clear already deletes them the same
    way."""

    from app.metadata.tmdb_apply import PEOPLE_RANKING_KEY

    with app.app_context():
        series = enriched_series()
        db.session.commit()
        for role in ("cast", "crew", "all"):
            app.redis.set(PEOPLE_RANKING_KEY.format(role=role), "[]")
        series.tmdb_tv_clear()
        db.session.commit()

    for role in ("cast", "crew", "all"):
        assert app.redis.get(PEOPLE_RANKING_KEY.format(role=role)) is None


def test_blank_lookup_on_a_detached_series_stays_detached(app, admin_client):
    """Keep a detached series detached after a blank lookup.

    A detached record has a NULL tmdb_id. Thus, the matched-record guard
    alone let a blank refresh clear tmdb_ignored. Then it ran the title
    search that the detach was meant to prevent. Only an id entered by
    hand clears the flag."""

    with app.app_context():
        series = make_tv_series("Home Movies Reel", tmdb_ignored=True)
        db.session.commit()
        series_id = series.id

    page = admin_client.get(f"/tv/{series_id}").get_data(as_text=True)
    response = admin_client.post(
        f"/tv/{series_id}/tmdb",
        data={
            "csrf_token": csrf_token_from(page),
            "tmdb_id": "",
            "lookup_submit": "Refresh TMDB Data",
        },
        follow_redirects=True,
    )

    assert "Enter a TMDB ID to refresh this series" in response.get_data(as_text=True)
    assert app.sql_queue.count == 0

    with app.app_context():
        assert db.session.get(TVSeries, series_id).tmdb_ignored is True


def test_blank_lookup_on_a_detached_movie_stays_detached(app, admin_client):
    """Test the copy of the same guard in the movie route."""

    with app.app_context():
        movie = make_movie("Family Reunion Tape", 1994, tmdb_ignored=True)
        make_movie_file(movie, "DVD")
        db.session.commit()
        movie_id = movie.id

    page = admin_client.get(f"/movie/{movie_id}").get_data(as_text=True)
    response = admin_client.post(
        f"/movie/{movie_id}/tmdb",
        data={
            "csrf_token": csrf_token_from(page),
            "tmdb_id": "",
            "lookup_submit": "Refresh TMDB Data",
        },
        follow_redirects=True,
    )

    assert "Enter a TMDB ID to refresh this movie" in response.get_data(as_text=True)
    assert app.sql_queue.count == 0

    with app.app_context():
        assert db.session.get(Movie, movie_id).tmdb_ignored is True


def test_movie_data_section_is_admin_only(app, admin_client, user_client):
    """Show the Movie Data section to admins only (#186 follow-up).

    The Movie Data forms are admin tools. The section does not render
    for regular users. The server rejects hand-made posts. It does not
    touch the record."""

    with app.app_context():
        movie = make_movie("Members Film", 1988, tmdb_id=41414)
        make_movie_file(movie, "DVD")
        db.session.commit()
        movie_id = movie.id

    page = user_client.get(f"/movie/{movie_id}").get_data(as_text=True)
    assert "Movie Data" not in page
    assert "lookup_submit" not in page
    assert "remove_submit" not in page
    assert "criterion_submit" not in page
    assert f"/movie/{movie_id}/poster" not in page

    admin_page = admin_client.get(f"/movie/{movie_id}").get_data(as_text=True)
    assert "Movie Data" in admin_page
    assert "lookup_submit" in admin_page

    for action, tampered in (
        ("tmdb", {"tmdb_id": "999", "lookup_submit": "Refresh TMDB Data"}),
        ("tmdb", {"remove_submit": "Remove TMDB ID"}),
        (
            "criterion",
            {
                "spine_number": "7",
                "quality": "1",
                "criterion_submit": "Update Criterion Info",
            },
        ),
    ):
        response = user_client.post(
            f"/movie/{movie_id}/{action}",
            data={"csrf_token": csrf_token_from(page), **tampered},
            follow_redirects=True,
        )
        assert "admin" in response.get_data(as_text=True)
    assert app.sql_queue.count == 0

    with app.app_context():
        stored = db.session.get(Movie, movie_id)
        assert stored.tmdb_id == 41414
        assert stored.criterion_spine_number is None


def test_fileless_record_locks_its_tmdb_id(app, admin_client, monkeypatch):
    """Lock the TMDB id of a record that has no local files.

    Such a record mirrors its TMDB entry. Admins see the id read-only,
    with a refresh-only button. There is no re-point and no detach. The
    route ignores a smuggled id in the post. Thus, the diary rows stay on
    the film that they were logged against."""

    from app.main import movie_pages

    monkeypatch.setattr(movie_pages.time, "sleep", lambda seconds: None)

    with app.app_context():
        movie = make_movie("Logged Only Film", 2001, tmdb_id=52520)
        db.session.commit()
        movie_id = movie.id

    page = admin_client.get(f"/movie/{movie_id}").get_data(as_text=True)
    assert "TMDB ID: 52520" in page
    assert 'name="tmdb_id"' not in page
    assert "Remove TMDB ID" not in page
    assert f"/movie/{movie_id}/poster" not in page
    assert "Refresh TMDB Data" in page
    assert "criterion_submit" in page  # the Criterion form stays

    response = admin_client.post(
        f"/movie/{movie_id}/tmdb",
        data={
            "csrf_token": csrf_token_from(page),
            "tmdb_id": "999",
            "lookup_submit": "Refresh TMDB Data",
        },
    )
    assert response.status_code == 302

    jobs = [
        job
        for job in app.sql_queue.jobs
        if job.func_name == "app.metadata.tmdb_refresh.refresh_tmdb_info"
    ]
    assert jobs and jobs[0].args == ("Movies", movie_id, 52520)

    with app.app_context():
        assert db.session.get(Movie, movie_id).tmdb_id == 52520


def test_fileless_record_refuses_detach(app, admin_client):
    """Refuse to detach a file-less record, even for an admin.

    The record has nothing behind it but its TMDB mirror. Thus,
    tmdb_movie_clear would leave an empty husk."""

    with app.app_context():
        movie = make_movie("Logged Only Film", 2001, tmdb_id=52520)
        db.session.commit()
        movie_id = movie.id

    page = admin_client.get(f"/movie/{movie_id}").get_data(as_text=True)
    response = admin_client.post(
        f"/movie/{movie_id}/tmdb",
        data={
            "csrf_token": csrf_token_from(page),
            "remove_submit": "Remove TMDB ID",
        },
        follow_redirects=True,
    )
    assert "mirrors TMDB" in response.get_data(as_text=True)

    with app.app_context():
        stored = db.session.get(Movie, movie_id)
        assert stored.tmdb_id == 52520
        assert stored.tmdb_ignored is not True


def test_a_fileless_record_with_a_deleted_id_can_change(app, admin_client, monkeypatch):
    """An admin can replace or remove an id that TMDB deleted.

    The record has no local files. After the removal, the form stays.
    Thus, an admin can enter a new id later."""

    from app.main import movie_pages
    from app.metadata.tmdb_apply import TMDB_MOVIE_MISSING_KEY

    monkeypatch.setattr(movie_pages.time, "sleep", lambda seconds: None)
    with app.app_context():
        app.redis.set(TMDB_MOVIE_MISSING_KEY.format(tmdb_id=52521), 1)
        movie = make_movie("Deleted Entry Film", 2001, tmdb_id=52521)
        db.session.commit()
        movie_id = movie.id

    def post(**data):
        page = admin_client.get(f"/movie/{movie_id}").get_data(as_text=True)
        assert 'name="tmdb_id"' in page
        return admin_client.post(
            f"/movie/{movie_id}/tmdb",
            data={"csrf_token": csrf_token_from(page), **data},
            follow_redirects=True,
        )

    def job_args():
        return [
            job.args
            for job in app.sql_queue.jobs
            if job.func_name == "app.metadata.tmdb_refresh.refresh_tmdb_info"
        ]

    post(tmdb_id="52522", lookup_submit="Refresh TMDB Data")
    assert job_args() == [("Movies", movie_id, 52522)]
    app.sql_queue.empty()

    response = post(remove_submit="Remove TMDB ID")
    assert "Removed the TMDB ID" in response.get_data(as_text=True)
    with app.app_context():
        stored = db.session.get(Movie, movie_id)
        assert (stored.tmdb_id, stored.tmdb_ignored) == (None, True)

    post(tmdb_id="52523", lookup_submit="Refresh TMDB Data")
    assert job_args() == [("Movies", movie_id, 52523)]


def test_tv_management_forms_are_admin_only(app, admin_client, user_client):
    """Show the management forms of the TV page to admins only.

    The forms are transcode, restore, delete, and the TMDB pair. They
    are admin tools, like the Movie Data section of the movie page. They
    are hidden from regular users. Each branch rejects a hand-made post
    on the server before it touches anything."""

    from tests.factories import make_tv_file

    with app.app_context():
        series = make_tv_series("Members Show", tmdb_id=110230)
        make_tv_file(series, 1, 1, "DVD")
        db.session.commit()
        series_id = series.id

    page = user_client.get(f"/tv/{series_id}").get_data(as_text=True)
    for control in (
        "lookup_submit",
        "remove_submit",
        "series_restore_submit",
        "delete_submit",
    ):
        assert control not in page, control
    assert "Seasons" in page  # the consumer-facing controls stay

    admin_page = admin_client.get(f"/tv/{series_id}").get_data(as_text=True)
    for control in (
        "lookup_submit",
        "remove_submit",
        "series_restore_submit",
        "delete_submit",
    ):
        assert control in admin_page, control

    # The gated page has no forms for a regular user. Thus, the test gets
    # the session-wide csrf token from a page that still has one

    token = csrf_token_from(user_client.get("/profile").get_data(as_text=True))
    for action, tampered in (
        ("tmdb", {"tmdb_id": "999", "lookup_submit": "Refresh TMDB Data"}),
        ("tmdb", {"remove_submit": "Remove TMDB ID"}),
        ("restore", {"password": "hunter2", "series_restore_submit": "Bulk restore"}),
        ("delete", {"delete_submit": "Delete Series"}),
    ):
        response = user_client.post(
            f"/tv/{series_id}/{action}",
            data={"csrf_token": token, **tampered},
            follow_redirects=True,
        )
        assert "admin" in response.get_data(as_text=True), tampered

    assert app.sql_queue.count == 0
    assert app.transcode_queue.count == 0
    assert app.request_queue.count == 0

    with app.app_context():
        stored = db.session.get(TVSeries, series_id)
        assert stored is not None  # the delete never ran
        assert stored.tmdb_id == 110230


def test_file_pages_are_admin_only(app, admin_client, user_client):
    """Show the file pages to admins only (#186 follow-up).

    The file management surfaces are whole-page admin tools. They are
    the /file pages, the per-movie and library-wide file listings, and
    the file poster picker. The season page stays open for its episode
    listing. But its restore form and its file links are for the admin.
    The server rejects a stray restore post."""

    from tests.factories import make_movie_file, make_tv_file

    with app.app_context():
        movie = make_movie("Filed Film", 1991, tmdb_id=222333)
        movie_file = make_movie_file(movie, "DVD")
        series = make_tv_series("Filed Show", tmdb_id=333444)
        tv_file = make_tv_file(series, 1, 1, "DVD")
        db.session.commit()
        movie_id = movie.id
        file_id = movie_file.id
        series_id = series.id
        tv_file_id = tv_file.id

    for path in (
        f"/file/{file_id}",
        f"/movie/{movie_id}/files",
        "/library/files",
        f"/file/{file_id}/poster",
    ):
        response = user_client.get(path)
        assert response.status_code == 302, path
        assert response.headers["Location"].endswith("/index"), path
        assert admin_client.get(path).status_code == 200, path

    page = user_client.get(f"/tv/{series_id}/1").get_data(as_text=True)
    assert "season_restore_submit" not in page
    assert f"/file/{tv_file_id}" not in page
    assert "Filed Show" in page  # the episode listing itself stays

    admin_page = admin_client.get(f"/tv/{series_id}/1").get_data(as_text=True)
    assert "season_restore_submit" in admin_page
    assert f"/file/{tv_file_id}" in admin_page

    token = csrf_token_from(user_client.get("/profile").get_data(as_text=True))
    response = user_client.post(
        f"/tv/{series_id}/1/restore",
        data={
            "csrf_token": token,
            "password": "hunter2",
            "season_restore_submit": "Bulk restore",
        },
        follow_redirects=True,
    )
    assert "admin" in response.get_data(as_text=True)
    assert app.request_queue.count == 0

    # The consumer doors to the file surfaces close too. There is no Files
    # button on the movie page. There is no Files entry in the Library
    # dropdown of the nav

    movie_page = user_client.get(f"/movie/{movie_id}").get_data(as_text=True)
    assert f"/movie/{movie_id}/files" not in movie_page
    assert "/library/files" not in movie_page
    admin_movie_page = admin_client.get(f"/movie/{movie_id}").get_data(as_text=True)
    assert f"/movie/{movie_id}/files" in admin_movie_page
    assert "/library/files" in admin_movie_page


def test_a_lock_busy_movie_rematch_keeps_the_hand_entered_id(app):
    """The lock-busy retry of a detached movie carries rematch (#560).

    Before, the retry dropped rematch. Then it found the record detached
    and discarded the payload of the hand-entered id."""

    import json
    import zlib

    from app.metadata.tmdb_refresh import _movie_refresh_lock_resources
    from app.metadata.tmdb_refresh import apply_tmdb_refresh
    from tests.test_scheduling import scheduled_jobs

    payload = zlib.compress(
        json.dumps({"id": 40222, "title": "Pompeii: The Last Day"}).encode("utf-8")
    )
    with app.app_context():
        movie = make_movie("Pompeii The Last Day", 2003, tmdb_ignored=True)
        db.session.commit()
        movie_id = movie.id
        (resource,) = _movie_refresh_lock_resources(movie)
        lock = app.lock_manager.lock(resource, 60000)
        assert lock
        try:
            assert (
                apply_tmdb_refresh(
                    "Movies",
                    movie_id,
                    tmdb_id=40222,
                    tmdb_payload=payload,
                    rematch=True,
                )
                is False
            )
        finally:
            app.lock_manager.unlock(lock)

        (retry,) = [
            job
            for job in scheduled_jobs(app.sql_queue)
            if job.func_name == "app.metadata.tmdb_refresh.apply_tmdb_refresh"
        ]
        assert retry.kwargs["rematch"] is True
        assert apply_tmdb_refresh(**retry.kwargs) is True
        db.session.expire_all()
        stored = db.session.get(Movie, movie_id)
        assert stored.tmdb_ignored is False
        assert stored.tmdb_id == 40222
