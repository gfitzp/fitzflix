"""The FLAC twins of the lossless tracks: how to find them, and their removal.

A twin is a FLAC copy of the lossless track directly after it. It is for
a player that cannot decode the original. With CREATE_FLAC_TWINS off, no
library file needs a twin.

Invariant: a FLAC track leaves a file only after its decoded audio was
equal to the audio of the track after it. The position alone is no
proof. Some films have an original mono mix as a FLAC directly before a
surround mix.
"""

import os
import subprocess
from datetime import datetime, timezone
from pymediainfo import MediaInfo
from rq import get_current_job
from flask import current_app
from werkzeug.local import LocalProxy
from app.tasks import report_progress
from app import db, get_app
from app.models import File
from app.settings import get_setting
from app.plex.plex_library import enqueue_plex_analyze
from app.media.importing import chain
from app.media.tracks import audio_compare, edits, remux, rewrite_guard, scan

app = LocalProxy(get_app)

TASK = "app.media.tracks.flac_twins.drop_flac_twins_task"

# The duration of the new file can differ from the old one by this much.

DURATION_DRIFT_MS = 5000


def takes_twin(track):
    """Return True if an audio track is lossless and neither FLAC nor PCM."""

    return track.get("compression_mode") == "Lossless" and track.get("format") not in (
        "FLAC",
        "PCM",
    )


def in_twin_position(flac, original):
    """Return True if a track directly before original has the shape of its twin.

    That is the pair shape of the MakeMKV profile "FLAC Plus Original
    Audio". The channel counts do not have to match. MediaInfo gives a
    DTS-ES Matrix source as "6.0", and its samples are 5.1."""

    return flac.get("format") == "FLAC" and flac.get("language") == original.get(
        "language"
    )


def twin_candidates(audio_tracks):
    """Return the indexes of the FLAC tracks in the position of a twin.

    The original of each one is the next track. Only the audio proves
    that a candidate is a twin (proven_twins)."""

    return [
        index
        for index, original in enumerate(audio_tracks[1:])
        if takes_twin(original) and in_twin_position(audio_tracks[index], original)
    ]


def proven_twins(file_path, candidates, name):
    """Return the candidates whose audio is the audio of the next track."""

    twins = []
    for index in candidates:
        if audio_compare.same_audio(file_path, index, index + 1):
            twins.append(index)
        else:
            current_app.logger.info(
                f"'{name}' Audio track {index + 1} is a FLAC in the position of a "
                f"twin, but its audio is not the audio of track {index + 2}. It stays"
            )
    return twins


def audio_args_without(audio_tracks, kept, twins):
    """Return the mkvmerge arguments that keep the tracks of kept and not the twins.

    kept and twins are indexes of audio_tracks. A twin can have the
    default flag. Then its original gets the flag."""

    stays = [index for index in kept if index not in twins]
    args = ["-a", ",".join(str(audio_tracks[index]["streamorder"]) for index in stays)]
    for index in twins:
        if audio_tracks[index].get("default"):
            args += [
                "--default-track-flag",
                f"{audio_tracks[index + 1]['streamorder']}:1",
            ]
    return args


def drop_flac_twins_task(file_id):
    """Remove the FLAC twins of 1 library file.

    A restore from modified/ or transcoded/ puts a library file back with
    no import. Thus, the import cannot leave out the twins of the archive,
    and the restore queues this task. The task does nothing while
    CREATE_FLAC_TWINS is on."""

    with app.app_context():
        if get_setting("CREATE_FLAC_TWINS"):
            current_app.logger.info(
                f"File {file_id}: Create FLAC twins is on. The FLAC twins stay"
            )
            return False
    return edits._locked_edit(
        TASK,
        file_id,
        (int(file_id),),
        "transcode",
        "TRANSCODE_TASK_TIMEOUT",
        "removal of the FLAC twins",
        lambda: _drop_flac_twins_unlocked(int(file_id)),
    )


class NoTwin(Exception):
    """The comparison found no twin. The file stays as it is."""


def _layout(file_path):
    """Return the tracks of a file as (type, UID, codec), and its duration."""

    tracks = [
        (
            track.get("type"),
            str((track.get("properties") or {}).get("uid")),
            track.get("codec"),
        )
        for track in edits.mkvmerge_identify(file_path)
    ]
    duration = None
    for track in MediaInfo.parse(file_path).tracks:
        if track.track_type == "General" and track.duration:
            duration = float(track.duration)
    return tracks, duration


def _check_new_file(source_layout, dropped_uids, output):
    """Raise if output is not the source without the dropped tracks."""

    tracks, duration = source_layout
    expected = [track for track in tracks if track[1] not in dropped_uids]
    new_tracks, new_duration = _layout(output)
    if sorted(new_tracks) != sorted(expected):
        raise RuntimeError(f"The new file has the tracks {new_tracks}, not {expected}")
    if len(tracks) - len(expected) != len(dropped_uids):
        raise RuntimeError(f"The tracks {sorted(dropped_uids)} are not all in {tracks}")
    if duration is not None and (
        new_duration is None or abs(new_duration - duration) > DURATION_DRIFT_MS
    ):
        raise RuntimeError(f"The duration changed from {duration} to {new_duration} ms")


def _could_have_a_twin(path, candidates, name):
    """Return False if no candidate has the layout of the track after it.

    The check reads only the start of the library file. Thus, a file with
    only an other mix in the position of a twin is not copied to staging.
    A check that fails is no proof. Then the full comparison decides."""

    try:
        return any(
            audio_compare.same_layout(path, index, index + 1) for index in candidates
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        current_app.logger.warning(f"'{name}' Cannot read the audio layouts: {e}")
        return True


def _drop_flac_twins_unlocked(file_id):
    """Remove the FLAC twins of 1 library file. The caller must hold the title lock.

    The file is not uploaded, and its archive does not become stale. An
    archive in untouched/ is the rip, and the import of a restored rip
    leaves the twins out. A restore from modified/ or transcoded/ queues
    this task. Thus, no restore brings a twin back.

    confirm_rewrite still sets the stale flag for the moment of the
    replacement. The commit of the new rows puts the old value back."""

    with app.app_context():
        job = get_current_job()
        file = db.session.get(File, file_id)
        name = file.basename
        path = os.path.join(current_app.config["LIBRARY_DIR"], file.file_path)
        if not os.path.isfile(path):
            current_app.logger.warning(f"'{name}' No library file. No twin to remove")
            return False
        stale_before = bool(file.aws_stale)

        # The stamp comes before each read of the file. Thus, an upgrade
        # from Radarr or Sonarr after this line stops the removal.

        stamp = remux.library_stamp(path)
        old_size = stamp["size"]
        if rewrite_guard.replaced_from_outside(file.filesize_bytes, stale_before, path):
            current_app.logger.warning(
                f"'{name}' The library file has an other size than its record. The "
                f"file goes to the import queue"
            )
            chain.enqueue_localization(path)
            return False

        candidates = twin_candidates(scan.get_audio_tracks_from_file(path))
        if not candidates or not _could_have_a_twin(path, candidates, name):
            current_app.logger.info(f"'{name}' Has no FLAC twin")
            return True

        checked = {}

        def build_command(source, output):
            """Compare the full audio of the copy, and leave out the twins."""

            tracks = scan.get_audio_tracks_from_file(source)
            report_progress(job, name, "Comparing the FLAC twins")
            twins = proven_twins(source, twin_candidates(tracks), name)
            if not twins:
                raise NoTwin()
            if any(track["streamorder"] is None for track in tracks):
                raise RuntimeError(f"'{name}' has an audio track with no track id")
            checked["uids"] = {str(tracks[index]["uid"]) for index in twins}
            checked["layout"] = _layout(source)
            checked["output"] = output
            current_app.logger.info(
                f"'{name}' Removing the FLAC twin(s) in audio track(s) "
                f"{', '.join(str(index + 1) for index in twins)}"
            )
            return (
                [current_app.config["MKVMERGE_BIN"], "-o", output]
                + audio_args_without(tracks, range(len(tracks)), twins)
                + [source]
            )

        def before_replace():
            """Check and read the new file, then confirm the record.

            The stale flag is set from confirm_rewrite to the commit. The
            reads of the new file come first. Thus, only the rename and the
            commit can fail with the flag set."""

            output = checked["output"]
            _check_new_file(checked["layout"], checked["uids"], output)
            checked["audio"] = scan.get_audio_tracks_from_file(output)
            checked["subtitles"] = scan.get_subtitle_tracks_from_file(output)
            checked["size"] = os.path.getsize(output)
            remux.refuse_changed_library_file(stamp, path)
            rewrite_guard.confirm_rewrite(file_id, path)

        try:
            remux.remux_file(
                path,
                build_command,
                job,
                name,
                "Removing the FLAC twins",
                before_replace=before_replace,
            )
        except NoTwin:
            current_app.logger.info(f"'{name}' Has no FLAC twin")
            return True
        except Exception:
            _unflag_an_old_file(file_id, stale_before, old_size, path, name)
            raise

        try:
            file = rewrite_guard._fresh_file(file_id)
            scan.replace_track_rows(file, checked["audio"], checked["subtitles"])
            rewrite_guard.record_filesize(file, checked["size"])
            file.date_updated = datetime.now(timezone.utc)
            file.aws_stale = stale_before
            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        current_app.logger.info(
            f"'{name}' Removed the FLAC twins. The file is "
            f"{(old_size - checked['size']) / 2**30:.2f} GiB smaller"
        )
        enqueue_plex_analyze(path)
        return True


def _unflag_an_old_file(file_id, stale_before, old_size, path, name):
    """Put the stale flag back after a removal that did not replace the file.

    A flag that stays would upload the file with its twins, and the
    upload deletes the rip in untouched/. The new file is always smaller.
    Thus, the old size means the old file. With no file to read, the
    flag stays."""

    try:
        replaced = os.path.getsize(path) != old_size
    except OSError:
        return
    if not replaced:
        rewrite_guard.put_stale_flag_back(file_id, stale_before, name)
