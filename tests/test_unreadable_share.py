"""Test a library share that is mounted but cannot be read.

macOS can hold each open of a file on a network volume while a privacy
prompt waits on the screen. The stat calls still answer. These tests
cover the 3 rules for that condition. A file that keeps its path touches
nothing on the share. A volume is alive only when its folder opens, and
the remount leaves a share that is mounted. An error names the TMDB
payload only when the apply of the payload failed.
"""

import errno
import glob
import json
import logging
import os
import threading
import zlib

import pytest

from app import db
from tests.factories import make_movie, make_movie_file
from tests.test_scheduling import scheduled_jobs


def _payload(details):
    return zlib.compress(json.dumps(details).encode("utf-8"))


def _put_on_disk(app, file):
    path = os.path.join(app.config["LIBRARY_DIR"], file.file_path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(b"payload")
    return path


def _interrupted(path="/Volumes/Movies"):
    return InterruptedError(errno.EINTR, "Interrupted system call", path)


def _apply_retries(app):
    return [
        job
        for queue in (app.sql_queue, app.request_queue, app.maintenance_queue)
        for job in scheduled_jobs(queue)
        if job.func_name == "app.metadata.tmdb_refresh.apply_tmdb_refresh"
    ]


def _dumps(app):
    return glob.glob(f"{app.config['LOG_FILE']}.tmdb-payload.*")


@pytest.fixture
def no_dumps(app):
    """Remove the payload dumps of a test, because the log folder is shared."""

    for path in _dumps(app):
        os.remove(path)
    yield
    for path in _dumps(app):
        os.remove(path)


@pytest.fixture
def share_calls(app, monkeypatch):
    """Record each call that can touch a file or a folder of the library."""

    import app.media.videos as videos
    import app.metadata.tmdb_refresh as tmdb_refresh

    calls = []
    library = app.config["LIBRARY_DIR"]

    def recorded(name, real):
        def call(path, *args, **kwargs):
            if str(path).startswith(library):
                calls.append((name, str(path)))
            return real(path, *args, **kwargs)

        return call

    for owner, name in (
        (tmdb_refresh.os, "listdir"),
        (tmdb_refresh.os, "scandir"),
        (tmdb_refresh.os, "rename"),
        (tmdb_refresh.os, "makedirs"),
        (tmdb_refresh.os.path, "exists"),
        (tmdb_refresh.os.path, "isdir"),
        (tmdb_refresh.os.path, "isfile"),
    ):
        monkeypatch.setattr(owner, name, recorded(name, getattr(owner, name)))
    monkeypatch.setattr(
        tmdb_refresh,
        "clear_leftover_directory",
        lambda path: calls.append(("clear", path)),
    )
    monkeypatch.setattr(
        videos, "_dead_volumes", lambda paths: calls.append(("probe", paths)) or []
    )
    return calls


# 1. A file that keeps its path touches nothing on the share.


def test_a_file_that_keeps_its_path_touches_nothing_on_the_share(app, share_calls):
    """The folder was listed for each file of a refresh that renamed nothing."""

    from app.metadata.tmdb_refresh import _rename_movie_file

    with app.app_context():
        movie = make_movie("Steady Tune", 1950)
        file = make_movie_file(movie, "DVD")
        file.untouched_basename = file.basename
        db.session.commit()
        path = _put_on_disk(app, file)
        folder = os.path.dirname(path)
        os.makedirs(os.path.join(folder, "@eaDir"))
        with open(os.path.join(folder, "poster.jpg"), "wb") as handle:
            handle.write(b"art")
        del share_calls[:]

        assert _rename_movie_file(file, None) is False

    assert share_calls == []
    assert sorted(os.listdir(folder)) == sorted(
        ["@eaDir", "poster.jpg", os.path.basename(path)]
    )


def test_a_file_that_keeps_its_path_still_stores_its_record(app, share_calls):
    """The record has the details of the name, also when nothing moves."""

    from app.metadata.tmdb_refresh import _rename_movie_file
    from app.models import File

    with app.app_context():
        movie = make_movie("Stored Tune", 1950)
        file = make_movie_file(movie, "DVD")
        file.untouched_basename = file.basename
        file.plex_title = "an old value"
        db.session.commit()
        file_id, path = file.id, file.file_path

        assert _rename_movie_file(file, None) is False
        db.session.expire_all()
        stored = db.session.get(File, file_id)
        assert stored.file_path == path
        assert stored.plex_title != "an old value"


def test_a_file_with_no_local_copy_that_keeps_its_path_gets_no_folder(app):
    """A folder that the rename made for a file with no move stayed empty."""

    from app.metadata.tmdb_refresh import _rename_movie_file

    with app.app_context():
        movie = make_movie("Absent Tune", 1950)
        file = make_movie_file(movie, "DVD")
        file.untouched_basename = file.basename
        db.session.commit()
        folder = os.path.dirname(
            os.path.join(app.config["LIBRARY_DIR"], file.file_path)
        )
        assert not os.path.exists(folder)

        assert _rename_movie_file(file, None) is False
        assert not os.path.exists(folder)


def test_an_apply_that_renames_nothing_does_not_wait_for_the_volume(app, monkeypatch):
    """A share that cannot be read booked each apply of the night again."""

    import app.media.videos as videos
    from app.metadata.tmdb_refresh import apply_tmdb_refresh

    probes = []
    monkeypatch.setattr(
        videos,
        "_dead_volumes",
        lambda paths: probes.append(paths) or ["/Volumes/Movies"],
    )
    with app.app_context():
        movie = make_movie("Quiet Night", 1950)
        for quality in ("DVD", "Bluray-1080p"):
            file = make_movie_file(movie, quality)
            file.untouched_basename = file.basename
        db.session.commit()
        movie_id = movie.id

        assert apply_tmdb_refresh("Movies", movie_id) is True
        assert probes == []
        assert _apply_retries(app) == []


def test_an_apply_with_new_names_asks_a_dead_volume_1_time(app, monkeypatch):
    """Each file must not wait for 1 probe timeout while the title locks are held."""

    import app.media.videos as videos
    import app.metadata.tmdb_refresh as tmdb_refresh
    from app.models import File

    probes = []
    monkeypatch.setattr(
        videos,
        "_dead_volumes",
        lambda paths: probes.append(paths) or ["/Volumes/Movies"],
    )
    library = app.config["LIBRARY_DIR"]
    stats = []
    real_exists = os.path.exists
    monkeypatch.setattr(
        tmdb_refresh.os.path,
        "exists",
        lambda path: (stats.append(path) if str(path).startswith(library) else None)
        or real_exists(path),
    )
    with app.app_context():
        movie = make_movie("Moving Night", 1950)
        files = []
        for quality in ("DVD", "Bluray-1080p"):
            file = make_movie_file(movie, quality)
            file.untouched_basename = file.basename
            files.append((file.id, file.file_path))
        movie.year = 1951
        db.session.commit()
        movie_id = movie.id

        assert tmdb_refresh.apply_tmdb_refresh("Movies", movie_id) is True
        retries = _apply_retries(app)
        try:
            assert len(probes) == 1
            assert stats == []
            assert [job.kwargs["volume_waits"] for job in retries] == [1]
            db.session.expire_all()
            for file_id, path in files:
                assert db.session.get(File, file_id).file_path == path
        finally:
            for job in retries:
                job.delete()


# 2. A volume is alive only when its folder opens.


@pytest.fixture
def mounted_share(monkeypatch, tmp_path):
    """Return a folder that the probe sees as a mounted volume."""

    import app.operations.maintenance as maintenance

    volumes = tmp_path / "Volumes"
    share = volumes / "Movies"
    share.mkdir(parents=True)
    monkeypatch.setattr(maintenance, "VOLUMES_ROOT", str(volumes))
    monkeypatch.setattr(maintenance.os.path, "ismount", lambda path: True)
    return str(share)


@pytest.fixture
def probe_clock(monkeypatch):
    """Give the probes a clock that only the test moves."""

    import time
    import types

    import app.operations.maintenance as maintenance

    clock = types.SimpleNamespace(now=1000.0)
    fake = types.SimpleNamespace(
        monotonic=lambda: clock.now, time=time.time, sleep=lambda seconds: None
    )
    monkeypatch.setattr(maintenance, "time", fake)
    return clock


def test_a_mounted_volume_whose_folder_does_not_open_is_not_alive(
    mounted_share, monkeypatch
):
    """The stat calls answered for 4 hours while no folder opened."""

    import app.operations.maintenance as maintenance

    assert maintenance.volume_alive(mounted_share) is True

    def refused(path):
        raise _interrupted(path)

    monkeypatch.setattr(maintenance.os, "scandir", refused)
    assert maintenance.volume_mounted(mounted_share) is True
    assert maintenance.volume_alive(mounted_share) is False


def test_a_mounted_volume_whose_open_hangs_is_not_alive(mounted_share, monkeypatch):
    """A held open does not end. The probe must answer in its timeout."""

    import app.operations.maintenance as maintenance

    released = threading.Event()
    real_scandir = os.scandir

    def held(path):
        released.wait(30)
        return real_scandir(path)

    monkeypatch.setattr(maintenance.os, "scandir", held)
    try:
        assert maintenance.volume_alive(mounted_share, timeout=0.2) is False
        assert maintenance.volume_mounted(mounted_share, timeout=0.2) is True
    finally:
        released.set()


def test_a_held_open_keeps_1_thread_and_the_next_probe_does_not_wait(
    mounted_share, monkeypatch
):
    """Each poll of the System page left 1 more thread and waited the full timeout."""

    import time

    import app.operations.maintenance as maintenance

    released = threading.Event()
    opens = []
    real_scandir = os.scandir

    def held(path):
        opens.append(path)
        released.wait(30)
        return real_scandir(path)

    monkeypatch.setattr(maintenance.os, "scandir", held)
    try:
        assert maintenance.volume_alive(mounted_share, timeout=0.2) is False
        started = time.monotonic()
        for _ in range(5):
            assert maintenance.volume_alive(mounted_share, timeout=0.2) is False
        assert time.monotonic() - started < 1
        assert opens == [mounted_share]
    finally:
        released.set()

    # The open ended. The next probe is a new one, and it gives the answer.
    monkeypatch.setattr(maintenance.os, "scandir", real_scandir)
    deadline = time.monotonic() + 5
    while not maintenance.volume_alive(mounted_share) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert maintenance.volume_alive(mounted_share) is True
    deadline = time.monotonic() + 5
    while maintenance._probes and time.monotonic() < deadline:
        time.sleep(0.01)
    assert [path for question, path in maintenance._probes] == []


def test_a_probe_that_never_returns_is_given_up(
    mounted_share, probe_clock, monkeypatch
):
    """A held call that stayed made the volume read as dead until a restart."""

    import app.operations.maintenance as maintenance

    released = threading.Event()
    real_scandir = os.scandir

    def held(path):
        released.wait(30)
        return real_scandir(path)

    monkeypatch.setattr(maintenance.os, "scandir", held)
    try:
        assert maintenance.volume_alive(mounted_share, timeout=0.1) is False

        # The volume can be read again, but the first call does not return.
        monkeypatch.setattr(maintenance.os, "scandir", real_scandir)
        probe_clock.now += maintenance.PROBE_RETRY_SECONDS - 1
        assert maintenance.volume_alive(mounted_share, timeout=0.1) is False
        probe_clock.now += 2
        assert maintenance.volume_alive(mounted_share, timeout=5) is True
        assert maintenance.volume_alive(mounted_share, timeout=5) is True
    finally:
        released.set()


def test_each_give_up_of_a_held_probe_doubles_the_wait_for_the_next(
    mounted_share, probe_clock, monkeypatch
):
    """A hold of 10 hours left 600 threads that hang for each share and process."""

    import app.operations.maintenance as maintenance

    released = threading.Event()
    real_scandir = os.scandir

    def held(path):
        released.wait(30)
        return real_scandir(path)

    monkeypatch.setattr(maintenance, "PROBE_RETRY_LIMIT_SECONDS", 200)
    monkeypatch.setattr(maintenance.os, "scandir", held)
    key = (maintenance._readable, mounted_share)

    def probe_after(seconds):
        probe_clock.now += seconds
        assert maintenance.volume_alive(mounted_share, timeout=0.01) is False
        return maintenance._probes[key]

    try:
        first = probe_after(0)
        assert probe_after(59) is first
        second = probe_after(2)
        assert second is not first
        assert probe_after(119) is second
        third = probe_after(2)
        assert third is not second

        # The limit stops the growth of the wait.
        assert probe_after(199) is third
        fourth = probe_after(2)
        assert fourth is not third
        assert probe_after(199) is fourth
        assert probe_after(2) is not fourth
    finally:
        released.set()


def test_a_probe_that_returns_starts_the_wait_from_the_first_value_again(
    mounted_share, probe_clock, monkeypatch
):
    """The longer wait is only for a hold that has not ended."""

    import time

    import app.operations.maintenance as maintenance

    released = threading.Event()
    real_scandir = os.scandir

    def held(path):
        released.wait(30)
        return real_scandir(path)

    monkeypatch.setattr(maintenance.os, "scandir", held)
    key = (maintenance._readable, mounted_share)
    try:
        assert maintenance.volume_alive(mounted_share, timeout=0.01) is False
        probe_clock.now += maintenance.PROBE_RETRY_SECONDS + 1
        assert maintenance.volume_alive(mounted_share, timeout=0.01) is False
        assert maintenance._probes[key]["retry"] == 2 * maintenance.PROBE_RETRY_SECONDS
    finally:
        released.set()

    deadline = time.monotonic() + 5
    while key in maintenance._probes and time.monotonic() < deadline:
        time.sleep(0.01)
    assert key not in maintenance._probes

    released.clear()
    try:
        assert maintenance.volume_alive(mounted_share, timeout=0.01) is False
        assert maintenance._probes[key]["retry"] == maintenance.PROBE_RETRY_SECONDS
    finally:
        released.set()


def test_a_remount_is_not_judged_by_a_probe_of_the_old_mount(
    app, mounted_share, probe_clock, monkeypatch
):
    """A call that hung before the remount made a good remount read as still dead."""

    import subprocess as subprocess_module

    import app.operations.maintenance as maintenance

    released = threading.Event()
    real_scandir = os.scandir

    def held(path):
        released.wait(30)
        return real_scandir(path)

    def fake_run(command, **kwargs):
        if command[0] == "osascript":
            # The new mount opens. The call on the old mount stays.
            monkeypatch.setattr(maintenance.os, "scandir", real_scandir)
        return subprocess_module.CompletedProcess(command, 0, stdout="", stderr="")

    # The heal waits for each of its probes. A short timeout keeps the
    # test fast.
    real_alive = maintenance.volume_alive

    def alive(mount, timeout=10):
        return real_alive(mount, timeout=0.05)

    monkeypatch.setitem(app.config, "MOUNT_URLS", {"Movies": "nfs://nas.test/Movies"})
    monkeypatch.setattr(maintenance, "volume_alive", alive)
    monkeypatch.setattr(maintenance, "volume_mounted", lambda mount, timeout=10: False)
    monkeypatch.setattr(maintenance.subprocess, "run", fake_run)
    monkeypatch.setattr(maintenance.os, "scandir", held)
    try:
        actions = maintenance.heal_mounts([mounted_share], app.redis, app.config)
    finally:
        released.set()

    assert actions == [f"remounted {mounted_share}"]


def test_the_heal_does_not_unmount_a_share_on_an_old_answer(
    app, mounted_share, probe_clock, monkeypatch
):
    """A probe that hung since an earlier health check unmounted a share that was back."""

    import subprocess as subprocess_module

    import app.operations.maintenance as maintenance

    released = threading.Event()
    real_statvfs = os.statvfs

    def held(path):
        released.wait(30)
        return real_statvfs(path)

    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess_module.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setitem(app.config, "MOUNT_URLS", {"Movies": "nfs://nas.test/Movies"})
    monkeypatch.setattr(maintenance.subprocess, "run", fake_run)
    monkeypatch.setattr(maintenance.os, "statvfs", held)
    try:
        assert maintenance.volume_alive(mounted_share, timeout=0.01) is False
        assert maintenance.volume_mounted(mounted_share, timeout=0.01) is False

        # The share is back, but the 2 calls of the earlier check stay.
        monkeypatch.setattr(maintenance.os, "statvfs", real_statvfs)
        probe_clock.now += 30
        actions = maintenance.heal_mounts([mounted_share], app.redis, app.config)
    finally:
        released.set()

    # The share gets no remount. The health check reports it until the
    # probe that opens the folder gets its new try.
    assert actions == []
    assert calls == []


def test_the_heal_starts_no_new_open_of_a_share_that_does_not_open(
    app, mounted_share, probe_clock, monkeypatch
):
    """Each health check left 1 more thread that hangs for a share that did not open."""

    import subprocess as subprocess_module

    import app.operations.maintenance as maintenance

    released = threading.Event()
    real_scandir = os.scandir

    def held(path):
        released.wait(30)
        return real_scandir(path)

    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess_module.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setitem(app.config, "MOUNT_URLS", {"Movies": "nfs://nas.test/Movies"})
    monkeypatch.setattr(maintenance.subprocess, "run", fake_run)
    monkeypatch.setattr(maintenance.os, "scandir", held)
    key = (maintenance._readable, mounted_share)
    try:
        assert maintenance.volume_alive(mounted_share, timeout=0.01) is False
        probe = maintenance._probes[key]
        probe_clock.now += 30
        assert maintenance.heal_mounts([mounted_share], app.redis, app.config) == []
        assert maintenance._probes[key] is probe
    finally:
        released.set()

    assert calls == []


def test_only_the_probes_of_the_mount_are_given_up(tmp_path):
    """The remount of 1 share must not start a second probe of an other share."""

    import app.operations.maintenance as maintenance

    mount = str(tmp_path / "Movies")
    kept = [
        (maintenance._readable, str(tmp_path / "Movies 2")),
        (maintenance._mounted, str(tmp_path / "TV Shows")),
    ]
    dropped = [
        (maintenance._readable, mount),
        (maintenance._mounted, mount),
        (maintenance._readable, os.path.join(mount, "A Film (2001)")),
    ]
    with maintenance._probes_lock:
        for key in kept + dropped:
            maintenance._probes[key] = {"started": 0, "retry": 60}
    try:
        maintenance._forget_probes(mount, maintenance._mounted)
        left = [key for key in kept + dropped if key in maintenance._probes]
        assert left == kept + [dropped[0], dropped[2]]

        maintenance._forget_probes(mount)
        assert [key for key in kept + dropped if key in maintenance._probes] == kept
    finally:
        with maintenance._probes_lock:
            for key in kept + dropped:
                maintenance._probes.pop(key, None)


def test_a_late_caller_of_a_slow_probe_has_its_own_full_timeout(
    mounted_share, monkeypatch
):
    """The timeout of a caller counted from the start of the probe of an other caller."""

    import time

    import app.operations.maintenance as maintenance

    real_scandir = os.scandir

    def slow(path):
        time.sleep(1.2)
        return real_scandir(path)

    monkeypatch.setattr(maintenance.os, "scandir", slow)
    answers = {}
    first = threading.Thread(
        target=lambda: answers.update(
            first=maintenance.volume_alive(mounted_share, timeout=0.4)
        )
    )
    first.start()

    # The second caller comes after 0.6 seconds. The probe answers after
    # 1.2 seconds. That is in the timeout of the second caller, but after
    # 1.0 seconds from the start of the probe.
    time.sleep(0.6)
    answers["second"] = maintenance.volume_alive(mounted_share, timeout=1.0)
    first.join(5)
    assert answers == {"first": False, "second": True}


def test_2_callers_at_the_same_time_get_the_answer_of_1_probe(
    mounted_share, monkeypatch
):
    """A caller that finds a probe in progress must not read it as a dead volume."""

    import time

    import app.operations.maintenance as maintenance

    opens = []
    real_scandir = os.scandir

    def slow(path):
        opens.append(path)
        time.sleep(0.3)
        return real_scandir(path)

    monkeypatch.setattr(maintenance.os, "scandir", slow)
    answers = []
    callers = [
        threading.Thread(
            target=lambda: answers.append(maintenance.volume_alive(mounted_share))
        )
        for _ in range(4)
    ]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(10)
    assert answers == [True, True, True, True]
    assert opens == [mounted_share]


def test_the_probe_does_not_read_the_entries_of_the_folder(mounted_share, monkeypatch):
    """The root of a share can hold thousands of folders. The open is the test."""

    import app.operations.maintenance as maintenance

    class Opened:
        def __enter__(self):
            return self

        def __exit__(self, *error):
            return False

        def __iter__(self):
            raise AssertionError("the probe read the entries")

        __next__ = __iter__

    monkeypatch.setattr(maintenance.os, "scandir", lambda path: Opened())
    assert maintenance.volume_alive(mounted_share) is True


def test_the_probe_of_a_file_opens_the_folder_of_the_file(tmp_path, monkeypatch):
    """The Plex analyze asks the probe about a file that is on no volume."""

    import app.operations.maintenance as maintenance

    monkeypatch.setattr(maintenance, "VOLUMES_ROOT", str(tmp_path / "Volumes"))
    film = tmp_path / "library" / "Film (1950).mkv"
    film.parent.mkdir()
    film.write_bytes(b"payload")
    opened = []
    real_scandir = os.scandir
    monkeypatch.setattr(
        maintenance.os,
        "scandir",
        lambda path: opened.append(path) or real_scandir(path),
    )

    assert maintenance.volume_alive(str(film)) is True
    assert opened == [str(film), str(film.parent)]


def test_the_remount_leaves_a_share_that_is_mounted_but_does_not_open(app, monkeypatch):
    """A force-unmount of a healthy share breaks the Plex streams on it."""

    import subprocess as subprocess_module

    import app.operations.maintenance as maintenance

    monkeypatch.setitem(app.config, "MOUNT_URLS", {"Movies": "nfs://nas.test/Movies"})
    monkeypatch.setattr(maintenance, "volume_alive", lambda mount, timeout=10: False)
    monkeypatch.setattr(maintenance, "volume_mounted", lambda mount, timeout=10: True)
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess_module.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(maintenance.subprocess, "run", fake_run)

    assert maintenance.heal_mounts(["/Volumes/Movies"], app.redis, app.config) == []
    assert calls == []

    # The share took no cooldown. A real death later gets its remount.
    monkeypatch.setattr(maintenance, "volume_mounted", lambda mount, timeout=10: False)
    maintenance.heal_mounts(["/Volumes/Movies"], app.redis, app.config)
    assert any(command[0] == "osascript" for command in calls)


def test_1_slow_answer_does_not_unmount_a_share(app, monkeypatch):
    """The remount asks 2 times if the share is mounted."""

    import subprocess as subprocess_module

    import app.operations.maintenance as maintenance

    monkeypatch.setitem(app.config, "MOUNT_URLS", {"Movies": "nfs://nas.test/Movies"})
    monkeypatch.setattr(maintenance, "volume_alive", lambda mount, timeout=10: False)
    answers = [False, True]
    asked = []

    def mounted(mount, timeout=10):
        asked.append(timeout)
        return answers.pop(0)

    monkeypatch.setattr(maintenance, "volume_mounted", mounted)
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess_module.CompletedProcess(command, 0, stdout="", stderr="")

    monkeypatch.setattr(maintenance.subprocess, "run", fake_run)

    assert maintenance.heal_mounts(["/Volumes/Movies"], app.redis, app.config) == []
    assert calls == []
    assert asked == [10, 20]


def test_the_system_page_probes_the_volumes_1_time(app, monkeypatch):
    """The disk gauges and the list of the mounts each ran the probes."""

    import app.operations.maintenance as maintenance

    probes = []
    monkeypatch.setattr(
        maintenance, "missing_volumes", lambda config: probes.append(1) or []
    )
    monkeypatch.setattr(maintenance, "_supervisor_status", lambda config: None)
    with app.app_context():
        maintenance.system_health(app)
    assert probes == [1]


def test_the_system_page_shows_a_share_that_cannot_be_read(
    app, admin_client, monkeypatch
):
    """The badge said "not mounted" for each cause."""

    import app.operations.maintenance as maintenance

    monkeypatch.setattr(maintenance, "missing_volumes", lambda config: ["/Volumes/X"])
    page = admin_client.get("/system").get_data(as_text=True)
    assert "/Volumes/X not available" in page
    assert "/Volumes/X not mounted" not in page


def test_the_health_check_tells_an_unreadable_share_from_a_dead_share(app, monkeypatch):
    """The message of a share that is mounted names the screen, not the mount."""

    import app.operations.maintenance as maintenance

    monkeypatch.setattr(maintenance, "volume_mounted", lambda mount, timeout=10: True)
    issues = dict(maintenance._mount_issues(["/Volumes/Movies"], app.config))
    assert list(issues) == ["unreadable:/Volumes/Movies"]
    assert (
        "is mounted, but its folders do not open"
        in issues["unreadable:/Volumes/Movies"]
    )
    assert "privacy prompt" in issues["unreadable:/Volumes/Movies"]

    monkeypatch.setattr(maintenance, "volume_mounted", lambda mount, timeout=10: False)
    issues = dict(maintenance._mount_issues(["/Volumes/Movies"], app.config))
    assert issues == {
        "mount:/Volumes/Movies": "Volume /Volumes/Movies is not mounted or not responding"
    }


# 3. An error names the payload only when the apply of the payload failed.


def test_an_error_after_the_apply_of_the_payload_saves_no_dump(
    app, monkeypatch, caplog, no_dumps
):
    """237 mails blamed TMDB payloads that were applied and stored."""

    import app.metadata.tmdb_refresh as tmdb_refresh
    from app.models import Movie

    def interrupted(f, tmdb_id):
        raise _interrupted("/Volumes/Movies/Blamed Tune (1950)")

    monkeypatch.setattr(tmdb_refresh, "_rename_movie_file", interrupted)
    with app.app_context():
        movie = make_movie("Blamed Tune", 1950)
        file = make_movie_file(movie, "DVD")
        file.untouched_basename = file.basename
        db.session.commit()
        movie_id = movie.id
        payload = _payload(
            {"id": 9100, "title": "Blamed Tune", "release_date": "1950-03-03"}
        )

        with caplog.at_level(logging.INFO, logger="app"):
            assert (
                tmdb_refresh.apply_tmdb_refresh(
                    "Movies", movie_id, tmdb_id=9100, tmdb_payload=payload
                )
                is False
            )

        assert _dumps(app) == []
        assert "InterruptedError" in caplog.text
        assert "TMDB payload" not in caplog.text

        # The payload was stored before the error.
        db.session.expire_all()
        assert db.session.get(Movie, movie_id).tmdb_id == 9100


@pytest.mark.parametrize("merge", [False, True])
def test_a_movie_payload_whose_apply_raises_is_saved(
    app, monkeypatch, caplog, no_dumps, merge
):
    """The dump lets a person read a payload that TMDB served for a short time."""

    import gzip

    from app.metadata.tmdb_refresh import apply_tmdb_refresh
    from app.models import Movie

    with app.app_context():
        movie = make_movie("Glitch Tune", 1950)
        if merge:
            make_movie("Glitch Tune Again", 1951, tmdb_id=9200)
        db.session.commit()
        movie_id = movie.id

        def explode(self, tmdb_info, **kwargs):
            raise AttributeError("'list' object has no attribute 'get'")

        monkeypatch.setattr(Movie, "tmdb_movie_apply", explode)
        info = {"id": 9200, "title": "Glitch Tune", "credits": {"cast": [["bad"]]}}

        with caplog.at_level(logging.INFO, logger="app"):
            assert (
                apply_tmdb_refresh(
                    "Movies", movie_id, tmdb_id=9200, tmdb_payload=_payload(info)
                )
                is False
            )

        dumps = glob.glob(
            f"{app.config['LOG_FILE']}.tmdb-payload.movie-{movie_id}.*.json.gz"
        )
        assert len(dumps) == 1
        with gzip.open(dumps[0], "rb") as saved:
            assert json.loads(saved.read()) == info

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "AttributeError" in errors[0]
    assert f"TMDB payload that failed to apply saved to {dumps[0]}" in errors[0]


def test_a_series_payload_that_the_database_refuses_is_saved(
    app, monkeypatch, caplog, no_dumps
):
    """A value of the payload can fail at the commit, after the apply returned."""

    from app.metadata.tmdb_refresh import apply_tmdb_refresh
    from app.models import TVSeries
    from tests.factories import make_tv_series

    with app.app_context():
        tv = make_tv_series("Refused Show")
        db.session.commit()
        tv_id = tv.id
        monkeypatch.setattr(TVSeries, "tmdb_tv_apply", lambda self, tmdb_info: None)
        real_commit = db.session.commit

        def refuse():
            monkeypatch.setattr(db.session, "commit", real_commit)
            raise RuntimeError("Data too long for column 'tmdb_name'")

        monkeypatch.setattr(db.session, "commit", refuse)
        with caplog.at_level(logging.INFO, logger="app"):
            assert (
                apply_tmdb_refresh("TV Shows", tv_id, tmdb_payload=_payload({"id": 5}))
                is False
            )

        dumps = glob.glob(f"{app.config['LOG_FILE']}.tmdb-payload.tv-{tv_id}.*.json.gz")
        assert len(dumps) == 1
    assert f"TMDB payload that failed to apply saved to {dumps[0]}" in caplog.text


def test_a_value_that_the_database_refuses_at_the_first_apply_is_saved(
    app, monkeypatch, caplog, no_dumps
):
    """The record of a new film has no merge commit. The error came at a later query."""

    from app.metadata.tmdb_refresh import apply_tmdb_refresh
    from app.models import Movie

    with app.app_context():
        movie = make_movie("Refused Tune", 1950)
        make_movie_file(movie, "DVD")
        db.session.commit()
        movie_id = movie.id

        def bad_value(self, tmdb_info, **kwargs):
            self.title = None

        monkeypatch.setattr(Movie, "tmdb_movie_apply", bad_value)
        info = {"id": 9300, "title": "Refused Tune", "release_date": "1950-03-03"}
        with caplog.at_level(logging.INFO, logger="app"):
            assert (
                apply_tmdb_refresh(
                    "Movies", movie_id, tmdb_id=9300, tmdb_payload=_payload(info)
                )
                is False
            )
        dumps = _dumps(app)
        assert len(dumps) == 1
    assert f"TMDB payload that failed to apply saved to {dumps[0]}" in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        _payload({"id": 9400, "title": "Bad Date Tune", "release_date": "1950"}),
        zlib.compress(b"this is not JSON"),
    ],
    ids=["a date that does not parse", "a body that is not JSON"],
)
def test_a_payload_that_cannot_be_read_is_saved(app, caplog, no_dumps, payload):
    """The name of the film comes from the payload before the apply."""

    from app.metadata.tmdb_refresh import apply_tmdb_refresh

    with app.app_context():
        movie = make_movie("Bad Date Tune", 1950)
        db.session.commit()
        movie_id = movie.id
        with caplog.at_level(logging.INFO, logger="app"):
            assert (
                apply_tmdb_refresh(
                    "Movies", movie_id, tmdb_id=9400, tmdb_payload=payload
                )
                is False
            )
        dumps = _dumps(app)
        assert len(dumps) == 1
    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert f"TMDB payload that failed to apply saved to {dumps[0]}" in errors[0]


def test_a_merge_that_the_database_refuses_is_saved(app, monkeypatch, caplog, no_dumps):
    """The commit of a merge stores the values of the payload."""

    from app.metadata.tmdb_refresh import apply_tmdb_refresh
    from app.models import Movie

    with app.app_context():
        movie = make_movie("Merge Tune", 1950)
        make_movie("Merge Tune Again", 1951, tmdb_id=9500)
        db.session.commit()
        movie_id = movie.id
        monkeypatch.setattr(Movie, "tmdb_movie_apply", lambda self, info, **kw: None)
        real_commit = db.session.commit

        def refuse():
            monkeypatch.setattr(db.session, "commit", real_commit)
            raise RuntimeError("Data too long for column 'tmdb_title'")

        monkeypatch.setattr(db.session, "commit", refuse)
        info = {"id": 9500, "title": "Merge Tune", "release_date": "1951-03-03"}
        with caplog.at_level(logging.INFO, logger="app"):
            assert (
                apply_tmdb_refresh(
                    "Movies", movie_id, tmdb_id=9500, tmdb_payload=_payload(info)
                )
                is False
            )
        dumps = _dumps(app)
        assert len(dumps) == 1
    assert f"TMDB payload that failed to apply saved to {dumps[0]}" in caplog.text
