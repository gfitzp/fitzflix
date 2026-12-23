"""Test the Letterboxd RSS sync.

The tests cover the feed parsing and the merge rules that keep one
viewing in one row. The rules are guid idempotence, CSV-twin adoption,
and Plex bare-watch completion."""

from datetime import datetime

import pytest

from app import db
from app.models import Movie, User, UserMovieReview
from tests.factories import make_movie

FEED_TEMPLATE = """<?xml version='1.0' encoding='utf-8'?>
<rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"
     xmlns:letterboxd="https://letterboxd.com" xmlns:tmdb="https://themoviedb.org">
<channel><title>Letterboxd - Test</title>
{items}
</channel></rss>"""

ITEM_TEMPLATE = """<item>
<title>{title}, {year}{stars}</title>
<link>https://letterboxd.com/test/film/x/</link>
<guid isPermaLink="false">{guid}</guid>
<pubDate>{pub_date}</pubDate>
<letterboxd:watchedDate>{watched}</letterboxd:watchedDate>
<letterboxd:rewatch>{rewatch}</letterboxd:rewatch>
<letterboxd:filmTitle>{title}</letterboxd:filmTitle>
<letterboxd:filmYear>{year}</letterboxd:filmYear>
{rating_tag}<letterboxd:memberLike>{liked}</letterboxd:memberLike>
<tmdb:movieId>{tmdb_id}</tmdb:movieId>
<description><![CDATA[ <p><img src="https://a.ltrbxd.com/poster.jpg"/></p> {body} ]]></description>
<dc:creator>Test</dc:creator>
</item>"""


def feed_item(
    guid,
    tmdb_id,
    title="Wavelength",
    year=1967,
    watched="2026-07-09",
    rewatch="No",
    rating=None,
    liked="No",
    body="<p>Watched on Thursday July 9, 2026.</p>",
    pub_date="Fri, 10 Jul 2026 02:55:27 +1200",
):
    rating_tag = (
        f"<letterboxd:memberRating>{rating}</letterboxd:memberRating>\n"
        if rating is not None
        else ""
    )
    return ITEM_TEMPLATE.format(
        guid=guid,
        tmdb_id=tmdb_id,
        title=title,
        year=year,
        watched=watched,
        rewatch=rewatch,
        rating_tag=rating_tag,
        liked=liked,
        body=body,
        stars="",
        pub_date=pub_date,
    )


def build_feed(*items):
    return FEED_TEMPLATE.format(items="\n".join(items))


def run_sync(app, xml_text, monkeypatch):
    import app.viewing.letterboxd as letterboxd

    monkeypatch.setattr(letterboxd, "fetch_letterboxd_feed", lambda username: xml_text)
    letterboxd.sync_letterboxd_feeds()


def test_parser_reads_fields_and_strips_boilerplate(app):
    from app.viewing.letterboxd import parse_letterboxd_feed

    xml = build_feed(
        feed_item(
            "letterboxd-review-2",
            88421,
            rating="3.5",
            liked="Yes",
            body="<p><b>My cat</b> hated the soundtrack.</p>",
            pub_date="Sat, 11 Jul 2026 02:55:27 +1200",
        ),
        feed_item("letterboxd-watch-1", 659994, title="Rams", year=2020),
        """<item><guid isPermaLink="false">letterboxd-list-9</guid></item>""",
    )
    entries = parse_letterboxd_feed(xml)

    # The oldest entry is first. The parser removes the list items
    assert [entry["guid"] for entry in entries] == [
        "letterboxd-watch-1",
        "letterboxd-review-2",
    ]
    watch, review = entries
    assert watch["tmdb_id"] == 659994
    assert watch["rating"] is None
    assert watch["review"] == ""  # the parser removed the boilerplate
    assert watch["watched_date"] == datetime(2026, 7, 9)
    assert review["rating"] == 3.5
    assert review["liked"] is True
    # The inline markup of Letterboxd is part of the written text. It stays
    assert review["review"] == "<b>My cat</b> hated the soundtrack."


def test_parser_strips_spoiler_boilerplate_into_flag(app, monkeypatch):
    from app.viewing.letterboxd import parse_letterboxd_feed

    xml = build_feed(
        feed_item(
            "letterboxd-review-843274716",
            718821,
            title="Twisters",
            year=2024,
            rating="2.5",
            body=(
                "<p><em>This review may contain spoilers.</em></p> "
                "<p>It was like a PSA about what not to do during a tornado.</p>"
            ),
        ),
        feed_item("letterboxd-watch-77", 659994, title="Rams", year=2020),
    )
    entries = {entry["guid"]: entry for entry in parse_letterboxd_feed(xml)}
    spoilery = entries["letterboxd-review-843274716"]
    plain = entries["letterboxd-watch-77"]
    assert spoilery["contains_spoilers"] is True
    assert spoilery["review"] == (
        "It was like a PSA about what not to do during a tornado."
    )
    assert plain["contains_spoilers"] is False

    # A row can hold the sentence from before the strip existed. The row
    # repairs itself through the guid-edit path. The flag arrives with it
    with app.app_context():
        user = User.query.first()
        user.letterboxd_username = "test"
        movie = make_movie("Twisters", 2024, tmdb_id=718821)
        db.session.add(
            UserMovieReview(
                user_id=user.id,
                movie_id=movie.id,
                letterboxd_guid="letterboxd-review-843274716",
                review=(
                    "This review may contain spoilers.\n\nIt was like a PSA "
                    "about what not to do during a tornado."
                ),
            )
        )
        db.session.commit()
        run_sync(app, xml, monkeypatch)
        db.session.expire_all()
        row = UserMovieReview.query.filter_by(
            letterboxd_guid="letterboxd-review-843274716"
        ).one()
        assert row.review == (
            "It was like a PSA about what not to do during a tornado."
        )
        assert row.contains_spoilers is True


def test_parser_unescapes_html_entities_in_review_text(app):
    from app.viewing.letterboxd import parse_letterboxd_feed

    xml = build_feed(
        feed_item(
            "letterboxd-review-846738055",
            88421,
            rating="4",
            body=(
                "<p>&quot;HERE&#039;S YOUR FETTUCCINE!&quot; I haven&#039;t "
                "laughed that hard at a line in ages &amp; won&#039;t soon "
                "&lt;3</p>"
            ),
        )
    )
    (entry,) = parse_letterboxd_feed(xml)
    assert entry["review"] == (
        "\"HERE'S YOUR FETTUCCINE!\" I haven't laughed that hard at a line "
        "in ages & won't soon <3"
    )


def test_sync_adds_rows_and_is_idempotent(app, monkeypatch):
    with app.app_context():
        user = User.query.first()
        user.letterboxd_username = "test"
        movie = make_movie("Wavelength", 1967, tmdb_id=88421)
        db.session.commit()
        movie_id = movie.id

        xml = build_feed(
            feed_item(
                "letterboxd-review-10",
                88421,
                rating="2.5",
                liked="Yes",
                body="<p>Guilty pleasure.</p>",
            )
        )
        run_sync(app, xml, monkeypatch)

        row = UserMovieReview.query.filter_by(
            letterboxd_guid="letterboxd-review-10"
        ).one()
        assert float(row.rating) == 2.5
        assert row.liked is True  # as given: a sub-3 rating keeps its heart
        assert row.review == "Guilty pleasure."
        assert row.rewatch is False
        assert row.movie_id == movie_id

        # Sync again. No row stacks
        run_sync(app, xml, monkeypatch)
        assert UserMovieReview.query.filter_by(movie_id=movie_id).count() == 1

        # An edited entry with the same guid updates the row in place
        xml = build_feed(
            feed_item(
                "letterboxd-review-10",
                88421,
                rating="4",
                liked="Yes",
                body="<p>On reflection, a masterpiece.</p>",
            )
        )
        run_sync(app, xml, monkeypatch)
        db.session.expire_all()
        row = UserMovieReview.query.filter_by(
            letterboxd_guid="letterboxd-review-10"
        ).one()
        assert float(row.rating) == 4.0
        assert row.review == "On reflection, a masterpiece."


def test_sync_adopts_csv_twin_and_completes_plex_watch(app, monkeypatch):
    from app.viewing.diary import star_rating_fields

    with app.app_context():
        user = User.query.first()
        user.letterboxd_username = "test"

        # A row from the CSV import: the same film, the same day, rated
        csv_movie = make_movie("Rams", 2020, tmdb_id=659994)
        db.session.add(
            UserMovieReview(
                user_id=user.id,
                movie_id=csv_movie.id,
                liked=True,
                date_watched=datetime(2026, 7, 18),
                **star_rating_fields(4.0),
            )
        )

        # A Plex scrobble: bare, with a timestamp late on the PREVIOUS day
        plex_movie = make_movie("Heat", 1995, tmdb_id=949)
        db.session.add(
            UserMovieReview(
                user_id=user.id,
                movie_id=plex_movie.id,
                date_watched=datetime(2026, 7, 19, 23, 40),
                **star_rating_fields(None),
            )
        )
        db.session.commit()
        csv_id, plex_id = csv_movie.id, plex_movie.id

        xml = build_feed(
            feed_item(
                "letterboxd-watch-20",
                659994,
                title="Rams",
                year=2020,
                watched="2026-07-18",
                liked="Yes",
            ),
            feed_item(
                "letterboxd-review-21",
                949,
                title="Heat",
                year=1995,
                watched="2026-07-20",
                rating="5",
                liked="Yes",
                body="<p>Pacino and De Niro.</p>",
            ),
        )
        run_sync(app, xml, monkeypatch)

        # The sync adopted the CSV twin. It did not make a duplicate
        assert UserMovieReview.query.filter_by(movie_id=csv_id).count() == 1
        adopted = UserMovieReview.query.filter_by(movie_id=csv_id).one()
        assert adopted.letterboxd_guid == "letterboxd-watch-20"

        # The unrated feed item keeps the stars of the CSV row (#542)
        assert float(adopted.rating) == 4.0
        assert float(adopted.modified_rating) == 4.0

        # The sync completed the Plex bare watch across the midnight
        # straddle. The watch keeps its clock-accurate timestamp
        assert UserMovieReview.query.filter_by(movie_id=plex_id).count() == 1
        completed = UserMovieReview.query.filter_by(movie_id=plex_id).one()
        assert completed.letterboxd_guid == "letterboxd-review-21"
        assert float(completed.rating) == 5.0
        assert completed.review == "Pacino and De Niro."
        assert completed.date_watched == datetime(2026, 7, 19, 23, 40)


def test_sync_creates_missing_movie_records(app, monkeypatch):
    with app.app_context():
        user = User.query.first()
        user.letterboxd_username = "test"
        db.session.commit()

        xml = build_feed(
            feed_item("letterboxd-watch-30", 424242, title="Obscure Short", year=2019)
        )
        run_sync(app, xml, monkeypatch)

        movie = Movie.query.filter_by(tmdb_id=424242).one()
        assert movie.title == "Obscure Short"
        row = UserMovieReview.query.filter_by(
            letterboxd_guid="letterboxd-watch-30"
        ).one()
        assert row.movie_id == movie.id

        # The new record goes into the standard refresh pipeline
        refreshes = [
            job
            for job in app.request_queue.jobs
            if job.func_name == "app.metadata.tmdb_refresh.refresh_tmdb_info"
            and job.args[1] == movie.id
        ]
        assert len(refreshes) == 1


def test_a_feed_entry_with_no_year_is_skipped(app, monkeypatch):
    """A film with no year gets no record. The other entries are stored (#760)."""

    with app.app_context():
        user = User.query.first()
        user.letterboxd_username = "test"
        db.session.commit()

        xml = build_feed(
            feed_item("letterboxd-watch-31", 424243, title="No Year Yet", year=""),
            feed_item("letterboxd-watch-32", 424244, title="Dated Short", year=2019),
        )
        run_sync(app, xml, monkeypatch)

        assert Movie.query.filter_by(tmdb_id=424243).first() is None
        assert (
            UserMovieReview.query.filter_by(
                letterboxd_guid="letterboxd-watch-31"
            ).first()
            is None
        )
        stored = UserMovieReview.query.filter_by(
            letterboxd_guid="letterboxd-watch-32"
        ).one()
        assert stored.movie_id == Movie.query.filter_by(tmdb_id=424244).one().id


def test_sync_corrects_drifted_dates_on_midnight_rows(app, monkeypatch):
    from app.viewing.diary import star_rating_fields

    with app.app_context():
        user = User.query.first()
        user.letterboxd_username = "test"

        # A CSV-era row with a date 1 day late (the UTC drift). Its time
        # is midnight. Thus, it has no clock knowledge, and the date of
        # the feed wins
        drifted_movie = make_movie("Speedy", 1928, tmdb_id=32595)
        db.session.add(
            UserMovieReview(
                user_id=user.id,
                movie_id=drifted_movie.id,
                review="",
                date_watched=datetime(2025, 10, 29),
                **star_rating_fields(None),
            )
        )
        db.session.commit()
        drifted_id = drifted_movie.id

        xml = build_feed(
            feed_item(
                "letterboxd-watch-40",
                32595,
                title="Speedy",
                year=1928,
                watched="2025-10-28",
            )
        )
        run_sync(app, xml, monkeypatch)

        # The sync adopted the row (no duplicate) and set the Letterboxd date
        assert UserMovieReview.query.filter_by(movie_id=drifted_id).count() == 1
        row = UserMovieReview.query.filter_by(movie_id=drifted_id).one()
        assert row.letterboxd_guid == "letterboxd-watch-40"
        assert row.date_watched == datetime(2025, 10, 28)

        # A later date edit on Letterboxd goes into the same row
        xml = build_feed(
            feed_item(
                "letterboxd-watch-40",
                32595,
                title="Speedy",
                year=1928,
                watched="2025-10-27",
            )
        )
        run_sync(app, xml, monkeypatch)
        db.session.expire_all()
        row = UserMovieReview.query.filter_by(movie_id=drifted_id).one()
        assert row.date_watched == datetime(2025, 10, 27)


@pytest.mark.parametrize(
    "stamp, watched, expected",
    [
        # A date corrected on Letterboxd by 2 days reaches the row. The
        # row takes midnight, because the feed has no clock time (#703).
        (datetime(2026, 11, 3, 21, 40), "2026-11-01", datetime(2026, 11, 1)),
        # The same watch across midnight keeps the clock of the scrobble.
        (datetime(2026, 11, 3, 23, 50), "2026-11-04", datetime(2026, 11, 3, 23, 50)),
        (datetime(2026, 11, 4, 0, 20), "2026-11-03", datetime(2026, 11, 4, 0, 20)),
        # A next-day stamp from noon on is not the same watch.
        (datetime(2026, 11, 4, 13, 0), "2026-11-03", datetime(2026, 11, 3)),
    ],
)
def test_a_clock_row_follows_a_feed_date_outside_the_midnight_window(
    app, monkeypatch, stamp, watched, expected
):
    """Test that a row with a clock time keeps it only across midnight."""
    from app.viewing.diary import star_rating_fields

    with app.app_context():
        user = User.query.first()
        user.letterboxd_username = "test"
        movie = make_movie("Speedy", 1928, tmdb_id=32595)
        db.session.add(
            UserMovieReview(
                user_id=user.id,
                movie_id=movie.id,
                review="",
                date_watched=stamp,
                letterboxd_guid="letterboxd-watch-70",
                **star_rating_fields(None),
            )
        )
        db.session.commit()
        movie_id = movie.id

        xml = build_feed(
            feed_item(
                "letterboxd-watch-70", 32595, title="Speedy", year=1928, watched=watched
            )
        )
        run_sync(app, xml, monkeypatch)
        db.session.expire_all()
        row = UserMovieReview.query.filter_by(movie_id=movie_id).one()
        assert row.date_watched == expected


def test_feed_logged_at_is_local_wall_clock(app):
    import app.viewing.letterboxd as letterboxd

    # 02:55 UTC is the previous local evening in each US timezone. The
    # stored value must be the local clock, not naive UTC
    xml = build_feed(
        feed_item(
            "letterboxd-review-50",
            88421,
            rating="4",
            body="<p>Good.</p>",
            pub_date="Fri, 10 Jul 2026 02:55:27 +0000",
        )
    )
    with app.app_context():
        entries = letterboxd.parse_letterboxd_feed(xml)
    from datetime import timezone as tz

    expected = (
        datetime(2026, 7, 10, 2, 55, 27, tzinfo=tz.utc)
        .astimezone()
        .replace(tzinfo=None)
    )
    assert entries[0]["logged_at"] == expected


def test_a_letterboxd_username_maps_to_1_account(app, admin_client):
    """The guid of a feed entry is unique. 2 accounts cannot share a feed."""

    import re

    from app.models import User
    from tests.conftest import ADMIN_EMAIL, MEMBER_EMAIL, _signed_in_client

    with app.app_context():
        User.query.filter_by(email=ADMIN_EMAIL).one().letterboxd_username = "Filmfan"
        db.session.commit()

    member_client = _signed_in_client(app, MEMBER_EMAIL)
    page = member_client.get("/profile").get_data(as_text=True)
    token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)
    response = member_client.post(
        "/profile",
        data={
            "csrf_token": token,
            "letterboxd_username": "filmfan",
            "letterboxd_submit": "Update Letterboxd Sync",
        },
        follow_redirects=True,
    )
    assert "already mapped to another user" in response.get_data(as_text=True)
    with app.app_context():
        assert (
            User.query.filter_by(email=MEMBER_EMAIL).one().letterboxd_username is None
        )


def test_a_review_added_later_updates_the_same_row(app, monkeypatch):
    """The guid flips from letterboxd-watch-N to letterboxd-review-N."""

    with app.app_context():
        user = User.query.first()
        user.letterboxd_username = "test"
        make_movie("Flipped Entry", 1968, tmdb_id=88430)
        db.session.commit()

        run_sync(
            app,
            build_feed(feed_item("letterboxd-watch-77", 88430, rating="4")),
            monkeypatch,
        )
        run_sync(
            app,
            build_feed(
                feed_item(
                    "letterboxd-review-77",
                    88430,
                    rating="4",
                    body="<p>Added later.</p>",
                )
            ),
            monkeypatch,
        )

        (row,) = UserMovieReview.query.filter(
            UserMovieReview.letterboxd_guid.like("letterboxd-%-77")
        ).all()
        assert row.letterboxd_guid == "letterboxd-review-77"
        assert "Added later." in row.review


def test_review_text_removed_on_letterboxd_goes_away(app, monkeypatch):
    """The guid flips to "watch" when the text is removed. The row follows."""

    from app import db
    from app.models import User, UserMovieReview

    with app.app_context():
        user = User.query.first()
        user.letterboxd_username = "test"
        make_movie("Unreviewed Entry", 1969, tmdb_id=88431)
        db.session.commit()
        run_sync(
            app,
            build_feed(
                feed_item(
                    "letterboxd-review-78", 88431, rating="4", body="<p>Spicy take.</p>"
                )
            ),
            monkeypatch,
        )
        run_sync(
            app,
            build_feed(feed_item("letterboxd-watch-78", 88431, rating=None)),
            monkeypatch,
        )
        (row,) = UserMovieReview.query.filter(
            UserMovieReview.letterboxd_guid.like("letterboxd-%-78")
        ).all()
        assert row.letterboxd_guid == "letterboxd-watch-78"
        assert row.rating is None
        assert row.review == ""


def test_the_letterboxd_username_never_leaks_into_the_next_test(app):
    """The fixture teardown resets the field on the kept user table (#333)."""

    from tests.conftest import reset_user_state

    with app.app_context():
        for user in User.query.all():
            user.letterboxd_username = "leaked"
        db.session.commit()

    reset_user_state(app)

    with app.app_context():
        db.session.expire_all()
        assert {user.letterboxd_username for user in User.query.all()} == {None}


def test_the_feed_claims_no_bare_row_of_the_wrong_day(app, monkeypatch):
    """A bare Plex row on Tuesday at 15:00 is not the twin of a Monday entry (#418).

    The merge follows the clock rule of the CSV twin finder (#381). A
    row on the next day counts only before noon. The Monday viewing gets
    its own row. The nearest qualifying row wins."""

    with app.app_context():
        user = User.query.first()
        user.letterboxd_username = "test"
        movie = make_movie("Two Days", 2001, tmdb_id=880418)
        afternoon = UserMovieReview(
            user_id=user.id, movie_id=movie.id, date_watched=datetime(2026, 7, 21, 15)
        )
        late = UserMovieReview(
            user_id=user.id, movie_id=movie.id, date_watched=datetime(2026, 7, 19, 13)
        )
        later = UserMovieReview(
            user_id=user.id, movie_id=movie.id, date_watched=datetime(2026, 7, 19, 22)
        )
        db.session.add_all([afternoon, late, later])
        db.session.commit()
        afternoon_id, later_id, movie_id = afternoon.id, later.id, movie.id

        xml = build_feed(
            feed_item(
                "letterboxd-review-418",
                880418,
                title="Two Days",
                year=2001,
                watched="2026-07-20",
                rating="4",
            )
        )
        run_sync(app, xml, monkeypatch)
        db.session.expire_all()

        claimed = UserMovieReview.query.filter_by(
            letterboxd_guid="letterboxd-review-418"
        ).one()
        assert claimed.id == later_id
        assert db.session.get(UserMovieReview, afternoon_id).letterboxd_guid is None
        assert UserMovieReview.query.filter_by(movie_id=movie_id).count() == 3


def test_a_text_less_claim_keeps_the_spoiler_flag_of_the_kept_text(app):
    """The spoiler flag goes with the review text (#558).

    A watch entry with no text claimed a row with a spoiler review. The
    row kept its text but took the False flag of the entry."""

    from types import SimpleNamespace

    from app.viewing.letterboxd import _apply_entry_fields

    row = SimpleNamespace(
        review="The twist is that he was dead.",
        contains_spoilers=True,
        liked=False,
        rewatch=False,
        date_watched=None,
        date_reviewed=datetime(2026, 7, 1),
        rating=None,
        modified_rating=None,
    )
    entry = {
        "guid": "letterboxd-watch-40",
        "rating": None,
        "liked": True,
        "contains_spoilers": False,
        "review": "",
        "rewatch": None,
        "watched_date": None,
        "logged_at": None,
    }
    with app.app_context():
        _apply_entry_fields(row, entry)
    assert row.review == "The twist is that he was dead."
    assert row.contains_spoilers is True
    assert row.liked is True

    # A row that the feed owns follows a watch guid: the text and the
    # flag were removed on Letterboxd.
    with app.app_context():
        _apply_entry_fields(row, entry, owned=True)
    assert row.review == ""
    assert row.contains_spoilers is False
