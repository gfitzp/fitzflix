"""Test the TMDB change-driven refresh sweep.

These tests cover the change-feed enumeration, the library
intersection, the ended/canceled TV filter, and the advance/hold
semantics of the watermark."""

from datetime import datetime, timedelta, timezone

from tests.factories import make_movie, make_tv_series
from tests.test_leaving_criterion import FakeResponse


def changes_page(ids, total_pages=1):
    return FakeResponse(
        payload={
            "results": [{"id": i, "adult": False} for i in ids],
            "page": 1,
            "total_pages": total_pages,
            "total_results": len(ids),
        }
    )


def sweep_with_feeds(app, monkeypatch, movie_pages=None, tv_pages=None):
    """Run the sweep against canned change feeds.

    The page lists are per media type. The fake serves the same pages
    for every day slice. The id sets remove the duplicates. Return
    (result, requests seen)."""

    import app.metadata.tmdb_changes as tc

    monkeypatch.setitem(app.config, "TMDB_API_KEY", "test-key")
    seen = []

    def fake_tmdb_get(url, params=None, **kwargs):
        seen.append((url, dict(params)))
        pages = movie_pages if url.endswith("/movie/changes") else tv_pages
        pages = pages or [[]]
        page = params["page"]
        if page <= len(pages):
            return changes_page(pages[page - 1], total_pages=len(pages))
        return changes_page([], total_pages=len(pages))

    monkeypatch.setattr("app.metadata.tmdb_apply.tmdb_get", fake_tmdb_get)
    return tc.refresh_changed_records(), seen


def test_only_changed_unignored_movies_are_queued(app, monkeypatch):
    from app import db

    with app.app_context():
        jaws = make_movie("Jaws", 1975, tmdb_id=578)
        make_movie("Gandhi", 1982, tmdb_id=783)
        make_movie("1982 Secret", 1982, tmdb_id=111, tmdb_ignored=True)
        make_movie("1990 Fileless", 1990)
        db.session.commit()
        jaws_id = jaws.id

    # The changed feed spans 2 pages. The id of the ignored movie and an
    # id outside the library both appear. They must queue nothing.

    queued, seen = sweep_with_feeds(
        app, monkeypatch, movie_pages=[[578, 999999], [111]]
    )

    assert queued == 1
    assert [job.args for job in app.request_queue.jobs] == [("Movies", jaws_id, 578)]
    assert max(p["page"] for url, p in seen if "/movie/" in url) == 2

    import app.metadata.tmdb_changes as tc

    assert app.redis.get(tc.LAST_RUN_KEY) is not None


def test_tv_takes_only_what_the_in_production_sweep_leaves(app, monkeypatch):
    """Test that the TV sweep covers only what the 3:45 sweep leaves.

    The 3:45 sweep already fetches all series again, except the ended
    and canceled series. This sweep must cover exactly the complement.
    Thus, a changed id queues only when the series is ended or canceled
    and not ignored."""

    from app import db

    with app.app_context():
        mash = make_tv_series("M*A*S*H", tmdb_id=918, tmdb_status="Ended")
        make_tv_series(
            "Strange New Worlds",
            tmdb_id=103516,
            tmdb_status="Returning Series",
            tmdb_in_production=True,
        )
        make_tv_series("Never Refreshed", tmdb_id=555)
        make_tv_series(
            "Baltimore Orioles", tmdb_id=666, tmdb_status="Ended", tmdb_ignored=True
        )
        db.session.commit()
        mash_id = mash.id

    queued, _ = sweep_with_feeds(app, monkeypatch, tv_pages=[[918, 103516, 555, 666]])

    assert queued == 1
    assert [job.args for job in app.request_queue.jobs] == [("TV Shows", mash_id, 918)]


def test_window_is_day_sliced_and_clamped_to_the_lookback(app, monkeypatch):
    """Test that the sweep slices the window by day and clamps the lookback.

    A watermark older than the 14-day change history of TMDB clamps to
    the cap. Older edits are unknowable. The end date of the API is a
    part of the range. Thus, a slice sends the same day 2 times, and
    the sweep reads each day 1 time."""

    import app.metadata.tmdb_changes as tc

    now = datetime.now(timezone.utc)
    app.redis.set(tc.LAST_RUN_KEY, (now - timedelta(days=30)).isoformat())

    _, seen = sweep_with_feeds(app, monkeypatch)

    starts = {p["start_date"] for _, p in seen}
    assert (
        min(starts) == (now - timedelta(days=tc.LOOKBACK_CAP_DAYS)).date().isoformat()
    )
    assert len(starts) == tc.LOOKBACK_CAP_DAYS + 1
    for _, p in seen:
        assert p["end_date"] == p["start_date"]


def refused_page():
    """Return the HTTP error that TMDB gives for a page after its last page."""

    import requests

    response = requests.Response()
    response.status_code = 400
    return requests.exceptions.HTTPError("400 Client Error", response=response)


def test_a_day_that_tmdb_does_not_give_in_full_moves_the_watermark(
    app, monkeypatch, caplog
):
    """Test that a day with too many changes does not hold the watermark.

    TMDB refuses the pages after its last permitted page. A new read of
    that day gets the same refusal. Thus, the sweep queues the ids that
    it read, writes 1 warning for the day, and moves the watermark."""

    import logging

    import app.metadata.tmdb_changes as tc
    from app import db

    with app.app_context():
        jaws = make_movie("Jaws", 1975, tmdb_id=578)
        make_movie("Gandhi", 1982, tmdb_id=783)
        db.session.commit()
        jaws_id = jaws.id

    monkeypatch.setitem(app.config, "TMDB_API_KEY", "test-key")
    stamp = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    app.redis.set(tc.LAST_RUN_KEY, stamp)
    large_day = datetime.fromisoformat(stamp).date().isoformat()
    movie_pages_asked = []

    def fake_tmdb_get(url, params=None, **kwargs):
        if url.endswith("/tv/changes") or params["start_date"] != large_day:
            return changes_page([])
        movie_pages_asked.append(params["page"])
        if params["page"] > 3:
            response = changes_page([])
            response.raise_for_status = lambda: (_ for _ in ()).throw(refused_page())
            return response
        response = changes_page([578] if params["page"] == 2 else [params["page"]])
        response._payload.update(total_pages=9, total_results=900)
        return response

    monkeypatch.setattr("app.metadata.tmdb_apply.tmdb_get", fake_tmdb_get)

    with caplog.at_level(logging.WARNING):
        assert tc.refresh_changed_records() == 1

    assert [job.args for job in app.request_queue.jobs] == [("Movies", jaws_id, 578)]
    assert movie_pages_asked == [1, 2, 3, 4]
    assert app.redis.get(tc.LAST_RUN_KEY).decode() != stamp
    warnings = [r.getMessage() for r in caplog.records if "TMDB changes" in r.msg]
    assert warnings == [
        f"TMDB changes: the movie list of {large_day} has 900 ids, and TMDB "
        f"gave only 3. The sweep cannot know the others. Run the bulk TMDB "
        f"refresh of the maintenance page to update the library"
    ]


def test_a_refusal_of_the_first_page_keeps_the_watermark(app, monkeypatch):
    """Test that a refused first page is a failed request.

    The first page of a day always exists. Thus, a refusal of it is an
    error of the request, and the next sweep must cover the window
    again."""

    import app.metadata.tmdb_changes as tc

    monkeypatch.setitem(app.config, "TMDB_API_KEY", "test-key")
    stamp = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    app.redis.set(tc.LAST_RUN_KEY, stamp)

    def fake_tmdb_get(url, params=None, **kwargs):
        response = changes_page([])
        response.raise_for_status = lambda: (_ for _ in ()).throw(refused_page())
        return response

    monkeypatch.setattr("app.metadata.tmdb_apply.tmdb_get", fake_tmdb_get)

    assert tc.refresh_changed_records() == 0
    assert app.redis.get(tc.LAST_RUN_KEY).decode() == stamp


def test_failed_enumeration_keeps_the_watermark(app, monkeypatch):
    """Test that a failed enumeration keeps the watermark.

    A request with no answer must not advance the watermark. The next
    sweep covers the window again. A title that is refreshed 2 times is
    harmless. A missed edit is not."""

    import app.metadata.tmdb_changes as tc

    monkeypatch.setitem(app.config, "TMDB_API_KEY", "test-key")
    stamp = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    app.redis.set(tc.LAST_RUN_KEY, stamp)

    def failing_tmdb_get(url, params=None, **kwargs):
        raise ConnectionError("TMDB unreachable")

    monkeypatch.setattr("app.metadata.tmdb_apply.tmdb_get", failing_tmdb_get)

    assert tc.refresh_changed_records() == 0
    assert app.redis.get(tc.LAST_RUN_KEY).decode() == stamp


def test_sweep_without_an_api_key_is_a_noop(app):
    import app.metadata.tmdb_changes as tc

    assert not app.config["TMDB_API_KEY"]
    assert tc.refresh_changed_records() == 0
    assert app.request_queue.count == 0


def test_cron_table_sweeps_tmdb_changes_nightly(app):
    """Test that the cron table sweeps the TMDB changes nightly.

    The sweep is in the nightly TMDB-heavy window, next to the
    in-production TV refresh. The sweep excludes the coverage of that
    refresh."""

    from app import cron_table

    with app.app_context():
        entries = {entry["func"]: entry for entry in cron_table(app.config)}

    entry = entries["app.metadata.tmdb_changes.refresh_changed_records"]
    assert entry["cron"] == "35 3 * * *"
    assert entry["queue"] == "fitzflix-maintenance"
