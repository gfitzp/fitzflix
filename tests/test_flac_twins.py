"""Test the FLAC twins: the audio comparison, the import rule, and the removal.

The sample files are real. ffmpeg makes a TrueHD track, and the FLAC is
the decode of that track, as in a MakeMKV rip."""

import os
import shutil
import subprocess
from datetime import datetime, timezone

import pytest

from tests.conftest import TestConfig
from tests.fakes import S3

LENGTH = 12


def _run(*command):
    subprocess.run([str(part) for part in command], check=True, capture_output=True)


def _build(directory, name, flac_filter=None, source="anoisesrc=d=12:r=48000:seed=1"):
    """Build video + [FLAC (default), TrueHD, AC-3], all English. Return the path.

    flac_filter changes the audio of the FLAC. With none, it is a twin."""

    ffmpeg = TestConfig.FFMPEG_BIN
    original = directory / f"{name}.original.mkv"
    made = directory / f"{name}.made.mkv"
    path = directory / f"{name}.mkv"
    _run(
        *[ffmpeg, "-v", "error", "-y", "-f", "lavfi", "-i"],
        f"testsrc=duration={LENGTH}:size=160x120:rate=10",
        *["-f", "lavfi", "-i"],
        f"{source},aformat=sample_fmts=s16:channel_layouts=stereo",
        *["-map", "0:v", "-map", "1:a", "-c:v", "libx264"],
        *["-c:a", "truehd", "-strict", "-2", original],
    )
    _run(
        *[ffmpeg, "-v", "error", "-y", "-i", original, "-map", "0:v"],
        *["-map", "0:a", "-map", "0:a", "-map", "0:a", "-c", "copy"],
        *["-c:a:0", "flac", "-c:a:2", "ac3"],
        *(["-filter:a:0", flac_filter] if flac_filter else []),
        made,
    )
    _run(
        *[TestConfig.MKVMERGE_BIN, "-o", path],
        *["--language", "1:eng", "--language", "2:eng", "--language", "3:eng"],
        *["--default-track-flag", "1:1", "--default-track-flag", "2:0"],
        *["--default-track-flag", "3:0", made],
    )
    return str(path)


def _cut(samples):
    """Return the filter that removes the first samples. The encoder needs even frames."""

    return f"atrim=start_sample={samples},asetnsamples=4096:p=0"


@pytest.fixture(scope="module")
def samples(tmp_path_factory):
    """Return a function that builds a sample 1 time and gives its path."""

    directory = tmp_path_factory.mktemp("flac-twins")
    built = {}

    def sample(name, **kwargs):
        if name not in built:
            built[name] = _build(directory, name, **kwargs)
        return built[name]

    return sample


@pytest.fixture
def twin(samples):
    return samples("twin")


@pytest.fixture
def mono_mix(samples):
    """A FLAC in the position of a twin, with an other channel count."""

    return samples("mono", flac_filter="pan=mono|c0=c0")


@pytest.fixture
def other_audio(samples):
    """A FLAC in the position of a twin, with the same layout and other samples."""

    return samples("other", flac_filter="volume=0.5")


@pytest.fixture
def twins_off(app, monkeypatch):
    monkeypatch.setitem(app.config, "CREATE_FLAC_TWINS", False)


def _formats(app, path):
    from app.media.tracks.scan import get_audio_tracks_from_file

    with app.app_context():
        return [
            (track["format"], track["default"])
            for track in get_audio_tracks_from_file(path)
        ]


WITH_TWIN = [("FLAC", True), ("MLP FBA", False), ("AC-3", False)]
WITHOUT_TWIN = [("MLP FBA", True), ("AC-3", False)]


# The comparison


def _same(app, path):
    from app.media.tracks.audio_compare import same_audio

    with app.app_context():
        return same_audio(path, 0, 1)


def test_a_twin_has_the_audio_of_its_original(app, twin):
    assert _same(app, twin) is True


def test_other_audio_is_not_the_same(app, mono_mix, other_audio):
    assert _same(app, mono_mix) is False
    assert _same(app, other_audio) is False


@pytest.mark.parametrize("cut", [148, 1000])
def test_the_decodes_can_start_some_samples_apart(app, samples, cut):
    path = samples(f"cut{cut}", flac_filter=_cut(cut))
    assert _same(app, path) is True


def test_a_start_too_far_apart_is_not_the_same(app, samples):
    path = samples("far", flac_filter=_cut(20000))
    assert _same(app, path) is False


def test_one_different_second_in_the_middle_is_not_the_same(app, samples):
    path = samples("middle", flac_filter="volume=0:enable='between(t,6,7)'")
    assert _same(app, path) is False


@pytest.mark.parametrize("end, same", [(LENGTH - 0.5, True), (LENGTH - 3, False)])
def test_a_flac_that_ends_early_is_not_the_same(app, samples, end, same):
    path = samples(f"end{end}", flac_filter=f"atrim=end={end}")
    assert _same(app, path) is same


def test_a_silent_start_still_finds_the_shift(app, samples):
    source = "anoisesrc=d=8:r=48000:seed=2,adelay=4000:all=1"
    path = samples("quiet", source=source, flac_filter=_cut(148))
    assert _same(app, path) is True


def test_a_start_that_repeats_is_still_the_same(app, samples):
    """A 480-frame period matches at many places. The right one is 0."""

    source = "sine=f=100:r=48000:d=8,adelay=0[a];anoisesrc=d=4:r=48000[b];[a][b]concat=v=0:a=1"
    assert _same(app, samples("tone", source=source)) is True


def _join(drop, at=6):
    """Return the filter that drops a number of samples at a second of the FLAC."""

    first = int(at * 48000)
    return (
        f"asplit[a][b];[a]atrim=end_sample={first}[c];"
        f"[b]atrim=start_sample={first + drop},asetpts=N/SR/TB[d];"
        "[c][d]concat=v=0:a=1,asetnsamples=4096:p=0"
    )


@pytest.mark.parametrize("drop, same", [(700, True), (8000, True), (20000, False)])
def test_a_join_of_the_disc_moves_the_rest_of_the_track(app, samples, drop, same):
    """The FLAC lost some samples in the middle. The rest must be equal again."""

    assert _same(app, samples(f"join{drop}", flac_filter=_join(drop))) is same


def _fill(at, fill="anullsrc=r=48000:cl=stereo", rest="anull"):
    """Return the filter that puts 3 seconds of fill into the FLAC at a second."""

    first = int(at * 48000)
    return (
        "aformat=sample_fmts=s16:channel_layouts=stereo,asplit[a][b];"
        f"[a]atrim=end_sample={first}[c];"
        f"{fill},aformat=sample_fmts=s16:channel_layouts=stereo,"
        "atrim=end_sample=144000[s];"
        f"[b]atrim=start_sample={first},asetpts=N/SR/TB,{rest}[d];"
        "[c][s][d]concat=n=3:v=0:a=1,asetnsamples=4096:p=0"
    )


@pytest.mark.parametrize("at", [0.01, 6])
def test_the_flac_can_have_silence_that_the_original_does_not_have(app, samples, at):
    """MakeMKV fills a time gap of the disc track with silence in the FLAC."""

    assert _same(app, samples(f"fill{at}", flac_filter=_fill(at))) is True


def test_a_silent_gap_in_a_silent_end_is_the_same(app, samples):
    """The end of a film is often silent, and silence gives no anchor."""

    source = "anoisesrc=d=8:r=48000:seed=4,apad=pad_dur=4"
    path = samples("silentend", source=source, flac_filter=_fill(9))
    assert _same(app, path) is True


def test_a_gap_that_is_not_silent_is_not_the_same(app, samples):
    """Audio that only the FLAC has must stay, also when it is very quiet."""

    quiet = "anoisesrc=r=48000:seed=9:a=0.0005"
    path = samples("quietfill", flac_filter=_fill(6, fill=quiet))
    assert _same(app, path) is False


def test_other_audio_after_a_silent_gap_is_not_the_same(app, samples):
    path = samples("fillother", flac_filter=_fill(6, rest="volume=0.5"))
    assert _same(app, path) is False


def test_a_flac_that_is_silent_to_its_end_is_not_the_same(app, samples):
    path = samples("mute", flac_filter="volume=0:enable='gt(t,6)'")
    assert _same(app, path) is False


def test_a_short_difference_in_the_last_second_is_a_tail(app, samples):
    path = samples("last", flac_filter="volume=0:enable='gt(t,11.5)'")
    assert _same(app, path) is True


def test_too_many_joins_are_not_the_same(app, samples, monkeypatch):
    from app.media.tracks import audio_compare

    path = samples("join700", flac_filter=_join(700))
    monkeypatch.setattr(audio_compare, "MAX_SPLICES", 0)
    assert _same(app, path) is False


def test_two_silent_tracks_are_the_same(app, samples):
    path = samples("silent", source=f"anullsrc=r=48000,atrim=duration={LENGTH}")
    assert _same(app, path) is True


def test_a_decode_that_fails_raises(app, tmp_path):
    """A failure is no proof. False would also keep the track with no report."""

    path = tmp_path / "broken.mkv"
    path.write_bytes(b"no matroska")
    with pytest.raises((RuntimeError, subprocess.CalledProcessError)):
        _same(app, str(path))


# The position


def _track(format, language="eng", mode="Lossless", default=False, streamorder=0):
    return {
        "format": format,
        "language": language,
        "compression_mode": mode,
        "default": default,
        "streamorder": streamorder,
    }


@pytest.mark.parametrize(
    "tracks, expected",
    [
        ([_track("FLAC"), _track("DTS")], [0]),
        ([_track("DTS"), _track("FLAC")], []),
        ([_track("FLAC", "jpn"), _track("DTS")], []),
        ([_track("FLAC"), _track("DTS", mode="Lossy")], []),
        ([_track("FLAC"), _track("FLAC")], []),
        ([_track("FLAC"), _track("PCM")], []),
        ([_track("FLAC"), _track("FLAC"), _track("DTS")], [1]),
        (
            [_track("E-AC-3", mode="Lossy"), _track("FLAC"), _track("MLP FBA")],
            [1],
        ),
        ([], []),
    ],
)
def test_twin_candidates(app, tracks, expected):
    from app.media.tracks.flac_twins import twin_candidates

    assert twin_candidates(tracks) == expected


def test_the_original_gets_the_default_flag_of_its_twin(app):
    from app.media.tracks.flac_twins import audio_args_without

    tracks = [
        _track("FLAC", default=True, streamorder=1),
        _track("DTS", streamorder=2),
        _track("FLAC", streamorder=3),
        _track("DTS", streamorder=4),
        _track("AC-3", "fre", "Lossy", streamorder=5),
    ]
    assert audio_args_without(tracks, [0, 1, 2, 3], [0, 2]) == [
        *["-a", "2,4", "--default-track-flag", "2:1"]
    ]


# The import


def _import(app, incoming_dir, sample, title):
    """Run the localization of a copy of sample. Return the path of its output."""

    from app.media.importing.localization import localization_task

    source = os.path.join(incoming_dir, f"{title} (2021) - [DVD].mkv")
    shutil.copy(sample, source)
    try:
        with app.app_context():
            assert localization_task(source) is True
            (move,) = [
                job
                for job in app.handoff_queue.jobs
                if job.func_name
                == "app.media.importing.library_move.move_localized_file"
            ]
        return move.args[3]
    finally:
        if os.path.exists(source):
            os.remove(source)


def test_the_import_leaves_out_the_twin_of_a_rip(app, incoming_dir, twins_off, twin):
    output = _import(app, incoming_dir, twin, "Twin Out")
    assert _formats(app, output) == WITHOUT_TWIN
    os.remove(output)


def test_the_import_keeps_the_twin_with_the_setting_on(
    app, incoming_dir, monkeypatch, twin
):
    monkeypatch.setitem(app.config, "CREATE_FLAC_TWINS", True)
    output = _import(app, incoming_dir, twin, "Twin Stays")
    assert _formats(app, output) == WITH_TWIN
    os.remove(output)


def test_the_import_keeps_an_original_mono_mix(app, incoming_dir, twins_off, mono_mix):
    output = _import(app, incoming_dir, mono_mix, "Mono Stays")
    assert _formats(app, output) == WITH_TWIN
    os.remove(output)


def test_a_failed_comparison_does_not_reject_the_import(
    app, incoming_dir, twins_off, monkeypatch, twin
):
    from app.media.tracks import audio_compare

    def broken(*args):
        raise subprocess.CalledProcessError(1, ["ffmpeg"])

    monkeypatch.setattr(audio_compare, "same_audio", broken)
    output = _import(app, incoming_dir, twin, "Compare Fails")
    assert _formats(app, output) == WITH_TWIN
    os.remove(output)


# The removal from a library file


@pytest.fixture
def library_file(app, twins_off, monkeypatch):
    """Return a function that puts a sample into the library with its record."""

    from app import db
    from app.archive import uploads
    from app.media.tracks import flac_twins, scan
    from tests.factories import make_movie, make_movie_file

    def no_upload(*args, **kwargs):
        raise AssertionError("the removal of a twin must not upload")

    monkeypatch.setitem(app.config, "ARCHIVE_ORIGINAL_MEDIA", True)
    monkeypatch.setattr(uploads, "archive_library_file", no_upload)
    monkeypatch.setattr(uploads, "aws_upload", no_upload)
    analyzed = []
    monkeypatch.setattr(flac_twins, "enqueue_plex_analyze", analyzed.append)
    paths = []

    def put(sample, title, **fields):
        with app.app_context():
            file = make_movie_file(make_movie(title, 2021), "DVD", **fields)
            path = os.path.join(app.config["LIBRARY_DIR"], file.file_path)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            shutil.copy(sample, path)
            paths.append(path)
            if "filesize_bytes" not in fields:
                file.filesize_bytes = os.path.getsize(path)
            scan.replace_track_rows(file, scan.get_audio_tracks_from_file(path), [])
            db.session.commit()
            return file.id, path

    put.analyzed = analyzed
    yield put
    for path in paths:
        if os.path.exists(path):
            os.remove(path)


def _record(app, file_id):
    from app import db
    from app.models import File, FileAudioTrack

    with app.app_context():
        file = db.session.get(File, file_id)
        rows = FileAudioTrack.query.filter_by(file_id=file_id)
        formats = [
            (row.format, row.default) for row in rows.order_by(FileAudioTrack.track)
        ]
        return file.filesize_bytes, bool(file.aws_stale), formats


def _drop(app, file_id):
    from app.media.tracks.flac_twins import drop_flac_twins_task

    return drop_flac_twins_task(file_id)


@pytest.mark.parametrize("stale", [False, True])
def test_the_removal_updates_the_record_and_uploads_nothing(
    app, library_file, twin, stale
):
    """The archive does not become stale. A stale one stays stale."""

    file_id, path = library_file(twin, f"Drop Stale {stale}", aws_stale=stale)
    before = os.path.getsize(path)
    assert _drop(app, file_id) is True
    assert _formats(app, path) == WITHOUT_TWIN
    size = os.path.getsize(path)
    assert size < before
    assert _record(app, file_id) == (size, stale, WITHOUT_TWIN)
    assert library_file.analyzed == [path]
    assert _drop(app, file_id) is True
    assert library_file.analyzed == [path]


def test_the_removal_keeps_an_original_mono_mix(app, library_file, mono_mix):
    file_id, path = library_file(mono_mix, "Drop Mono")
    before = os.stat(path)
    assert _drop(app, file_id) is True
    assert os.stat(path).st_ino == before.st_ino
    assert _record(app, file_id) == (before.st_size, False, WITH_TWIN)
    assert library_file.analyzed == []


def test_an_other_layout_stops_the_removal_before_the_copy(
    app, library_file, monkeypatch, mono_mix
):
    from app.media.tracks import remux

    def no_remux(*args, **kwargs):
        raise AssertionError("The file must not go to staging")

    monkeypatch.setattr(remux, "remux_file", no_remux)
    file_id, path = library_file(mono_mix, "Drop Layout")
    assert _drop(app, file_id) is True
    assert _formats(app, path) == WITH_TWIN


def test_a_layout_check_that_fails_leaves_the_decision_to_the_comparison(
    app, library_file, monkeypatch, twin
):
    from app.media.tracks import audio_compare

    def broken(*args):
        raise RuntimeError("no header")

    monkeypatch.setattr(audio_compare, "same_layout", broken)
    file_id, path = library_file(twin, "Drop Broken Layout")
    assert _drop(app, file_id) is True
    assert _formats(app, path) == WITHOUT_TWIN


def test_the_removal_does_nothing_with_the_setting_on(
    app, library_file, monkeypatch, twin
):
    file_id, path = library_file(twin, "Drop On")
    monkeypatch.setitem(app.config, "CREATE_FLAC_TWINS", True)
    assert _drop(app, file_id) is False
    assert _formats(app, path) == WITH_TWIN


def test_a_file_from_outside_goes_to_its_import(app, library_file, monkeypatch, twin):
    from app.media.importing import chain

    queued = []
    monkeypatch.setattr(chain, "enqueue_localization", queued.append)
    file_id, path = library_file(twin, "Drop Outside", filesize_bytes=1)
    assert _drop(app, file_id) is False
    assert queued == [path]
    assert _formats(app, path) == WITH_TWIN


def test_a_new_file_that_lost_an_other_track_does_not_replace_the_old_one(
    app, library_file, monkeypatch, twin
):
    from app.media.tracks import flac_twins

    file_id, path = library_file(twin, "Drop Too Much")
    monkeypatch.setattr(
        flac_twins, "audio_args_without", lambda tracks, kept, twins: ["-a", "2"]
    )
    with pytest.raises(RuntimeError, match="has the tracks"):
        _drop(app, file_id)
    assert _formats(app, path) == WITH_TWIN
    assert _record(app, file_id)[1] is False


def test_a_failed_rename_leaves_no_stale_flag(app, library_file, monkeypatch, twin):
    """The old file is still there. A stale flag would upload it with its twin."""

    from app.media.tracks import remux

    file_id, path = library_file(twin, "Drop Rename Fails")
    replace = os.replace

    def lost(source, target):
        if target == path:
            raise OSError(5, "Input/output error")
        return replace(source, target)

    monkeypatch.setattr(remux.os, "replace", lost)
    with pytest.raises(OSError):
        _drop(app, file_id)
    monkeypatch.undo()
    assert _formats(app, path) == WITH_TWIN
    assert _record(app, file_id)[1] is False


def test_an_upgrade_during_the_check_is_not_replaced(
    app, library_file, monkeypatch, twin, mono_mix
):
    """Radarr puts a new file at the path while the new copy is checked."""

    from app.media.tracks import flac_twins
    from app.media.tracks.remux import LibraryFileChanged

    file_id, path = library_file(twin, "Drop Upgrade")
    check = flac_twins._check_new_file

    def upgrade(*args):
        check(*args)
        shutil.copy(mono_mix, path)

    monkeypatch.setattr(flac_twins, "_check_new_file", upgrade)
    with pytest.raises(LibraryFileChanged):
        _drop(app, file_id)
    assert os.path.getsize(path) == os.path.getsize(mono_mix)
    assert _record(app, file_id)[1] is False


def test_a_failed_commit_after_the_rename_leaves_the_stale_flag(
    app, library_file, monkeypatch, twin
):
    """The new file has an other size than its record. Without the flag, it
    reads as a file from outside."""

    from app.media.tracks import scan

    file_id, path = library_file(twin, "Drop Commit Fails")

    def lost(*args):
        raise RuntimeError("Lost connection")

    monkeypatch.setattr(scan, "replace_track_rows", lost)
    with pytest.raises(RuntimeError, match="Lost connection"):
        _drop(app, file_id)
    assert _formats(app, path) == WITHOUT_TWIN
    assert _record(app, file_id)[1] is True


# The restore straight into the library


def _restore(app, monkeypatch, title, size):
    """Restore a modified/ object of 3 bytes over a record of size bytes.

    Return (file id, queued jobs, stored size, pending time at the queue)."""

    import app.media.videos as videos
    from app import db
    from app.archive import aws_clients, downloads
    from app.models import File
    from tests.factories import make_movie, make_movie_file

    with app.app_context():
        file = make_movie_file(make_movie(title, 1952), "DVD", filesize_bytes=size)
        file.aws_key = key = f"modified/{file.basename}"
        file.restore_requested_at = datetime.now(timezone.utc)
        db.session.commit()
        file_id = file.id
        path = os.path.join(app.config["LIBRARY_DIR"], file.file_path)
    queued, pending = [], []

    def enqueue(name, *args, **kwargs):
        queued.append((name.rsplit(".", 1)[-1], args))
        db.session.rollback()
        pending.append(db.session.get(File, file_id).restore_requested_at)

    monkeypatch.setattr(downloads, "enqueue_task", enqueue)
    monkeypatch.setattr(aws_clients, "aws_s3_client", lambda **kwargs: S3())
    monkeypatch.setattr(aws_clients, "aws_sqs_client", lambda: None)
    monkeypatch.setattr(videos, "_dead_volumes", lambda paths: [])
    try:
        with app.app_context():
            assert downloads.download_task(key, os.path.basename(key)) is True
            db.session.rollback()
            stored = db.session.get(File, file_id).filesize_bytes
    finally:
        if os.path.exists(path):
            os.remove(path)
    return file_id, queued, stored, pending


@pytest.mark.parametrize(
    "create, size, names",
    [
        (False, 3, ["drop_flac_twins_task"]),
        (False, 2, ["track_metadata_scan_task", "drop_flac_twins_task"]),
        (True, 2, ["track_metadata_scan_task"]),
        (True, 3, []),
    ],
)
def test_a_direct_restore_queues_the_removal_and_stores_the_size(
    app, monkeypatch, create, size, names
):
    """The jobs come after the end of the pending restore, or they refuse."""

    monkeypatch.setitem(app.config, "CREATE_FLAC_TWINS", create)
    title = f"Direct Restore {create} {size}"
    file_id, queued, stored, pending = _restore(app, monkeypatch, title, size)
    assert queued == [(name, (file_id,)) for name in names]
    assert stored == 3
    assert pending == [None] * len(names)


def test_a_restore_that_places_nothing_queues_nothing(app, monkeypatch):
    from app.archive import downloads

    monkeypatch.setitem(app.config, "CREATE_FLAC_TWINS", False)
    queued = []
    monkeypatch.setattr(downloads, "enqueue_task", lambda *a, **k: queued.append(a))
    monkeypatch.setattr(
        downloads, "aws_download", lambda *a, **k: downloads.DOWNLOAD_OBJECT_MISSING
    )
    with app.app_context():
        downloads.download_task("modified/nothing.mkv", "nothing.mkv")
    assert queued == []
