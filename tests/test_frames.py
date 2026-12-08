"""Test Name That Frame.

The tests cover the nightly frame pool: the pruning, the top-up, the
rotation, and the extraction. They also cover the 4 difficulties of the
game, the fuzzy Siracusa matcher, the Extra Difficult zoom-out rounds,
and the authenticated frame route."""

import json
import os
import time

from tests.factories import make_movie as _make_movie, make_movie_file

_tmdb_seq = iter(range(700000, 800000))


def make_movie(title, year, **kwargs):
    """Make a film that has a TMDB id by default.

    From #205 on, the pool candidacy and the option list require a TMDB id.
    Pass tmdb_id=None explicitly to model a home movie."""

    kwargs.setdefault("tmdb_id", next(_tmdb_seq))
    return _make_movie(title, year, **kwargs)


def seed_frame(app, movie_id, token=None, extracted_at=None):
    """Seed a pooled frame: a stub jpg on disk plus the Redis hash entry."""

    from app.frames import POOL_KEY, frame_path

    token = token or f"testtoken{movie_id:04d}"
    with app.app_context():
        os.makedirs(app.config["FRAME_POOL_DIR"], exist_ok=True)
        with open(frame_path(token), "wb") as handle:
            handle.write(b"jpegbytes")
    app.redis.hset(
        POOL_KEY,
        token,
        json.dumps(
            {
                "movie_id": movie_id,
                "extracted_at": extracted_at or int(time.time()),
                "offset": 123.4,
            }
        ),
    )
    return token


def reopen_rounds(app):
    """Open the graded rounds again, as a new deal of the frame does.

    These tests grade many guesses against 1 dealt frame. The game
    grades a round only 1 time. A graded round keeps its difficulty in
    the marker (#490). Thus, it opens again for the same difficulty."""

    for key in app.redis.keys("fitzflix:frames:graded:*"):
        value = (app.redis.get(key) or b"").decode()
        if value.startswith("graded:"):
            app.redis.set(key, "open:" + value[len("graded:") :])


def open_round(app, user_id, token, difficulty):
    """Open the round of token for difficulty, as a deal of the frame does (#490)."""

    from app.main.game import GRADED_KEY

    app.redis.set(GRADED_KEY.format(user_id=user_id, token=token), f"open:{difficulty}")


def test_refresh_prunes_and_tops_up(app):
    """Prune and top up the pool in the nightly pass.

    The pass removes the entries with a movie or an image that is gone.
    It queues extractions for the unpooled films, up to the pool size."""

    from app import db
    from app.frames import POOL_KEY, frame_path, refresh_frame_pool_task

    with app.app_context():
        kept = make_movie("Frame Kept", 1990)
        make_movie_file(kept, "Bluray-1080p")
        fresh = make_movie("Frame Fresh", 1991)
        make_movie_file(fresh, "Bluray-1080p")
        fileless = make_movie("Frame Fileless", 1992)
        # This is a home movie (#205). It has a playable file but no TMDB
        # entry. Thus, it must not stay pooled. The pass must not queue it
        # for extraction
        home = make_movie("Frame Home Movie", 1993, tmdb_id=None)
        make_movie_file(home, "Bluray-1080p")
        db.session.commit()
        kept_id, fresh_id, fileless_id = kept.id, fresh.id, fileless.id
        home_id = home.id

    kept_token = seed_frame(app, kept_id)
    dead_token = seed_frame(app, fileless_id)  # no main-feature file
    home_token = seed_frame(app, home_id)  # no TMDB id (#205)
    gone_token = "goneimage0001"
    app.redis.hset(
        POOL_KEY,
        gone_token,
        json.dumps({"movie_id": kept_id, "extracted_at": 1, "offset": 1.0}),
    )  # an entry without an image on disk

    with app.app_context():
        summary = refresh_frame_pool_task()
        assert summary["pooled"] == 1
        # Only the unpooled playable film needs an extraction
        assert summary["queued"] == 1
        job_ids = app.transcode_queue.get_job_ids()
        jobs = [app.transcode_queue.fetch_job(job_id) for job_id in job_ids]
        frame_jobs = [
            job for job in jobs if "extract_frame_task" in (job.func_name or "")
        ]
        assert [job.args[0] for job in frame_jobs] == [fresh_id]
        assert not os.path.isfile(frame_path(dead_token))

    assert app.redis.hexists(POOL_KEY, kept_token)
    assert not app.redis.hexists(POOL_KEY, dead_token)
    assert not app.redis.hexists(POOL_KEY, gone_token)
    assert not app.redis.hexists(POOL_KEY, home_token)


def test_refresh_rotates_the_oldest_when_full(app, monkeypatch):
    """Rotate the oldest entries when the pool is full.

    A full pool retires its oldest entries and queues replacements. New
    films come first. Then come new frames of the same films."""

    from app import db
    from app.frames import POOL_KEY, refresh_frame_pool_task

    monkeypatch.setitem(app.config, "FRAME_POOL_SIZE", 2)
    monkeypatch.setitem(app.config, "FRAME_POOL_ROTATE", 1)

    with app.app_context():
        old = make_movie("Frame Oldest", 1990)
        make_movie_file(old, "Bluray-1080p")
        young = make_movie("Frame Younger", 1991)
        make_movie_file(young, "Bluray-1080p")
        db.session.commit()
        old_id, young_id = old.id, young.id

    old_token = seed_frame(app, old_id, extracted_at=100)
    seed_frame(app, young_id, extracted_at=200)

    with app.app_context():
        summary = refresh_frame_pool_task()
        assert summary == {"pooled": 2, "queued": 1}
        # The pass retired the oldest entry. No unpooled films remain.
        # Thus, its own movie gets a new frame
        assert not app.redis.hexists(POOL_KEY, old_token)
        job_ids = app.transcode_queue.get_job_ids()
        jobs = [app.transcode_queue.fetch_job(job_id) for job_id in job_ids]
        frame_jobs = [
            job for job in jobs if "extract_frame_task" in (job.func_name or "")
        ]
        assert [job.args[0] for job in frame_jobs] == [old_id]


def test_extract_frame_pools_one_frame_per_movie(app, monkeypatch):
    """Pool 1 frame per movie.

    The extraction writes the image and records the pool entry. It
    replaces the previous frame of the movie."""

    import app.frames as frames
    from app import db

    with app.app_context():
        movie = make_movie("Frame Extracted", 1993)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    from PIL import Image

    stale_token = seed_frame(app, movie_id)
    monkeypatch.setattr(frames, "_probe_duration", lambda path: 3600.0)

    def fake_run(cmd, **kwargs):
        # This is a real, bright JPEG. The extraction now inspects what it
        # got
        Image.new("RGB", (120, 80), (128, 128, 128)).save(cmd[-1], "JPEG")

    monkeypatch.setattr(frames.subprocess, "run", fake_run)

    with app.app_context():
        assert frames.extract_frame_task(movie_id) is True
        entries = frames.pool_entries()

    assert stale_token not in entries
    assert len(entries) == 1
    ((token, entry),) = entries.items()
    assert entry["movie_id"] == movie_id
    # The offset stays inside the bounds that avoid the credits
    assert 0.05 * 3600 <= entry["offset"] <= 0.85 * 3600
    with app.app_context():
        assert os.path.isfile(frames.frame_path(token))


def test_game_round_and_choice_guessing(app, admin_client):
    """Play a Difficult round and grade both verdicts.

    The round serves the frame by token. It lists the answer among the
    options. The streak increases on a hit. It resets on a miss."""

    import re

    from app import db

    with app.app_context():
        answer = make_movie("Frame Answer Film", 1994)
        make_movie_file(answer, "Bluray-1080p")
        for n in range(8):
            extra = make_movie(f"Frame Distractor {n}", 1980 + n)
            make_movie_file(extra, "Bluray-1080p")
        db.session.commit()
        answer_id = answer.id

    token = seed_frame(app, answer_id)

    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    assert f'src="/game/frame/{token}"' in page
    assert "Frame Answer Film (1994)" in page
    # There are 8 choices. The id of the answer is among them. The answer
    # does not leak. It has only an equal place in the shuffled list
    assert page.count('name="choice"') == 8
    assert f'value="{answer_id}"' in page

    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)
    response = admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "difficult",
            "choice": str(answer_id),
            "guess_submit": "y",
        },
    )
    body = response.get_data(as_text=True)
    assert "Correct" in body
    assert f'href="/movie/{answer_id}"' in body

    # A reload of the reveal posts the guess again. The round is graded
    # only 1 time

    resubmit = admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "difficult",
            "choice": str(answer_id),
            "guess_submit": "y",
        },
    )
    assert resubmit.status_code == 302

    from app.models import UserFrameScore

    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="difficult").one()
        assert score.current_streak == 1 and score.rounds_won == 1

    # A new deal of the frame opens a new round

    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    assert f'src="/game/frame/{token}"' in page

    wrong = admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "difficult",
            "choice": "999999",
            "guess_submit": "y",
        },
    ).get_data(as_text=True)
    assert "alert-danger" in wrong
    assert "Frame Answer Film (1994)" in wrong

    # The standings are in the DB now. The miss reset the run. The best
    # from the earlier hit survives

    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="difficult").one()
        assert score.current_streak == 0
        assert score.best_streak == 1


def test_easy_serves_only_rated_films(app, admin_client, admin_id):
    """Deal only rated films on Easy.

    When the pool has no rated film, the page says so. It does not
    deal."""

    from app import db
    from app.models import UserMovieReview
    from app.viewing.diary import star_rating_fields

    with app.app_context():
        rated = make_movie("Frame Rated Film", 1995)
        make_movie_file(rated, "Bluray-1080p")
        unrated = make_movie("Frame Unrated Film", 1996)
        make_movie_file(unrated, "Bluray-1080p")
        for n in range(3):
            filler = make_movie(f"Frame Filler {n}", 1970 + n)
            make_movie_file(filler, "Bluray-1080p")
        db.session.add(
            UserMovieReview(
                user_id=admin_id,
                movie_id=rated.id,
                liked=True,
                **star_rating_fields(4.0),
            )
        )
        db.session.commit()
        rated_id, unrated_id = rated.id, unrated.id

    unrated_token = seed_frame(app, unrated_id)
    page = admin_client.get("/game?difficulty=easy").get_data(as_text=True)
    assert "There are no frames for this difficulty yet." in page
    assert unrated_token not in page

    # With a 1-film diary, the distractors come from the whole library.
    # Thus, the round still deals 4 choices

    rated_token = seed_frame(app, rated_id)
    page = admin_client.get("/game?difficulty=easy").get_data(as_text=True)
    assert f'src="/game/frame/{rated_token}"' in page
    assert page.count('name="choice"') == 4


def test_siracusa_fuzzy_matching(app, admin_client):
    """Match free-text guesses with tolerance for typos and missing articles.

    A wrong film is still a wrong film. An empty guess is a reveal."""

    import re

    from app import db

    with app.app_context():
        movie = make_movie("The Naked Kiss", 1964)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_frame(app, movie_id)
    page = admin_client.get("/game?difficulty=siracusa&unrated=1").get_data(
        as_text=True
    )
    assert 'name="guess"' in page
    assert "The Naked Kiss" not in page  # no answer leak on the round page
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    def guess(text):
        reopen_rounds(app)
        return admin_client.post(
            "/game",
            data={
                "csrf_token": csrf,
                "token": token,
                "difficulty": "siracusa",
                "guess": text,
                "guess_submit": "y",
            },
        ).get_data(as_text=True)

    assert "Correct" in guess("The Naked Kiss")
    assert "Correct" in guess("naked kiss")  # the article is dropped
    assert "Correct" in guess("nakd kiss")  # the typo is forgiven
    assert "alert-danger" in guess("Shock Corridor")
    assert "alert-danger" in guess("")  # a reveal counts as a miss


def test_frame_route_requires_auth_and_pool_membership(app, admin_client):
    """Serve frames only to logged-in users and only for pooled tokens.

    The route never serves a path-shaped name."""

    from app import db

    with app.app_context():
        movie = make_movie("Frame Gated Film", 1997)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_frame(app, movie_id)
    assert admin_client.get(f"/game/frame/{token}").status_code == 200
    assert admin_client.get("/game/frame/unpooledtoken").status_code == 404
    assert app.test_client().get(f"/game/frame/{token}").status_code == 302

    empty = admin_client.get("/game")
    assert b"The frame pool is still empty." not in empty.data


def test_empty_pool_renders_the_waiting_state(app, admin_client):
    page = admin_client.get("/game").get_data(as_text=True)
    assert "The frame pool is still empty." in page
    assert "flask frames refresh" in page


def test_rounds_never_repeat_until_the_pool_laps(app, admin_client):
    """Never repeat a round until the pool laps.

    Dealt frames go into a per-user seen set. 3 pooled films deal 3
    distinct rounds. Only then does the lap reset. The game never deals
    the same frame 2 times in a row (reported by Glenn, the Finding Nemo
    report)."""

    import re

    from app import db

    with app.app_context():
        movies = []
        for n in range(3):
            movie = make_movie(f"Frame Cycle {n}", 1990 + n)
            make_movie_file(movie, "Bluray-1080p")
            movies.append(movie)
        db.session.commit()
        movie_ids = [movie.id for movie in movies]

    tokens = {seed_frame(app, movie_id) for movie_id in movie_ids}

    def deal():
        page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
            as_text=True
        )
        return re.search(r'src="/game/frame/([A-Za-z0-9_-]+)"', page).group(1)

    first_lap = [deal() for _ in range(3)]
    assert set(first_lap) == tokens  # all 3 served, no repeats

    # The next deal starts a new lap. It does not repeat the last frame

    fourth = deal()
    assert fourth in tokens
    assert fourth != first_lap[-1]


def test_high_scores_persist_per_difficulty(app, admin_client):
    """Keep the high scores per difficulty.

    Two hits set a best of 2. A miss resets the run but never the best.
    Each difficulty keeps its own standings row."""

    import re

    from app import db
    from app.models import UserFrameScore

    with app.app_context():
        answer = make_movie("Frame Score Film", 1998)
        make_movie_file(answer, "Bluray-1080p")
        for n in range(8):
            extra = make_movie(f"Frame Score Distractor {n}", 1960 + n)
            make_movie_file(extra, "Bluray-1080p")
        db.session.commit()
        answer_id = answer.id

    token = seed_frame(app, answer_id)
    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    def guess(difficulty, choice):
        reopen_rounds(app)
        return admin_client.post(
            "/game",
            data={
                "csrf_token": csrf,
                "token": token,
                "difficulty": difficulty,
                "choice": choice,
                "guess_submit": "y",
            },
        ).get_data(as_text=True)

    guess("difficult", str(answer_id))
    body = guess("difficult", str(answer_id))
    assert "That is 2 in a row. This is a new personal best." in body
    guess("difficult", "999999")

    # A hit on a different difficulty starts its own row. The token must
    # be dealt on that difficulty first (#490).

    admin_client.get("/game?difficulty=siracusa&unrated=1")
    guess("siracusa", "")  # a miss, but it creates the row
    with app.app_context():
        difficult = UserFrameScore.query.filter_by(difficulty="difficult").one()
        assert (difficult.current_streak, difficult.best_streak) == (0, 2)
        siracusa = UserFrameScore.query.filter_by(difficulty="siracusa").one()
        assert (siracusa.current_streak, siracusa.best_streak) == (0, 0)

    # The round page shows the standing best, even after the reset

    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    assert "Best: 2" in page


def test_refresh_guarantees_the_rated_floor(app, monkeypatch, admin_id):
    """Guarantee the rated floor for each reviewer.

    The pass queues at least FRAME_POOL_MIN_RATED rated films of each
    reviewer into the pool before the general fill."""

    from app import db
    from app.models import UserMovieReview
    from app.frames import refresh_frame_pool_task
    from app.viewing.diary import star_rating_fields

    monkeypatch.setitem(app.config, "FRAME_POOL_SIZE", 3)
    monkeypatch.setitem(app.config, "FRAME_POOL_ROTATE", 1)
    monkeypatch.setitem(app.config, "FRAME_POOL_MIN_RATED", 2)

    with app.app_context():
        rated_ids = []
        for n in range(2):
            movie = make_movie(f"Frame Floor Rated {n}", 1950 + n)
            make_movie_file(movie, "Bluray-1080p")
            db.session.add(
                UserMovieReview(
                    user_id=admin_id,
                    movie_id=movie.id,
                    liked=True,
                    **star_rating_fields(4.0),
                )
            )
            rated_ids.append(movie.id)
        for n in range(3):
            unrated = make_movie(f"Frame Floor Unrated {n}", 1970 + n)
            make_movie_file(unrated, "Bluray-1080p")
        db.session.commit()

        summary = refresh_frame_pool_task()
        assert summary["queued"] == 3
        job_ids = app.transcode_queue.get_job_ids()
        jobs = [app.transcode_queue.fetch_job(job_id) for job_id in job_ids]
        queued = [
            job.args[0] for job in jobs if "extract_frame_task" in (job.func_name or "")
        ]
        # Both rated films made the cut. There were 5 candidates for 3
        # slots
        assert set(rated_ids) <= set(queued)


def test_reveal_offers_the_answer_as_an_action_tile(app, admin_client):
    """Show the answer as a standard poster tile after a guess.

    The tile has a popover-armed anchor, a hydration container, a
    ladder, and the watchlist toggle. Thus, the user can rate or bank
    the film in place."""

    import re

    from app import db

    with app.app_context():
        answer = make_movie("Frame Reveal Film", 1999)
        make_movie_file(answer, "Bluray-1080p")
        for n in range(8):
            extra = make_movie(f"Frame Reveal Distractor {n}", 1960 + n)
            make_movie_file(extra, "Bluray-1080p")
        db.session.commit()
        answer_id = answer.id

    token = seed_frame(app, answer_id)
    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)
    body = admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "difficult",
            "choice": str(answer_id),
            "guess_submit": "y",
        },
    ).get_data(as_text=True)

    assert f'data-card-url="/movie_card?movie_id={answer_id}"' in body
    assert f'data-state-movie="{answer_id}"' in body
    assert 'name="add_watchlist_submit"' in body
    assert 'data-ladder-live="1"' in body
    assert f'href="/movie/{answer_id}"' in body


def test_options_stay_within_the_answers_era(app, admin_client, monkeypatch, admin_id):
    """Keep the options in the era of the answer.

    Difficult tries ±2 years, then ±5 years. An out-of-era title never
    appears while in-era titles remain. The rated universe of Easy
    widens from ±5 years to ±10 years the same way."""

    import app.main.game as game

    from app import db
    from app.models import UserMovieReview
    from app.viewing.diary import star_rating_fields

    # Difficult has 3 options. Thus, 2 distractors decide the tiers

    monkeypatch.setitem(game.DIFFICULTIES, "difficult", 3)

    with app.app_context():
        answer = make_movie("Era Answer", 1960)
        make_movie_file(answer, "Bluray-1080p")
        # Each option is a library film with a main-feature file (#704).
        for title, year in (
            ("Era Near", 1961),  # inside ±2
            ("Era Mid", 1964),  # inside ±5 only
            ("Era Far", 1990),  # outside each window
        ):
            make_movie_file(make_movie(title, year), "Bluray-1080p")
        db.session.commit()
        answer_id = answer.id

    seed_frame(app, answer_id)
    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    assert "Era Near (1961)" in page
    assert "Era Mid (1964)" in page  # ±2 alone cannot fill 2 slots
    assert "Era Far (1990)" not in page

    # On Easy, the rated universe widens before unrated films fill in

    with app.app_context():
        rated_near = make_movie("Era Rated Near", 1963)  # rated, ±5
        rated_wide = make_movie("Era Rated Wide", 1968)  # rated, ±10 only
        rated_far = make_movie("Era Rated Far", 1990)  # rated, out of era
        for movie in (rated_near, rated_wide, rated_far):
            make_movie_file(movie, "Bluray-1080p")
        for movie in (rated_near, rated_wide, rated_far, answer):
            db.session.add(
                UserMovieReview(
                    user_id=admin_id,
                    movie_id=movie.id,
                    liked=True,
                    **star_rating_fields(4.0),
                )
            )
        db.session.commit()

    page = admin_client.get("/game?difficulty=easy").get_data(as_text=True)
    assert "Era Rated Near (1963)" in page
    assert "Era Rated Wide (1968)" in page
    assert "Era Rated Far (1990)" not in page
    # The 4th slot fills from in-era unrated films, not from the far one
    assert "Era Far (1990)" not in page


def test_a_lapped_difficulty_replays_least_recently_seen_first(app, admin_client):
    """Replay the least recently seen frame first after a lap (#200).

    After a difficulty has dealt each frame that it holds, the pool
    comes back least-recently-seen first, not at random. Thus, the whole
    pool cycles before a frame shows 2 times."""

    import re

    from app import db

    with app.app_context():
        movie_ids = []
        for n in range(6):
            movie = make_movie(f"Frame Lap {n}", 1990 + n)
            make_movie_file(movie, "Bluray-1080p")
            movie_ids.append(movie.id)
        db.session.commit()
        movie_ids = [movie_id for movie_id in movie_ids]

    for movie_id in movie_ids:
        seed_frame(app, movie_id)

    def deal():
        page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
            as_text=True
        )
        return re.search(r'src="/game/frame/([A-Za-z0-9_-]+)"', page).group(1)

    first_lap = [deal() for _ in range(6)]
    assert len(set(first_lap)) == 6

    # The second lap replays the first lap in the same order. The frame
    # seen longest ago always comes back first

    assert [deal() for _ in range(6)] == first_lap


def test_rotation_retires_played_frames_before_merely_old_ones(
    app, admin_client, monkeypatch
):
    """Retire played frames before frames that are only old (#200).

    A frame that the game has dealt is spent. The nightly pass retires
    it before an older frame that nobody has seen. After the frame has
    left the pool, the pass forgets its token."""

    import re

    from app import db
    from app.frames import POOL_KEY, dealt_key, refresh_frame_pool_task

    with app.app_context():
        movie_ids = []
        for n in range(3):
            movie = make_movie(f"Frame Spent {n}", 1990 + n)
            make_movie_file(movie, "Bluray-1080p")
            movie_ids.append(movie.id)
        db.session.commit()
        movie_ids = [movie_id for movie_id in movie_ids]

    # The ages run oldest-first. Only the youngest frame is played

    tokens = [
        seed_frame(app, movie_id, extracted_at=100 * (n + 1))
        for n, movie_id in enumerate(movie_ids)
    ]
    oldest, played = tokens[0], tokens[-1]

    with app.app_context():
        monkeypatch.setitem(app.config, "FRAME_POOL_SIZE", 3)
        monkeypatch.setitem(app.config, "FRAME_POOL_ROTATE", 1)
        # Deal until the youngest frame comes up. Then it goes into the
        # dealt record of the user. The other frames stay unseen
        keys = set()
        while played not in keys:
            page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
                as_text=True
            )
            keys.add(re.search(r'src="/game/frame/([A-Za-z0-9_-]+)"', page).group(1))
        app.redis.delete(dealt_key(1))
        app.redis.zadd(dealt_key(1), {played: 1})

        refresh_frame_pool_task()

        # Spent beats old. The played frame goes. The oldest frame stays
        assert not app.redis.hexists(POOL_KEY, played)
        assert app.redis.hexists(POOL_KEY, oldest)
        # Its token no longer counts as spent
        assert app.redis.zscore(dealt_key(1), played) is None


def test_rotation_cannot_undercut_the_rated_floor(app, monkeypatch, admin_id):
    """Make sure the rotation cannot undercut the rated floor (#200).

    The rotation runs before the pass measures the reviewer floors.
    Thus, the pass replaces a retired rated frame the same night. The
    floor used to be counted against a pool that the rotation then
    reduced."""

    from app import db
    from app.models import UserMovieReview
    from app.frames import refresh_frame_pool_task
    from app.viewing.diary import star_rating_fields

    monkeypatch.setitem(app.config, "FRAME_POOL_SIZE", 3)
    monkeypatch.setitem(app.config, "FRAME_POOL_ROTATE", 1)
    monkeypatch.setitem(app.config, "FRAME_POOL_MIN_RATED", 2)

    with app.app_context():
        rated_ids = []
        for n in range(2):
            movie = make_movie(f"Frame Floor Keeps {n}", 1950 + n)
            make_movie_file(movie, "Bluray-1080p")
            db.session.add(
                UserMovieReview(
                    user_id=admin_id,
                    movie_id=movie.id,
                    liked=True,
                    **star_rating_fields(4.0),
                )
            )
            rated_ids.append(movie.id)
        unrated = make_movie("Frame Floor Spare", 1970)
        make_movie_file(unrated, "Bluray-1080p")
        for n in range(2):
            spare = make_movie(f"Frame Floor Unpooled {n}", 1975 + n)
            make_movie_file(spare, "Bluray-1080p")
        db.session.commit()
        unrated_id = unrated.id

    # This is a full pool. Its oldest entry is 1 of the rated films
    seed_frame(app, rated_ids[0], extracted_at=100)
    seed_frame(app, rated_ids[1], extracted_at=300)
    seed_frame(app, unrated_id, extracted_at=400)

    with app.app_context():
        refresh_frame_pool_task()
        job_ids = app.transcode_queue.get_job_ids()
        jobs = [app.transcode_queue.fetch_job(job_id) for job_id in job_ids]
        queued = {
            job.args[0] for job in jobs if "extract_frame_task" in (job.func_name or "")
        }
        from app.frames import pool_entries

        pooled = {entry["movie_id"] for entry in pool_entries().values()}
        # The rotation retired the oldest rated frame. Thus, a queued
        # extraction restores the floor of 2 rated films
        assert len(set(rated_ids) & (pooled | queued)) == 2


def test_the_pool_never_grows_past_its_configured_size(app, monkeypatch, admin_id):
    """Never grow the pool past its configured size.

    FRAME_POOL_SIZE is the ceiling. The reviewer floors are a
    composition rule inside it. They are not a licence to grow past it.
    A big floor deficit fills only the room that the rotation freed."""

    from app import db
    from app.models import UserMovieReview
    from app.frames import pool_entries, refresh_frame_pool_task
    from app.viewing.diary import star_rating_fields

    monkeypatch.setitem(app.config, "FRAME_POOL_SIZE", 4)
    monkeypatch.setitem(app.config, "FRAME_POOL_ROTATE", 1)
    monkeypatch.setitem(app.config, "FRAME_POOL_MIN_RATED", 3)

    with app.app_context():
        # There are 3 rated films. None of them is pooled. The floor
        # deficit is much wider than the 1 slot that the rotation frees
        for n in range(3):
            movie = make_movie(f"Frame Cap Rated {n}", 1950 + n)
            make_movie_file(movie, "Bluray-1080p")
            db.session.add(
                UserMovieReview(
                    user_id=admin_id,
                    movie_id=movie.id,
                    liked=True,
                    **star_rating_fields(4.0),
                )
            )
        pooled_ids = []
        for n in range(4):
            movie = make_movie(f"Frame Cap Pooled {n}", 1970 + n)
            make_movie_file(movie, "Bluray-1080p")
            pooled_ids.append(movie.id)
        for n in range(2):
            spare = make_movie(f"Frame Cap Spare {n}", 1980 + n)
            make_movie_file(spare, "Bluray-1080p")
        db.session.commit()
        pooled_ids = [movie_id for movie_id in pooled_ids]

    for n, movie_id in enumerate(pooled_ids):
        seed_frame(app, movie_id, extracted_at=100 * (n + 1))

    with app.app_context():
        refresh_frame_pool_task()
        jobs = [
            app.transcode_queue.fetch_job(job_id)
            for job_id in app.transcode_queue.get_job_ids()
        ]
        queued = [
            job.args[0] for job in jobs if "extract_frame_task" in (job.func_name or "")
        ]
        # One slot is freed. One slot is filled. The pool stays at 4
        assert len(pool_entries()) + len(queued) == 4


def seed_image_frame(app, movie_id, size=(120, 80), token=None):
    """Seed a pooled frame with a real JPEG image, for the crop tests."""

    from PIL import Image

    from app.frames import POOL_KEY, frame_path

    token = token or f"imagetoken{movie_id:04d}"
    with app.app_context():
        os.makedirs(app.config["FRAME_POOL_DIR"], exist_ok=True)
        Image.new("RGB", size, (40, 90, 160)).save(frame_path(token), "JPEG")
    app.redis.hset(
        POOL_KEY,
        token,
        json.dumps(
            {"movie_id": movie_id, "extracted_at": int(time.time()), "offset": 12.3}
        ),
    )
    return token


def test_options_prefer_shared_cast_then_genre(app, admin_client, monkeypatch):
    """Prefer distractors with shared cast, then with shared genre (#201).

    The distractors follow the ladder that Glenn requested. An in-era
    film that shares the top-billed cast of the answer fills a slot
    first. Then an in-era film that shares a genre fills a slot. A plain
    in-era film fills a slot only after both."""

    import app.main.game as game

    from app import db
    from app.models import MovieCast, TMDBCredit, TMDBGenre

    # There are 3 options. Thus, 2 distractor slots decide the ladder

    monkeypatch.setitem(game.DIFFICULTIES, "difficult", 3)

    with app.app_context():
        answer = make_movie("Ladder Answer", 1960)
        make_movie_file(answer, "Bluray-1080p")
        castmate = make_movie("Ladder Castmate", 1961)
        genremate = make_movie("Ladder Genremate", 1961)
        plain = make_movie("Ladder Plain", 1961)
        for movie in (castmate, genremate, plain):
            make_movie_file(movie, "Bluray-1080p")
        lead = TMDBCredit(id=911911, name="Ladder Lead")
        db.session.add(lead)
        db.session.flush()
        for movie, order in ((answer, 0), (castmate, 3)):
            db.session.add(
                MovieCast(
                    movie_id=movie.id,
                    credit_id=lead.id,
                    character="Lead",
                    billing_order=order,
                )
            )
        genre = TMDBGenre(id=987654, name="Ladder Drama")
        db.session.add(genre)
        db.session.flush()
        answer.genres.append(genre)
        genremate.genres.append(genre)
        db.session.commit()
        answer_id = answer.id

    seed_frame(app, answer_id)
    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    assert "Ladder Castmate (1961)" in page
    assert "Ladder Genremate (1961)" in page
    assert "Ladder Plain (1961)" not in page


def test_options_fall_back_to_shared_genre_outside_the_era(
    app, admin_client, monkeypatch
):
    """Fall back to a shared genre outside the era (#201).

    When nothing is in the era of the answer, a same-genre film outside
    the era beats a random out-of-era film. This is the last real rung
    of the ladder before anything goes."""

    import app.main.game as game

    from app import db
    from app.models import TMDBGenre

    # There are 2 options. Thus, there is 1 distractor slot

    monkeypatch.setitem(game.DIFFICULTIES, "difficult", 2)

    with app.app_context():
        answer = make_movie("Ladder Era Answer", 1960)
        make_movie_file(answer, "Bluray-1080p")
        far_genre = make_movie("Ladder Far Genremate", 1990)
        far_plain = make_movie("Ladder Far Plain", 1991)
        for movie in (far_genre, far_plain):
            make_movie_file(movie, "Bluray-1080p")
        genre = TMDBGenre(id=987655, name="Ladder Noir")
        db.session.add(genre)
        db.session.flush()
        answer.genres.append(genre)
        far_genre.genres.append(genre)
        db.session.commit()
        answer_id = answer.id

    seed_frame(app, answer_id)
    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    assert "Ladder Far Genremate (1990)" in page
    assert "Ladder Far Plain (1991)" not in page


def test_extra_difficult_zooms_out_and_scores_points(app, admin_client, admin_id):
    """Play an Extra Difficult round with zoom-outs and points (#202).

    The round opens on a stage-one crop worth 3 points. Zoom Out widens
    the crop, and the round drops to 2 points. A mid-round miss widens
    the crop again to the full frame. A hit there banks 1 point. A
    first-look hit on the next round banks 3 points. The image route
    serves the crop of the server-side stage, never more. The film is
    rated. Thus, the points stay at their base values. The unrated 2x
    bonus has its own test."""

    import io
    import re

    from PIL import Image

    from app import db
    from app.models import UserFrameScore, UserMovieReview
    from app.viewing.diary import star_rating_fields

    with app.app_context():
        movie = make_movie("Extra Round Film", 2001)
        make_movie_file(movie, "Bluray-1080p")
        db.session.add(
            UserMovieReview(
                user_id=admin_id,
                movie_id=movie.id,
                liked=True,
                **star_rating_fields(4.0),
            )
        )
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id, size=(120, 80))

    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    assert 'name="guess"' in page
    assert 'name="zoom_out"' in page
    assert "3 points" in page
    assert "Extra Round Film" not in page  # no answer leak
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    def frame_size(query=""):
        response = admin_client.get(f"/game/frame/{token}{query}")
        return Image.open(io.BytesIO(response.data)).size

    # Stage one serves a 30% crop, even when the URL asks for more

    assert frame_size("?stage=1") == (36, 24)
    assert frame_size("?stage=3") == (36, 24)

    def post(data):
        return admin_client.post(
            "/game",
            data={"csrf_token": csrf, "token": token, "difficulty": "extra", **data},
        ).get_data(as_text=True)

    # Zoom Out widens the crop and drops the round to 2 points. A plain
    # revisit resumes the stage. It does not reset the stage

    body = post({"zoom_out": "y"})
    assert "2 points" in body
    assert frame_size("?stage=2") == (72, 48)
    assert "2 points" in admin_client.get("/game?difficulty=extra&unrated=1").get_data(
        as_text=True
    )

    # A mid-round miss zooms out to the full frame. It does not end the
    # round. Stage three offers no further Zoom Out

    body = post({"guess": "Wrong Film", "guess_submit": "y"})
    assert "Not <em>Wrong Film</em>" in body
    assert "1 point" in body
    assert 'name="zoom_out"' not in body
    assert frame_size() == (120, 80)

    # A full-frame hit banks 1 point and starts the streak

    body = post({"guess": "Extra Round Film", "guess_submit": "y"})
    assert "Correct" in body
    assert "(+1 point)" in body
    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="extra").one()
        assert (score.points, score.current_streak) == (1, 1)

    # The next round opens new at 3 points. A first-look hit banks all 3
    # points

    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    assert "3 points" in page
    body = post({"guess": "extra round film", "guess_submit": "y"})
    assert "(+3 points)" in body
    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="extra").one()
        assert (score.points, score.current_streak) == (4, 2)

    # The standings badge shows the running total

    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    assert "Points: 4" in page


def test_extra_difficult_full_frame_miss_ends_the_round(app, admin_client):
    """End the round on a full-frame miss (#202).

    The user gets no points. The streak resets. The reveal shows the
    answer."""

    import re

    from app import db
    from app.models import UserFrameScore

    with app.app_context():
        movie = make_movie("Extra Miss Film", 2002)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id)
    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    def post(data):
        return admin_client.post(
            "/game",
            data={"csrf_token": csrf, "token": token, "difficulty": "extra", **data},
        ).get_data(as_text=True)

    post({"zoom_out": "y"})
    post({"zoom_out": "y"})
    body = post({"guess": "Still Wrong", "guess_submit": "y"})
    assert "alert-danger" in body
    assert "Extra Miss Film" in body  # the reveal
    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="extra").one()
        assert (score.points, score.current_streak) == (0, 0)


def test_extra_skip_abandons_the_round(app, admin_client):
    """Abandon an untouched round with Skip.

    After the first zoom-out, the user must win, lose, or give up the
    round. Thus, the route ignores a hand-typed ?skip=1 (rule set by
    Glenn, 2026-08-27)."""

    import re

    from app import db

    with app.app_context():
        movie = make_movie("Extra Skip Film", 2003)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id)
    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    assert "skip=1" in page
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)
    admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "extra",
            "zoom_out": "y",
        },
    )

    assert "2 points" in admin_client.get("/game?difficulty=extra&unrated=1").get_data(
        as_text=True
    )
    # The round is zoomed out already. The skip parameter no longer
    # resets the round
    assert "2 points" in admin_client.get("/game?difficulty=extra&skip=1").get_data(
        as_text=True
    )


def test_extra_give_up_ends_the_round_as_a_miss(app, admin_client):
    """End the round as a miss when the user gives up.

    After the first zoom-out, I-give-up replaces Skip. The round ends
    with the reveal. The streak resets. No points bank. The game queues
    the replacement of the played frame (requested by Glenn,
    2026-08-27)."""

    import re

    from app import db
    from app.models import UserFrameScore

    with app.app_context():
        movie = make_movie("Surrender Film", 2007)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id)
    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    # An untouched round offers Skip, not I-give-up

    assert 'name="give_up"' not in page
    assert "skip=1" in page

    def post(data):
        return admin_client.post(
            "/game",
            data={"csrf_token": csrf, "token": token, "difficulty": "extra", **data},
        ).get_data(as_text=True)

    body = post({"zoom_out": "y"})
    assert 'name="give_up"' in body
    assert "skip=1" not in body

    # Give the user a streak to lose

    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="extra").one()
        score.current_streak = 3
        db.session.commit()

    body = post({"give_up": "y"})
    assert "alert-danger" in body
    assert "Surrender Film" in body  # the reveal
    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="extra").one()
        assert (score.current_streak, score.points, score.rounds_won) == (0, 0, 0)
    jobs = [
        app.transcode_queue.fetch_job(job_id)
        for job_id in app.transcode_queue.get_job_ids()
    ]
    assert [
        job.args[0] for job in jobs if "replace_frame_task" in (job.func_name or "")
    ] == [movie_id]

    # The round is over. The next visit deals a new round at 3 points

    assert "3 points" in admin_client.get("/game?difficulty=extra&unrated=1").get_data(
        as_text=True
    )


def test_crop_boxes_roam_the_whole_frame():
    """Put crop windows anywhere on the frame, not only in its middle.

    (Reported by Glenn, 2026-08-27.) The windows stay in bounds and
    nested. Thus, a zoom-out still reveals more of the same spot."""

    from app.main.game import _crop_box

    width, height = 1000, 600
    lefts, tops = [], []
    for n in range(200):
        token = f"roamtoken{n:04d}"
        s1 = _crop_box(token, 1, width, height)
        s2 = _crop_box(token, 2, width, height)
        assert 0 <= s1[0] and s1[2] <= width and 0 <= s1[1] and s1[3] <= height
        assert 0 <= s2[0] and s2[2] <= width and 0 <= s2[1] and s2[3] <= height
        # The window of stage one is inside the window of stage two
        assert s2[0] <= s1[0] and s1[2] <= s2[2]
        assert s2[1] <= s1[1] and s1[3] <= s2[3]
        lefts.append(s1[0])
        tops.append(s1[1])
    # The centres range across the frame. Some crops touch the edges
    assert min(lefts) == 0 and max(lefts) == width - int(width * 0.3)
    assert min(tops) == 0 and max(tops) == height - int(height * 0.3)


def test_rated_films_are_the_default_world(app, admin_client, admin_id):
    """Deal only rated films by default on the library-wide difficulties.

    This is the inverse of the old default (requested by Glenn,
    2026-08-27). The switch now *widens* the deals to unrated films. The
    switch persists across plain visits."""

    from app import db
    from app.models import UserMovieReview
    from app.viewing.diary import star_rating_fields

    with app.app_context():
        rated = make_movie("Filter Rated Film", 1990)
        make_movie_file(rated, "Bluray-1080p")
        unrated = make_movie("Filter Unrated Film", 1991)
        make_movie_file(unrated, "Bluray-1080p")
        db.session.add(
            UserMovieReview(
                user_id=admin_id,
                movie_id=rated.id,
                liked=True,
                **star_rating_fields(4.0),
            )
        )
        db.session.commit()
        rated_id, unrated_id = rated.id, unrated.id

    rated_token = seed_frame(app, rated_id)
    unrated_token = seed_frame(app, unrated_id)

    # Bare visits deal only the rated film, visit after visit

    for _ in range(3):
        page = admin_client.get("/game?difficulty=difficult").get_data(as_text=True)
        assert 'id="include-unrated" checked' not in page
        assert f'src="/game/frame/{rated_token}' in page
        assert unrated_token not in page

    # The switch widens the deals. The unrated frame is the only unseen
    # frame. Thus, it comes up immediately. The switch persists

    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    assert 'id="include-unrated" checked' in page
    assert f'src="/game/frame/{unrated_token}' in page
    page = admin_client.get("/game?difficulty=difficult").get_data(as_text=True)
    assert 'id="include-unrated" checked' in page

    # When the user clears the switch, the deals narrow to rated films

    page = admin_client.get("/game?difficulty=difficult&unrated=0").get_data(
        as_text=True
    )
    assert 'id="include-unrated" checked' not in page
    assert f'src="/game/frame/{rated_token}' in page


def test_rated_default_empty_state_offers_the_way_out(app, admin_client):
    """Offer the way out of an empty rated-only default.

    When the pool has no rated film, the page explains the rated-only
    default. It keeps the include-unrated switch on screen."""

    from app import db

    with app.app_context():
        unrated = make_movie("Filter Only Unrated", 1992)
        make_movie_file(unrated, "Bluray-1080p")
        db.session.commit()
        unrated_id = unrated.id

    seed_frame(app, unrated_id)
    page = admin_client.get("/game?difficulty=siracusa").get_data(as_text=True)
    assert "There are no frames for this difficulty yet." in page
    assert "Include films that I have not rated" in page
    assert "Rate some more films" in page
    assert 'id="include-unrated" checked' not in page


def test_win_rate_counts_skips_as_frames_seen(app, admin_client):
    """Count skips as frames seen in the win rate.

    Each dealt frame counts as seen, a skipped frame included. Only a
    correct guess counts as won. Thus, the badge shows wins over
    deals."""

    import re

    from app import db
    from app.models import UserFrameScore

    with app.app_context():
        answer = make_movie("Winrate Film", 1993)
        make_movie_file(answer, "Bluray-1080p")
        for n in range(8):
            make_movie(f"Winrate Distractor {n}", 1985 + n)
        db.session.commit()
        answer_id = answer.id

    token = seed_frame(app, answer_id)
    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    def guess(choice):
        reopen_rounds(app)
        return admin_client.post(
            "/game",
            data={
                "csrf_token": csrf,
                "token": token,
                "difficulty": "difficult",
                "choice": choice,
                "guess_submit": "y",
            },
        ).get_data(as_text=True)

    body = guess(str(answer_id))
    assert "Win rate: 100%" in body  # 1 seen, 1 won

    # A second deal (in effect, a skip) counts as 1 more frame seen

    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    assert "Win rate: 50%" in page

    guess("999999")
    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="difficult").one()
        assert (score.rounds_seen, score.rounds_won) == (2, 1)


def test_extra_resume_counts_one_frame_seen(app, admin_client):
    """Count a resumed Extra round as 1 frame seen.

    A plain visit that resumes a live Extra round is not 1 more frame
    seen. Only a new deal (a skip included) counts."""

    from app import db
    from app.models import UserFrameScore

    with app.app_context():
        movie = make_movie("Extra Seen Film", 2004)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    seed_image_frame(app, movie_id)
    admin_client.get("/game?difficulty=extra&unrated=1")
    admin_client.get("/game?difficulty=extra&unrated=1")  # resumes, no new deal
    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="extra").one()
        assert score.rounds_seen == 1

    admin_client.get("/game?difficulty=extra&skip=1")  # abandons and deals
    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="extra").one()
        assert score.rounds_seen == 2


def test_profile_reset_wipes_frame_standings(app, admin_client, admin_id):
    """Delete the frame standings with the reset button of the profile.

    The button deletes each standings row of the user: the streaks, the
    points, and the win stats together."""

    import re

    from app import db
    from app.models import UserFrameScore

    with app.app_context():
        for difficulty, best in (("difficult", 4), ("extra", 2)):
            db.session.add(
                UserFrameScore(
                    user_id=admin_id,
                    difficulty=difficulty,
                    current_streak=1,
                    best_streak=best,
                    points=7,
                    rounds_seen=10,
                    rounds_won=5,
                )
            )
        db.session.commit()

    page = admin_client.get("/profile").get_data(as_text=True)
    assert 'name="reset_frames_submit"' in page
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)
    body = admin_client.post(
        "/profile",
        data={"csrf_token": csrf, "reset_frames_submit": "Reset game scores"},
        follow_redirects=True,
    ).get_data(as_text=True)
    assert "Reset your Name That Frame scores" in body
    with app.app_context():
        assert UserFrameScore.query.count() == 0


def test_finished_rounds_queue_a_frame_replacement(app, admin_client):
    """Queue a frame replacement after a finished round.

    A graded reveal queues the per-round top-up for the played film. A
    deal or a skip alone never does (requested by Glenn, 2026-08-27)."""

    import re

    from app import db

    with app.app_context():
        answer = make_movie("Topup Answer Film", 1994)
        make_movie_file(answer, "Bluray-1080p")
        for n in range(8):
            make_movie(f"Topup Distractor {n}", 1985 + n)
        db.session.commit()
        answer_id = answer.id

    token = seed_frame(app, answer_id)

    def replacement_jobs():
        jobs = [
            app.transcode_queue.fetch_job(job_id)
            for job_id in app.transcode_queue.get_job_ids()
        ]
        return [
            job.args[0] for job in jobs if "replace_frame_task" in (job.func_name or "")
        ]

    # A deal (and a second deal, a skip) queues nothing

    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    admin_client.get("/game?difficulty=difficult&unrated=1")
    assert replacement_jobs() == []

    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)
    admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "difficult",
            "choice": str(answer_id),
            "guess_submit": "y",
        },
    )
    assert replacement_jobs() == [answer_id]


def test_extra_round_queues_replacement_only_at_the_end(app, admin_client):
    """Queue the replacement only at the end of an Extra round.

    Zoom-outs and mid-round misses keep the round alive. The top-up runs
    1 time, when the round ends."""

    import re

    from app import db

    with app.app_context():
        movie = make_movie("Topup Extra Film", 2005)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id)
    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    def post(data):
        return admin_client.post(
            "/game",
            data={"csrf_token": csrf, "token": token, "difficulty": "extra", **data},
        )

    def replacement_jobs():
        jobs = [
            app.transcode_queue.fetch_job(job_id)
            for job_id in app.transcode_queue.get_job_ids()
        ]
        return [
            job.args[0] for job in jobs if "replace_frame_task" in (job.func_name or "")
        ]

    post({"zoom_out": "y"})
    post({"guess": "Wrong Film", "guess_submit": "y"})  # mid-round miss
    assert replacement_jobs() == []

    post({"guess": "Topup Extra Film", "guess_submit": "y"})
    assert replacement_jobs() == [movie_id]


def test_replace_frame_task_swaps_in_an_unpooled_film(app, monkeypatch):
    """Swap an unpooled film into the pool.

    The top-up extracts a film that the pool does not hold. On success,
    it retires the frame of the played film. When the whole library is
    pooled, it extracts the played film itself again."""

    import app.frames as frames

    from app import db
    from app.frames import POOL_KEY, replace_frame_task

    with app.app_context():
        played = make_movie("Swap Played Film", 1990)
        make_movie_file(played, "Bluray-1080p")
        fresh = make_movie("Swap Fresh Film", 1991)
        make_movie_file(fresh, "Bluray-1080p")
        db.session.commit()
        played_id, fresh_id = played.id, fresh.id

    played_token = seed_frame(app, played_id)
    extracted = []
    monkeypatch.setattr(
        frames,
        "extract_frame_task",
        lambda movie_id: extracted.append(movie_id) or True,
    )

    with app.app_context():
        assert replace_frame_task(played_id) == fresh_id
    assert extracted == [fresh_id]
    assert not app.redis.hexists(POOL_KEY, played_token)

    # The whole library is pooled. The played film comes back on a new
    # frame. Its current frame stays until the real extraction replaces it

    played_token = seed_frame(app, played_id)
    seed_frame(app, fresh_id)
    with app.app_context():
        assert replace_frame_task(played_id) == played_id
    assert extracted == [fresh_id, played_id]
    assert app.redis.hexists(POOL_KEY, played_token)


def test_frame_pool_tasks_stay_off_the_running_banners(app):
    """Keep the frame pool tasks off the running banners.

    Frame extractions and per-round replacements never show as
    top-of-page task alerts. In the middle of a game, they disrupt the
    round. They also name films that are about to become answers. But
    the queue page still lists them."""

    from rq.registry import StartedJobRegistry

    from app.models import User
    from tests.conftest import ADMIN_EMAIL

    with app.app_context():
        replace_job = app.transcode_queue.enqueue(
            "app.frames.replace_frame_task",
            args=(1,),
            description="Replacing the played frame from 'Secret Answer'",
        )
        extract_job = app.transcode_queue.enqueue(
            "app.frames.extract_frame_task",
            args=(1,),
            description="Extracting a frame from 'Secret Answer'",
        )
        visible_job = app.transcode_queue.enqueue(
            "app.media.triage.generate_audio_comparison",
            args=(1,),
            description="Transcoding a visible file",
        )
        # StartedJobRegistry.add raises NotImplementedError in rq 2. Thus,
        # the test writes the sorted set of the registry directly
        registry = StartedJobRegistry("fitzflix-transcode", connection=app.redis)
        for job in (replace_job, extract_job, visible_job):
            app.redis.zadd(registry.key, {job.id: int(time.time()) + 300})

        details = User.query.filter_by(email=ADMIN_EMAIL).one().get_queue_details()
        running = " ".join(task["description"] for task in details["running"])
        assert "Transcoding a visible file" in running
        assert "Secret Answer" not in running
        listed = " ".join(task["description"] for task in details["all"])
        assert "Replacing the played frame" in listed
        assert "Extracting a frame" in listed


def test_difficulty_picker_is_a_radio_group(app, admin_client):
    """Render the difficulty switcher as 1 radio button group.

    The current level is checked."""

    import re

    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    assert 'aria-label="Difficulty"' in page
    assert 'class="btn-check"' in page
    assert re.search(r'id="difficulty-difficult"[^>]*\schecked', page)
    assert not re.search(r'id="difficulty-easy"[^>]*\schecked', page)
    assert 'id="difficulty-extra"' in page


def test_fuzzy_matching_disregards_punctuation(app, admin_client):
    """Ignore punctuation in the fuzzy match.

    A title with much punctuation matches its plain spelling. 'mash'
    names M*A*S*H (reported by Glenn, 2026-08-27). A wrong film is still
    a wrong film."""

    import re

    from app import db

    with app.app_context():
        movie = make_movie("M*A*S*H", 1970)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_frame(app, movie_id)
    page = admin_client.get("/game?difficulty=siracusa&unrated=1").get_data(
        as_text=True
    )
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    def guess(text):
        reopen_rounds(app)
        return admin_client.post(
            "/game",
            data={
                "csrf_token": csrf,
                "token": token,
                "difficulty": "siracusa",
                "guess": text,
                "guess_submit": "y",
            },
        ).get_data(as_text=True)

    assert "Correct" in guess("mash")
    assert "Correct" in guess("M*A*S*H")
    assert "Correct" in guess("m.a.s.h.")
    assert "alert-danger" in guess("Catch-22")


def test_unrated_watches_do_not_count_as_rated(app, admin_client, admin_id):
    """Do not count an unrated watch as rated.

    A diary row without a star rating, for example a Netflix-import
    watch, satisfies neither Easy nor the rated-only default. Glenn
    reported this on 2026-08-27 (the Conversation report). 'Seen'
    surfaced films that nobody remembers. Thus, the filter now means
    rated."""

    from app import db
    from app.models import UserMovieReview
    from app.viewing.diary import star_rating_fields

    with app.app_context():
        watched = make_movie("Unrated Watch Film", 1974)
        make_movie_file(watched, "Bluray-1080p")
        rated = make_movie("Rated Film Proper", 1975)
        make_movie_file(rated, "Bluray-1080p")
        db.session.add(
            UserMovieReview(user_id=admin_id, movie_id=watched.id, liked=False)
        )
        db.session.add(
            UserMovieReview(
                user_id=admin_id,
                movie_id=rated.id,
                liked=True,
                **star_rating_fields(4.0),
            )
        )
        db.session.commit()
        watched_id, rated_id = watched.id, rated.id

    watched_token = seed_frame(app, watched_id)
    rated_token = seed_frame(app, rated_id)

    for difficulty in ("easy", "difficult"):
        for _ in range(3):
            page = admin_client.get(f"/game?difficulty={difficulty}").get_data(
                as_text=True
            )
            assert f'src="/game/frame/{rated_token}' in page
            assert watched_token not in page


def test_pool_floor_ignores_unrated_watches(app, monkeypatch, admin_id):
    """Ignore unrated watches in the pool floor.

    The nightly rated floor matches the tightened world of the game. An
    unrated watch cannot claim a floor slot. If it could, the floor
    would pool films that Easy can no longer deal."""

    from app import db
    from app.models import UserMovieReview
    from app.frames import refresh_frame_pool_task
    from app.viewing.diary import star_rating_fields

    monkeypatch.setitem(app.config, "FRAME_POOL_SIZE", 1)
    monkeypatch.setitem(app.config, "FRAME_POOL_ROTATE", 1)
    monkeypatch.setitem(app.config, "FRAME_POOL_MIN_RATED", 1)

    with app.app_context():
        watched = make_movie("Floor Unrated Watch", 1976)
        make_movie_file(watched, "Bluray-1080p")
        rated = make_movie("Floor Rated Star", 1977)
        make_movie_file(rated, "Bluray-1080p")
        db.session.add(
            UserMovieReview(user_id=admin_id, movie_id=watched.id, liked=False)
        )
        db.session.add(
            UserMovieReview(
                user_id=admin_id,
                movie_id=rated.id,
                liked=True,
                **star_rating_fields(3.5),
            )
        )
        db.session.commit()
        rated_id = rated.id

        refresh_frame_pool_task()
        jobs = [
            app.transcode_queue.fetch_job(job_id)
            for job_id in app.transcode_queue.get_job_ids()
        ]
        queued = [
            job.args[0] for job in jobs if "extract_frame_task" in (job.func_name or "")
        ]
        # The 1 slot goes to the starred film, not to the bare watch
        assert queued == [rated_id]


def test_zoom_crops_avoid_letterbox_bars(app, admin_client):
    """Keep the zoom crops off the letterbox bars.

    Extra Difficult crops stay inside the active picture area of the
    frame. Thus, a zoom window never goes onto baked-in letterbox or
    pillarbox bars (reported by Glenn, 2026-08-27). An all-dark frame
    falls back to the whole frame."""

    import io

    from PIL import Image

    from app import db
    from app.frames import POOL_KEY, frame_path
    from app.main.game import ACTIVE_LUMA, _active_picture_box, _crop_box

    # This is a letterboxed frame: a grey picture between 20px black bars

    frame = Image.new("RGB", (200, 100), (0, 0, 0))
    frame.paste(Image.new("RGB", (200, 60), (128, 128, 128)), (0, 20))
    active = _active_picture_box(frame)
    assert active == (0, 20, 200, 80)

    for n in range(100):
        token = f"barstoken{n:04d}"
        s1 = _crop_box(token, 1, 200, 100, active)
        s2 = _crop_box(token, 2, 200, 100, active)
        for box in (s1, s2):
            assert box[1] >= 20 and box[3] <= 80  # never into the bars
            assert box[0] >= 0 and box[2] <= 200
        # The stages still nest inside the active area
        assert s2[0] <= s1[0] and s1[2] <= s2[2]
        assert s2[1] <= s1[1] and s1[3] <= s2[3]

    # There are no bright pixels at all. There is no active box. The
    # callers use the whole frame

    assert _active_picture_box(Image.new("RGB", (50, 40), (0, 0, 0))) is None

    # End to end, a letterboxed pooled frame serves bar-free crops

    with app.app_context():
        movie = make_movie("Letterboxed Film", 2006)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id
        os.makedirs(app.config["FRAME_POOL_DIR"], exist_ok=True)
        token = "barstokenlive"
        frame.save(frame_path(token), "JPEG", quality=95)
    app.redis.hset(
        POOL_KEY,
        token,
        json.dumps(
            {"movie_id": movie_id, "extracted_at": int(time.time()), "offset": 1.0}
        ),
    )

    admin_client.get("/game?difficulty=extra&unrated=1")
    served = admin_client.get(f"/game/frame/{token}?stage=1")
    crop = Image.open(io.BytesIO(served.data)).convert("L")
    darkest, _ = crop.getextrema()
    assert darkest > ACTIVE_LUMA  # not a single letterbox pixel
    assert crop.size[0] == 60  # 30% of the frame width
    assert crop.size[1] < 24  # 30% of the ~60px active height, not the 100px frame


def test_fuzzy_matching_accepts_the_pre_subtitle_title(app, admin_client):
    """Accept the part of a title before its subtitle.

    That part stands alone. 'Rogue One' names 'Rogue One: A Star Wars
    Story' (reported by Glenn, 2026-08-27). The filename-safe ' - ' form
    of local titles splits the same way. A different film still
    misses."""

    import re

    from app import db

    with app.app_context():
        # The local title has the filename-safe dash. TMDB has the colon
        movie = make_movie("Rogue One - A Star Wars Story", 2016)
        movie.tmdb_title = "Rogue One: A Star Wars Story"
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_frame(app, movie_id)
    page = admin_client.get("/game?difficulty=siracusa&unrated=1").get_data(
        as_text=True
    )
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    def guess(text):
        reopen_rounds(app)
        return admin_client.post(
            "/game",
            data={
                "csrf_token": csrf,
                "token": token,
                "difficulty": "siracusa",
                "guess": text,
                "guess_submit": "y",
            },
        ).get_data(as_text=True)

    assert "Correct" in guess("Rogue One")
    assert "Correct" in guess("rogue one a star wars story")
    assert "alert-danger" in guess("Solo")
    assert "alert-danger" in guess("A New Hope")


def test_fuzzy_matching_accepts_the_subtitle_alone(app, admin_client):
    """Accept the subtitle alone.

    The half after the colon stands alone too. People name that film
    'Wrath of Khan' (requested by Glenn, 2026-08-27)."""

    import re

    from app import db

    with app.app_context():
        movie = make_movie("Star Trek II - The Wrath of Khan", 1982)
        movie.tmdb_title = "Star Trek II: The Wrath of Khan"
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_frame(app, movie_id)
    page = admin_client.get("/game?difficulty=siracusa&unrated=1").get_data(
        as_text=True
    )
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    def guess(text):
        reopen_rounds(app)
        return admin_client.post(
            "/game",
            data={
                "csrf_token": csrf,
                "token": token,
                "difficulty": "siracusa",
                "guess": text,
                "guess_submit": "y",
            },
        ).get_data(as_text=True)

    assert "Correct" in guess("wrath of khan")
    assert "Correct" in guess("The Wrath of Khan")
    assert "Correct" in guess("star trek ii")
    assert "alert-danger" in guess("The Search for Spock")


def test_fuzzy_matching_folds_spelled_numbers_to_digits(app, admin_client, admin_id):
    """Fold spelled numbers to digits in the fuzzy match.

    Digits and their spelled-out forms are interchangeable. 'Pelham 123'
    names 'The Taking of Pelham One Two Three'. 'apollo thirteen' names
    Apollo 13 (reported by Glenn, 2026-08-27)."""

    import re

    from app import db

    with app.app_context():
        pelham = make_movie("The Taking of Pelham One Two Three", 1974)
        make_movie_file(pelham, "Bluray-1080p")
        apollo = make_movie("Apollo 13", 1995)
        make_movie_file(apollo, "Bluray-1080p")
        db.session.commit()
        pelham_id, apollo_id = pelham.id, apollo.id

    pelham_token = seed_frame(app, pelham_id)
    apollo_token = seed_frame(app, apollo_id)
    page = admin_client.get("/game?difficulty=siracusa&unrated=1").get_data(
        as_text=True
    )
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    def guess(token, text):
        open_round(app, admin_id, token, "siracusa")
        return admin_client.post(
            "/game",
            data={
                "csrf_token": csrf,
                "token": token,
                "difficulty": "siracusa",
                "guess": text,
                "guess_submit": "y",
            },
        ).get_data(as_text=True)

    assert "Correct" in guess(pelham_token, "The Taking of Pelham 123")
    assert "Correct" in guess(pelham_token, "taking of pelham one two three")
    assert "alert-danger" in guess(pelham_token, "The French Connection")
    assert "Correct" in guess(apollo_token, "apollo thirteen")
    assert "Correct" in guess(apollo_token, "Apollo 13")


def test_a_number_of_2_words_is_one_number(app):
    """A tens and a units word are 1 number, a century and 2 digits a year (#771).

    'twenty one' names 21, and 'nineteen eighty four' names 1984. A
    century word is 'eighteen', 'nineteen' or 'twenty'. Only a number in
    words of 2 digits joins the century, and digits that the text has
    already are never joined. A guess with an other sequel number still
    fails (#491)."""

    from app import db
    from app.main.game import _fuzzy_match, _normalize
    from app.models import Movie

    assert _normalize("twenty ten") == "2010"
    assert _normalize("eighteen twelve overture") == "1812 overture"
    assert _normalize("nineteen five") == "19 5"
    assert _normalize("nineteen 84") == "19 84"

    films = [
        ("21", 2008),
        ("Winchester '73", 1950),
        ("Summer of '42", 1971),
        ("Nineteen Eighty-Four", 1984),
        ("1984", 1956),
        ("Apollo 13", 1995),
        ("Rocky", 1976),
        ("Rocky II", 1979),
        ("Toy Story 2", 1999),
        ("Toy Story 3", 2010),
    ]
    with app.app_context():
        ids = {}
        for title, year in films:
            movie = make_movie(title, year)
            make_movie_file(movie, "Bluray-1080p")
            ids[title] = movie.id
        db.session.commit()

        def grade(guess, title):
            return _fuzzy_match(guess, db.session.get(Movie, ids[title]))

        assert grade("winchester seventy three", "Winchester '73")
        assert grade("winchester seventy-three", "Winchester '73")
        assert grade("summer of forty two", "Summer of '42")
        assert grade("twenty one", "21")
        assert grade("twenty-one", "21")
        assert grade("1984", "Nineteen Eighty-Four")
        assert grade("nineteen eighty four", "1984")
        assert grade("nineteen eighty-four", "Nineteen Eighty-Four")
        assert grade("apollo thirteen", "Apollo 13")
        assert grade("Apollo 13", "Apollo 13")
        for title, _ in films:
            assert grade(title, title), title

        assert not grade("rocky two", "Rocky")
        assert not grade("rocky", "Rocky II")
        assert not grade("toy story 3", "Toy Story 2")
        assert not grade("toy story three", "Toy Story 2")
        assert not grade("twenty two", "21")
        assert not grade("winchester seventy four", "Winchester '73")


def test_extra_unrated_hit_earns_a_hidden_double_bonus(app, admin_client):
    """Double the points for an unrated film on Extra Difficult, in secret.

    A correct guess of an unrated film doubles the points of the stage.
    But the round prompt continues to show the base points. A prompt of
    'guess now for 6 points' would itself mark the film as unrated. Only
    the toggle label and the reveal afterwards show the bonus."""

    import re

    from app import db
    from app.models import UserFrameScore

    with app.app_context():
        movie = make_movie("Bonus Secret Film", 2008)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id)
    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    assert "(2&times; point bonus)" in page  # the toggle label may say so
    assert "3 points" in page  # the prompt shows base points only
    assert "6 points" not in page
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    def post(data):
        return admin_client.post(
            "/game",
            data={"csrf_token": csrf, "token": token, "difficulty": "extra", **data},
        ).get_data(as_text=True)

    # A first-look hit banks 3 points doubled to 6. Only now does the
    # page say why

    body = post({"guess": "Bonus Secret Film", "guess_submit": "y"})
    assert "(+6 points, with the 2&times; bonus for an unrated film)" in body
    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="extra").one()
        assert (score.points, score.current_streak) == (6, 1)

    # A stage-two hit banks 2 points doubled to 4 the same way

    page = admin_client.get("/game?difficulty=extra").get_data(as_text=True)
    assert "3 points" in page and "6 points" not in page  # no leak
    post({"zoom_out": "y"})
    body = post({"guess": "bonus secret film", "guess_submit": "y"})
    assert "(+4 points, with the 2&times; bonus for an unrated film)" in body
    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="extra").one()
        assert (score.points, score.current_streak) == (10, 2)


def test_extra_rated_hit_earns_no_bonus_when_the_game_cannot_deal_the_film(
    app, admin_client
):
    """The bonus asks if the player rated the film, not if the game can deal it (#704).

    The films that the game can deal have a main-feature file and a
    TMDB id. A pooled frame can be older than its film: the pool is
    pruned 1 time each day. A rated film outside that rule is still a
    rated film, and a correct guess earns the base points."""

    import re

    from app import db
    from app.models import User, UserFrameScore, UserMovieReview
    from app.viewing.diary import star_rating_fields

    with app.app_context():
        # A home movie has a file and no TMDB id. The game cannot deal it.

        movie = make_movie("Rated Secret Film", 2008, tmdb_id=None)
        make_movie_file(movie, "Bluray-1080p")
        admin = User.query.filter_by(admin=True).first()
        db.session.add(
            UserMovieReview(
                user_id=admin.id, movie_id=movie.id, **star_rating_fields(4.0)
            )
        )
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id)
    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)
    body = admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "extra",
            "guess": "Rated Secret Film",
            "guess_submit": "y",
        },
    ).get_data(as_text=True)
    assert "bonus for an unrated film" not in body
    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="extra").one()
        assert score.points == 3


def test_zoomed_win_offers_bragging_rights(app, admin_client):
    """Offer bragging rights after a zoomed win.

    A correct guess while still zoomed in stores the winning crop under
    a share token (requested by Glenn, 2026-08-27). The reveal offers
    the exact brag message and the stored PNG. The PNG matches the crop
    of the stage. It outlives the played frame. A full-frame win and a
    miss offer nothing."""

    import io
    import re

    from PIL import Image

    from app import db
    from app.frames import POOL_KEY, frame_path
    from app.main.game import BRAG_KEY

    with app.app_context():
        movie = make_movie("Brag Film", 2010)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id, size=(120, 80))
    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    def post(data):
        return admin_client.post(
            "/game",
            data={"csrf_token": csrf, "token": token, "difficulty": "extra", **data},
        ).get_data(as_text=True)

    body = post({"guess": "Brag Film", "guess_submit": "y"})
    assert 'id="brag-box"' in body
    assert (
        'data-brag-text="I was able to guess Brag Film (2010) from just this image"'
        in body
    )
    # There is a share sheet plus image-copy only (Glenn, 2026-08-27). A
    # paste gives 1 clipboard representation. Thus, there is no
    # message-copy button
    assert 'id="brag-share"' in body
    assert 'id="brag-copy-image"' in body
    assert 'id="brag-copy-text"' not in body
    share_token = re.search(r'data-brag-url="/game/brag/([A-Za-z0-9_-]+)"', body).group(
        1
    )

    # The stored image is the stage-one crop as PNG, with a TTL. It
    # outlives the replacement of the played frame

    response = admin_client.get(f"/game/brag/{share_token}")
    assert response.status_code == 200
    assert response.mimetype == "image/png"
    assert Image.open(io.BytesIO(response.data)).size == (36, 24)
    assert app.redis.ttl(BRAG_KEY.format(token=share_token)) > 0
    app.redis.hdel(POOL_KEY, token)
    with app.app_context():
        os.remove(frame_path(token))
    assert admin_client.get(f"/game/brag/{share_token}").status_code == 200

    # The route is auth-gated like the frames themselves. An unknown
    # token gets a 404

    assert app.test_client().get(f"/game/brag/{share_token}").status_code == 302
    assert admin_client.get("/game/brag/nosuchbragtoken").status_code == 404

    # A full-frame win is only a win. There is no brag on the stage-three
    # reveal. There is no brag on a miss

    token = seed_image_frame(app, movie_id, size=(120, 80), token="bragtoken0002")
    admin_client.get("/game?difficulty=extra")
    post({"zoom_out": "y", "token": "bragtoken0002"})
    post({"zoom_out": "y", "token": "bragtoken0002"})
    body = post({"guess": "Brag Film", "guess_submit": "y", "token": "bragtoken0002"})
    assert "Correct" in body
    assert 'id="brag-box"' not in body

    token = seed_image_frame(app, movie_id, size=(120, 80), token="bragtoken0003")
    admin_client.get("/game?difficulty=extra")
    body = post({"guess": "Wrong Film", "guess_submit": "y", "token": "bragtoken0003"})
    body = post({"guess": "Still Wrong", "guess_submit": "y", "token": "bragtoken0003"})
    body = post({"guess": "Wrong Again", "guess_submit": "y", "token": "bragtoken0003"})
    assert "alert-danger" in body
    assert 'id="brag-box"' not in body


def test_game_reopens_at_the_last_chosen_difficulty(app, admin_client):
    """Reopen the game at the last chosen difficulty.

    A plain /game visit resumes the difficulty that the user chose last.
    It does not reset to Easy (requested by Glenn, 2026-08-27)."""

    import re

    page = admin_client.get("/game").get_data(as_text=True)
    assert re.search(r'id="difficulty-easy"[^>]*\schecked', page)

    admin_client.get("/game?difficulty=siracusa")
    page = admin_client.get("/game").get_data(as_text=True)
    assert re.search(r'id="difficulty-siracusa"[^>]*\schecked', page)
    assert not re.search(r'id="difficulty-easy"[^>]*\schecked', page)

    # An unknown slug falls back to the remembered pick, not to Easy

    page = admin_client.get("/game?difficulty=bogus").get_data(as_text=True)
    assert re.search(r'id="difficulty-siracusa"[^>]*\schecked', page)


def test_extraction_rejects_black_frames_and_retries(app, monkeypatch):
    """Reject black frames and retry the extraction.

    A black frame never enters the pool (reported by Glenn, the Empire
    Strikes Back report, 2026-08-27). The extraction inspects what it
    got. It retries at new offsets while the frame is almost all black.
    When each attempt is black, it gives up and pools nothing."""

    import app.frames as frames

    from PIL import Image

    from app import db

    with app.app_context():
        movie = make_movie("Black Frame Film", 1980)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    monkeypatch.setattr(frames, "_probe_duration", lambda path: 3600.0)
    attempts = []

    def dark_then_bright(cmd, **kwargs):
        colour = (0, 0, 0) if len(attempts) < 2 else (128, 128, 128)
        attempts.append(cmd[-1])
        Image.new("RGB", (120, 80), colour).save(cmd[-1], "JPEG")

    monkeypatch.setattr(frames.subprocess, "run", dark_then_bright)
    with app.app_context():
        assert frames.extract_frame_task(movie_id) is True
        entries = frames.pool_entries()
    assert len(attempts) == 3  # 2 black frames retried, the 3rd pooled
    assert len(entries) == 1

    # Each attempt is black. Nothing pools. No orphan image remains

    app.redis.delete(frames.POOL_KEY)
    attempts.clear()

    def always_black(cmd, **kwargs):
        attempts.append(cmd[-1])
        Image.new("RGB", (120, 80), (0, 0, 0)).save(cmd[-1], "JPEG")

    monkeypatch.setattr(frames.subprocess, "run", always_black)
    with app.app_context():
        assert frames.extract_frame_task(movie_id) is False
        assert frames.pool_entries() == {}
    assert len(attempts) == frames.FRAME_ATTEMPTS
    assert not os.path.isfile(attempts[-1])


def test_zoom_crops_hunt_for_light_inside_the_active_area(app, admin_client):
    """Steer the crop centre onto real picture inside the active area.

    The active-area box is a bounding box, not a mask. Thus, a frame
    that is mostly black inside the box could serve an all-black window.
    An example is a ship against empty space (reported by Glenn, the
    Empire Strikes Back report, 2026-08-27). The chosen window holds
    real content. The stages still nest."""

    import io

    from PIL import Image

    from app import db
    from app.frames import ACTIVE_LUMA, POOL_KEY, frame_path
    from app.main.game import _active_picture_box, _crop_box, _crop_centre

    # The left 55% is bright picture. A lone 'star' at the far corner
    # stretches the active box across the whole frame

    frame = Image.new("RGB", (400, 200), (0, 0, 0))
    frame.paste(Image.new("RGB", (220, 200), (150, 150, 150)), (0, 0))
    frame.paste(Image.new("RGB", (4, 4), (200, 200, 200)), (396, 196))
    active = _active_picture_box(frame)
    assert active == (0, 0, 400, 200)  # the box alone cannot avoid the dark

    grey = frame.convert("L")
    for n in range(60):
        token = f"spacetoken{n:04d}"
        centre = _crop_centre(token, frame, active)
        s1 = _crop_box(token, 1, 400, 200, active, centre=centre)
        s2 = _crop_box(token, 2, 400, 200, active, centre=centre)
        histogram = grey.crop(s1).histogram()
        assert sum(histogram[ACTIVE_LUMA + 1 :]) / sum(histogram) >= 0.1
        # The stages still nest around the shared centre
        assert s2[0] <= s1[0] and s1[2] <= s2[2]
        assert s2[1] <= s1[1] and s1[3] <= s2[3]

    # End to end, the pooled 'space' frame serves a stage-one crop with
    # real picture in it

    with app.app_context():
        movie = make_movie("Space Shot Film", 2009)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id
        os.makedirs(app.config["FRAME_POOL_DIR"], exist_ok=True)
        token = "spacetokenlive"
        frame.save(frame_path(token), "JPEG", quality=95)
    app.redis.hset(
        POOL_KEY,
        token,
        json.dumps(
            {"movie_id": movie_id, "extracted_at": int(time.time()), "offset": 1.0}
        ),
    )

    admin_client.get("/game?difficulty=extra&unrated=1")
    served = admin_client.get(f"/game/frame/{token}?stage=1")
    crop = Image.open(io.BytesIO(served.data)).convert("L")
    histogram = crop.histogram()
    assert sum(histogram[ACTIVE_LUMA + 1 :]) / sum(histogram) >= 0.1


def test_grade_round_is_the_rule_of_each_action(app):
    from app.main.game import EXTRA_STAGES, Outcome, grade_round

    assert EXTRA_STAGES == 3
    assert grade_round("easy", None, False, False, True) == Outcome(
        True, None, None, True
    )
    assert grade_round("hard", None, False, False, False) == Outcome(
        True, None, None, False
    )
    cases = [
        # (stage, zoom_out, gave_up, correct) -> Outcome
        ((1, True, False, False), Outcome(False, 2, None, False)),
        ((3, True, False, False), Outcome(False, 3, None, False)),
        ((1, False, False, False), Outcome(False, 2, None, False)),
        ((2, False, False, False), Outcome(False, 3, None, False)),
        ((3, False, False, False), Outcome(True, None, 0, False)),
        ((2, False, True, False), Outcome(True, None, 0, False)),
        ((1, False, False, True), Outcome(True, None, 3, True)),
        ((3, False, False, True), Outcome(True, None, 1, True)),
    ]
    for args, outcome in cases:
        assert grade_round("extra", *args) == outcome, args


def test_apply_outcome_updates_the_score_row(app):
    from types import SimpleNamespace

    from app.main.game import Outcome, apply_outcome

    score = SimpleNamespace(
        points=None, current_streak=2, best_streak=2, rounds_won=None
    )
    assert apply_outcome(score, Outcome(True, None, None, True)) is True
    assert (score.points, score.current_streak, score.best_streak) == (None, 3, 3)
    assert score.rounds_won == 1

    assert apply_outcome(score, Outcome(True, None, 0, False)) is False
    assert (score.points, score.current_streak, score.best_streak) == (0, 0, 3)
    assert score.rounds_won == 1

    assert apply_outcome(score, Outcome(True, None, 6, True)) is False
    assert (score.points, score.current_streak, score.rounds_won) == (6, 1, 2)


def test_two_overlapping_extra_posts_grade_the_round_once(
    app, admin_client, admin_id, monkeypatch
):
    """Two posts of 1 token both read the live round. Only 1 banks (#477).

    The test makes both posts see the round at its final stage, as two
    overlapping requests on two workers do."""

    import re

    from app import db
    from app.main import game
    from app.models import UserFrameScore

    with app.app_context():
        movie = make_movie("Double Tap Film", 2003)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id, size=(120, 80))
    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)
    live = {"token": token, "stage": game.EXTRA_STAGES}
    app.redis.set(game.EXTRA_ROUND_KEY.format(user_id=admin_id), json.dumps(live))
    monkeypatch.setattr(game, "_extra_round", lambda: dict(live))

    def post():
        return admin_client.post(
            "/game",
            data={
                "csrf_token": csrf,
                "token": token,
                "difficulty": "extra",
                "guess": "Double Tap Film",
                "guess_submit": "y",
            },
        )

    first = post()
    assert first.status_code == 200
    assert "Correct" in first.get_data(as_text=True)
    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="extra").one()
        banked = (score.points, score.current_streak)
    assert banked[0] > 0 and banked[1] == 1

    second = post()
    assert second.status_code == 302
    with app.app_context():
        db.session.expire_all()
        score = UserFrameScore.query.filter_by(difficulty="extra").one()
        assert (score.points, score.current_streak) == banked


def test_a_malformed_pool_entry_leaves_the_pool(app):
    """A malformed field and its image go, not only out of the answer (#471)."""

    from app import frames

    with app.app_context():
        os.makedirs(app.config["FRAME_POOL_DIR"], exist_ok=True)
        bad_json = "malformedjson01"
        with open(frames.frame_path(bad_json), "wb") as handle:
            handle.write(b"jpegbytes")
        app.redis.hset(frames.POOL_KEY, bad_json, "{not json")
        app.redis.hset(frames.POOL_KEY, "notadict0001", json.dumps(5))
        app.redis.hset(frames.POOL_KEY, "../escape", json.dumps({"movie_id": 1}))
        good = seed_frame(app, 4711)
        try:
            entries = frames.pool_entries()
            assert set(entries) == {good}
            fields = {field.decode() for field in app.redis.hkeys(frames.POOL_KEY)}
            assert fields == {good}
            assert not os.path.exists(frames.frame_path(bad_json))
            assert os.path.exists(frames.frame_path(good))
        finally:
            app.redis.delete(frames.POOL_KEY)
            os.remove(frames.frame_path(good))


def test_a_live_extra_round_cannot_be_revealed_as_siracusa(app, admin_client):
    """The Siracusa post of the live Extra token redirects with no reveal (#490)."""

    import re

    from app import db
    from app.models import UserFrameScore

    with app.app_context():
        movie = make_movie("Bound Extra Film", 2002)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id, size=(120, 80))
    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    response = admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "siracusa",
            "guess": "",
            "guess_submit": "y",
        },
    )
    assert response.status_code == 302
    assert "Bound Extra Film" not in response.get_data(as_text=True)
    with app.app_context():
        assert UserFrameScore.query.filter_by(difficulty="siracusa").count() == 0


def test_an_easy_token_cannot_be_graded_as_siracusa(app, admin_client):
    """A token dealt on Easy redirects a Siracusa post (#490)."""

    import re

    from app import db
    from app.models import UserFrameScore

    with app.app_context():
        answer = make_movie("Bound Easy Film", 1994)
        make_movie_file(answer, "Bluray-1080p")
        for n in range(4):
            make_movie_file(make_movie(f"Bound Distractor {n}", 1990 + n), "DVD")
        db.session.commit()
        answer_id = answer.id

    token = seed_frame(app, answer_id)
    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    assert f'src="/game/frame/{token}"' in page
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    response = admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "siracusa",
            "guess": "Bound Easy Film",
            "guess_submit": "y",
        },
    )
    assert response.status_code == 302
    with app.app_context():
        assert UserFrameScore.query.filter_by(difficulty="siracusa").count() == 0

    # The post of the dealt difficulty still grades the round.
    body = admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "difficult",
            "choice": str(answer_id),
            "guess_submit": "y",
        },
    ).get_data(as_text=True)
    assert "Correct" in body


def test_a_stale_mid_round_post_cannot_bring_back_an_ended_round(
    app, admin_client, monkeypatch
):
    """A miss that read stage 1 after another post ended the round saves nothing (#492)."""

    import re

    from app import db
    from app.main import game

    with app.app_context():
        movie = make_movie("Ended Round Film", 2004)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id, size=(120, 80))
    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    # The other post banked the round after this post read stage 1.
    stale = {"token": token, "stage": 1}
    monkeypatch.setattr(game, "_extra_round", lambda: dict(stale))
    app.redis.delete(*app.redis.keys("fitzflix:frames:extra:*"))

    response = admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "extra",
            "guess": "Wrong Film",
            "guess_submit": "y",
        },
    )
    assert response.status_code == 302
    assert app.redis.keys("fitzflix:frames:extra:*") == []


def test_a_stale_post_cannot_end_a_round_that_moved_on(
    app, admin_client, admin_id, monkeypatch
):
    """A hit that read stage 1 banks nothing after another post zoomed out (#634)."""

    import re

    from app import db
    from app.main import game
    from app.models import UserFrameScore

    with app.app_context():
        movie = make_movie("Moved Round Film", 2006)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id, size=(120, 80))
    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)

    # The other post moved the round to stage 2 after this post read stage 1.
    key = game.EXTRA_ROUND_KEY.format(user_id=admin_id)
    moved = json.dumps({"token": token, "stage": 2})
    app.redis.set(key, moved)
    monkeypatch.setattr(game, "_extra_round", lambda: {"token": token, "stage": 1})

    def score():
        with app.app_context():
            row = UserFrameScore.query.filter_by(
                user_id=admin_id, difficulty="extra"
            ).first()
            return row and (row.points, row.current_streak, row.rounds_won)

    before = score()
    response = admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "extra",
            "guess": "Moved Round Film",
            "guess_submit": "y",
        },
    )
    assert response.status_code == 302
    assert app.redis.get(key) == moved.encode()
    assert score() == before


def test_an_untick_of_unrated_films_resumes_the_live_extra_round(app, admin_client):
    """The round of an unrated film stays live after the filter narrows (#492)."""

    import re

    from app import db

    with app.app_context():
        movie = make_movie("Unrated Round Film", 2005)
        make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id

    token = seed_image_frame(app, movie_id, size=(120, 80))
    page = admin_client.get("/game?difficulty=extra&unrated=1").get_data(as_text=True)
    csrf = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page).group(1)
    admin_client.post(
        "/game",
        data={
            "csrf_token": csrf,
            "token": token,
            "difficulty": "extra",
            "zoom_out": "y",
        },
    )

    page = admin_client.get("/game?difficulty=extra&unrated=0").get_data(as_text=True)
    assert f"/game/frame/{token}" in page
    assert "2 points" in page


def test_an_expired_token_post_resumes_the_open_round(app, admin_client):
    """A guess with an expired CSRF token deals no new frame (#549).

    The post fell into the visit branch. It dealt a new frame and
    counted the lost round. Now it goes back to the same round."""

    from app import db
    from app.models import UserFrameScore

    with app.app_context():
        answer = make_movie("Expired Guess Film", 1994)
        make_movie_file(answer, "Bluray-1080p")
        for n in range(8):
            extra = make_movie(f"Expired Distractor {n}", 1980 + n)
            make_movie_file(extra, "Bluray-1080p")
        db.session.commit()
        answer_id = answer.id
    import re

    seed_frame(app, answer_id)
    seed_frame(app, answer_id + 1)

    # The deal picks 1 of the 2 frames. The post names the dealt one.
    first = admin_client.get("/game?difficulty=difficult&unrated=1")
    token = re.search(r'src="/game/frame/([^"?]+)"', first.get_data(as_text=True))[1]
    with app.app_context():
        seen = UserFrameScore.query.filter_by(difficulty="difficult").one().rounds_seen

    response = admin_client.post(
        "/game",
        data={
            "csrf_token": "expired",
            "token": token,
            "difficulty": "difficult",
            "choice": str(answer_id),
            "guess_submit": "y",
        },
    )
    assert response.status_code == 302
    assert "difficulty=difficult" in response.headers["Location"]
    page = admin_client.get(response.headers["Location"]).get_data(as_text=True)
    assert f'src="/game/frame/{token}"' in page
    assert "The page was out of date" in page
    with app.app_context():
        score = UserFrameScore.query.filter_by(difficulty="difficult").one()
        assert score.rounds_seen == seen


def test_the_floor_spares_are_rated_films_of_the_reviewer(app, monkeypatch, admin_id):
    """The floor top-up draws only on the rated films of the reviewer (#550).

    The rotation retires an unrated film and a rated one. The floor
    needs the rated one back. The spare draw took any retired film."""

    import app.frames as frames
    from app import db
    from app.models import UserMovieReview
    from app.viewing.diary import star_rating_fields

    monkeypatch.setitem(app.config, "FRAME_POOL_SIZE", 3)
    monkeypatch.setitem(app.config, "FRAME_POOL_ROTATE", 2)
    monkeypatch.setitem(app.config, "FRAME_POOL_MIN_RATED", 2)
    # The order of the retired list decides. Keep it.
    monkeypatch.setattr(frames.random, "shuffle", lambda items: None)

    with app.app_context():
        rated_ids = []
        for n in range(2):
            movie = make_movie(f"Floor Rated {n}", 1950 + n)
            make_movie_file(movie, "Bluray-1080p")
            db.session.add(
                UserMovieReview(
                    user_id=admin_id, movie_id=movie.id, **star_rating_fields(4.0)
                )
            )
            rated_ids.append(movie.id)
        unrated = make_movie("Floor Unrated", 1970)
        make_movie_file(unrated, "Bluray-1080p")
        fresh = make_movie("Floor Fresh", 1971)
        make_movie_file(fresh, "Bluray-1080p")
        db.session.commit()
        unrated_id = unrated.id

    seed_frame(app, unrated_id, extracted_at=100)
    seed_frame(app, rated_ids[0], extracted_at=200)
    seed_frame(app, rated_ids[1], extracted_at=300)

    with app.app_context():
        frames.refresh_frame_pool_task()
        jobs = [
            app.transcode_queue.fetch_job(job_id)
            for job_id in app.transcode_queue.get_job_ids()
        ]
        queued = {
            job.args[0] for job in jobs if "extract_frame_task" in (job.func_name or "")
        }
        pooled = {entry["movie_id"] for entry in frames.pool_entries().values()}
    assert set(rated_ids) <= pooled | queued
    assert unrated_id not in queued


def test_a_resumed_round_shows_the_same_options(app, admin_client):
    """A resume drew new distractors for the same frame (#573).

    The answer was then the 1 film in both option sets."""

    import re

    from app import db

    with app.app_context():
        answer = make_movie("Resumed Options Film", 1994)
        make_movie_file(answer, "Bluray-1080p")
        for n in range(30):
            extra = make_movie(f"Resumed Distractor {n}", 1990 + n % 9)
            make_movie_file(extra, "Bluray-1080p")
        db.session.commit()
        answer_id = answer.id
    seed_frame(app, answer_id)

    def options(page):
        return re.findall(r'name="choice" id="choice-\d+" value="(\d+)"', page)

    first = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    token = re.search(r'src="/game/frame/([^"?]+)"', first)[1]
    dealt = options(first)
    assert len(dealt) == 8

    response = admin_client.post(
        "/game",
        data={
            "csrf_token": "expired",
            "token": token,
            "difficulty": "difficult",
            "choice": str(answer_id),
            "guess_submit": "y",
        },
    )
    resumed = admin_client.get(response.headers["Location"]).get_data(as_text=True)
    assert f'src="/game/frame/{token}"' in resumed
    assert options(resumed) == dealt


def test_a_switch_on_the_resume_url_keeps_the_dealt_options(app, admin_client):
    """The unrated switch changed the pool of a resumed round (#573 follow-up).

    The seed holds the token. The pool held the rated-only preference,
    which the resume URL could change. Two option sets for one frame
    gave the answer away again."""

    import re

    from app import db
    from app.models import User, UserMovieReview
    from app.viewing.diary import star_rating_fields

    with app.app_context():
        admin_id = User.query.filter_by(admin=True).first().id
        answer = make_movie("Switched Options Film", 1994)
        make_movie_file(answer, "Bluray-1080p")
        for n in range(30):
            extra = make_movie(f"Switched Distractor {n}", 1990 + n % 9)
            make_movie_file(extra, "Bluray-1080p")
            # 10 rated distractors: the rated-only pool differs from
            # the whole pool.
            if n < 10:
                db.session.add(
                    UserMovieReview(
                        user_id=admin_id,
                        movie_id=extra.id,
                        liked=True,
                        **star_rating_fields(4.0),
                    )
                )
        db.session.commit()
        answer_id = answer.id
    seed_frame(app, answer_id)

    def options(page):
        return re.findall(r'name="choice" id="choice-\d+" value="(\d+)"', page)

    first = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    token = re.search(r'src="/game/frame/([^"?]+)"', first)[1]
    dealt = options(first)
    assert len(dealt) == 8

    switched = admin_client.get(
        f"/game?difficulty=difficult&resume={token}&unrated=0"
    ).get_data(as_text=True)
    assert f'src="/game/frame/{token}"' in switched
    assert options(switched) == dealt


def test_each_option_is_a_film_with_a_main_feature_file(app, admin_client):
    """Offer only films that could be the answer (#704).

    The answer always has a main-feature file. A catalog record with no
    file cannot be the answer. As an option, it gives the answer away."""

    from app import db

    with app.app_context():
        answer = make_movie("Owned Answer", 1960)
        make_movie_file(answer, "Bluray-1080p")
        owned = make_movie("Owned Other", 1961)
        make_movie_file(owned, "Bluray-1080p")
        for n in range(5):
            make_movie(f"Catalog Only {n}", 1960 + n % 2)
        db.session.commit()
        answer_id = answer.id

    seed_frame(app, answer_id)
    page = admin_client.get("/game?difficulty=difficult&unrated=1").get_data(
        as_text=True
    )
    assert "Owned Other (1961)" in page
    assert "Catalog Only" not in page
    assert page.count('name="choice"') == 2


def test_easy_offers_only_the_rated_films_with_a_file(app, admin_client, admin_id):
    """The rated films of Easy are films with a main-feature file (#704).

    A rated film with no file cannot be the answer. The library pads
    the list after the rated film that has a file."""

    from app import db
    from app.models import UserMovieReview
    from app.viewing.diary import star_rating_fields

    with app.app_context():
        answer = make_movie("Easy Owned Answer", 1980)
        make_movie_file(answer, "Bluray-1080p")
        rated_owned = make_movie("Easy Rated Owned", 1981)
        make_movie_file(rated_owned, "Bluray-1080p")
        rated_records = [
            make_movie(f"Easy Rated Record {n}", 1981 + n) for n in range(2)
        ]
        for n in range(2):
            padding = make_movie(f"Easy Padding {n}", 1982 + n)
            make_movie_file(padding, "Bluray-1080p")
        for movie in [answer, rated_owned] + rated_records:
            db.session.add(
                UserMovieReview(
                    user_id=admin_id,
                    movie_id=movie.id,
                    liked=True,
                    **star_rating_fields(4.0),
                )
            )
        db.session.commit()
        answer_id = answer.id

    seed_frame(app, answer_id)
    page = admin_client.get("/game?difficulty=easy").get_data(as_text=True)
    assert "Easy Rated Owned (1981)" in page
    assert "Easy Rated Record" not in page
    assert "Easy Padding 0 (1982)" in page
    assert "Easy Padding 1 (1983)" in page
    assert page.count('name="choice"') == 4


def test_refresh_removes_the_old_images_that_the_pool_does_not_name(app):
    """A Redis loss empties the pool, and its images stay on the disk (#720).

    The nightly pass removes an old image with no entry. A new image
    with no entry stays, because an extraction writes the image before
    its entry. A file that is not an image of the pool stays too."""

    from app import db
    from app.frames import frame_path, refresh_frame_pool_task

    with app.app_context():
        kept = make_movie("Frame Named", 1994)
        make_movie_file(kept, "Bluray-1080p")
        db.session.commit()
        kept_id = kept.id
    kept_token = seed_frame(app, kept_id)

    with app.app_context():
        folder = os.path.dirname(frame_path(kept_token))
        old_orphan = os.path.join(folder, "orphanold0001.jpg")
        new_orphan = os.path.join(folder, "orphannew0001.jpg")
        other = os.path.join(folder, "notes.txt")
        for path in (old_orphan, new_orphan, other):
            with open(path, "wb") as handle:
                handle.write(b"x")
        day_ago = time.time() - 86400
        os.utime(old_orphan, (day_ago, day_ago))
        os.utime(other, (day_ago, day_ago))
        os.utime(frame_path(kept_token), (day_ago, day_ago))

        refresh_frame_pool_task()

        assert not os.path.exists(old_orphan)
        assert os.path.exists(new_orphan)
        assert os.path.exists(other)
        assert os.path.exists(frame_path(kept_token))
        os.remove(new_orphan)
        os.remove(other)


def test_refresh_retires_no_frame_when_the_library_volume_cannot_be_read(
    app, monkeypatch, caplog
):
    """A night with a share that did not open cost the pool 60 frames.

    The rotation retired the frames. Each extraction that must replace
    them failed. The prune of a dead entry needs no library file, and
    it still runs."""

    import logging

    import app.media.videos as videos
    from app import db
    from app.frames import POOL_KEY, refresh_frame_pool_task

    monkeypatch.setitem(app.config, "FRAME_POOL_SIZE", 2)
    monkeypatch.setitem(app.config, "FRAME_POOL_ROTATE", 1)

    with app.app_context():
        old = make_movie("Frame Closed Oldest", 1990)
        make_movie_file(old, "Bluray-1080p")
        young = make_movie("Frame Closed Younger", 1991)
        make_movie_file(young, "Bluray-1080p")
        fileless = make_movie("Frame Closed Fileless", 1992)
        db.session.commit()
        old_id, young_id, fileless_id = old.id, young.id, fileless.id

    old_token = seed_frame(app, old_id, extracted_at=100)
    young_token = seed_frame(app, young_id, extracted_at=200)
    dead_token = seed_frame(app, fileless_id, extracted_at=300)

    asked = []

    def dead(paths):
        asked.append(list(paths))
        return ["/Volumes/Movies"]

    monkeypatch.setattr(videos, "_dead_volumes", dead)

    with app.app_context():
        with caplog.at_level(logging.INFO):
            summary = refresh_frame_pool_task()
        assert summary == {"pooled": 2, "queued": 0}
        assert asked == [[app.config["MOVIE_LIBRARY"]]]
        assert app.transcode_queue.get_job_ids() == []

    assert app.redis.hexists(POOL_KEY, old_token)
    assert app.redis.hexists(POOL_KEY, young_token)
    assert not app.redis.hexists(POOL_KEY, dead_token)
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "the volume /Volumes/Movies cannot be read" in warnings[0]


def test_extract_names_a_volume_that_cannot_be_read(app, monkeypatch, caplog):
    """The log said that the film had no duration, after a wait of 60 seconds."""

    import logging

    import app.frames as frames
    import app.media.videos as videos
    from app import db

    with app.app_context():
        movie = make_movie("Frame Closed Source", 1994)
        file = make_movie_file(movie, "Bluray-1080p")
        db.session.commit()
        movie_id = movie.id
        source = os.path.join(app.config["LIBRARY_DIR"], file.file_path)

    kept_token = seed_frame(app, movie_id)
    asked = []

    def dead(paths):
        asked.append(list(paths))
        return ["/Volumes/Movies"]

    def no_probe(path):
        raise AssertionError("the task opened a file of the volume")

    monkeypatch.setattr(videos, "_dead_volumes", dead)
    monkeypatch.setattr(frames, "_probe_duration", no_probe)

    with app.app_context():
        with caplog.at_level(logging.INFO):
            assert frames.extract_frame_task(movie_id) is False
        assert list(frames.pool_entries()) == [kept_token]

    assert asked == [[source]]
    assert "the volume /Volumes/Movies, which cannot be read" in caplog.text
    assert "duration" not in caplog.text
