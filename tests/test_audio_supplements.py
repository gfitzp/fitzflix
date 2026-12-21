"""Test the audio supplement passes.

The tests cover the FLAC planner and builder of #55a. They also cover
the E-AC-3 Atmos candidate detection and the remux command construction
of #55b. All of them are pure functions. The presence rules keep both
passes idempotent across S3 re-downloads. A file that already has its
supplements plans nothing.

Each test takes the `app` fixture and imports inside the function, like
the rest of the suite. An app that exists before conftest builds the
test app would silently point each task function at production.
conftest asserts against it."""


def track(fmt, compression=None, language="en", channels="5.1"):
    """Return a minimal audio-track dict shaped like get_audio_tracks_from_file."""

    return {
        "format": fmt,
        "compression_mode": compression,
        "language": language,
        "channels": channels,
    }


def atmos_track(codec, language="eng", fmt=None):
    """Return a minimal track dict for the Atmos candidate detector."""

    return {"codec": codec, "language": language, "format": fmt}


def test_lossless_track_gains_a_leading_flac_twin(app):
    """Plan a bare lossless track as [FLAC twin, original].

    A lossy track keeps its position after the pair."""

    from app.media.tracks.audio_supplements import plan_audio_supplements

    tracks = [
        track("MLP FBA", "Lossless"),
        track("AC-3", "Lossy"),
    ]
    assert plan_audio_supplements(tracks) == [
        ("flac", 0),
        ("copy", 0),
        ("copy", 1),
    ]


def test_flac_and_pcm_originals_need_no_twin(app):
    """Plan no twin for FLAC and PCM. They already play natively."""

    from app.media.tracks.audio_supplements import plan_audio_supplements

    tracks = [
        track("FLAC", "Lossless"),
        track("PCM", "Lossless"),
        track("AC-3", "Lossy"),
    ]
    assert plan_audio_supplements(tracks) == [
        ("copy", 0),
        ("copy", 1),
        ("copy", 2),
    ]


def test_existing_twin_makes_the_pass_a_no_op(app):
    """Plan pure copies for a MakeMKV-profile rip.

    That rip already has a FLAC twin before the lossless original. Thus,
    a re-import never stacks twins."""

    from app.media.tracks.audio_supplements import plan_audio_supplements

    tracks = [
        track("FLAC", "Lossless"),
        track("MLP FBA", "Lossless"),
        track("AC-3", "Lossy"),
    ]
    assert plan_audio_supplements(tracks) == [
        ("copy", 0),
        ("copy", 1),
        ("copy", 2),
    ]


def test_twins_match_count_wise_within_a_group(app):
    """Match a twin only to its adjacent neighbor.

    The second lossless track has no FLAC before it. Thus, it still gets
    its twin, in place."""

    from app.media.tracks.audio_supplements import plan_audio_supplements

    tracks = [
        track("FLAC", "Lossless"),
        track("MLP FBA", "Lossless"),
        track("DTS", "Lossless"),
    ]
    assert plan_audio_supplements(tracks) == [
        ("copy", 0),
        ("copy", 1),
        ("flac", 2),
        ("copy", 2),
    ]


def test_twins_match_by_language_not_channels(app):
    """Match twins by language, not by channel count.

    A French FLAC does not cover an English lossless track. But a
    same-language FLAC with a DIFFERENT channel count does cover it.
    MediaInfo labels a DTS-ES Matrix source as 6.0. Its discrete content
    (and each FLAC decode of it) is 5.1. Thus, a channel-strict match
    would stack redundant twins on correct rips (the LOTR discs)."""

    from app.media.tracks.audio_supplements import plan_audio_supplements

    tracks = [
        track("FLAC", "Lossless", language="fr"),
        track("MLP FBA", "Lossless"),
    ]
    assert plan_audio_supplements(tracks) == [
        ("copy", 0),
        ("flac", 1),
        ("copy", 1),
    ]

    es_shaped = [
        track("FLAC", "Lossless", channels="5.1"),
        track("DTS-HD Master Audio", "Lossless", channels="6.0"),
        track("DTS", "Lossy", channels="6.0"),
    ]
    assert plan_audio_supplements(es_shaped) == [
        ("copy", 0),
        ("copy", 1),
        ("copy", 2),
    ]


def test_builder_numbers_by_output_position(app):
    """Number the codec options by the OUTPUT index.

    A twin shifts each later track. The -map option keeps the source
    index. The first output is the default. The builder clears each
    different disposition."""

    from app.media.tracks.audio_supplements import build_supplement_args

    plan = [("flac", 0), ("copy", 0), ("copy", 1)]
    assert build_supplement_args(plan) == [
        "-map",
        "0:a:0",
        "-c:a:0",
        "flac",
        "-map",
        "0:a:0",
        "-c:a:1",
        "copy",
        "-map",
        "0:a:1",
        "-c:a:2",
        "copy",
        "-disposition:a:0",
        "default",
        "-disposition:a:1",
        "none",
        "-disposition:a:2",
        "none",
    ]


def test_truehd_atmos_without_twin_is_a_candidate(app):
    """Report a lone TrueHD Atmos track as a candidate for an E-AC-3 Atmos twin.

    Plain TrueHD and lossy tracks are never candidates."""

    from app.media.atmos import TRUEHD_ATMOS_CODEC, atmos_supplement_candidates

    tracks = [
        atmos_track(TRUEHD_ATMOS_CODEC),
        atmos_track("Dolby TrueHD"),
        atmos_track("Dolby Digital"),
    ]
    assert atmos_supplement_candidates(tracks) == [0]


def test_existing_eac3_atmos_twin_satisfies_the_source(app):
    """Plan nothing for a file that already has its DD+ Atmos twin.

    The pass is idempotent across S3 re-downloads."""

    from app.media.atmos import (
        EAC3_ATMOS_CODEC,
        TRUEHD_ATMOS_CODEC,
        atmos_supplement_candidates,
    )

    tracks = [
        atmos_track(EAC3_ATMOS_CODEC),
        atmos_track(TRUEHD_ATMOS_CODEC),
    ]
    assert atmos_supplement_candidates(tracks) == []


def test_atmos_twins_match_per_language_and_count(app):
    """Match Atmos twins per language and per count.

    A Japanese twin does not cover an English source. One twin cannot
    cover 2 same-language sources."""

    from app.media.atmos import (
        EAC3_ATMOS_CODEC,
        TRUEHD_ATMOS_CODEC,
        atmos_supplement_candidates,
    )

    tracks = [
        atmos_track(EAC3_ATMOS_CODEC, language="jpn"),
        atmos_track(TRUEHD_ATMOS_CODEC, language="eng"),
        atmos_track(TRUEHD_ATMOS_CODEC, language="jpn"),
        atmos_track(TRUEHD_ATMOS_CODEC, language="jpn"),
    ]
    assert atmos_supplement_candidates(tracks) == [1, 3]


def test_insertion_lands_ahead_of_the_flac_twin(app):
    """Put the E-AC-3 twin at the front of its trio.

    The twin goes before the FLAC twin that directly precedes the
    source. If there is no FLAC twin, it goes directly before the
    source."""

    from app.media.atmos import insertion_point

    paired = [
        {"format": "FLAC", "language": "eng"},
        {"format": "MLP FBA", "language": "eng"},
    ]
    assert insertion_point(paired, 1) == 0

    bare = [
        {"format": "AC-3", "language": "eng"},
        {"format": "MLP FBA", "language": "eng"},
    ]
    assert insertion_point(bare, 1) == 1
    assert insertion_point(bare[1:], 0) == 0


def test_remux_command_orders_the_trio(app):
    """Order the trio in the mkvmerge command.

    mkvmerge gets the ec3 inputs first and the source last. It gets an
    explicit --track-order. That order puts each twin at its insertion
    position, with the video first and the subtitles last."""

    from app.media.atmos import build_remux_command

    command = build_remux_command(
        "mkvmerge",
        "out.mkv",
        "source.mkv",
        video_orders=[0],
        audio_orders=[1, 2, 3],
        text_orders=[4],
        inserts=[(0, "twin.ec3", "eng")],
    )
    assert command[:3] == ["mkvmerge", "-o", "out.mkv"]
    assert "twin.ec3" in command and "source.mkv" in command
    assert command.index("twin.ec3") < command.index("source.mkv")
    order = command[command.index("--track-order") + 1]
    # Order: video, then [ec3 twin, FLAC, TrueHD, other audio], then subtitles
    assert order == "1:0,0:0,1:1,1:2,1:3,1:4"
    language = command[command.index("--language") + 1]
    assert language == "0:eng"


def test_mediaconvert_settings_match_the_validated_job(app):
    """Keep the validated shape of the job settings.

    The shape is a RAW container, EAC3_ATMOS at 9.1.6, and the bitrate
    passed through."""

    from app.media.atmos import mediaconvert_job_settings

    settings = mediaconvert_job_settings("s3://b/in.atmos", "s3://b/out/x", 1024000)
    assert settings["Inputs"][0]["FileInput"] == "s3://b/in.atmos"
    output = settings["OutputGroups"][0]["Outputs"][0]
    assert output["ContainerSettings"]["Container"] == "RAW"
    codec = output["AudioDescriptions"][0]["CodecSettings"]
    assert codec["Codec"] == "EAC3_ATMOS"
    assert codec["Eac3AtmosSettings"] == {
        "Bitrate": 1024000,
        "CodingMode": "CODING_MODE_9_1_6",
        "SampleRate": 48000,
    }


def test_trailing_flac_is_never_counted_as_a_twin(app):
    """Never count a FLAC AFTER a lossless track as a twin.

    That FLAC could be anything, for example a commentary. Thus, it
    never satisfies the twin rule (the Father Goose case). The lossless
    track gets a new twin before it. The unknown FLAC keeps its place.
    The planner does not judge its identity."""

    from app.media.tracks.audio_supplements import plan_audio_supplements

    tracks = [
        track("DTS-HD Master Audio", "Lossless"),
        track("FLAC", "Lossless"),
    ]
    assert plan_audio_supplements(tracks) == [
        ("flac", 0),
        ("copy", 0),
        ("copy", 1),
    ]

    # After the supplement, the file is in the twinned shape. The second
    # run plans pure copies

    supplemented = [
        track("FLAC", "Lossless"),
        track("DTS-HD Master Audio", "Lossless"),
        track("FLAC", "Lossless"),
    ]
    assert plan_audio_supplements(supplemented) == [
        ("copy", 0),
        ("copy", 1),
        ("copy", 2),
    ]


def test_non_adjacent_flac_is_not_a_twin(app):
    """Count only an adjacent FLAC as a twin.

    A FLAC that a different track separates from the lossless track does
    not count. This is true even when the language and the channels
    match."""

    from app.media.tracks.audio_supplements import plan_audio_supplements

    tracks = [
        track("FLAC", "Lossless"),
        track("AC-3", "Lossy"),
        track("MLP FBA", "Lossless"),
    ]
    assert plan_audio_supplements(tracks) == [
        ("copy", 0),
        ("copy", 1),
        ("flac", 2),
        ("copy", 2),
    ]


def test_a_failed_flac_pass_removes_its_partial_output(app, monkeypatch, tmp_path):
    """The import cleanup does not know the name of the partial FLAC output."""

    import subprocess

    from app.media.tracks import audio_supplements
    from app.media.tracks import remux
    from app.media.tracks import scan
    import app.media.videos as videos

    source = tmp_path / "film.mkv"
    source.write_bytes(b"source")
    partial = tmp_path / ".film.mkv"

    class General:
        track_type = "General"
        format = "Matroska"
        duration = 1000

    class Info:
        tracks = [General()]

        def to_json(self):
            return "{}"

    class FakeProcess:
        stdout = []
        returncode = 1

        def __init__(self, command, **kwargs):
            partial.write_bytes(b"half a film")

        def poll(self):
            return 1

        def kill(self):
            pass

    def failing_wait(process, *args, **kwargs):
        raise subprocess.CalledProcessError(1, "ffmpeg")

    monkeypatch.setattr(
        scan,
        "get_audio_tracks_from_file",
        lambda path: [
            {"streamorder": 1, "format": "MLP FBA", "compression_mode": "Lossless"}
        ],
    )
    monkeypatch.setattr(
        audio_supplements, "plan_audio_supplements", lambda audio: [("flac", 1)]
    )
    monkeypatch.setattr(audio_supplements, "build_supplement_args", lambda plan: [])
    monkeypatch.setattr(scan.MediaInfo, "parse", lambda path: Info())
    monkeypatch.setattr(remux.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(videos, "wait_for_subprocess", failing_wait)

    with app.app_context():
        try:
            audio_supplements.supplement_lossless_tracks(str(source))
        except subprocess.CalledProcessError:
            pass

    assert not partial.exists()
    assert source.exists()


def test_the_flac_pass_keeps_the_attachments(app, monkeypatch, tmp_path):
    """The fonts of styled ASS subtitles are attachments. ffmpeg needs a map for them."""

    import subprocess

    from app.media.tracks import audio_supplements
    from app.media.tracks import remux
    from app.media.tracks import scan
    import app.media.videos as videos

    source = tmp_path / "anime.mkv"
    source.write_bytes(b"source")
    commands = []

    class General:
        track_type = "General"
        format = "Matroska"
        duration = 1000

    class Info:
        tracks = [General()]

        def to_json(self):
            return "{}"

    class FakeProcess:
        stdout = []

        def __init__(self, command, **kwargs):
            commands.append(command)

        def poll(self):
            return 1

        def kill(self):
            pass

    def failing_wait(process, *args, **kwargs):
        raise subprocess.CalledProcessError(1, "ffmpeg")

    monkeypatch.setattr(
        scan,
        "get_audio_tracks_from_file",
        lambda path: [
            {"streamorder": 1, "format": "MLP FBA", "compression_mode": "Lossless"}
        ],
    )
    monkeypatch.setattr(
        audio_supplements, "plan_audio_supplements", lambda audio: [("flac", 1)]
    )
    monkeypatch.setattr(audio_supplements, "build_supplement_args", lambda plan: [])
    monkeypatch.setattr(scan.MediaInfo, "parse", lambda path: Info())
    monkeypatch.setattr(remux.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(videos, "wait_for_subprocess", failing_wait)

    with app.app_context():
        try:
            audio_supplements.supplement_lossless_tracks(str(source))
        except subprocess.CalledProcessError:
            pass

    (command,) = commands
    pairs = list(zip(command, command[1:]))
    assert ("-map", "0:t?") in pairs
    assert ("-map", "0:V") in pairs


def test_a_truncated_matroska_without_a_duration_still_gets_its_twins(
    app, monkeypatch, tmp_path
):
    """A truncated Matroska has no General duration (#417).

    The FLAC pass must run without a progress percentage. It must not
    raise TypeError and send an imported file to rejects."""

    from app.media.tracks import audio_supplements
    from app.media.tracks import remux
    from app.media.tracks import scan
    import app.media.videos as videos

    source = tmp_path / "truncated.mkv"
    source.write_bytes(b"source")
    commands = []

    class General:
        track_type = "General"
        format = "Matroska"
        duration = None

    class Info:
        tracks = [General()]

        def to_json(self):
            return "{}"

    class FakeProcess:
        stdout = ["size=1kB time=00:00:05.00 bitrate=1kbits/s\n"]

        def __init__(self, command, **kwargs):
            commands.append(command)
            (tmp_path / ".truncated.mkv").write_bytes(b"twin")

        def poll(self):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(
        scan,
        "get_audio_tracks_from_file",
        lambda path: [
            {"streamorder": 1, "format": "MLP FBA", "compression_mode": "Lossless"}
        ],
    )
    monkeypatch.setattr(
        audio_supplements, "plan_audio_supplements", lambda audio: [("flac", 1)]
    )
    monkeypatch.setattr(audio_supplements, "build_supplement_args", lambda plan: [])
    monkeypatch.setattr(scan.MediaInfo, "parse", lambda path: Info())
    monkeypatch.setattr(remux.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(videos, "wait_for_subprocess", lambda process, *a, **k: None)
    monkeypatch.setattr(audio_supplements, "copy_image_attachments", lambda *args: None)
    monkeypatch.setattr(
        audio_supplements, "add_track_statistics_tags", lambda path: None
    )

    with app.app_context():
        audio_supplements.supplement_lossless_tracks(str(source))

    assert len(commands) == 1
    assert source.read_bytes() == b"twin"


def test_the_cover_art_survives_the_ffmpeg_remux(app, tmp_path):
    """The "0:V" map drops an image attachment. The cover must come back."""

    import json
    import os
    import subprocess

    from app.media.tracks.audio_supplements import copy_image_attachments

    from tests.media import make_sample_mkv

    ffmpeg = app.config["FFMPEG_BIN"]
    mkvmerge = app.config["MKVMERGE_BIN"]
    cover = tmp_path / "cover.jpg"
    output = tmp_path / "output.mkv"
    subprocess.run(
        [ffmpeg, "-y", "-f", "lavfi", "-i", "color=red:size=64x64"]
        + ["-frames:v", "1", str(cover)],
        check=True,
        capture_output=True,
    )
    source = make_sample_mkv(
        str(tmp_path / "source.mkv"),
        audio=(("und", True),),
        audio_codec="flac",
        size="160x120",
        attachments=((cover, "image/jpeg"),),
    )

    # The same maps as the remuxes.

    subprocess.run(
        [ffmpeg, "-y", "-i", str(source), "-map", "0:V", "-map", "0:a"]
        + ["-map", "0:s:?", "-map", "0:t?", "-c", "copy", str(output)],
        check=True,
        capture_output=True,
    )
    with app.app_context():
        assert copy_image_attachments(str(source), str(output)) == 1

    identity = json.loads(
        subprocess.run(
            [mkvmerge, "-J", str(output)], check=True, capture_output=True
        ).stdout
    )
    assert [track["codec"] for track in identity["tracks"]] == [
        "AVC/H.264/MPEG-4p10",
        "FLAC",
    ]
    assert [
        (attachment["file_name"], attachment["content_type"])
        for attachment in identity["attachments"]
    ] == [("cover.jpg", "image/jpeg")]
    assert not [p for p in os.listdir(tmp_path) if p.startswith(".attachments-")]


def test_a_failed_ffmpeg_exit_never_replaces_the_source(app, monkeypatch, tmp_path):
    """ffmpeg exits with 1 on a truncated file. The source stays, and the twin goes (#446).

    The fake keeps the real wait_for_subprocess. Thus, the exit code is
    checked as in production. The kill of a finished child is a no-op,
    as in Popen."""

    import subprocess

    import pytest

    from app.media.tracks import audio_supplements
    from app.media.tracks import remux
    from app.media.tracks import scan

    source = tmp_path / "broken.mkv"
    source.write_bytes(b"source")
    twin = tmp_path / ".broken.mkv"

    class General:
        track_type = "General"
        format = "Matroska"
        duration = None

    class Info:
        tracks = [General()]

        def to_json(self):
            return "{}"

    class FailingProcess:
        stdout = ["[matroska] Read error at pos. 1234\n"]
        args = ["ffmpeg"]

        def __init__(self, command, **kwargs):
            twin.write_bytes(b"half a twin")
            self.returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.returncode = 1
            return 1

        def kill(self):
            pass

    monkeypatch.setattr(
        scan,
        "get_audio_tracks_from_file",
        lambda path: [
            {"streamorder": 1, "format": "MLP FBA", "compression_mode": "Lossless"}
        ],
    )
    monkeypatch.setattr(
        audio_supplements, "plan_audio_supplements", lambda audio: [("flac", 1)]
    )
    monkeypatch.setattr(audio_supplements, "build_supplement_args", lambda plan: [])
    monkeypatch.setattr(scan.MediaInfo, "parse", lambda path: Info())
    monkeypatch.setattr(remux.subprocess, "Popen", FailingProcess)
    monkeypatch.setattr(audio_supplements, "copy_image_attachments", lambda *args: None)

    with app.app_context(), pytest.raises(subprocess.CalledProcessError):
        audio_supplements.supplement_lossless_tracks(str(source))

    assert source.read_bytes() == b"source"
    assert not twin.exists()


def test_a_real_truncated_sample_gets_its_twin_with_real_mediainfo(
    app, monkeypatch, tmp_path
):
    """A truncated sample has no General duration in the real MediaInfo (#417, #446).

    The FLAC pass reads it with the real MediaInfo and runs the real
    ffmpeg. It must add the twin and not fail on the missing duration."""

    from pymediainfo import MediaInfo

    from app.media.tracks import audio_supplements
    from tests.media import make_sample_mkv

    path = make_sample_mkv(str(tmp_path / "cut.mkv"), duration=3, truncate=True)
    general = [t for t in MediaInfo.parse(path).tracks if t.track_type == "General"]
    assert general and general[0].duration is None

    # The sample has 1 AAC track. The plan treats it as lossless: a FLAC
    # twin first, then the original.
    monkeypatch.setattr(
        audio_supplements,
        "plan_audio_supplements",
        lambda audio: [("flac", 0), ("copy", 0)],
    )
    monkeypatch.setattr(audio_supplements, "copy_image_attachments", lambda *args: None)
    with app.app_context():
        assert audio_supplements.supplement_lossless_tracks(path) is True

    formats = [
        t.format for t in MediaInfo.parse(path).tracks if t.track_type == "Audio"
    ]
    assert "FLAC" in formats


def test_remux_command_leaves_out_the_empty_subtitles(app):
    """The mux selects the kept subtitles. No second remux runs (#518)."""

    from app.media.atmos import build_remux_command

    def command(text_orders, dropped):
        return build_remux_command(
            "mkvmerge",
            "out.mkv",
            "source.mkv",
            video_orders=[0],
            audio_orders=[1],
            text_orders=text_orders,
            inserts=[(0, "twin.ec3", "eng")],
            dropped_text_orders=dropped,
        )

    kept = command([3], [2])
    assert kept[kept.index("-s") + 1] == "3"
    assert kept.index("-s") < kept.index("source.mkv")
    assert "--no-subtitles" in command([], [2])
    unchanged = command([2, 3], [])
    assert "-s" not in unchanged and "--no-subtitles" not in unchanged


def test_two_same_named_audio_plans_stage_under_different_names(app, monkeypatch):
    """2 extras named Trailer.mkv do not share staging files (#519).

    ffmpeg -y overwrote the output of the other run, and the first
    cleanup deleted the files of the second."""

    import os
    import shutil
    from types import SimpleNamespace

    import pytest

    import app.media.videos as videos
    from app import db
    from app.media.tracks.audio_supplements import _remux_audio_plan_unlocked
    from tests.factories import make_movie, make_movie_file

    staged = []

    def stop_after_naming(src, dst, *args, **kwargs):
        staged.append(os.path.basename(dst))
        raise RuntimeError("stop")

    monkeypatch.setattr(videos, "copy_with_progress", stop_after_naming)
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: SimpleNamespace(total=2**60, free=2**60)
    )
    ids = []
    with app.app_context():
        for title in ("Jaws", "Alien"):
            file = make_movie_file(make_movie(title, 1979), "DVD", "Trailers")
            file.basename = "Trailer.mkv"
            file.file_path = f"{file.dirname}/Trailer.mkv"
            library = os.path.join(app.config["LIBRARY_DIR"], file.file_path)
            os.makedirs(os.path.dirname(library), exist_ok=True)
            open(library, "wb").close()
            ids.append(file.id)
        db.session.commit()

    for file_id in ids:
        with pytest.raises(RuntimeError):
            _remux_audio_plan_unlocked(file_id, [("copy", 0)])
    assert len(staged) == 2 and staged[0] != staged[1]
    assert all(name.startswith(".src-") for name in staged)
    assert all(name.endswith("-Trailer.mkv") for name in staged)


def _size_tags(app, path):
    """Return the NUMBER_OF_BYTES tag of each audio track of a file, in order."""

    import json
    import subprocess

    identity = json.loads(
        subprocess.run(
            [app.config["MKVMERGE_BIN"], "-J", str(path)],
            check=True,
            capture_output=True,
        ).stdout
    )
    return [
        (track["codec"], track["properties"].get("tag_number_of_bytes"))
        for track in identity["tracks"]
        if track["type"] == "audio"
    ]


def test_the_audio_pass_counts_the_size_tags_of_its_output(app, tmp_path):
    """A new FLAC twin has its own size tag, not the tag of its source track.

    ffmpeg copies the tags of the track that it decoded to the twin, or
    writes none. The pass must count them from the output."""

    from app.media.tracks.audio_supplements import run_audio_pass

    from tests.media import make_sample_mkv

    source = make_sample_mkv(
        str(tmp_path / "source.mkv"),
        audio=(("eng", True),),
        audio_codec="pcm_s16le",
        size="160x120",
    )
    ((_, source_bytes),) = _size_tags(app, source)
    assert source_bytes

    output = tmp_path / "output.mkv"
    lines = []
    with app.app_context():
        run_audio_pass(source, str(output), [("flac", 0), ("copy", 0)], lines.append)

    (flac, flac_bytes), (original, original_bytes) = _size_tags(app, output)
    assert flac == "FLAC" and original != "FLAC"
    assert original_bytes == source_bytes
    assert flac_bytes and flac_bytes != source_bytes
    assert 0 < int(flac_bytes) < int(source_bytes)
    assert lines


def test_a_failed_audio_pass_raises_and_names_the_failure(app, tmp_path, caplog):
    """ffmpeg cannot read the source. The pass raises, and the log has the cause."""

    import logging
    import subprocess

    import pytest

    from app.media.tracks.audio_supplements import run_audio_pass

    source = tmp_path / "broken.mkv"
    source.write_bytes(b"this is not a Matroska file")
    with app.app_context(), caplog.at_level(logging.WARNING):
        with pytest.raises(subprocess.CalledProcessError):
            run_audio_pass(str(source), str(tmp_path / "out.mkv"), [("copy", 0)])
    assert "'broken.mkv' ffmpeg failed" in caplog.text
