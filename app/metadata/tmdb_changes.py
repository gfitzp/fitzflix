"""The refresh sweep that the TMDB change lists drive.

The TMDB details payloads carry no last-updated stamp. The change lists
(/movie/changes, /tv/changes) are the cache-invalidation feed of the
API. They are a paginated list of every id edited in a window. The
window can go back a maximum of 14 days. A nightly task enumerates the
window since the last successful sweep. It intersects the window with
the ids of the library. Then it enqueues the standard TMDB refresh for
only the records that changed. Thus, the edits arrive within a day, and
the task does not fetch thousands of titles again for no reason.

The task enumerates the window in slices of 1 day. The API gives only
a limited number of pages for 1 query, and a usual day has approximately
70 pages of films. TMDB ignores a time of day in the dates. Thus, a
slice cannot be smaller than 1 day. The end date is a part of the range.
Thus, a slice sends the same day as its start date and its end date.

A Redis watermark records the last sweep in which each request got an
answer. The watermark stays only when a request failed. Then the next
sweep covers the window again. In the worst case, Fitzflix refreshes a
title 2 times. That is harmless.

A day with a bulk edit at TMDB can have more pages than the API gives.
A new read of that day cannot give more. Thus, the sweep reads the pages
that the API gives, writes 1 warning for that day, and moves the
watermark. The warning points to the bulk refresh on the maintenance
page.

A watermark older than the 14-day history cannot be recovered from here.
The sweep clamps to the cap. The log then points to the bulk refresh on
the maintenance page.

The TV filter selects only ended and canceled series.
refresh_in_production_tv fetches all the other series again each night.
This sweep exists to catch the metadata edits that the nightly sweep
leaves to "rarely changes" on purpose. It does not refresh again what
the nightly sweep covers.
"""

import traceback

import requests

from datetime import datetime, timedelta, timezone

from flask import current_app
from werkzeug.local import LocalProxy

from app.tasks import enqueue_task
from app import db, get_app
from app.models import Movie, TVSeries
from app.metadata.tmdb_apply import tmdb_json

# The app instance of this process. Fitzflix resolves it lazily. Thus,
# the nightly task can run on a worker without a second application.

app = LocalProxy(get_app)

# The time of the last completed sweep (ISO datetime, UTC). The window
# of the next run starts here.

LAST_RUN_KEY = "fitzflix:tmdb-changes:last-run"

# TMDB keeps 14 days of change history. This endpoint cannot show
# older changes.

LOOKBACK_CAP_DAYS = 14

# The API answers a page after its last permitted page with this status.

REFUSED_PAGE_STATUS = 400


def _changed_ids_of_day(media_type, day):
    """Return (ids, total, full) for the TMDB ids edited on 1 day.

    total is the number of ids that TMDB reports for the day. full is
    False if the API refused a page. A refused page ends the read of the
    day. It is not a failure, because a new request for that page gets
    the same answer. Each other error goes to the caller."""

    ids = set()
    total = 0
    page = 1
    total_pages = 1
    while page <= total_pages:
        try:
            body = tmdb_json(
                f"/{media_type}/changes",
                {
                    "start_date": day.isoformat(),
                    "end_date": day.isoformat(),
                    "page": page,
                },
            )
        except requests.exceptions.HTTPError as error:
            refused = (
                page > 1
                and error.response is not None
                and error.response.status_code == REFUSED_PAGE_STATUS
            )
            if not refused:
                raise
            return ids, total, False
        body = body or {}
        ids.update(item["id"] for item in body.get("results") or [] if item.get("id"))
        total = body.get("total_results") or 0
        total_pages = body.get("total_pages") or 1
        page += 1
    return ids, total, True


def _changed_ids(media_type, window_start, window_end):
    """Return (ids, answered) for the TMDB ids edited in the window.

    The type is "movie" or "tv". This function enumerates the window in
    slices of 1 day. answered is False if a request failed. Then the
    caller keeps the watermark. Thus, the sweep of the next day covers
    the window again. A day that the API does not give in full gets 1
    warning, and answered stays True."""

    ids = set()
    answered = True
    day = window_start.date()
    while day <= window_end.date():
        try:
            day_ids, total, full = _changed_ids_of_day(media_type, day)
        except Exception:
            current_app.logger.warning(traceback.format_exc())
            answered = False
        else:
            ids.update(day_ids)
            if not full:
                current_app.logger.warning(
                    f"TMDB changes: the {media_type} list of {day} has "
                    f"{total} ids, and TMDB gave only {len(day_ids)}. The "
                    f"sweep cannot know the others. Run the bulk TMDB "
                    f"refresh of the maintenance page to update the library"
                )
        day += timedelta(days=1)
    return ids, answered


def refresh_changed_records():
    """Enqueue the standard TMDB refresh for each changed library record.

    This is a nightly task. A record counts as changed if its TMDB entry
    changed after the last sweep."""

    with app.app_context():
        if not current_app.config["TMDB_API_KEY"]:
            return 0
        redis = current_app.redis
        now = datetime.now(timezone.utc)

        window_start = None
        raw = redis.get(LAST_RUN_KEY)
        if raw:
            try:
                window_start = datetime.fromisoformat(raw.decode())
            except ValueError:
                pass
        if window_start is None:
            # This is the first sweep. Use the default window of the endpoint.
            window_start = now - timedelta(days=1)
        cap = now - timedelta(days=LOOKBACK_CAP_DAYS)
        if window_start < cap:
            current_app.logger.warning(
                f"TMDB changes: the last sweep at {window_start:%Y-%m-%d} is "
                f"older than the {LOOKBACK_CAP_DAYS}-day change history of "
                f"TMDB. Fitzflix cannot know the edits before {cap:%Y-%m-%d}. "
                f"Run the bulk TMDB refresh of the maintenance page to update "
                f"the library"
            )
            window_start = cap

        changed_movies, movies_answered = _changed_ids("movie", window_start, now)
        changed_tv, tv_answered = _changed_ids("tv", window_start, now)

        movies_queued = 0
        movie_rows = (
            db.session.query(Movie.id, Movie.tmdb_id, Movie.title, Movie.year)
            .filter(Movie.tmdb_id != None)
            .filter(Movie.tmdb_ignored == False)
            .order_by(Movie.title.asc())
            .all()
        )
        for movie_id, tmdb_id, title, year in movie_rows:
            if tmdb_id not in changed_movies:
                continue
            enqueue_task(
                "app.metadata.tmdb_refresh.refresh_tmdb_info",
                "Movies",
                movie_id,
                tmdb_id,
                description=f"Refreshing TMDB data for '{title} ({year})'",
            )
            movies_queued += 1

        # Select only the series that the nightly in-production sweep does
        # not touch. That predicate takes all rows except the ended and
        # canceled rows. Thus, this predicate takes exactly those rows. A
        # NULL in_production counts as not touched only together with an
        # ended or canceled status.

        tv_queued = 0
        tv_rows = (
            db.session.query(TVSeries.id, TVSeries.tmdb_id, TVSeries.title)
            .filter(TVSeries.tmdb_id != None)
            .filter(TVSeries.tmdb_ignored == False)
            .filter(TVSeries.tmdb_status.in_(["Ended", "Canceled"]))
            .filter(
                db.or_(
                    TVSeries.tmdb_in_production == False,
                    TVSeries.tmdb_in_production == None,
                )
            )
            .order_by(TVSeries.title.asc())
            .all()
        )
        for series_id, tmdb_id, title in tv_rows:
            if tmdb_id not in changed_tv:
                continue
            enqueue_task(
                "app.metadata.tmdb_refresh.refresh_tmdb_info",
                "TV Shows",
                series_id,
                tmdb_id,
                description=f"Refreshing TMDB data for '{title}'",
            )
            tv_queued += 1

        if movies_answered and tv_answered:
            redis.set(LAST_RUN_KEY, now.isoformat())
        else:
            current_app.logger.warning(
                "TMDB changes: a request failed. The watermark stays, and "
                "the next sweep covers the window again"
            )

        current_app.logger.info(
            f"TMDB changes: {len(changed_movies)} changed movies and "
            f"{len(changed_tv)} changed series since "
            f"{window_start:%Y-%m-%d %H:%M} UTC; queued {movies_queued} "
            f"movie and {tv_queued} TV refreshes"
        )
        return movies_queued + tv_queued
