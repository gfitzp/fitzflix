"""Test the Plex scan of the folder of a new library file.

An import asks Plex to scan only the folder that got the file. Plex must
never scan a folder that this host cannot read. Such a scan puts the files
of the folder in the trash of Plex.
"""

import os

import pytest

from rq.registry import ScheduledJobRegistry

SCAN = "app.plex.plex_library.scan_plex_folder"
SYNC = "app.plex.plex_collections.sync_criterion_after_scan"


def _wire(app, monkeypatch, movies, tv):
    """Connect a fake Plex with 1 movie, 1 show and 1 music section.

    Return the module and the list of the calls that it sends."""

    import app.plex.plex_library as plex_library

    sections = [
        {"key": "5", "type": "movie", "title": "Movies", "path": str(movies)},
        {"key": "4", "type": "show", "title": "TV Shows", "path": str(tv)},
        {"key": "9", "type": "artist", "title": "Music", "path": str(movies)},
    ]
    calls = []

    def get(path, params=None):
        assert path == "/library/sections"
        return {
            "MediaContainer": {
                "Directory": [
                    {**section, "Location": [{"path": section["path"]}]}
                    for section in sections
                ]
            }
        }

    monkeypatch.setitem(app.config, "PLEX_URL", "http://plex.test")
    monkeypatch.setitem(app.config, "PLEX_TOKEN", "token")
    monkeypatch.setattr(plex_library, "plex_get", get)
    monkeypatch.setattr(
        plex_library,
        "plex_command",
        lambda method, path, params=None: calls.append((method, path, params)),
    )
    return plex_library, calls


def _folders(tmp_path):
    film = tmp_path / "Movies" / "Holiday (1938)"
    season = tmp_path / "Movies and TV" / "30 Rock" / "Season 01"
    film.mkdir(parents=True)
    season.mkdir(parents=True)
    return film, season


def test_only_the_library_of_the_folder_scans_it(app, monkeypatch, tmp_path):
    """The name of 1 library can start with the name of the other one."""

    film, season = _folders(tmp_path)
    plex_library, calls = _wire(
        app, monkeypatch, tmp_path / "Movies", tmp_path / "Movies and TV"
    )
    assert plex_library.scan_plex_folder(str(film)) is True
    assert plex_library.scan_plex_folder(str(season)) is True
    assert calls == [
        ("GET", "/library/sections/5/refresh", {"path": str(film)}),
        ("GET", "/library/sections/4/refresh", {"path": str(season)}),
    ]


@pytest.mark.parametrize("fault", ["no folder", "dead volume"])
def test_a_folder_that_is_not_readable_gets_no_scan(app, monkeypatch, tmp_path, fault):
    film, _ = _folders(tmp_path)
    plex_library, calls = _wire(app, monkeypatch, tmp_path / "Movies", tmp_path)
    if fault == "no folder":
        film.rmdir()
    else:
        monkeypatch.setattr(plex_library, "volume_alive", lambda path: False)
    assert plex_library.scan_plex_folder(str(film)) is True
    assert calls == []


def test_a_plex_with_other_mount_paths_gets_no_full_scan(app, monkeypatch, tmp_path):
    """Without a matching location, the task must not scan each library."""

    film, _ = _folders(tmp_path)
    plex_library, calls = _wire(app, monkeypatch, "/data/Movies", "/data/TV")
    assert plex_library.scan_plex_folder(str(film)) is True
    assert calls == []


def test_a_plex_fault_does_not_fail_the_scan_task(app, monkeypatch, tmp_path):
    film, _ = _folders(tmp_path)
    plex_library, _ = _wire(app, monkeypatch, tmp_path / "Movies", tmp_path / "TV")

    def refuse(*args, **kwargs):
        raise OSError("Plex is away")

    monkeypatch.setattr(plex_library, "plex_command", refuse)
    assert plex_library.scan_plex_folder(str(film)) is True


def test_the_episodes_of_1_season_share_a_scan_that_waits(app, monkeypatch, tmp_path):
    _, season = _folders(tmp_path)
    plex_library, _ = _wire(app, monkeypatch, tmp_path / "Movies", tmp_path / "TV")
    with app.app_context():
        assert plex_library.enqueue_plex_folder_scan(str(season)) is True
        assert plex_library.enqueue_plex_folder_scan(str(season)) is False
        jobs = app.maintenance_queue.jobs
        assert [(job.func_name, job.args) for job in jobs] == [(SCAN, (str(season),))]
        assert jobs[0].description == "Scanning '30 Rock/Season 01' in Plex"


@pytest.mark.parametrize(
    "basename, spine, synced",
    [
        ("Folder Scan (1940) - [DVD].mkv", 1340, True),
        ("Folder Scan (1940) - [DVD].mkv", None, False),
        ("Folder Scan Show - S01E01 - Pilot - [DVD].mkv", None, False),
    ],
)
def test_an_import_scans_its_folder_and_then_syncs_a_criterion_film(
    app, sample_mkv, incoming_dir, monkeypatch, basename, spine, synced
):
    """The scan waits for nothing. The Criterion sync comes some minutes later."""

    from datetime import datetime, timedelta, timezone

    from app import db
    from app.models import File
    from tests.factories import make_movie
    from tests.test_finalize_follow_ups import _capture_emails, _import

    monkeypatch.setitem(app.config, "PLEX_URL", "http://plex.test:32400")
    monkeypatch.setitem(app.config, "PLEX_TOKEN", "test-token")
    _capture_emails(monkeypatch)
    registry = ScheduledJobRegistry(queue=app.maintenance_queue)
    output = None
    try:
        with app.app_context():
            if spine:
                make_movie("Folder Scan", 1940, criterion_spine_number=spine)
                db.session.commit()
            _import(app, sample_mkv, incoming_dir, basename)
            file = File.query.filter_by(basename=basename).one()
            output = os.path.join(app.config["LIBRARY_DIR"], file.file_path)
            scans = [job for job in app.maintenance_queue.jobs if job.func_name == SCAN]
            assert [job.args for job in scans] == [(os.path.dirname(output),)]

            booked = {
                job_id: app.maintenance_queue.fetch_job(job_id)
                for job_id in registry.get_job_ids()
            }
            syncs = [i for i, job in booked.items() if job.func_name == SYNC]
            assert len(syncs) == (1 if synced else 0)
            for job_id in syncs:
                assert booked[job_id].kwargs == {"again": True}
                due = registry.get_scheduled_time(job_id).replace(tzinfo=timezone.utc)
                wait = due - datetime.now(timezone.utc)
                assert timedelta(minutes=3) < wait < timedelta(minutes=6)
    finally:
        for job_id in registry.get_job_ids():
            registry.remove(job_id, delete_job=True)
        if output and os.path.exists(output):
            os.remove(output)
