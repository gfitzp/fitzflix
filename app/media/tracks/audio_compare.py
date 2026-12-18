"""The comparison of the decoded audio of 2 tracks of a file.

The position of a FLAC track suggests that it is a copy of the lossless
track after it. Only the samples prove it. Some films have an original
mono mix as a FLAC directly before a surround mix.
"""

import struct
import subprocess
from flask import current_app
from app.media.tracks import remux

# The 2 decodes of the same audio can start some samples apart. A DTS
# decode and the FLAC of a MakeMKV rip differ by 148 samples, for example.

MAX_LAG_FRAMES = 8192

# The anchor is a piece of the kept track. Its place in the other track
# gives the distance between the 2 decodes.

ANCHOR_FRAMES = 4096

# An anchor needs this many different frames. Silence and the noise of 1
# or 2 steps have few, and they match at many places.

ANCHOR_VARIETY = 256

# The tracks can end at most this many samples apart.

MAX_TAIL_FRAMES = 48000

# A film can start with digital silence, and silence gives no anchor. The
# search for an anchor stops after this many bytes.

MAX_HEAD_BYTES = 256 * 2**20

# A disc can join 2 pieces of a programme. At the join, one decode can have
# some samples more than the other one. After it, the tracks are the same
# again, with an other distance. One join can leave this many frames with no
# match, and a track can have this many joins.

MAX_GAP_FRAMES = 48000
MAX_SPLICES = 16

# A disc track can also have a time gap with no audio at all. The time
# stamps of the file keep it, but a decode gives no samples for it. MakeMKV
# fills the gap in the FLAC with digital silence, also for many seconds.

BLOCK_FRAMES = 2**17
SAMPLE_BYTES = 4


class _Decoded:
    """The decoded samples of 1 audio track, as a stream of 32-bit PCM."""

    def __init__(self, file_path, position):
        self.command = [
            current_app.config["FFMPEG_BIN"],
            "-nostdin",
            "-v",
            "quiet",
            "-i",
            file_path,
            "-map",
            f"0:a:{position}",
            "-c:a",
            "pcm_s32le",
            "-f",
            "wav",
            "-",
        ]
        self.process = subprocess.Popen(
            self.command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
        self.pending = b""
        try:
            self.channels, self.rate = self._read_header()
        except BaseException:
            self.stop()
            raise

    def _read_header(self):
        """Read the WAV header. Return the channel count and the sample rate.

        A decode that fails at its start gives no header, and that raises."""

        stream = self.process.stdout
        stream.read(12)
        channels = rate = None
        while True:
            chunk = stream.read(8)
            if len(chunk) < 8:
                self.finish()
                raise RuntimeError(f"ffmpeg gave no audio: {self.command}")
            name, size = struct.unpack("<4sI", chunk)
            if name == b"data":
                return channels, rate
            body = stream.read(size + size % 2)
            if name == b"fmt ":
                if len(body) < 8:
                    raise RuntimeError(f"ffmpeg gave no WAV header: {self.command}")
                channels, rate = struct.unpack("<HI", body[2:8])

    def read(self, size):
        """Return the next size bytes. The end of the track gives less."""

        taken, self.pending = self.pending[:size], self.pending[size:]
        if len(taken) < size:
            taken += self.process.stdout.read(size - len(taken))
        return taken

    def give_back(self, data):
        """Put bytes back before the next ones."""

        self.pending = data + self.pending

    def look(self, size, limit):
        """Load the next size bytes into pending, and do not take them.

        Each load doubles pending, up to limit. Thus, a long silence at
        the start costs no copy per step."""

        have = len(self.pending)
        if have < size:
            wanted = max(size, min(max(2**24, 2 * have), limit))
            self.pending += self.process.stdout.read(wanted - have)

    def finish(self):
        """Wait for a decode that is at its end. Raise if ffmpeg failed."""

        self.process.stdout.close()
        self.process.wait()
        if self.process.returncode != 0:
            raise subprocess.CalledProcessError(self.process.returncode, self.command)

    def stop(self):
        """End the decode, also before its end."""

        remux.stop_process(self.process)
        self.process.stdout.close()


def _find_aligned(haystack, needle, frame):
    """Return the byte offset of needle at a whole frame of haystack, or None."""

    found = haystack.find(needle)
    while found != -1:
        if found % frame == 0:
            return found
        found = haystack.find(needle, found + 1)
    return None


def _align(first, second, frame, limit):
    """Find the same piece of audio in 2 decodes, at most limit bytes ahead.

    Return (start, lag) in bytes, or None. The piece starts at start in
    second and at start + lag in first. This moves neither decode. The
    piece is an anchor of second with ANCHOR_VARIETY."""

    margin = MAX_LAG_FRAMES * frame
    size = ANCHOR_FRAMES * frame
    start = margin
    while start <= limit:
        need = start + size + margin
        for decoded in (first, second):
            decoded.look(need, limit)
        anchor = second.pending[start : start + size]
        if len(anchor) < size:
            return None
        frames = {anchor[place : place + frame] for place in range(0, size, frame)}
        if len(frames) >= ANCHOR_VARIETY:
            # The same place comes first. A start that repeats, for example
            # a test tone, matches at more than one place.

            if first.pending[start : start + size] == anchor:
                return start, 0
            found = _find_aligned(first.pending[start - margin : need], anchor, frame)
            return None if found is None else (start, found - margin)
        start += size
    return None


def _skip_silence(decoded, frame):
    """Move a decode to its next frame that is not digital silence."""

    size = BLOCK_FRAMES * frame
    while True:
        block = decoded.read(size)
        sound = block.lstrip(b"\0")
        if sound:
            silent = (len(block) - len(sound)) // frame * frame
            decoded.give_back(block[silent:])
        if sound or len(block) < size:
            return


def _first_difference(one, two, frame):
    """Return the byte offset of the first frame that differs in 2 blocks."""

    low, high = 0, min(len(one), len(two)) // frame
    while high - low > 1:
        middle = (low + high) // 2
        if one[low * frame : middle * frame] == two[low * frame : middle * frame]:
            low = middle
        else:
            high = middle
    return low * frame


def _cross_splice(first, second, frame):
    """Move 2 decodes from a difference to the same sample after it.

    Return False if the audio does not become the same again in
    MAX_GAP_FRAMES. One of the tracks can also have more digital silence
    there, of any length. At the end of the tracks, a short rest is
    enough."""

    found = _align(first, second, frame, MAX_GAP_FRAMES * frame)
    if found is None:
        for decoded in (first, second):
            _skip_silence(decoded, frame)
            decoded.look(ANCHOR_FRAMES * frame, ANCHOR_FRAMES * frame)
        one, two = (
            decoded.pending[: ANCHOR_FRAMES * frame] for decoded in (first, second)
        )
        if one == two:
            return True
        found = _align(first, second, frame, MAX_GAP_FRAMES * frame)
    if found is not None:
        start, lag = found
        second.read(start)
        first.read(start + lag)
        return True
    rest = MAX_TAIL_FRAMES * frame
    return all(len(decoded.read(rest + 1)) <= rest for decoded in (first, second))


def _same_to_the_end(first, second, frame):
    """Return True if 2 aligned decodes have the same samples up to the end of one.

    The other one can go on with silence, and then for MAX_TAIL_FRAMES at
    most. The tracks can differ at MAX_SPLICES places."""

    size = BLOCK_FRAMES * frame
    splices = 0
    while True:
        one, two = first.read(size), second.read(size)
        common = min(len(one), len(two))
        if one[:common] != two[:common]:
            splices += 1
            if splices > MAX_SPLICES:
                return False
            place = _first_difference(one, two, frame)
            first.give_back(one[place:])
            second.give_back(two[place:])
            if not _cross_splice(first, second, frame):
                return False
            continue
        if len(one) == len(two) == size:
            continue
        longer, rest = (
            (first, one[common:]) if len(one) > common else (second, two[common:])
        )
        longer.give_back(rest)
        _skip_silence(longer, frame)
        tail = MAX_TAIL_FRAMES * frame
        return len(longer.read(tail + 1)) <= tail


def same_layout(file_path, first_position, second_position):
    """Return True if 2 audio tracks have the same channel count and sample rate.

    This reads only the start of the file. Tracks with an other layout
    cannot have the same audio."""

    first = second = None
    try:
        first = _Decoded(file_path, first_position)
        second = _Decoded(file_path, second_position)
        return (first.channels, first.rate) == (second.channels, second.rate)
    finally:
        for decoded in (first, second):
            if decoded is not None:
                decoded.stop()


def same_audio(file_path, first_position, second_position):
    """Return True if the second track has all the audio of the first one.

    The positions count the audio tracks from 0. The comparison reads
    both tracks from the start to the end. The channel count and the
    sample rate must be the same too. The 2 decodes can start
    MAX_LAG_FRAMES apart.

    Invariant: True means that the samples of the first track are in the
    second one, in the same order. The limits permit only a short
    difference at the start, at the end, and at a join of the disc. More
    than that can be missing from the second track only if it is digital
    silence. A decode that fails raises. It is no proof in either
    direction."""

    first = second = None
    try:
        first = _Decoded(file_path, first_position)
        second = _Decoded(file_path, second_position)
        if (first.channels, first.rate) != (second.channels, second.rate):
            return False
        frame = first.channels * SAMPLE_BYTES

        # With no anchor before the limit, the comparison starts at the
        # first samples. Thus, 2 tracks of only silence are the same.

        _, lag = _align(first, second, frame, MAX_HEAD_BYTES) or (0, 0)
        first.read(max(lag, 0))
        second.read(max(-lag, 0))
        if not _same_to_the_end(first, second, frame):
            return False
        first.finish()
        second.finish()
        return True
    finally:
        for decoded in (first, second):
            if decoded is not None:
                decoded.stop()
