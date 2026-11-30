"""A DASH representation's audio as a native file (``delivery.native``), checked against
ffmpeg's stream copy of the same segments (what a join wrote before): the same decoded
audio and length, the same audio bytes for FLAC, a valid file for every reader asked; the
same file whatever the first range of a scan and however a ``moof`` says its samples;
refusals of what it does not write; its tags in a tag space that later tags fit in. Made-up
audio: ffmpeg's dash muxer over a synthetic tone (``tests/harness/dash_fixtures.py``)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import shutil
import struct
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import mutagen
import pytest
from mutagen.flac import FLAC

from shijhon.delivery import dash, finalform, mpd, native, segmented
from shijhon.placeholders import tags as tagging
from tests.harness.dash_fixtures import dash_audio

SECONDS = 20
KINDS = {  # (the mix, the quality range that chooses the kind)
    "flac": ("flac", ("lossless", "lossless")),
    "aac": ("flac", ("320", "320")),
    "mp3": ("mp3", ("192", "192")),
    "alac": ("alac", ("lossless", "lossless")),
}
TAGS = {
    "title": ["Tone of the Native File"],
    "artist": ["Tone Maker", "The Sines"],
    "album": ["Invented Tones II"],
    "albumartist": ["Tone Maker"],
    "tracknumber": ["3"],
    "discnumber": ["1"],
    "date": ["2026-03-04"],
    "genre": ["Test Tone", "Noise"],
    "isrc": ["ZZTST2600002"],
    tagging.MARKER_TRACK: ["demo:910000003"],
    tagging.MARKER_RELEASE: ["demo:810000001"],
}


@dataclass
class Fixture:
    kind: str
    plan: mpd.Plan
    raw_init: bytes
    segments: list[bytes]

    @property
    def init(self) -> native.Init:
        return native.read_init(self.raw_init, self.kind)


def fixture(kind: str, seed: str = "native-unit") -> Fixture:
    mix, quality = KINDS[kind]
    folder = dash_audio(seed, SECONDS, "timeline", 1, mix)
    plan = mpd.plan((folder / "out.mpd").read_bytes(), "http://x.invalid/d/out.mpd", quality)
    assert plan.kind == kind and plan.init is not None

    def read(part: mpd.Part) -> bytes:
        return (folder / part.url.rsplit("/", 1)[1]).read_bytes()

    return Fixture(kind, plan, read(plan.init), [read(part) for part in plan.media])


def scan_all(fx: Fixture, segments: list[bytes], prefix: int) -> list[native.Scanned]:
    """Every segment scanned as a fetch would: ranges of it, as ``Scan`` asks for them."""
    found = []
    for number, segment in enumerate(segments):
        first = 4 if fx.kind == "mp3" and number == 0 else 0
        scan = native.Scan(fx.init, prefix=prefix, first=first)
        while (want := scan.want()) is not None:
            scan.feed(want[0], segment[want[0] : want[1] + 1], len(segment))
        found.append(scan.result())
    return found


def whole(made: native.Native, segments: list[bytes]) -> bytes:
    return made.head + b"".join(made.payload(n, s) for n, s in enumerate(segments))


RECIPE = finalform.Recipe(json.dumps(TAGS))


def built(fx: Fixture, recipe: finalform.Recipe | None = RECIPE) -> tuple[bytes, native.Native]:
    made = native.assemble(fx.init, scan_all(fx, fx.segments, native.PREFIX), recipe)
    return whole(made, fx.segments), made


def ffmpeg_copy(fx: Fixture, folder: Path) -> Path:
    """Today's library copy before its tags: ffmpeg's stream copy of the MP4 of the
    segments (``dash.copy_out``, what a join and the keep of today's MP4 make)."""
    part = folder / "today.mp4"
    part.write_bytes(segmented.unindexed(fx.raw_init) + b"".join(fx.segments))
    out = folder / f"today{native.OUTPUTS[fx.kind][0]}"
    ffmpeg = shutil.which("ffmpeg") or "ffmpeg"
    anyio.run(dash.copy_out, ffmpeg, part, out, fx.kind)
    return out


def decoded(path: Path, edits: bool = True) -> tuple[str, int, str]:
    """ffmpeg's whole decode: a digest of the PCM, how many samples, and its messages (with
    those of a seek near the end). ``edits`` False: an M4A's every sample, its edit list
    left aside."""
    raw = [] if edits or path.suffix != ".m4a" else ["-ignore_editlist", "1"]
    run = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", *raw, "-i", str(path), "-map", "0:a:0",
         "-ac", "2", "-f", "s16le", "-"],
        capture_output=True, check=True,
    )  # fmt: skip
    seek = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-ss", str(SECONDS - 4), "-i", str(path),
         "-t", "2", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    said = (run.stderr.decode("utf-8", "replace") + seek.stderr).strip()
    return hashlib.sha256(run.stdout).hexdigest(), len(run.stdout) // 4, said


@pytest.mark.parametrize("kind", list(KINDS))
def test_the_native_file_is_the_audio_ffmpeg_s_copy_has(kind: str, tmp_path: Path) -> None:
    fx = fixture(kind)
    data, made = built(fx)
    assert len(data) == made.total and made.suffix == native.OUTPUTS[kind][0]
    path = tmp_path / f"native{made.suffix}"
    path.write_bytes(data)
    today = ffmpeg_copy(fx, tmp_path)
    assert decoded(path)[2] == ""  # (decoded whole and sought without a message)
    # The same audio, sample for sample. (An M4A's edit list aside: ffmpeg before 7 writes
    # its copy's otherwise - 5.1 keeps the AAC priming in it - and reads only its start;
    # test_an_edit_that_ends_early_is_copied_with_its_length checks the edit.)
    assert decoded(path, edits=False)[:2] == decoded(today, edits=False)[:2]
    mine, theirs = mutagen.File(path), mutagen.File(today)
    assert mine is not None and theirs is not None
    # (An M4A tells its length exactly: ffmpeg 6.1's ALAC copy says 19.97 s.)
    length = SECONDS if made.suffix == ".m4a" else theirs.info.length
    assert abs(mine.info.length - length) < 0.03
    assert abs(made.seconds - SECONDS) < 0.1
    assert tagging.raw_tags(path).get(tagging.MARKER_TRACK) == TAGS[tagging.MARKER_TRACK]
    assert made.form == finalform.Prepared(made.suffix[1:], RECIPE.tags, made.tag_space)
    if kind == "flac":
        # The very frames ffmpeg's copy holds, after the head.
        assert today.read_bytes().endswith(data[len(made.head) :])
        assert isinstance(mine, FLAC) and mine.seektable is not None
        points = mine.seektable.seekpoints
        assert len(points) == len(fx.segments)  # a point where each segment's audio is
        assert [p.byte_offset for p in points] == [sum(made.sizes[:n]) for n in range(len(points))]
        if (reference := shutil.which("flac")) is None:
            pytest.skip("the reference decoder's check needs the flac tool")
        assert subprocess.run([reference, "-t", "-s", str(path)]).returncode == 0
    if kind in ("aac", "alac"):
        assert data.find(b"moov") < data.find(b"mdat") and b"moof" not in data  # fast start
    if kind == "mp3":
        info = data[made.tag_space[1] :][:400]
        assert b"Info" in info or b"Xing" in info  # its length told: frames and bytes


@pytest.mark.parametrize("kind", list(KINDS))
def test_without_tags_it_is_a_plain_file_of_the_same_audio(kind: str, tmp_path: Path) -> None:
    fx = fixture(kind)
    data, made = built(fx, None)
    assert made.form is None
    path = tmp_path / f"plain{made.suffix}"
    path.write_bytes(data)
    tagged = tmp_path / f"tagged{made.suffix}"
    tagged.write_bytes(built(fx)[0])
    md5, samples, said = decoded(path)
    assert said == "" and (md5, samples) == decoded(tagged)[:2]
    assert not tagging.raw_tags(path).get("title")
    assert tagged.read_bytes().endswith(data[len(made.head) :])  # (the same audio bytes)


@pytest.mark.parametrize("kind", list(KINDS))
def test_the_same_segments_and_tags_give_the_same_file_whatever_the_first_range(
    kind: str,
) -> None:
    fx = fixture(kind)
    files = {
        whole(native.assemble(fx.init, scan_all(fx, fx.segments, prefix), RECIPE), fx.segments)
        for prefix in (16, 64, 512, 4096, 1 << 20)
    }
    assert len(files) == 1


@pytest.mark.parametrize("kind", list(KINDS))
def test_later_tags_fit_its_tag_space_and_move_no_audio(kind: str, tmp_path: Path) -> None:
    """The final form's keep: unchanged tags keep every byte ("as served"); changed tags are
    written into the reserve ("in its tag space"), the size and the audio offsets stay."""
    fx = fixture(kind)
    data, made = built(fx)
    served = tmp_path / f"served{made.suffix}"
    served.write_bytes(data)
    assert made.form is not None
    staged = tmp_path / f"staged{made.suffix}"
    shutil.copyfile(served, staged)
    assert finalform.settled(staged, served, made.form, TAGS, None) == "as served"
    assert staged.read_bytes() == data
    later = {**TAGS, "title": ["A Much Longer Title, Corrected Since"], "genre": ["A", "B", "C"]}
    assert finalform.settled(staged, served, made.form, later, None) == "in its tag space"
    after = staged.read_bytes()
    assert len(after) == len(data) and after[made.tag_space[1] :] == data[made.tag_space[1] :]
    assert b"A Much Longer Title, Corrected Since" in after[: made.tag_space[1]]


@pytest.mark.parametrize("kind", ["flac", "aac", "alac"])
def test_a_segment_s_boxes_before_its_audio_are_all_a_scan_needs(kind: str) -> None:
    """(An add-on that has a segment's audio later - decrypting it as it comes - answers
    its first range with these alone.)"""
    fx = fixture(kind)
    whole_scans = scan_all(fx, fx.segments, native.PREFIX)
    for segment, told in zip(fx.segments, whole_scans, strict=True):
        scan = native.Scan(fx.init, prefix=native.PREFIX)
        want = scan.want()
        assert want is not None
        audio = told.spans[0][0]
        scan.feed(0, segment[: min(want[1] + 1, audio)], len(segment))
        assert scan.want() is None  # (nothing of its audio asked for)
        assert scan.result().sizes == told.sizes


def test_a_flac_of_the_silent_placeholder_s_size_gets_a_byte_more_padding() -> None:
    fx = fixture("flac")
    scans = scan_all(fx, fx.segments, native.PREFIX)
    usual = native.assemble(fx.init, scans, RECIPE)
    assert usual.padding == finalform.RESERVE
    moved = native.assemble(fx.init, scans, RECIPE, not_size=usual.total)
    assert moved.total == usual.total + 1 and moved.padding == finalform.RESERVE + 1
    kept = native.assemble(fx.init, scans, RECIPE, not_size=usual.total, padding=usual.padding)
    assert kept.total == usual.total  # (a play that began with its padding keeps it)


def test_its_entity_tag_names_the_file_at_the_add_on_by_d93_s_rule() -> None:
    """The add-on's track, the head, and every segment's size, place and strong ETag - and
    the exact link when a segment has no strong ETag."""
    fx = fixture("aac")
    _, made = built(fx)
    strong = [(len(seg), f'"seg-{n}"', None) for n, seg in enumerate(fx.segments)]
    tag = native.etag("track", made.head, strong, None)
    assert tag.startswith('"sf-') and tag == native.etag("track", made.head, strong, None)
    assert tag != native.etag("other track", made.head, strong, None)  # (the add-on's track)
    assert tag != native.etag("track", made.head, [(1, *strong[0][1:]), *strong[1:]], None)
    assert tag != native.etag("track", made.head, [(*strong[0][:2], 0), *strong[1:]], None)
    assert tag != native.etag("track", made.head, [(strong[0][0], '"x"', None), *strong[1:]], None)
    assert tag != native.etag("track", built(fx, None)[1].head, strong, None)
    tagless = [(size, None, at) for size, _, at in strong]
    by_link = native.etag("track", made.head, tagless, "https://a.invalid/1.mpd")
    assert by_link != native.etag("track", made.head, tagless, "https://a.invalid/2.mpd")


def test_an_edit_that_ends_early_is_copied_with_its_length(tmp_path: Path) -> None:
    """An init segment whose edit lasts five seconds (in the movie's timescale): the M4A's
    edit and its length say five seconds, not the whole audio's."""
    fx = fixture("aac")
    raw = bytearray(fx.raw_init)
    mvhd = raw.index(b"mvhd") + 4
    movie = struct.unpack_from(">I", raw, mvhd + (20 if raw[mvhd] == 1 else 12))[0]
    elst = raw.index(b"elst") + 4
    assert raw[elst] == 0 and struct.unpack_from(">I", raw, elst + 4)[0] == 1
    struct.pack_into(">I", raw, elst + 8, 5 * movie)
    info = native.read_init(bytes(raw), "aac")
    assert info.edit == 5 * info.timescale
    made = native.assemble(info, scan_all(fx, fx.segments, native.PREFIX), RECIPE)
    assert made.seconds == pytest.approx(5.0, abs=0.01)
    path = tmp_path / "edited.m4a"
    path.write_bytes(
        made.head + b"".join(made.payload(n, seg) for n, seg in enumerate(fx.segments))
    )
    said = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
         str(path)], capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    assert float(said) == pytest.approx(5.0, abs=0.05)  # (players follow the edit)
    assert decoded(path)[1] == pytest.approx(5 * 44100, abs=2048)


@pytest.mark.parametrize("kind", ["flac", "mp3"])
def test_an_edit_that_ends_even_one_frame_early_is_refused_for_flac_and_mp3(kind: str) -> None:
    """(A FLAC or an MP3 file cannot say an early end: such audio keeps today's path.) An
    edit exactly as long as the audio is no early end."""
    fx = fixture(kind)
    scans = scan_all(fx, fx.segments, native.PREFIX)
    units = sum(scan.units for scan in scans)
    frame = scans[-1].durations[-1][1]
    shown = units - fx.init.media_time
    scale = fx.init.timescale
    exact = dataclasses.replace(fx.init, edit=shown, movie_edit=shown, movie_scale=scale)
    native.assemble(exact, scans, RECIPE)
    early = dataclasses.replace(
        fx.init, edit=shown - frame, movie_edit=shown - frame, movie_scale=scale
    )
    with pytest.raises(native.Unsupported):
        native.assemble(early, scans, RECIPE)


def test_a_flac_in_another_timescale_keeps_its_seek_table_or_is_refused() -> None:
    fx = fixture("flac")
    scans = scan_all(fx, fx.segments, native.PREFIX)
    usual = native.assemble(fx.init, scans, RECIPE)

    def scaled(factor: int) -> list[native.Scanned]:
        return [
            dataclasses.replace(
                scan,
                durations=tuple((count, each * factor) for count, each in scan.durations),
                time=None if scan.time is None else scan.time * factor,
            )
            for scan in scans
        ]

    double = dataclasses.replace(fx.init, timescale=fx.init.timescale * 2)
    assert native.assemble(double, scaled(2), RECIPE).head == usual.head  # (its seek table)
    shifted = scaled(2)  # (a boundary between two samples, made up by the next segment)
    first, second = shifted[0], shifted[1]
    shifted[0] = dataclasses.replace(first, durations=(*first.durations, (1, 1)))
    shifted[1] = dataclasses.replace(second, durations=(*second.durations[:-1],
        (second.durations[-1][0], second.durations[-1][1]), (1, -1)))  # fmt: skip
    with pytest.raises(native.Unsupported):
        native.assemble(double, shifted, RECIPE)
    odd = dataclasses.replace(fx.init, timescale=fx.init.timescale * 3)
    with pytest.raises(native.Unsupported):  # (segments that begin between samples)
        native.assemble(odd, [dataclasses.replace(s, durations=((1, 1), *s.durations))
                              for s in scaled(3)], RECIPE)  # fmt: skip


def test_samples_with_composition_offsets_are_refused() -> None:
    fx = fixture("aac")
    scans = scan_all(fx, fx.segments, native.PREFIX)
    mine = remade(fx.segments[0], scans[0], fx.init.track, 1, every=True, composition=1)
    with pytest.raises(native.Unsupported):
        scan_all(fx, [mine], 4096)


def test_more_samples_than_a_segment_holds_are_refused_before_they_are_taken() -> None:
    fx = fixture("aac")
    data = bytearray(fx.segments[0])
    trun = data.index(b"trun") + 4
    struct.pack_into(">I", data, trun + 4, 10**8)  # (its count)
    with pytest.raises(native.Unsupported):
        scan_all(fx, [bytes(data)], 4096)


# --- other shapes of segments: the very same file ----------------------------------------


def box(kind: bytes, *parts: bytes) -> bytes:
    payload = b"".join(parts)
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def remade(
    segment: bytes, told: native.Scanned, track: int, number: int, *, every: bool = False,
    base_is_moof: bool = True, runs: int = 1, long_mdat: bool = False, free: int = 0,
    defaults: bool = False, composition: int = 0,
) -> bytes:  # fmt: skip
    """The segment's samples in another ``moof``: ``every`` field for each sample, without
    the default-base-is-moof flag, in several runs, a 64-bit ``mdat`` header, a ``free``
    box before the ``mdat``, or (``defaults``) the duration as the track header's default."""
    audio = b"".join(segment[a:b] for a, b in told.spans)
    durations = [each for count, each in told.durations for _ in range(count)]
    sizes = list(told.sizes)
    per = -(-len(sizes) // runs)
    groups = [(sizes[i : i + per], durations[i : i + per]) for i in range(0, len(sizes), per)]
    tf_flags = (0x020000 if base_is_moof else 0) | (0x8 if defaults else 0)
    tfhd = box(
        b"tfhd", struct.pack(">II", tf_flags, track),
        struct.pack(">I", durations[0]) if defaults else b"",
    )  # fmt: skip
    tfdt = box(b"tfdt", struct.pack(">IQ", 1 << 24, told.time or 0))

    def moof(offset: int) -> bytes:
        truns, at = [], offset
        for group_sizes, group_durations in groups:
            flags = 0x001 | 0x200 | (0 if defaults else 0x100) | (0xC00 if every else 0)
            rows = b"".join(
                (b"" if defaults else struct.pack(">I", d)) + struct.pack(">I", s)
                + (struct.pack(">II", 0x02000000, composition) if every else b"")
                for s, d in zip(group_sizes, group_durations, strict=True)
            )  # fmt: skip
            truns.append(box(b"trun", struct.pack(">IIi", flags, len(group_sizes), at), rows))
            at += sum(group_sizes)
        mfhd = box(b"mfhd", struct.pack(">II", 0, number))
        return box(b"moof", mfhd, box(b"traf", tfhd, tfdt, *truns))

    gap = box(b"free", bytes(free - 8)) if free else b""
    header = (
        struct.pack(">I4sQ", 1, b"mdat", 16 + len(audio))
        if long_mdat
        else struct.pack(">I4s", 8 + len(audio), b"mdat")
    )
    made = moof(len(moof(0)) + len(gap) + len(header))
    return box(b"styp", b"msdh", bytes(4), b"msdhmsix") + made + gap + header + audio


SHAPES: dict[str, dict[str, Any]] = {
    "every field for each sample": {"every": True},
    "no default-base-is-moof flag": {"base_is_moof": False},
    "three runs in a fragment": {"runs": 3},
    "a 64-bit mdat header": {"long_mdat": True},
    "a free box before the mdat": {"free": 64},
    "the duration as the track header's default": {"defaults": True},
}


@pytest.mark.parametrize("kind", list(KINDS))
@pytest.mark.parametrize("shape", list(SHAPES))
def test_another_moof_of_the_same_samples_gives_the_same_file(kind: str, shape: str) -> None:
    fx = fixture(kind)
    scans = scan_all(fx, fx.segments, native.PREFIX)
    options = SHAPES[shape]
    keep = list(range(len(scans)))
    if options.get("defaults"):  # (only where every sample is as long: not the last)
        keep = [n for n, s in enumerate(scans) if len(s.durations) == 1]
    track = fx.init.track
    mine = [remade(fx.segments[n], scans[n], track, n + 1, **options) for n in keep]
    want = whole(
        native.assemble(fx.init, [scans[n] for n in keep], RECIPE), [fx.segments[n] for n in keep]
    )
    for prefix in (64, 4096):
        again = scan_all(fx, mine, prefix)
        for told, segment in zip(again, mine, strict=True):
            native.check(fx.init, told, segment)
        assert whole(native.assemble(fx.init, again, RECIPE), mine) == want


# --- what is refused -----------------------------------------------------------------------


def two_tracks(init: bytes) -> bytes:
    data = bytearray(init)
    at = init.index(b"trak") - 4
    size = struct.unpack_from(">I", init, at)[0]
    moov = init.index(b"moov") - 4
    data[at + size : at + size] = init[at : at + size]
    struct.pack_into(">I", data, moov, struct.unpack_from(">I", init, moov)[0] + size)
    return bytes(data)


def two_edits(init: bytes) -> bytes:
    data = bytearray(init)
    at = init.index(b"elst") + 4
    struct.pack_into(">I", data, at + 4, 2)  # (the count alone: the box is then too short)
    return bytes(data)


def with_base(segment: bytes) -> bytes:
    data = bytearray(segment)
    at = segment.index(b"tfhd") + 4
    struct.pack_into(">I", data, at, struct.unpack_from(">I", segment, at)[0] | 1)
    return bytes(data)


def short_run(segment: bytes) -> bytes:
    data = bytearray(segment)
    at = segment.index(b"trun") + 4
    struct.pack_into(">I", data, at + 4, struct.unpack_from(">I", segment, at + 4)[0] - 1)
    return bytes(data)


def other_track(segment: bytes) -> bytes:
    data = bytearray(segment)
    at = segment.index(b"tfhd") + 4
    struct.pack_into(">I", data, at + 4, struct.unpack_from(">I", segment, at + 4)[0] + 1)
    return bytes(data)


def two_entries(init: bytes, *, other: bool = False) -> bytes:
    """The init segment with its sample entry twice (the second with a ``free`` box in it,
    as a decrypted stream's scheme becomes one - or, ``other``, a channel count changed)."""
    data = bytearray(init)
    stsd = init.index(b"stsd") - 4
    at = stsd + 16  # (the first entry)
    size = struct.unpack_from(">I", init, at)[0]
    second = bytearray(init[at : at + size] + box(b"free", bytes(12)))
    struct.pack_into(">I", second, 0, len(second))
    if other:
        second[8 + 16 : 8 + 18] = (1).to_bytes(2, "big")
    data[at + size : at + size] = second
    struct.pack_into(">I", data, stsd + 12, 2)
    for name in (b"stsd", b"stbl", b"minf", b"mdia", b"trak", b"moov"):
        where = init.index(name) - 4
        struct.pack_into(">I", data, where, struct.unpack_from(">I", init, where)[0] + len(second))
    return bytes(data)


def second_entry(segment: bytes) -> bytes:
    """A fragment that names the second sample entry (its ``tfhd``'s index field, the
    ``moof`` grown by 4 bytes and the runs' offsets with it)."""
    tfhd = segment.index(b"tfhd") - 4
    size, _, flags = struct.unpack_from(">I4sI", segment, tfhd)
    assert not flags & 0x2
    track = segment[tfhd + 12 : tfhd + 16]
    grown = struct.pack(">I4sI", size + 4, b"tfhd", flags | 0x2) + track + struct.pack(">I", 2)
    data = bytearray(segment[:tfhd] + grown + segment[tfhd + 16 :])
    for name in (b"traf", b"moof"):
        where = segment.index(name) - 4
        struct.pack_into(">I", data, where, struct.unpack_from(">I", segment, where)[0] + 4)
    trun = data.index(b"trun") + 4
    if struct.unpack_from(">I", data, trun)[0] & 0x1:  # (its data offset, from the moof)
        struct.pack_into(">i", data, trun + 8, struct.unpack_from(">i", data, trun + 8)[0] + 4)
    return bytes(data)


@pytest.mark.parametrize("kind", ["aac", "alac", "flac"])
def test_sample_entries_that_describe_the_same_audio_give_the_same_file(kind: str) -> None:
    """A decrypted stream's init segment can keep a sample entry for each key it had, and
    its fragments name one or the other: one file all the same."""
    fx = fixture(kind)
    want = built(fx)[0]
    raw = two_entries(fx.raw_init)
    info = native.read_init(raw, kind)
    assert info.entries == 2 and info.entry == fx.init.entry
    mixed = [second_entry(s) if n % 2 else s for n, s in enumerate(fx.segments)]
    again = Fixture(kind, fx.plan, raw, mixed)
    scans = scan_all(again, mixed, native.PREFIX)
    assert whole(native.assemble(info, scans, RECIPE), mixed) == want
    with pytest.raises(native.Unsupported):
        native.read_init(two_entries(fx.raw_init, other=True), kind)


def test_what_a_native_file_is_not_written_of_is_refused() -> None:
    aac = fixture("aac")
    raw, seg = aac.raw_init, aac.segments[0]
    init = aac.init
    assert b"mp4a" in raw and b"elst" in raw
    entry = raw.index(b"mp4a")
    refused: dict[str, Callable[[], object]] = {
        "init: an encrypted sample entry (enca)": lambda: native.read_init(
            raw[:entry] + b"enca" + raw[entry + 4 :], "aac"
        ),
        "init: of another kind than the manifest says": lambda: native.read_init(raw, "flac"),
        "init: two tracks": lambda: native.read_init(two_tracks(raw), "aac"),
        "segment: a sample entry that is not there": lambda: scan_all(
            aac, [second_entry(seg)], 4096
        ),
        "init: an edit list of two edits": lambda: native.read_init(two_edits(raw), "aac"),
        "init: not whole boxes": lambda: native.read_init(raw[:-5], "aac"),
        "segment: a fragment of another track": lambda: scan_all(aac, [other_track(seg)], 4096),
        "segment: a base data offset": lambda: scan_all(aac, [with_base(seg)], 4096),
        "segment: sample encryption boxes (senc)": lambda: scan_all(
            aac, [seg.replace(b"tfdt", b"senc", 1)], 4096
        ),
        "segment: cut short": lambda: scan_all(aac, [seg[:-10]], 4096),
        "segment: no movie fragment": lambda: scan_all(aac, [raw], 4096),
        "segment: audio that is not the whole mdat": lambda: scan_all(aac, [short_run(seg)], 4096),
        "segments out of order": lambda: native.assemble(
            init, [scan_all(aac, [s], 4096)[0] for s in aac.segments[:3:2]], RECIPE
        ),
    }
    for label, what in refused.items():
        with pytest.raises(native.Unsupported):
            what()
        assert label  # (each one refused)
    scans = scan_all(aac, aac.segments, 4096)
    with pytest.raises(native.Unsupported):  # another segment at the fetch (another size)
        native.check(init, scans[3], aac.segments[3] + bytes(8))
    other = aac.segments[4][: len(aac.segments[3])].ljust(len(aac.segments[3]), b"\0")
    with pytest.raises(native.Unsupported):  # another segment's header at the fetch
        native.check(init, scans[3], other)


def test_really_encrypted_audio_is_refused(tmp_path: Path) -> None:
    """A file ffmpeg encrypted (cenc), cut into its init segment and fragments."""
    source = tmp_path / "tone.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
         str(source)], check=True,
    )  # fmt: skip
    cenc = tmp_path / "cenc.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(source), "-c:a", "aac",
         "-movflags", "+frag_keyframe+empty_moov+default_base_moof", "-frag_duration", "2000000",
         "-encryption_scheme", "cenc-aes-ctr",
         "-encryption_key", "00112233445566778899aabbccddeeff",
         "-encryption_kid", "0123456789abcdef0123456789abcdef", "-f", "mp4", str(cenc)],
        check=True,
    )  # fmt: skip
    data = cenc.read_bytes()
    first = data.index(b"moof") - 4
    with pytest.raises(native.Unsupported):
        native.read_init(data[:first], "aac")
    aac = fixture("aac")
    with pytest.raises(native.Unsupported):
        scan_all(aac, [data[first:]], 4096)


def test_several_fragments_in_a_segment_take_more_ranges() -> None:
    """A segment of several movie fragments is read whole by the scan, a range each: what
    a file served at once does not wait for (today's MP4 is served then)."""
    folder = dash_audio("native-unit-frag", 6, "timeline", 1, "frag")
    plan = mpd.plan((folder / "out.mpd").read_bytes(), "http://x.invalid/d/out.mpd",
                    ("lossless", "lossless"))  # fmt: skip
    assert plan.init is not None
    fx = Fixture("flac", plan, (folder / plan.init.url.rsplit("/", 1)[1]).read_bytes(),
                 [(folder / p.url.rsplit("/", 1)[1]).read_bytes() for p in plan.media])  # fmt: skip
    scans = scan_all(fx, fx.segments, native.PREFIX)
    assert max(len(scan.spans) for scan in scans) > 1 and max(s.requests for s in scans) > 2
    native.assemble(fx.init, scans, RECIPE)  # (a join writes it all the same)


# --- the multi-range answer and the learned first range -----------------------------------


def test_a_multipart_byteranges_body_is_read_by_its_parts_lengths() -> None:
    boundary = b"made-up-boundary"
    data = bytes(range(256)) * 4
    body = b"".join(
        b"\r\n--" + boundary + b"\r\nContent-Type: video/mp4\r\n"
        + f"Content-Range: bytes {a}-{b}/{len(data)}\r\n\r\n".encode() + data[a : b + 1]
        for a, b in ((0, 99), (500, 520), (900, 1023))
    ) + b"\r\n--" + boundary + b"--\r\n"  # fmt: skip
    parts = dash._byteranges(body, boundary)
    assert parts == [(0, data[:100]), (500, data[500:521]), (900, data[900:])]
    with pytest.raises(dash.DashError):
        dash._byteranges(body[:-40], boundary)  # cut short
    with pytest.raises(dash.DashError):
        dash._byteranges(b"not a multipart body", boundary)


def test_the_learned_first_range_is_twice_the_most_needed_as_a_power_of_two() -> None:
    assert dash._learned(360) == 1024
    assert dash._learned(876) == 2048
    assert dash._learned(10) == 512
    assert dash._learned(10**6) == dash.MAX_SCAN_BYTES
