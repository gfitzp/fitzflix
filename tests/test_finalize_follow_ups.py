"""Pin the follow-ups of finalize_localization that its phase split moved.

The phase split of tranche 3 cut finalize_localization into the record
build, the file placement, the commit, and the follow-ups after the
commit. Each test here passed against the old function.
"""

import os
import shutil

import pytest


from app.media.importing import cataloging
from app.media.importing import chain
from app.media.importing import follow_ups
from app.media.importing import library_move
from app.media.importing import localization

from app.models import File
from app.media.importing.cataloging import finalize_localization
from app.media.importing.localization import localization_task

from tests.localization_helpers import run_full_chain, separate_library_volume

# The pins of the finalize_localization follow-ups that the phase split
# moves (tranche 3). Each test passed against the old function.

# The codec names of MediaInfo that the audio alerts read.

AC3 = "Dolby Digital"
DDP = "Dolby Digital Plus"
DDP_ATMOS = "Dolby Digital Plus with Dolby Atmos"
TRUEHD_ATMOS = "Dolby TrueHD with Dolby Atmos"
FLAC = "FLAC"


def _roster_jobs(app, func_name):
    """Return the queued jobs of func_name on every queue of the roster."""

    from app.queues import roster_queues

    return [
        job
        for queue in roster_queues(app)
        for job in queue.jobs
        if job.func_name == func_name
    ]


def _capture_emails(monkeypatch):
    """Record each admin email and each direct email of the importing module."""

    from app.media.importing import cataloging
    from app.media.importing import follow_ups
    from app.media.importing import library_move
    from app.media.importing import localization

    sent = []
    monkeypatch.setattr(
        localization,
        "notify_admin",
        lambda subject, template, **kwargs: sent.append(("notify", template)),
    )
    monkeypatch.setattr(
        library_move,
        "notify_admin",
        lambda subject, template, **kwargs: sent.append(("notify", template)),
    )
    monkeypatch.setattr(
        follow_ups,
        "notify_admin",
        lambda subject, template, **kwargs: sent.append(("notify", template)),
    )

    def admin_email(subject, template, **kwargs):
        return lambda: sent.append(("admin", template))

    monkeypatch.setattr(cataloging, "admin_email", admin_email)
    monkeypatch.setattr(
        cataloging,
        "send_email",
        lambda subject, **kwargs: sent.append(("todo", subject)),
    )
    return sent


def _import(app, sample_mkv, directory, basename):
    """Write a copy of the sample under basename and run the full chain."""

    source = os.path.join(directory, basename)
    os.makedirs(directory, exist_ok=True)
    with open(sample_mkv, "rb") as f_in, open(source, "wb") as f_out:
        f_out.write(f_in.read())
    run_full_chain(app, source)
    for job in app.handoff_queue.jobs + app.sql_queue.jobs:
        job.delete()
    return source


def test_a_physical_replacement_runs_every_follow_up(
    app, sample_mkv, incoming_dir, monkeypatch
):
    """A Blu-ray replaces a DVD: delete it, send 2 emails, and queue the TMDB refresh."""

    monkeypatch.setitem(app.config, "TODO_EMAIL", "todo@example.test")
    sent = _capture_emails(monkeypatch)
    movies = os.path.join(app.config["LIBRARY_DIR"], "Movies/Replacement Pin (2021)")
    dvd = os.path.join(movies, "Replacement Pin (2021) - [DVD].mkv")
    bluray = os.path.join(movies, "Replacement Pin (2021) - [Bluray-1080p].mkv")
    with app.app_context():
        _import(app, sample_mkv, incoming_dir, os.path.basename(dvd))
        assert os.path.exists(dvd)
        sent.clear()
        source = _import(app, sample_mkv, incoming_dir, os.path.basename(bluray))

        assert not os.path.exists(dvd)
        assert os.path.exists(bluray)
        assert not os.path.exists(source)
        assert [f.basename for f in File.query.all()] == [os.path.basename(bluray)]
        assert ("admin", "replaced_physical_media") in sent
        assert (
            "todo",
            "Find and dispose of the media for 'Replacement Pin (2021) - [DVD].mkv'",
        ) in sent
        # The DVD import queued the first refresh, and the Blu-ray the second.
        refreshes = _roster_jobs(app, "app.metadata.tmdb_refresh.refresh_tmdb_info")
        movie_id = File.query.one().movie_id
        assert [job.args[:2] for job in refreshes] == [("Movies", movie_id)] * 2
        assert refreshes[1].kwargs == {"notify_if_missing": True}
        lock = app.lock_manager.lock(File.query.one().file_identifier(), 1000)
        assert lock
        app.lock_manager.unlock(lock)
    os.remove(bluray)


def test_a_tv_import_creates_its_series_and_queues_its_refresh(
    app, sample_mkv, incoming_dir
):
    """An episode gets a TVSeries row and a TV Shows TMDB refresh."""

    from app.models import TVSeries

    basename = "Pin Show - S01E01 - [DVD].mkv"
    with app.app_context():
        _import(app, sample_mkv, incoming_dir, basename)
        file = File.query.filter_by(basename=basename).one()
        assert file.tv_series.title == "Pin Show"
        assert TVSeries.query.count() == 1
        refreshes = _roster_jobs(app, "app.metadata.tmdb_refresh.refresh_tmdb_info")
        assert [job.args[:2] for job in refreshes] == [("TV Shows", file.series_id)]
        output = os.path.join(app.config["LIBRARY_DIR"], file.file_path)
    assert os.path.exists(output)
    os.remove(output)


def test_finalize_gives_back_an_output_that_is_on_another_volume(
    app, sample_mkv, incoming_dir, monkeypatch
):
    """The output is not on the library volume. The library copy is queued again.

    The records roll back, and the title lock stays for the new chain."""

    basename = "Wrong Volume (2021) - [DVD].mkv"
    source = os.path.join(incoming_dir, basename)
    with open(sample_mkv, "rb") as f_in, open(source, "wb") as f_out:
        f_out.write(f_in.read())
    with app.app_context():
        assert localization_task(source) is True
        (move,) = [
            job
            for job in app.handoff_queue.jobs
            if job.func_name == "app.media.importing.library_move.move_localized_file"
        ]
        move.delete()
        source_path, details, lock, hidden = move.args
        inspection = library_move.inspect_localized_file(hidden, "Matroska")
        separate_library_volume(app, monkeypatch)
        assert (
            finalize_localization(source_path, details, lock, hidden, inspection)
            is False
        )
        (again,) = [
            job
            for job in app.handoff_queue.jobs
            if job.func_name == "app.media.importing.library_move.move_localized_file"
        ]
        assert again.args[0] == source
        assert again.args[3] == hidden
        assert File.query.count() == 0
        assert app.redis.get(lock[1]) is not None
        app.lock_manager.unlock(lock)
        again.delete()
    os.remove(hidden)
    os.remove(source)


def test_foreign_and_lossy_audio_send_their_emails(
    app, sample_mkv, incoming_dir, monkeypatch
):
    """A foreign first track with a second track emails, and so does a lossy lead."""

    import copy

    sent = _capture_emails(monkeypatch)
    basename = "Audio Mails (2021) - [DVD].mkv"
    source = os.path.join(incoming_dir, basename)
    with open(sample_mkv, "rb") as f_in, open(source, "wb") as f_out:
        f_out.write(f_in.read())
    with app.app_context():
        assert localization_task(source) is True
        (move,) = list(app.handoff_queue.jobs)
        assert library_move.move_localized_file(*move.args) is True
        (finalize,) = list(app.sql_queue.jobs)
        args = list(finalize.args)
        inspection = copy.deepcopy(args[4])
        lead = inspection["audio_tracks"][0]
        lead["language"] = "fre"
        lead["compression_mode"] = "Lossy"
        second = dict(lead, language="eng", compression_mode="Lossless")
        inspection["audio_tracks"].append(second)
        args[4] = inspection
        finalize_localization(*args, **finalize.kwargs)
        assert ("notify", "possibly_foreign_audio") in sent
        assert ("notify", "lossy_audio") in sent
        output = os.path.join(
            app.config["LIBRARY_DIR"],
            File.query.filter_by(basename=basename).one().file_path,
        )
    os.remove(output)


def test_an_in_place_import_keeps_the_file_that_it_made(app, sample_mkv):
    """The source is at its library path. The finished file replaces it there."""

    directory = os.path.join(app.config["LIBRARY_DIR"], "Movies/In Place Pin (2021)")
    basename = "In Place Pin (2021) - [DVD].mkv"
    with app.app_context():
        source = _import(app, sample_mkv, directory, basename)
        assert os.path.exists(source)
        assert File.query.filter_by(basename=basename).one()
    assert os.listdir(directory) == [basename]
    os.remove(source)


def test_a_failed_follow_up_does_not_skip_the_next_ones(
    app, sample_mkv, incoming_dir, monkeypatch
):
    """Each follow-up after the commit is best effort on its own.

    Before the phase split, the first failure skipped every later step:
    here the source removal and the TMDB refresh."""

    from app.media.importing import follow_ups

    def broken(*args, **kwargs):
        raise RuntimeError("Redis is not reachable")

    monkeypatch.setattr(follow_ups, "_delete_worse_copies", broken)
    basename = "Later Steps (2021) - [DVD].mkv"
    with app.app_context():
        source = _import(app, sample_mkv, incoming_dir, basename)
        file = File.query.filter_by(basename=basename).one()
        output = os.path.join(app.config["LIBRARY_DIR"], file.file_path)
        assert [
            job.args[:2]
            for job in _roster_jobs(app, "app.metadata.tmdb_refresh.refresh_tmdb_info")
        ] == [("Movies", file.movie_id)]
        lock = app.lock_manager.lock(file.file_identifier(), 1000)
        assert lock
        app.lock_manager.unlock(lock)
    assert not os.path.exists(source)
    assert os.listdir(app.config["STAGING_DIR"]) == []
    os.remove(output)


@pytest.mark.parametrize(
    "tracks, expected",
    [
        ([], (False, False, False)),
        ([{"language": "eng", "compression_mode": "Lossy"}], (False, False, False)),
        ([{"language": "und"}, {"language": "fre"}], (False, False, False)),
        ([{"language": "fre", "compression_mode": "Lossless"}], (True, False, False)),
        (
            [
                {"language": "eng", "compression_mode": "Lossy"},
                {"language": "eng", "compression_mode": "Lossless"},
            ],
            (False, True, False),
        ),
        (
            [
                {"language": "eng", "compression_mode": "Lossy", "codec": AC3},
                {"language": "eng", "compression_mode": "Lossy", "codec": DDP_ATMOS},
            ],
            (False, False, True),
        ),
    ],
)
def test_audio_alerts(app, tracks, expected):
    """The foreign-audio, lossy-lead and Atmos-order flags of the import emails are pure."""

    from app.media.importing.follow_ups import _audio_alerts

    assert _audio_alerts(tracks, "eng") == expected


def _audio(codec, language="eng"):
    """Return a track dict with the fields that the Atmos rules read."""

    return {
        "language": language,
        "language_name": {"eng": "English", "fre": "French"}[language],
        "codec": codec,
        "format": "FLAC" if codec == FLAC else None,
        "channels": "5.1",
        "default": False,
        "compression_mode": "Lossless" if codec in (FLAC, TRUEHD_ATMOS) else "Lossy",
    }


@pytest.mark.parametrize(
    "codecs, expected",
    [
        # No Atmos track of this type.
        ([AC3, DDP], False),
        ([FLAC, TRUEHD_ATMOS], False),
        # The Atmos track leads.
        ([DDP_ATMOS], False),
        ([DDP_ATMOS, AC3], False),
        # The Atmos track is behind a lossy track.
        ([AC3, DDP_ATMOS], True),
        # The shape of file 34161: the Atmos track is behind the lossless pair.
        ([FLAC, TRUEHD_ATMOS, DDP_ATMOS], True),
        # The 3-track set of the Atmos pipeline.
        ([DDP_ATMOS, FLAC, TRUEHD_ATMOS], False),
        # The pipeline put the twin before a source that was not first.
        ([FLAC, DDP_ATMOS, FLAC, TRUEHD_ATMOS], False),
        ([AC3, DDP_ATMOS, TRUEHD_ATMOS], False),
        # A placed twin does not excuse a second Atmos track.
        ([AC3, DDP_ATMOS, TRUEHD_ATMOS, DDP_ATMOS], True),
        # The twin position needs the language of the source.
        ([AC3, (DDP_ATMOS, "fre"), TRUEHD_ATMOS], True),
        ([AC3, (DDP_ATMOS, "fre"), (FLAC, "fre"), (TRUEHD_ATMOS, "fre")], False),
    ],
)
def test_atmos_not_lead(app, codecs, expected):
    """A Dolby Digital Plus Atmos track behind the first track is flagged.

    The position that the Atmos pipeline gives a twin is not flagged."""

    from app.media.importing.follow_ups import _audio_alerts

    tracks = [
        _audio(*codec) if isinstance(codec, tuple) else _audio(codec)
        for codec in codecs
    ]
    assert _audio_alerts(tracks, "eng")[2] is expected


def _finalize_with_audio(app, sample_mkv, incoming_dir, basename, tracks):
    """Import a sample and finalize it with the given audio tracks. Return the output path."""

    import copy

    source = os.path.join(incoming_dir, basename)
    with open(sample_mkv, "rb") as f_in, open(source, "wb") as f_out:
        f_out.write(f_in.read())
    assert localization_task(source) is True
    (move,) = list(app.handoff_queue.jobs)
    assert library_move.move_localized_file(*move.args) is True
    (finalize,) = list(app.sql_queue.jobs)
    args = list(finalize.args)
    inspection = copy.deepcopy(args[4])
    lead = inspection["audio_tracks"][0]
    inspection["audio_tracks"] = [dict(lead, **track) for track in tracks]
    args[4] = inspection
    finalize_localization(*args, **finalize.kwargs)
    return os.path.join(
        app.config["LIBRARY_DIR"],
        File.query.filter_by(basename=basename).one().file_path,
    )


def test_an_atmos_track_behind_the_lead_sends_its_email(
    app, sample_mkv, incoming_dir, monkeypatch
):
    """The email names the file, links its page and lists the tracks in order."""

    from flask import render_template

    from app.media.importing import follow_ups
    from app.media.importing import library_move
    from app.media.importing import localization

    sent = []
    monkeypatch.setattr(
        localization,
        "notify_admin",
        lambda subject, template, **context: sent.append((template, context)),
    )
    monkeypatch.setattr(
        library_move,
        "notify_admin",
        lambda subject, template, **context: sent.append((template, context)),
    )
    monkeypatch.setattr(
        follow_ups,
        "notify_admin",
        lambda subject, template, **context: sent.append((template, context)),
    )
    basename = "Atmos Order (2021) - [WEBDL-1080p].mkv"
    tracks = [_audio(FLAC), _audio(TRUEHD_ATMOS), _audio(DDP_ATMOS)]
    with app.app_context():
        output = _finalize_with_audio(app, sample_mkv, incoming_dir, basename, tracks)
        ((template, context),) = sent
        assert template == "ddp_atmos_not_first"
        file_id = File.query.filter_by(basename=basename).one().id
        with app.test_request_context(base_url="http://fitzflix.test/"):
            text = render_template(f"email/{template}.txt", **context)
            html = render_template(f"email/{template}.html", **context)
    link = f"http://fitzflix.test/file/{file_id}"
    for body in (text, html):
        assert basename in body
        assert link in body
        assert (
            body.index(FLAC) < body.index(TRUEHD_ATMOS) < body.index(DDP_ATMOS + ", ")
        )
    assert (
        "\n1. English, FLAC, 5.1 channels"
        "\n2. English, Dolby TrueHD with Dolby Atmos, 5.1 channels"
        "\n3. English, Dolby Digital Plus with Dolby Atmos, 5.1 channels\n\nGo here"
    ) in text
    assert "<li>English, FLAC, 5.1 channels</li>" in html
    os.remove(output)


@pytest.mark.parametrize("queued, mailed", [(True, False), (False, True)])
def test_a_coming_atmos_lead_sends_no_atmos_order_email(
    app, sample_mkv, incoming_dir, monkeypatch, queued, mailed
):
    """The queued Atmos job puts its twin first. Without the job, the email goes out."""

    from app.media.importing import follow_ups

    sent = _capture_emails(monkeypatch)
    monkeypatch.setattr(follow_ups, "_atmos_handoff", lambda *args: None)
    monkeypatch.setattr(follow_ups, "_enqueue_atmos_twin", lambda *args: queued)
    basename = f"Atmos Coming {int(queued)} (2021) - [Bluray-1080p].mkv"
    tracks = [_audio(FLAC), _audio(TRUEHD_ATMOS), _audio(DDP_ATMOS, "fre")]
    with app.app_context():
        output = _finalize_with_audio(app, sample_mkv, incoming_dir, basename, tracks)
        assert (("notify", "ddp_atmos_not_first") in sent) is mailed
    os.remove(output)


def test_an_atmos_twin_behind_another_track_does_not_lead(app):
    """A twin leads only if the insertion point of a source that wants it is 0."""

    from app.media.importing.follow_ups import _atmos_twin_will_lead

    assert _atmos_twin_will_lead([_audio(FLAC), _audio(TRUEHD_ATMOS)])
    assert _atmos_twin_will_lead([_audio(TRUEHD_ATMOS), _audio(AC3)])
    assert not _atmos_twin_will_lead([_audio(AC3), _audio(FLAC), _audio(TRUEHD_ATMOS)])
    assert not _atmos_twin_will_lead(
        [_audio(FLAC), _audio(TRUEHD_ATMOS), _audio(DDP_ATMOS)]
    )


def test_a_failed_radarr_report_does_not_skip_the_tmdb_refresh(
    app, sample_mkv, incoming_dir, monkeypatch
):
    """The movie_id read of the Radarr report runs inside its own guarded step."""

    from app.media.importing import library_move

    def broken(*args, **kwargs):
        raise RuntimeError("Radarr is away")

    monkeypatch.setattr(library_move, "_report_import_move_to_radarr", broken)
    basename = "Radarr Away (2021) - [DVD].mkv"
    with app.app_context():
        _import(app, sample_mkv, incoming_dir, basename)
        file = File.query.filter_by(basename=basename).one()
        output = os.path.join(app.config["LIBRARY_DIR"], file.file_path)
        assert _roster_jobs(app, "app.metadata.tmdb_refresh.refresh_tmdb_info")
    assert os.listdir(app.config["STAGING_DIR"]) == []
    os.remove(output)


def _booked_analyzes(app):
    """Return {path: scheduled time} of each booked Plex analyze."""

    from rq.registry import ScheduledJobRegistry

    registry = ScheduledJobRegistry(queue=app.maintenance_queue)
    booked = {}
    for job_id in registry.get_job_ids():
        job = app.maintenance_queue.fetch_job(job_id)
        if job and job.func_name == "app.plex.plex_library.analyze_plex_media":
            booked[job.args[0][0]] = registry.get_scheduled_time(job_id)
    return booked


@pytest.mark.parametrize("second", ["upgrade", "same name"])
def test_a_replacement_import_books_the_plex_analyze_after_the_scan(
    app, sample_mkv, incoming_dir, monkeypatch, second
):
    """A new part of an item that Plex has gets no webhook (#661).

    The analyze after the next scan finds the item by its path and
    aligns the stream selection. A first import books nothing. The
    library.new webhook covers it."""

    from datetime import datetime, timedelta, timezone

    from rq.registry import ScheduledJobRegistry

    monkeypatch.setitem(app.config, "PLEX_URL", "http://plex.test:32400")
    monkeypatch.setitem(app.config, "PLEX_TOKEN", "test-token")
    _capture_emails(monkeypatch)
    title = f"Plex Part {second.title()}"
    movies = os.path.join(app.config["LIBRARY_DIR"], f"Movies/{title} (2021)")
    dvd = os.path.join(movies, f"{title} (2021) - [DVD].mkv")
    bluray = os.path.join(movies, f"{title} (2021) - [Bluray-1080p].mkv")
    output = bluray if second == "upgrade" else dvd
    registry = ScheduledJobRegistry(queue=app.maintenance_queue)
    try:
        with app.app_context():
            _import(app, sample_mkv, incoming_dir, os.path.basename(dvd))
            assert _booked_analyzes(app) == {}
            _import(app, sample_mkv, incoming_dir, os.path.basename(output))

            booked = _booked_analyzes(app)
            assert list(booked) == [output]
            due = booked[output].replace(tzinfo=timezone.utc)
            assert due > datetime.now(timezone.utc) + timedelta(minutes=15)
            assert not [
                job
                for job in app.maintenance_queue.jobs
                if job.func_name == "app.plex.plex_library.analyze_plex_media"
            ]
    finally:
        for job_id in registry.get_job_ids():
            registry.remove(job_id, delete_job=True)
        for path in (dvd, bluray):
            if os.path.exists(path):
                os.remove(path)


def _booked_film_refreshes(app):
    """Return the film folder of each booked Plex film refresh."""

    from rq.registry import ScheduledJobRegistry

    registry = ScheduledJobRegistry(queue=app.maintenance_queue)
    folders = []
    for job_id in registry.get_job_ids():
        job = app.maintenance_queue.fetch_job(job_id)
        if job and job.func_name == "app.plex.plex_library.refresh_plex_film":
            folders.append(job.args[0])
    return folders


def test_an_extra_books_a_plex_refresh_of_its_film(
    app, sample_mkv, incoming_dir, monkeypatch
):
    """The scan of Plex does not see an extra in an extras folder that
    exists already. A refresh of its film does (#775). A main file
    books no refresh. Its folder list changes, and the scan sees it."""

    from rq.registry import ScheduledJobRegistry

    monkeypatch.setitem(app.config, "PLEX_URL", "http://plex.test:32400")
    monkeypatch.setitem(app.config, "PLEX_TOKEN", "test-token")
    _capture_emails(monkeypatch)
    film = os.path.join(app.config["LIBRARY_DIR"], "Movies/Plex Extra (2021)")
    main = os.path.join(film, "Plex Extra (2021) - [DVD].mkv")
    extras = [
        os.path.join(film, "Featurettes", f"{name}.mkv")
        for name in ("Making Of", "On the Set")
    ]
    registry = ScheduledJobRegistry(queue=app.maintenance_queue)
    try:
        with app.app_context():
            _import(app, sample_mkv, incoming_dir, os.path.basename(main))
            assert _booked_film_refreshes(app) == []

            for extra in extras:
                name = os.path.splitext(os.path.basename(extra))[0]
                _import(
                    app,
                    sample_mkv,
                    incoming_dir,
                    f"Plex Extra (2021) - Featurettes - {name} [DVD].mkv",
                )
                assert os.path.exists(extra)

            assert _booked_film_refreshes(app) == [film]
    finally:
        for job_id in registry.get_job_ids():
            registry.remove(job_id, delete_job=True)
        for path in [main, *extras]:
            if os.path.exists(path):
                os.remove(path)


def test_a_failed_booking_of_the_plex_analyze_keeps_the_import(
    app, sample_mkv, incoming_dir, monkeypatch, caplog
):
    """The booking never fails the import (#661)."""

    import logging

    from app.plex import plex_library

    monkeypatch.setitem(app.config, "PLEX_URL", "http://plex.test:32400")
    monkeypatch.setitem(app.config, "PLEX_TOKEN", "test-token")
    _capture_emails(monkeypatch)
    movies = os.path.join(app.config["LIBRARY_DIR"], "Movies/Plex Fault (2021)")
    dvd = os.path.join(movies, "Plex Fault (2021) - [DVD].mkv")

    def refuse(*args, **kwargs):
        raise RuntimeError("simulated Redis fault")

    try:
        with app.app_context():
            _import(app, sample_mkv, incoming_dir, os.path.basename(dvd))
            monkeypatch.setattr(plex_library, "enqueue_task", refuse)
            with caplog.at_level(logging.WARNING):
                source = _import(app, sample_mkv, incoming_dir, os.path.basename(dvd))
            assert os.path.exists(dvd) and not os.path.exists(source)
            assert File.query.filter_by(basename=os.path.basename(dvd)).one()
            assert any(
                "simulated Redis fault" in record.getMessage()
                and record.levelno == logging.WARNING
                for record in caplog.records
            )
    finally:
        if os.path.exists(dvd):
            os.remove(dvd)


class _Row:
    """A committed File row of an import. A listed column fails like an outage."""

    def __init__(self, failing=(), **columns):
        object.__setattr__(self, "_failing", set(failing))
        self.__dict__.update(
            id=7,
            basename="Follow Up (2021) - [DVD].mkv",
            aws_key=None,
            movie_id=None,
            converted_from_quality=None,
        )
        self.__dict__.update(columns)

    def __getattribute__(self, name):
        if name != "_failing" and name in object.__getattribute__(self, "_failing"):
            from pymysql import err as mysql_err
            from sqlalchemy import exc as sa_exc

            raise sa_exc.OperationalError(
                "SELECT", {}, mysql_err.OperationalError(2013, "Lost connection")
            )
        return object.__getattribute__(self, name)


def _record_steps(monkeypatch):
    """Record the source steps and the arr record step of _after_commit."""

    from app.media.importing import filenames
    from app.media.importing import follow_ups

    calls = []
    monkeypatch.setattr(
        follow_ups, "_remove_source", lambda path: calls.append(("removal", path))
    )
    monkeypatch.setattr(
        filenames,
        "move_to_rejects",
        lambda path, reason="": calls.append(("hold", path, reason)),
    )
    monkeypatch.setattr(
        follow_ups,
        "_restore_arr_record",
        lambda path, output: calls.append(("arr record", path)),
    )
    return calls


def test_a_failed_first_read_after_the_commit_stops_no_later_follow_up(
    app, tmp_path, monkeypatch
):
    """The read of the archive key is a step. The later steps run (#689).

    The state of the archive is not known. Thus, the source goes to
    rejects/unarchived, as a missing pending upload does."""

    from app.media.importing import follow_ups

    calls = _record_steps(monkeypatch)
    source = str(tmp_path / "import" / "Follow Up.mkv")
    output = str(tmp_path / "Movies" / "Follow Up (2021) - [DVD].mkv")
    with app.app_context():
        assert (
            follow_ups._after_commit(
                _Row(failing={"aws_key"}),
                source,
                {"media_library": "Movies"},
                output,
                str(tmp_path / "Movies"),
                None,
                [],
                [],
                [],
                [],
            )
            is False
        )
    assert calls == [("hold", source, "unarchived"), ("arr record", source)]


def test_the_time_limit_of_rq_in_a_follow_up_ends_the_cataloging(
    app, tmp_path, monkeypatch
):
    """The time limit passes the handler of the caller (#376, #689). The lock goes."""

    from rq.timeouts import JobTimeoutException

    from app.media.importing import cataloging
    from app.media.importing import follow_ups

    def hang(path, output):
        raise JobTimeoutException("Task exceeded maximum timeout value")

    name = "Time Limit (2021) - [DVD].mkv"
    details = {
        "basename": name,
        "dirname": "Movies/Time Limit (2021)",
        "file_path": f"Movies/Time Limit (2021)/{name}",
        "media_library": "Movies",
    }
    monkeypatch.setitem(app.config, "LIBRARY_DIR", str(tmp_path))
    monkeypatch.setattr(
        cataloging, "_build_records", lambda *a, **k: (_Row(), [], [], [], [])
    )
    monkeypatch.setattr(cataloging, "_place_file", lambda *a, **k: "renamed")
    monkeypatch.setattr(cataloging, "_commit_records", lambda *a, **k: None)
    monkeypatch.setattr(follow_ups, "_remove_source", lambda path: None)
    monkeypatch.setattr(follow_ups, "_restore_arr_record", hang)
    removed = []
    monkeypatch.setattr(
        follow_ups, "_enqueue_tmdb_enrichment", lambda *a: removed.append("tmdb")
    )
    with app.app_context():
        lock = app.lock_manager.lock('{"title": "Time Limit"}', 60000)
        with pytest.raises(JobTimeoutException):
            cataloging.finalize_localization(
                str(tmp_path / "import" / name),
                details,
                lock,
                str(tmp_path / f".{name}"),
                {"audio_tracks": []},
            )
    assert app.redis.get('{"title": "Time Limit"}') is None
    assert removed == []


def test_a_failed_move_request_keeps_the_source_and_the_replaced_archive(
    app, tmp_path, monkeypatch
):
    """The row stays on its pending key. Nothing that it needs goes (#690)."""

    from app.media.importing import follow_ups

    calls = _record_steps(monkeypatch)
    monkeypatch.setattr(follow_ups, "ensure_pending_upload", lambda file, path: True)

    def refuse(file):
        raise RuntimeError("simulated commit fault")

    monkeypatch.setattr(follow_ups, "_request_final_archive_key", refuse)
    monkeypatch.setattr(
        follow_ups,
        "_delete_replaced_archive",
        lambda key: calls.append(("archive delete", key)),
    )
    source = str(tmp_path / "import" / "Follow Up.mkv")
    output = str(tmp_path / "Movies" / "Follow Up (2021) - [DVD].mkv")
    row = _Row(aws_key="pending-untouched/run2/Follow Up.mkv")
    with app.app_context():
        follow_ups._after_commit(
            row,
            source,
            {"media_library": "Movies"},
            output,
            str(tmp_path / "Movies"),
            None,
            [],
            ["untouched/Follow Up.mkv"],
            [],
            [],
        )
    assert calls == [("hold", source, "unarchived"), ("arr record", source)]


def _record_with_other_spelling(app, monkeypatch, title):
    """Make a film record whose path is the lower case of its library path.

    MariaDB finds this record for the path in any letter case. The test
    database does not. Thus, the lookup is given the record directly.
    Return (file id, old path, library path of the name in title case)."""

    from app import db
    from app.media.importing import cataloging
    from tests.factories import make_movie, make_movie_file

    file = make_movie_file(make_movie(title, 1962), "DVD")
    new_relative = file.file_path
    file.basename = file.basename.lower()
    file.file_path = os.path.join(file.dirname, file.basename)
    db.session.commit()
    file_id = file.id
    monkeypatch.setattr(
        cataloging, "_record_at_path", lambda path: db.session.get(File, file_id)
    )
    library = app.config["LIBRARY_DIR"]
    return (
        file_id,
        os.path.join(library, file.file_path),
        os.path.join(library, new_relative),
    )


def test_a_record_with_an_other_letter_case_takes_the_path_of_the_new_file(
    app, monkeypatch, sample_mkv
):
    """The path lookup of MariaDB ignores letter case, and the shares do not (#739).

    Sonarr or Radarr replaced the file, so no file is at the old
    spelling. The record got the tracks and the archive of the new file
    and kept its old path, which named no file. The record must follow
    the file. The thumb of an episode moves with it, as in a rename."""

    from app import db
    from app.media.importing import follow_ups

    thumbs = []
    monkeypatch.setattr(
        follow_ups, "move_episode_thumb", lambda old, new: thumbs.append((old, new))
    )
    with app.app_context():
        file_id, old_path, new_path = _record_with_other_spelling(
            app, monkeypatch, "Mixed Case Film"
        )
        os.makedirs(os.path.dirname(new_path), exist_ok=True)
        shutil.copy(sample_mkv, new_path)
        finalize = _chain_until_the_cataloging(app, new_path)
        finalize_localization(*finalize.args, **finalize.kwargs)

        db.session.expire_all()
        row = db.session.get(File, file_id)
        assert row.file_path == os.path.relpath(new_path, app.config["LIBRARY_DIR"])
        assert row.basename == os.path.basename(new_path)
        assert File.query.count() == 1
        assert thumbs == [(old_path, new_path)]
    assert os.path.basename(new_path) in os.listdir(os.path.dirname(new_path))
    os.remove(new_path)


def test_a_file_at_the_other_spelling_makes_the_new_file_a_reject(
    app, monkeypatch, tmp_path
):
    """The file at the old spelling can be a different extra of the film (#749).

    "Trailer.mkv" and "trailer.mkv" are 2 files on the shares, and only
    1 can have a record. The new file goes to the rejects before any
    work. The record, its file and its archive do not change."""

    from types import SimpleNamespace

    from app import db
    from app.media.importing import cataloging
    from app.media.importing import filenames
    from app.media.importing import localization

    rejected, released, mails = [], [], []
    monkeypatch.setattr(
        filenames,
        "move_to_rejects",
        lambda path, reason: rejected.append((path, reason)),
    )
    monkeypatch.setattr(
        localization,
        "notify_admin_text",
        lambda subject, text, html: mails.append(text),
    )
    source = tmp_path / "Other Spelling Film (1962) - [DVD].mkv"
    source.write_bytes(b"the new file")
    with app.app_context():
        file_id, old_path, new_path = _record_with_other_spelling(
            app, monkeypatch, "Other Spelling Film"
        )
        os.makedirs(os.path.dirname(old_path), exist_ok=True)
        with open(old_path, "wb") as handle:
            handle.write(b"the file of the record")
        details = {
            "file_path": os.path.relpath(new_path, app.config["LIBRARY_DIR"]),
            "dirname": os.path.dirname(
                os.path.relpath(new_path, app.config["LIBRARY_DIR"])
            ),
            "media_library": "Movies",
            "title": "Other Spelling Film",
            "year": 1962,
            "quality_title": "DVD",
        }
        run = SimpleNamespace(
            basename=source.name,
            counters={"space_waits": 0},
            release_lock=lambda: released.append(True),
        )
        before = db.session.get(File, file_id).file_path

        assert cataloging._file_at_other_spelling(str(source), details) == old_path
        assert (
            localization._quality_and_space_gate(str(source), details, None, run)
            == "reject"
        )
        assert rejected == [(str(source), "other spelling")]
        assert released == [True]
        assert len(mails) == 1 and source.name in mails[0]
        assert db.session.get(File, file_id).file_path == before
        with open(old_path, "rb") as handle:
            assert handle.read() == b"the file of the record"

        # A path that names the source itself is no other file. A volume
        # that ignores letter case has 1 file for the 2 spellings.
        assert cataloging._file_at_other_spelling(old_path, details) is None
        os.remove(old_path)
        assert cataloging._file_at_other_spelling(str(source), details) is None


def _chain_until_the_cataloging(app, source):
    """Run the localization and the move of a source. Return the cataloging job."""

    assert localization.localization_task(source) is True
    (move,) = [
        job
        for job in app.handoff_queue.jobs
        if job.func_name == "app.media.importing.library_move.move_localized_file"
    ]
    assert library_move.move_localized_file(*move.args) is True
    (finalize,) = [
        job
        for job in app.sql_queue.jobs
        if job.func_name == "app.media.importing.cataloging.finalize_localization"
    ]
    return finalize


def test_a_second_download_during_an_in_place_import_is_not_replaced(app, sample_mkv):
    """Radarr puts a second download at the path during the chain of the first (#742).

    Its webhook queues no job, because the chain of the first names the
    path. The cataloging must not put the localized copy of the first
    download over the second. The record does not change, and the
    import of the new file is booked."""

    from rq.registry import ScheduledJobRegistry

    directory = os.path.join(app.config["LIBRARY_DIR"], "Movies/Second Grab (2021)")
    basename = "Second Grab (2021) - [DVD].mkv"
    os.makedirs(directory, exist_ok=True)
    source = os.path.join(directory, basename)
    shutil.copy(sample_mkv, source)
    with app.app_context():
        finalize = _chain_until_the_cataloging(app, source)
        assert finalize.args[1]["source_stamp"]["size"] == os.path.getsize(sample_mkv)

        os.remove(source)
        with open(source, "wb") as handle:
            handle.write(b"the second download")

        assert finalize_localization(*finalize.args, **finalize.kwargs) is False

        with open(source, "rb") as handle:
            assert handle.read() == b"the second download"
        assert os.listdir(directory) == [basename]
        assert File.query.filter_by(basename=basename).count() == 0
        registry = ScheduledJobRegistry(queue=app.import_queue)
        booked = [app.import_queue.fetch_job(i) for i in registry.get_job_ids()]
        assert [
            job.args
            for job in booked
            if job.func_name == "app.media.importing.localization.localization_task"
        ] == [(source,)]
        for job in booked:
            registry.remove(job, delete_job=True)
    os.remove(source)


def test_a_source_of_the_import_directory_gets_no_stamp(app, sample_mkv, incoming_dir):
    """Only a source in the library can be a download of Radarr or Sonarr (#742)."""

    basename = "Import Dir Stamp (2021) - [DVD].mkv"
    source = os.path.join(incoming_dir, basename)
    shutil.copy(sample_mkv, source)
    with app.app_context():
        finalize = _chain_until_the_cataloging(app, source)
        assert "source_stamp" not in finalize.args[1]
        finalize_localization(*finalize.args, **finalize.kwargs)
        output = os.path.join(
            app.config["LIBRARY_DIR"],
            File.query.filter_by(basename=basename).one().file_path,
        )
    os.remove(output)


def test_the_import_directory_is_not_a_library_folder(app, tmp_path, monkeypatch):
    """On the server, the import directory is beside the libraries (#742).

    LIBRARY_DIR is /Volumes there. It holds the 2 libraries and also
    the folder with the import, held and rejects directories. Only a
    source in the movie library or the TV library is a download of
    Radarr or Sonarr."""

    monkeypatch.setitem(app.config, "LIBRARY_DIR", str(tmp_path))
    monkeypatch.setitem(app.config, "MOVIE_LIBRARY", str(tmp_path / "Movies"))
    monkeypatch.setitem(app.config, "TV_LIBRARY", str(tmp_path / "TV Shows"))
    monkeypatch.setitem(app.config, "IMPORT_DIR", str(tmp_path / "fitzflix/import"))
    with app.app_context():
        assert follow_ups._in_library(str(tmp_path / "Movies/Film (2021)/Film.mkv"))
        assert follow_ups._in_library(str(tmp_path / "TV Shows/Show/Season 01/x.mkv"))
        assert not follow_ups._in_library(str(tmp_path / "fitzflix/import/Film.mkv"))
        assert not follow_ups._in_library(str(tmp_path / "fitzflix/held/Film.mkv"))
        assert not follow_ups._in_library(str(tmp_path / "Movies"))


def test_a_changed_source_of_a_conversion_is_not_removed(app, tmp_path, monkeypatch):
    """A conversion has an other name than its source. The source goes at the end (#742).

    A source that an other program changed during the chain is a new
    download. It stays, and its import is booked. The release data of
    Sonarr or Radarr for the path is the data of the new download.
    Thus, the 2 arr steps do not run. An unchanged source goes, and the
    arr steps run, as before."""

    calls = _record_steps(monkeypatch)
    monkeypatch.setattr(
        follow_ups, "_report_film_move", lambda *a: calls.append(("radarr", a[1]))
    )
    uploads = []
    monkeypatch.setattr(
        follow_ups,
        "_pending_upload_ready",
        lambda file, path, output: uploads.append(path) or True,
    )
    booked = []
    monkeypatch.setattr(chain, "requeue", lambda name, **kw: booked.append(kw["args"]))
    monkeypatch.setattr(
        localization, "requeue", lambda name, **kw: booked.append(kw["args"])
    )
    monkeypatch.setattr(
        library_move, "requeue", lambda name, **kw: booked.append(kw["args"])
    )
    monkeypatch.setattr(
        cataloging, "requeue", lambda name, **kw: booked.append(kw["args"])
    )
    monkeypatch.setattr(
        follow_ups, "requeue", lambda name, **kw: booked.append(kw["args"])
    )
    monkeypatch.setitem(app.config, "LIBRARY_DIR", str(tmp_path))
    source = tmp_path / "Movies" / "Converted (2021) - [Remux-2160p].mkv"
    source.parent.mkdir()
    source.write_bytes(b"first download")
    output = str(tmp_path / "Movies" / "Converted (2021) - [Bluray-1080p].mkv")

    def after_commit(details):
        return follow_ups._after_commit(
            _Row(),
            str(source),
            details,
            output,
            str(tmp_path / "Movies"),
            None,
            [],
            [],
            [],
            [],
        )

    with app.app_context():
        details = {
            "media_library": "Movies",
            "source_stamp": localization.library_stamp(str(source)),
        }
        after_commit(dict(details))
        assert calls == [
            ("removal", str(source)),
            ("radarr", str(source)),
            ("arr record", str(source)),
        ]
        assert booked == []
        assert uploads == [str(source)]

        # The step of the pending upload can upload the source. A changed
        # source is not the file of the record, so the step does not run.
        calls.clear()
        uploads.clear()
        source.write_bytes(b"the second download, of an other size")
        after_commit(dict(details))
        assert calls == []
        assert uploads == []
        assert booked == [(str(source),)]
        assert source.exists()

        # A source with no stamp is a source of the older code. It goes.
        calls.clear()
        after_commit({"media_library": "Movies"})
        assert calls[0] == ("removal", str(source))


@pytest.mark.parametrize("spine", [1340, None])
def test_a_criterion_film_books_the_collection_sync_after_the_scan(
    app, sample_mkv, incoming_dir, monkeypatch, spine
):
    """The sync matches the file path, so it waits for the next Plex scan.

    A film with no Criterion details books nothing."""

    from rq.registry import ScheduledJobRegistry

    from app import db
    from tests.factories import make_movie

    monkeypatch.setitem(app.config, "PLEX_URL", "http://plex.test:32400")
    monkeypatch.setitem(app.config, "PLEX_TOKEN", "test-token")
    _capture_emails(monkeypatch)
    basename = f"Spine {spine} (1940) - [DVD].mkv"
    registry = ScheduledJobRegistry(queue=app.maintenance_queue)
    output = None
    try:
        with app.app_context():
            make_movie(f"Spine {spine}", 1940, criterion_spine_number=spine)
            db.session.commit()
            _import(app, sample_mkv, incoming_dir, basename)
            file = File.query.filter_by(basename=basename).one()
            output = os.path.join(app.config["LIBRARY_DIR"], file.file_path)
            booked = [
                job_id
                for job_id in registry.get_job_ids()
                if app.maintenance_queue.fetch_job(job_id).func_name
                == "app.plex.plex_collections.sync_criterion_after_scan"
            ]
            assert len(booked) == (1 if spine else 0)
    finally:
        for job_id in registry.get_job_ids():
            registry.remove(job_id, delete_job=True)
        if output and os.path.exists(output):
            os.remove(output)
