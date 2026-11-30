"""A placeholder's audio in its final library form (``delivery/finalform.py``): for each
format and layout, the output is a file of the same audio with the placeholder's tags, the
same for the same input, a stated tag space that takes changed tags without moving the
audio - and what is not written so is left alone."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
from collections.abc import Callable
from pathlib import Path

import mutagen
import pytest
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp4 import MP4, MP4Cover
from mutagen.ogg import OggPage
from mutagen.oggvorbis import OggVorbis

from shijhon.delivery import finalform
from shijhon.delivery.finalform import Plan, Recipe, Unplanned
from shijhon.placeholders import tags as tagging
from tests.harness.audio_forms import FINAL, UNCHANGED, audio_form, decoded
from tests.harness.fragmented import fragmented_mp4
from tests.harness.library import cover_image

TAGS = {
    "album": ["Invented Tones"],
    "albumartist": ["Tone Maker"],
    "title": ["Tone One"],
    "artist": ["Tone Maker & The Sines"],
    "artists": ["Tone Maker", "The Sines"],
    "tracknumber": ["3"],
    "discnumber": ["1"],
    "tracktotal": ["12"],
    "disctotal": ["1"],
    "date": ["2026-03-04"],
    "releasedate": ["2026-03-04"],
    "genre": ["Test Tone", "Noise"],
    "isrc": ["ZZTST2600001"],
    "itunesadvisory": ["1"],
    tagging.MARKER_TRACK: ["demo:900000003"],
    tagging.MARKER_RELEASE: ["demo:800000001"],
    tagging.MARKER_SILENCE: ["1"],
}
CHANGED = {
    **TAGS,
    "title": ["Tone One (the title, corrected to a much longer one)"],
    "artists": ["Tone Maker", "The Sines", "A Third Artist"],
    "genre": ["Test Tone", "Noise", "One More"],
}
RECIPE = Recipe(json.dumps(TAGS))


def planned(
    source: bytes, recipe: Recipe = RECIPE, *, silent: int | None = None, sized: bool = True
) -> tuple[Plan, list[tuple[int, int]]]:
    """The plan for ``source`` (``silent``: the silent placeholder's size; ``sized``
    False: a source whose size is not told), and the spans it read."""
    needs: list[tuple[int, int]] = []

    def read(offset: int, size: int) -> bytes:
        needs.append((offset, size))
        return source[offset : offset + size]

    steps = finalform.planning(len(source) if sized else None, recipe)
    return finalform.run(steps, read, silent), needs


def written(tmp_path: Path, name: str, data: bytes, kind: str) -> Path:
    path = tmp_path / f"{name}.{kind}"
    path.write_bytes(data)
    return path


@pytest.mark.parametrize("name", sorted(FINAL))
def test_the_output_is_the_songs_file_with_the_same_audio(name: str, tmp_path: Path) -> None:
    source_path = audio_form(name)
    source = source_path.read_bytes()
    plan, _ = planned(source)
    assert plan.kind == FINAL[name]
    output = finalform.whole(plan, source)
    assert len(output) == plan.total  # (its size is stated before any of it is read)
    path = written(tmp_path, name, output, plan.kind)
    # The same audio, sample for sample, and the same length as Mutagen reads it.
    assert decoded(path) == decoded(source_path)
    assert mutagen.File(path).info.length == pytest.approx(mutagen.File(source_path).info.length)
    # The placeholder's tags as today's writer maps them; the file's own are gone.
    today = tmp_path / f"today-{source_path.name}"
    shutil.copyfile(source_path, today)
    tagging.write_delivered(today, TAGS)
    assert tagging.raw_tags(path) == tagging.raw_tags(today)
    marker = tagging.marker_of(path)
    assert marker is not None and not marker.silence and marker.track == "demo:900000003"
    if plan.kind == "flac":
        assert not FLAC(path).pictures
    if plan.kind == "m4a":
        assert "covr" not in (MP4(path).tags or {})


@pytest.mark.parametrize("name", sorted(FINAL))
def test_the_same_source_and_tags_give_the_same_bytes(name: str) -> None:
    source = audio_form(name).read_bytes()
    first, second = planned(source)[0], planned(source)[0]
    assert finalform.whole(first, source) == finalform.whole(second, source)
    assert first.digest == second.digest and first.total == second.total
    other = planned(source, Recipe(json.dumps(CHANGED)))[0]
    assert other.digest != first.digest  # (other tags: another file, told apart)


@pytest.mark.parametrize("name", sorted(FINAL))
def test_a_range_of_the_output_maps_to_the_plan_and_the_source(name: str) -> None:
    source = audio_form(name).read_bytes()
    plan, _ = planned(source)
    output = finalform.whole(plan, source)
    start, end = plan.space
    edges = {0, 1, start, end - 1, end, end + 1, plan.total // 2, plan.total - 2, plan.total - 1}
    if plan.tail is not None:
        edges |= {plan.tail - 1, plan.tail, plan.tail + 1}
    for first in sorted(e for e in edges if 0 <= e < plan.total):
        for last in sorted(e for e in edges if first <= e < plan.total):
            made = bytearray()
            for piece in plan.spans(first, last):
                if piece.data is not None:
                    made += piece.data
                elif piece.swap is not None:
                    last128 = source[piece.source : piece.source + finalform.TRAILER]
                    made += finalform.trailed(last128, piece.swap)[piece.skip :][: piece.size]
                elif plan.tail is not None and piece.at >= plan.tail:
                    ending = plan.ending()
                    assert ending is not None
                    made += ending[piece.at - plan.tail :][: piece.size]
                else:
                    made += source[piece.source : piece.source + piece.size]
            assert bytes(made) == output[first : last + 1], (first, last)


def test_what_a_plan_reads_before_the_first_byte_is_bounded() -> None:
    """A plan asks for a file's first part only - never for its audio - whatever cover or
    padding the file carries."""
    limits = {
        "mp3_plain": 4096, "mp3_id3": 16 * 1024, "mp3_xing": 4096, "flac_nopad": 1024,
        "flac_pad": 1024, "opus": 4096, "vorbis": 16 * 1024, "m4a_aac_end": 256,
        "m4a_alac_end": 256,
    }  # fmt: skip
    for name, limit in limits.items():
        source = audio_form(name).read_bytes()
        plan, needs = planned(source)
        # (With its audio's first bytes, read last: what tells one file from another.)
        assert sum(size for _, size in needs) <= limit + finalform.EVIDENCE, name
    # A cover is not read: its block is passed over by its stated size.
    source = audio_form("flac_pic").read_bytes()
    _, needs = planned(source)
    with_cover = FLAC(audio_form("flac_pic"))
    assert with_cover.pictures and sum(size for _, size in needs) < 1024 + finalform.EVIDENCE
    # A file whose index comes last states its size before that index is read.
    source = audio_form("m4a_aac_end").read_bytes()
    plan, needs = planned(source)
    assert plan.tail is not None and all(offset + size <= plan.tail for offset, size in needs)
    assert plan.total == len(source) + plan.room


@pytest.mark.parametrize("name", sorted(FINAL))
def test_what_is_kept_is_what_was_served(name: str, tmp_path: Path) -> None:
    source = audio_form(name).read_bytes()
    plan, _ = planned(source)
    served = written(tmp_path, "served", finalform.whole(plan, source), plan.kind)
    staged = tmp_path / f"staged.{plan.kind}"
    shutil.copyfile(served, staged)
    prepared = plan.prepared
    # (The row's tags are the ones it was served with: not a byte changes.)
    assert finalform.settled(staged, served, prepared, TAGS, None) == "as served"
    assert staged.read_bytes() == served.read_bytes()


@pytest.mark.parametrize("name", sorted(FINAL))
def test_changed_tags_go_into_the_tag_space_without_moving_audio(name: str, tmp_path: Path) -> None:
    source_path = audio_form(name)
    source = source_path.read_bytes()
    plan, _ = planned(source)
    output = finalform.whole(plan, source)
    served = written(tmp_path, "served", output, plan.kind)
    staged = tmp_path / f"staged.{plan.kind}"
    shutil.copyfile(served, staged)
    prepared = plan.prepared
    assert finalform.settled(staged, served, prepared, CHANGED, None) == "in its tag space"
    kept = staged.read_bytes()
    start, end = prepared.space
    assert len(kept) == len(output)
    assert kept[:start] == output[:start]
    tail = len(output) - 128 if name == "mp3_id3v1" else len(output)  # (its ID3v1 tag)
    assert kept[end:tail] == output[end:tail]
    assert kept[start:end] != output[start:end]
    today = tmp_path / f"today-{source_path.name}"
    shutil.copyfile(source_path, today)
    tagging.write_delivered(today, CHANGED)
    assert tagging.raw_tags(staged) == tagging.raw_tags(today)
    assert decoded(staged) == decoded(source_path)


def test_an_id3v1_tag_at_the_end_is_replaced_by_the_placeholders(tmp_path: Path) -> None:
    """A file's own ID3v1 tag would bring back tags the placeholder never had (readers
    merge the two): its 128 bytes are sent as an ID3v1 tag of the placeholder's values -
    the same length, nothing moved."""
    source_path = audio_form("mp3_id3v1")
    source = source_path.read_bytes()
    assert source[-128:-125] == b"TAG" and b"Old Title" in source[-128:]
    plan, _ = planned(source)
    output = finalform.whole(plan, source)
    assert len(output) == plan.total
    assert output[-128:-125] == b"TAG" and b"Old" not in output[-128:]
    assert b"Tone One" in output[-128:]
    assert output[plan.space[1] : -128] == source[len(source) - (plan.total - plan.space[1]) : -128]
    served = written(tmp_path, "served", output, "mp3")
    # Read with its ID3v1 tag too, as a reader that merges them does: nothing of the old.
    merged = ID3(served, load_v1=True)
    assert not any("Old" in str(frame) for frame in merged.values())
    assert decoded(served) == decoded(source_path)
    # A range that ends, or starts, within those 128 bytes gets them the same way.
    for first, last in ((plan.total - 200, plan.total - 60), (plan.total - 100, plan.total - 1)):
        made = bytearray()
        for piece in plan.spans(first, last):
            if piece.swap is not None:
                tail = finalform.trailed(source[piece.source : piece.source + 128], piece.swap)
                made += tail[piece.skip : piece.skip + piece.size]
            else:
                made += source[piece.source : piece.source + piece.size]
        assert bytes(made) == output[first : last + 1]
    # Kept as served; tags changed since go into both tags, the audio where it was.
    staged = tmp_path / "staged.mp3"
    shutil.copyfile(served, staged)
    prepared = plan.prepared
    assert prepared is not None
    assert finalform.settled(staged, served, prepared, TAGS, None) == "as served"
    assert finalform.settled(staged, served, prepared, CHANGED, None) == "in its tag space"
    kept = staged.read_bytes()
    assert len(kept) == len(output) and kept[-128:-125] == b"TAG"
    assert kept[prepared.space[1] : -128] == output[prepared.space[1] : -128]
    # A file without such a tag has its own last bytes: audio.
    plain = audio_form("mp3_plain").read_bytes()
    assert finalform.whole(planned(plain)[0], plain)[-128:] == plain[-128:]


def test_tags_that_need_more_than_the_tag_space_leave_the_served_copy(tmp_path: Path) -> None:
    source = audio_form("mp3_plain").read_bytes()
    plan, _ = planned(source)
    output = finalform.whole(plan, source)
    served = written(tmp_path, "served", output, "mp3")
    staged = tmp_path / "staged.mp3"
    shutil.copyfile(served, staged)
    huge = {**TAGS, "comment": ["x" * (2 * finalform.RESERVE)]}
    prepared = plan.prepared
    assert finalform.settled(staged, served, prepared, huge, None) is None
    assert staged.read_bytes() == output  # (as served again: tagged as any delivery is)


def test_a_flac_file_never_has_the_silent_placeholders_size(tmp_path: Path) -> None:
    source = audio_form("flac_pad").read_bytes()
    plain = planned(source)[0]
    avoiding = planned(source, silent=plain.total)[0]
    assert avoiding.total == plain.total + 1
    output = finalform.whole(avoiding, source)
    path = written(tmp_path, "one-more", output, "flac")
    assert decoded(path) == decoded(audio_form("flac_pad"))
    # Another size to avoid changes nothing.
    assert planned(source, silent=plain.total + 7)[0].total == plain.total
    # At keep time: a file that has that size after all is tagged as any delivery is.
    served = written(tmp_path, "served", finalform.whole(plain, source), "flac")
    staged = tmp_path / "staged.flac"
    shutil.copyfile(served, staged)
    prepared = plain.prepared
    assert finalform.settled(staged, served, prepared, TAGS, plain.total) is None


@pytest.mark.parametrize("name", UNCHANGED)
def test_other_formats_are_not_planned(name: str) -> None:
    source = audio_form(name).read_bytes()
    with pytest.raises(Unplanned):
        planned(source)


def test_a_fragmented_mp4_is_not_planned(tmp_path: Path) -> None:
    for held in (False, True):
        source = fragmented_mp4(tmp_path / f"fragments-{held}.m4a", 440, 3, held=held).read_bytes()
        with pytest.raises(Unplanned):
            planned(source)


def test_a_file_cut_short_or_not_audio_is_not_planned() -> None:
    for name in ("flac_pad", "m4a_aac_fast", "opus", "vorbis"):
        source = audio_form(name).read_bytes()
        with pytest.raises(Unplanned):
            planned(source[:40])
    with pytest.raises(Unplanned):
        planned(b"ID3\x04\x00\x00\x00\x00\x00\x0a" + bytes(10) + b"not audio at all" * 200)
    with pytest.raises(Unplanned):
        planned(b"plain text, no audio " * 100)


def test_a_tail_that_takes_no_tags_keeps_the_stated_size(tmp_path: Path) -> None:
    """An M4A whose index comes last is stated ``room`` bytes longer before that index is
    read; when it then takes no tags, the file keeps that size - with its own tags - and is
    kept as any delivery is, not as it was served."""
    source_path = audio_form("m4a_aac_end")
    source = source_path.read_bytes()
    plan, _ = planned(source)
    assert plan.tail is not None
    broken = bytearray(source)
    at = source.index(b"moov", plan.tail)
    broken[at : at + 4] = b"skip"  # (no index Mutagen can write into)
    plan_broken, _ = planned(bytes(broken))
    output = finalform.whole(plan_broken, bytes(broken))
    assert len(output) == plan_broken.total == len(source) + plan_broken.room
    assert output[: plan_broken.tail] == bytes(broken[: plan_broken.tail])
    # The keep is told nothing of it: it is tagged as any delivery is. (The file itself
    # would not tell: one whose own tags happened to name the track would pass for it.)
    assert plan_broken.tagged is False
    assert plan_broken.prepared is None and plan_broken.outcome.prepared is None
    # The intact file takes its tags in exactly that room - known once its tail is made.
    assert plan.tagged is None and plan.outcome.prepared is None
    output = finalform.whole(plan, source)
    assert len(output) == plan.total and plan.tagged is True
    assert plan.outcome.prepared == plan.prepared and plan.prepared is not None
    # (A tail weighs on the plans held from the start: what it may yet take is counted.)
    assert plan_broken.held >= len(source) - plan_broken.tail


def test_a_joined_file_is_tagged_whole_with_the_same_reserve(tmp_path: Path) -> None:
    for name, kind in (("flac_pad", "flac"), ("mp3_xing", "mp3"), ("m4a_aac_fast", "m4a")):
        path = tmp_path / f"joined.{kind}"
        shutil.copyfile(audio_form(name), path)
        prepared = finalform.tagged_whole(path, RECIPE)
        assert prepared is not None and prepared.kind == kind
        today = tmp_path / f"today.{kind}"
        shutil.copyfile(audio_form(name), today)
        tagging.write_delivered(today, TAGS)
        assert tagging.raw_tags(path) == tagging.raw_tags(today)
        served = path.read_bytes()
        staged = tmp_path / f"staged.{kind}"
        shutil.copyfile(path, staged)
        assert finalform.settled(staged, path, prepared, CHANGED, None) == "in its tag space"
        kept = staged.read_bytes()
        start, end = prepared.space
        assert len(kept) == len(served) and kept[end:] == served[end:]
        assert kept[:start] == served[:start]
    other = tmp_path / "joined.wav"
    shutil.copyfile(audio_form("wav"), other)
    assert finalform.tagged_whole(other, RECIPE) is None


# --- a source whose size is not told -----------------------------------------------------


@pytest.mark.parametrize("name", sorted(FINAL))
def test_a_source_of_a_size_not_told_gives_the_same_file(name: str) -> None:
    """Where only a file's first part is rewritten, its plan needs no size: the output is
    the same bytes, its own size known when the source ends. An M4A whose index comes last
    cannot be stated a size so, and is not planned."""
    source = audio_form(name).read_bytes()
    known, _ = planned(source)
    if known.tail is not None:
        with pytest.raises(Unplanned):
            planned(source, sized=False)
        return
    unsized, _ = planned(source, sized=False)
    assert unsized.total is None and unsized.source_total is None
    assert unsized.digest == known.digest  # (the same output: told as one)
    assert finalform.whole(unsized, source) == finalform.whole(known, source)
    assert unsized.prepared == known.prepared


@pytest.mark.parametrize("name", sorted(FINAL))
def test_no_plan_adds_more_than_the_bound_says(name: str) -> None:
    """A byte of the audio lies in the source at most ``added_bound`` before its place in
    the output: what a request that starts mid-file asks the add-on for at once."""
    source = audio_form(name).read_bytes()
    for recipe in (RECIPE, Recipe(json.dumps(CHANGED))):
        plan, _ = planned(source, recipe)
        bound = finalform.added_bound(recipe)
        for piece in plan.pieces:
            if piece.data is None:
                assert piece.at - piece.source <= bound, (name, piece.at - piece.source, bound)
        assert plan.total - len(source) <= bound


# --- checked without the planner ---------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["mp3_id3", "mp3_id3v1", "mp3_xing", "flac_pic", "flac_pad", "m4a_aac_fast"]
)
def test_the_output_is_what_mutagen_writes_into_the_whole_file(name: str, tmp_path: Path) -> None:
    """The expected bytes made without the planner: the whole source file, tagged in place
    by Mutagen with the same tags and the padding stated. A plan that mapped a byte wrong,
    or fell back to the file as it is, cannot agree with it."""
    source_path = audio_form(name)
    source = source_path.read_bytes()
    whole = tmp_path / f"whole{source_path.suffix}"
    shutil.copyfile(source_path, whole)
    comments = {k: v for k, v in TAGS.items() if k != tagging.MARKER_SILENCE}
    tagging.write_delivered(whole, comments, padding=lambda info: finalform.RESERVE)
    plan, _ = planned(source)
    assert finalform.whole(plan, source) == whole.read_bytes()
    assert whole.read_bytes() != source


def _pages(data: bytes) -> list[OggPage]:
    import io

    held, pages = io.BytesIO(data), []
    while held.tell() < len(data):
        pages.append(OggPage(held))
    return pages


@pytest.mark.parametrize("name", ["opus", "vorbis"])
def test_an_ogg_files_header_is_written_on_the_pages_it_had(name: str, tmp_path: Path) -> None:
    """Checked page by page, without the planner: as many header pages as before (so no
    audio page is numbered anew, and each is the source's own, byte for byte), every page's
    checksum right as written, and the header pages' positions as the codec has them -
    zero on a Vorbis header page whatever it holds; on an Opus page that no packet ends
    on, none (-1)."""
    source_path = audio_form(name)
    source = source_path.read_bytes()
    before = _pages(source)
    for tags in (TAGS, CHANGED, {**TAGS, "comment": ["x" * 40_000]}):
        plan, _ = planned(source, Recipe(json.dumps(tags)))
        output = finalform.whole(plan, source)
        after = _pages(output)
        assert len(after) == len(before)
        headers = sum(1 for page in before if page.position <= 0 and before.index(page) < 8)
        audio = len(output) - plan.space[1]
        assert output[-audio:] == source[-audio:]  # (every audio page as it was)
        at = 0
        for number, page in enumerate(after):
            raw = page.write()
            assert output[at : at + len(raw)] == raw  # (its checksum is the one written)
            at += len(raw)
            assert page.sequence == number and page.serial == before[0].serial
        packets = OggPage.to_packets(after[: len(after) - _audio_pages(before)])
        for page in after[1 : len(after) - _audio_pages(before)]:
            if name == "vorbis":
                assert page.position == 0
            else:
                assert page.position == (0 if page.complete or len(page.packets) > 1 else -1)
        assert headers and packets
        path = written(tmp_path, f"{name}-{len(json.dumps(tags))}", output, plan.kind)
        assert decoded(path) == decoded(source_path)
        wanted = {k: v for k, v in tags.items() if k != tagging.MARKER_SILENCE}
        today = tmp_path / f"today-{len(json.dumps(tags))}{source_path.suffix}"
        shutil.copyfile(source_path, today)
        tagging.write_delivered(today, wanted)
        assert tagging.raw_tags(path) == tagging.raw_tags(today)


def _audio_pages(pages: list[OggPage]) -> int:
    """How many of ``pages`` come after the header packets (2 for Opus, 3 for Vorbis)."""
    wanted = 2 if pages[0].packets[0].startswith(b"OpusHead") else 3
    done = 0
    for index, page in enumerate(pages):
        done += len(page.packets) - (0 if page.complete else 1)
        if done >= wanted:
            return len(pages) - index - 1
    return 0


def test_tags_too_long_for_an_ogg_files_header_pages_are_not_planned() -> None:
    """An Ogg page holds 65,025 bytes at most: tags that need more pages than the header
    has would number every audio page anew, and are written when the song is kept."""
    source = audio_form("opus").read_bytes()
    count = len(_pages(source)) - _audio_pages(_pages(source)) - 1
    too_long = {**TAGS, "comment": ["x" * (255 * 255 * count + 1)]}
    with pytest.raises(Unplanned):
        planned(source, Recipe(json.dumps(too_long)))


# --- found by the second reviews --------------------------------------------------------------


@pytest.mark.parametrize("name", ["mp3_id3", "mp3_id3v1", "flac_pad", "m4a_aac_fast", "opus"])
def test_a_plan_made_without_a_size_keeps_its_choices_when_the_size_is_told(name: str) -> None:
    """A file sent without a size, then asked for by a range whose answer tells it: the
    plan is the same one, completed (``sized``) - also for a FLAC file whose output has the
    silent placeholder's size, which a plan made with the size at hand would have avoided
    by a byte: what was sent of the file joins what is sent now. (The keep's own check
    settles that case.)"""
    source = audio_form(name).read_bytes()
    unsized, _ = planned(source, sized=False)
    output = finalform.whole(unsized, source)
    later = finalform.sized(unsized, len(source))
    assert later.total == len(output) and later.digest == unsized.digest
    assert finalform.whole(later, source) == output
    assert later.space == unsized.space
    if name == "flac_pad":
        avoiding, _ = planned(source, silent=len(output))
        assert avoiding.total == len(output) + 1  # (what a fresh plan would have done)


def test_audio_that_shares_the_last_header_page_stays_on_it(tmp_path: Path) -> None:
    """An Ogg Vorbis file whose first audio packets are on the page its last header ends
    on: that page is written with the new comments before them, the audio's packets and
    the page's position as they were, and every later page is the source's own."""
    plain_path = audio_form("vorbis")
    plain = plain_path.read_bytes()
    pages = _pages(plain)
    headers = len(pages) - _audio_pages(pages)
    last, first_audio = pages[headers - 1], pages[headers]
    assert len(last.packets) + len(first_audio.packets) < 200
    shared = OggPage()
    shared.serial, shared.sequence = last.serial, last.sequence
    shared.continued, shared.complete = last.continued, first_audio.complete
    shared.position = first_audio.position
    shared.packets = [*last.packets, *first_audio.packets]
    source = bytearray()
    for index, page in enumerate(pages):
        if index == headers - 1:
            source += shared.write()
        elif index == headers:
            continue
        else:
            if index > headers:
                page.sequence -= 1
            source += page.write()
    source_path = written(tmp_path, "shared", bytes(source), "ogg")
    assert decoded(source_path) == decoded(plain_path)
    plan, _ = planned(bytes(source))
    output = finalform.whole(plan, bytes(source))
    path = written(tmp_path, "formed", output, "ogg")
    assert decoded(path) == decoded(plain_path)
    after = _pages(output)
    assert len(after) == len(pages) - 1
    remade = after[headers - 1]
    assert remade.position == first_audio.position and remade.complete == first_audio.complete
    assert remade.packets[-len(first_audio.packets) :] == first_audio.packets
    audio = len(output) - plan.space[1]
    assert output[-audio:] == bytes(source)[-audio:]
    wanted = {k: v for k, v in TAGS.items() if k != tagging.MARKER_SILENCE}
    today = tmp_path / "today.ogg"
    shutil.copyfile(plain_path, today)
    tagging.write_delivered(today, wanted)
    assert tagging.raw_tags(path) == tagging.raw_tags(today)


def test_a_plan_tells_what_it_takes_out_of_the_file() -> None:
    """A tag or a cover of the file's own that goes moves the audio's place in the source
    further on: the plan says by how much as soon as it knows (``SKIPPED``)."""
    plain = audio_form("flac_pad").read_bytes()
    cover = bytes(300 * 1024)
    picture = bytes([6]) + len(cover).to_bytes(3, "big") + cover
    source = plain[:42] + picture + plain[42:]
    told: list[int] = []
    steps = finalform.planning(len(source), RECIPE)
    need = next(steps)
    try:
        while True:
            if need[0] == finalform.SKIPPED:
                told.append(need[1])
                need = steps.send(b"")
            elif need == finalform.SILENT:
                need = steps.send(b"")
            else:
                need = steps.send(source[need[0] : need[0] + need[1]])
    except StopIteration:
        pass
    assert len(picture) in told


# --- an MP4's index, without the tags and cover it had ---------------------------------------


def driven(source: bytes, recipe: Recipe = RECIPE) -> tuple[Plan, list[tuple[int, int]], list[int]]:
    """The plan for ``source``, the spans it read, and what it told it passes over."""
    needs: list[tuple[int, int]] = []
    told: list[int] = []
    steps = finalform.planning(len(source), recipe)
    need = next(steps)
    try:
        while True:
            if need[0] == finalform.SKIPPED:
                told.append(need[1])
                need = steps.send(b"")
            elif need == finalform.SILENT:
                need = steps.send(b"")
            else:
                needs.append(need)
                need = steps.send(source[need[0] : need[0] + need[1]])
    except StopIteration as done:
        plan: Plan = done.value
        return plan, needs, told


def box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def boxes(data: bytes, start: int = 0, end: int | None = None) -> list[tuple[bytes, int, int]]:
    """The MP4 boxes of ``data`` between ``start`` and ``end``: (type, where it starts,
    where it ends) each."""
    found = []
    at, end = start, len(data) if end is None else end
    while at + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, at)
        found.append((kind, at, at + size))
        at += size
    return found


def index_of(data: bytes) -> tuple[int, int]:
    return next((at, end) for kind, at, end in boxes(data) if kind == b"moov")


def rebuilt(data: bytes, change: Callable[[bytes, bytes], bytes | None], shift: int = 0) -> bytes:
    """``data`` (boxes) with every box's payload as ``change(type, payload)`` makes it
    (None: as it is; the boxes inside a ``moov`` and its tracks are walked), and every
    chunk offset moved by ``shift``."""
    out = b""
    for kind, at, end in boxes(data):
        payload = data[at + 8 : end]
        if kind in (b"moov", b"trak", b"mdia", b"minf", b"stbl"):
            payload = rebuilt(payload, change, shift)
        if kind == b"stco" and shift:
            entries = struct.iter_unpack(">I", payload[8:])
            payload = payload[:8] + b"".join(struct.pack(">I", o + shift) for (o,) in entries)
        changed = change(kind, payload)
        out += box(kind, payload) if changed is None else changed
    return out


def with_m4a_cover(tmp_path: Path, size: int, name: str = "m4a_aac_fast") -> bytes:
    """An M4A whose index comes first and holds a cover of ``size`` bytes."""
    path = tmp_path / f"cover-{size}.m4a"
    shutil.copyfile(audio_form(name), path)
    tagged = MP4(path)
    image = cover_image().read_bytes()  # (a picture a decoder reads, made as long as asked)
    cover = image + (bytes(range(256)) * (size // 256 + 1))[: size - len(image)]
    tagged["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
    tagged.save()
    return path.read_bytes()


def test_an_m4a_files_own_tags_and_cover_are_not_read(tmp_path: Path) -> None:
    """The tag container of an index that comes first (``udta/meta`` - the file's own
    tags, its cover) is replaced, and none of it is read: the plan reads the boxes of the
    index and of its ``udta`` one by one, passes that one over by its stated size (and
    says so), and writes the tags into an index without it. The audio is the source's,
    found where the index says."""
    plain_path = audio_form("m4a_aac_fast")
    source = with_m4a_cover(tmp_path, 1024 * 1024)
    start, end = index_of(source)
    kind, at, stop = boxes(source, start + 8, end)[-1]
    assert kind == b"udta" and stop - at > 1024 * 1024  # (its last box: the cover is in it)
    meta = boxes(source, at + 8, stop)
    assert [k for k, _, _ in meta] == [b"meta"]  # (its one box: the tags and the cover)
    plan, needs, told = driven(source)
    assert told == [stop - at - 8]
    assert all(offset + size <= at + 24 or offset >= stop for offset, size in needs), needs
    assert sum(size for _, size in needs) < 2 * (at - start) + 8 * 1024
    output = finalform.whole(plan, source)
    assert plan.total == len(output) < len(source) - 1024 * 1024 + 16 * 1024
    path = written(tmp_path, "formed", output, "m4a")
    assert decoded(path) == decoded(plain_path)
    tags = MP4(path).tags
    assert tags is not None and tags["©nam"] == ["Tone One"] and "covr" not in tags
    # It is the file Mutagen makes of the same source without its cover: byte for byte.
    whole = tmp_path / "whole.m4a"
    shutil.copyfile(plain_path, whole)
    comments = {k: v for k, v in TAGS.items() if k != tagging.MARKER_SILENCE}
    tagging.write_delivered(whole, comments, padding=lambda info: finalform.RESERVE)
    assert output == whole.read_bytes()
    # Changed tags still go into its tag space, the audio where it was.
    served = written(tmp_path, "served", output, "m4a")
    staged = written(tmp_path, "staged", output, "m4a")
    changed = {k: v for k, v in CHANGED.items() if k != tagging.MARKER_SILENCE}
    assert plan.prepared is not None
    assert finalform.settled(staged, served, plan.prepared, changed, None) == "in its tag space"
    assert decoded(staged) == decoded(plain_path)


def test_an_m4a_index_with_its_tags_in_the_middle_is_read_past_them(tmp_path: Path) -> None:
    """A ``udta`` box that is not the last one of its index: what follows its tag
    container is read by one read past it, and the ``udta`` stays where it was."""
    plain_path = audio_form("m4a_aac_fast")
    covered = with_m4a_cover(tmp_path, 300 * 1024)
    start, end = index_of(covered)
    inside = boxes(covered, start + 8, end)
    assert [kind for kind, _, _ in inside] == [b"mvhd", b"trak", b"udta"]
    parts = {kind: covered[at:stop] for kind, at, stop in inside}
    moved = parts[b"mvhd"] + parts[b"udta"] + parts[b"trak"]  # (the same size: no offset moves)
    source = covered[: start + 8] + moved + covered[end:]
    source_path = written(tmp_path, "middle", source, "m4a")
    assert decoded(source_path) == decoded(plain_path)
    plan, needs, told = driven(source)
    assert told == [len(parts[b"udta"]) - 8]
    udta = start + 8 + len(parts[b"mvhd"])
    assert all(
        offset + size <= udta + 24 or offset >= udta + len(parts[b"udta"]) for offset, size in needs
    )
    output = finalform.whole(plan, source)
    path = written(tmp_path, "formed", output, "m4a")
    assert decoded(path) == decoded(plain_path)
    made = index_of(output)
    assert [kind for kind, _, _ in boxes(output, made[0] + 8, made[1])] == [
        b"mvhd", b"udta", b"trak"
    ]  # fmt: skip
    assert (MP4(path).tags or {})["©nam"] == ["Tone One"]


def test_an_m4a_index_without_tags_or_with_wide_offsets_is_written_the_same_way(
    tmp_path: Path,
) -> None:
    """An index that has no ``udta`` box gets one, as its last box; one whose chunk
    offsets are 64 bits wide (``co64``), and that holds a box Shijhon does not know, keeps
    both. Offsets that would not fit their table are no file to write."""
    plain_path = audio_form("m4a_aac_fast")
    plain = plain_path.read_bytes()
    start, end = index_of(plain)
    udta = next((at, stop) for kind, at, stop in boxes(plain, start + 8, end) if kind == b"udta")
    gone = udta[1] - udta[0]
    bare = rebuilt(plain, lambda kind, payload: b"" if kind == b"udta" else None, -gone)
    assert len(bare) == len(plain) - gone and b"udta" not in bare[: end - gone]
    assert decoded(written(tmp_path, "bare", bare, "m4a")) == decoded(plain_path)
    plan, _, told = driven(bare)
    assert told == []
    output = finalform.whole(plan, bare)
    path = written(tmp_path, "formed-bare", output, "m4a")
    assert decoded(path) == decoded(plain_path)
    made = index_of(output)
    assert boxes(output, made[0] + 8, made[1])[-1][0] == b"udta"
    assert (MP4(path).tags or {})["©nam"] == ["Tone One"]

    private = box(b"uuid", bytes(range(16)) + b"an invented private box")

    def wide(kind: bytes, payload: bytes, by: int = 0) -> bytes | None:
        if kind == b"stco":
            entries = struct.iter_unpack(">I", payload[8:])
            return box(
                b"co64", payload[:8] + b"".join(struct.pack(">Q", o + by) for (o,) in entries)
            )
        return box(kind, payload + private) if kind == b"moov" else None

    grown = len(rebuilt(plain, wide)) - len(plain)
    source = rebuilt(plain, lambda kind, payload: wide(kind, payload, grown))
    assert decoded(written(tmp_path, "wide", source, "m4a")) == decoded(plain_path)
    plan, _, _ = driven(source)
    output = finalform.whole(plan, source)
    path = written(tmp_path, "formed-wide", output, "m4a")
    assert decoded(path) == decoded(plain_path)
    assert private in output and b"co64" in output
    assert (MP4(path).tags or {})["©nam"] == ["Tone One"]
    # An offset inside the tags that go: no audio Shijhon can place.
    inside = rebuilt(plain, lambda kind, payload: None, udta[0] + 12 - _first_chunk(plain))
    with pytest.raises(Unplanned):
        planned(inside)


def _first_chunk(data: bytes) -> int:
    at = data.index(b"stco") + 12
    return int.from_bytes(data[at : at + 4], "big")


def not_rewritable(source: bytes) -> bytes:
    """An M4A whose index comes last, with a box in that index that says fragments may
    follow (``mvex``): a file that plays, and one whose index Shijhon does not write
    into."""
    start, end = index_of(source)
    assert end == len(source)
    trex = box(b"trex", bytes(4) + struct.pack(">IIIII", 1, 1, 0, 0, 0))
    mvex = box(b"mvex", trex)
    size = end - start + len(mvex)
    return source[:start] + struct.pack(">I", size) + source[start + 4 : end] + mvex


def test_an_index_that_comes_last_and_cannot_be_written_settles_one_file(tmp_path: Path) -> None:
    """A file that plays, whose index after the audio takes no tags: what its output is
    - the source's own last part, and padding up to the size stated - is one file for
    every request, known as soon as that part was read; the keep is told nothing of it."""
    plain_path = audio_form("m4a_aac_end")
    source = not_rewritable(plain_path.read_bytes())
    source_path = written(tmp_path, "mvex", source, "m4a")
    assert decoded(source_path) == decoded(plain_path)
    plan, needs, _ = driven(source)
    assert plan.tail is not None and plan.tagged is None
    assert all(offset + size <= plan.tail for offset, size in needs)  # (lazy: not read yet)
    ending = plan.ending(source[plan.tail :])
    assert ending is not None and plan.tagged is False and plan.outcome.prepared is None
    assert ending[: len(source) - plan.tail] == source[plan.tail :]
    output = finalform.whole(plan, source)
    assert len(output) == plan.total == len(source) + plan.room
    path = written(tmp_path, "formed", output, "m4a")
    assert decoded(path) == decoded(plain_path)
    again, _, _ = driven(source)
    assert finalform.whole(again, source) == output and again.digest == plan.digest


def test_a_short_clips_last_page_still_ends_its_stream(tmp_path: Path) -> None:
    """An Ogg Vorbis clip so short that all its audio shares the page its last header
    ends on: that page ends the stream, and the page written in its place says so too."""
    plain_path = audio_form("vorbis", 440, 0.5)
    pages = _pages(plain_path.read_bytes())
    assert len(pages) == 3 and pages[-1].last
    shared, audio = pages[1], pages[2]
    shared.packets = [*shared.packets, *audio.packets]
    shared.last, shared.position, shared.complete = True, audio.position, audio.complete
    source = pages[0].write() + shared.write()
    source_path = written(tmp_path, "short", source, "ogg")
    assert decoded(source_path) == decoded(plain_path)
    plan, _ = planned(source)
    output = finalform.whole(plan, source)
    after = _pages(output)
    assert len(after) == 2 and after[-1].last and not after[0].last
    assert after[-1].position == audio.position
    path = written(tmp_path, "formed", output, "ogg")
    assert decoded(path) == decoded(plain_path)
    assert OggVorbis(path).info.length == pytest.approx(OggVorbis(source_path).info.length)
    # A stream that goes on keeps its last header page open, as before.
    longer = audio_form("vorbis").read_bytes()
    made = _pages(finalform.whole(planned(longer)[0], longer))
    assert not any(page.last for page in made[:-1]) and made[-1].last


@pytest.mark.parametrize("name", ["opus", "vorbis"])
def test_a_conforming_ogg_file_takes_the_placeholders_tags_on_the_pages_it_has(name: str) -> None:
    """Vorbis I and Ogg Opus have the first audio packet begin a fresh page: a
    conforming file's header pages hold headers only, and the comments have all the room
    those pages leave - tens of kilobytes on one page, far more than a placeholder's
    tags. (Audio on a header page is no conforming file: it is written when it fits, and
    served as it is when the page has no lacing value left.)"""
    source = audio_form(name).read_bytes()
    pages = _pages(source)
    headers = len(pages) - _audio_pages(pages)
    setup = sum(len(packet) // 255 + 1 for page in pages[1:headers] for packet in page.packets[1:])
    room = 255 * (255 * (headers - 1) - setup) - 1  # (what the comments may take)
    assert room > 40_000
    for size in (1_000, 8_000, 30_000):
        long = {**TAGS, "comment": ["x" * size]}
        plan, _ = planned(source, Recipe(json.dumps(long)))
        made = _pages(finalform.whole(plan, source))
        assert len(made) == len(pages)  # (no page more: every later page is the source's)


def test_a_plan_says_what_it_was_made_from() -> None:
    """Two files of one size and one layout whose audio differs give plans that say so
    (``Plan.head``: what the plan read, with the audio's first bytes), whatever drives
    the plan; the same file gives the same, with its size told or not."""
    one = audio_form("mp3_plain", 440).read_bytes()
    other = audio_form("mp3_plain", 550).read_bytes()
    assert len(one) == len(other) and one != other
    first, second = planned(one)[0], planned(other)[0]
    assert first.digest == second.digest and first.total == second.total  # (the same layout)
    assert first.head and second.head and first.head != second.head
    assert planned(one)[0].head == first.head == planned(one, sized=False)[0].head
    assert finalform.sized(planned(one, sized=False)[0], len(one)).head == first.head
    # The audio's first bytes are part of it, also behind an index that comes last.
    rear = audio_form("m4a_aac_end").read_bytes()
    plan, needs = planned(rear)
    start = finalform.audio_start(plan)
    assert (start, finalform.EVIDENCE) in needs and rear[start - 8 : start - 4] != b"moov"
    changed = bytearray(rear)
    changed[start + 100] ^= 0xFF
    assert planned(bytes(changed))[0].head != plan.head


# --- the user data an index keeps, and where its audio starts ------------------------------


def chapter_box(tmp_path: Path) -> bytes:
    """A chapter list (``udta/chpl``) of one chapter, "Intro", as FFmpeg writes one."""
    listed = tmp_path / "chapters.txt"
    listed.write_text(";FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=500\ntitle=Intro\n")
    made = tmp_path / "chapters.m4a"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", str(audio_form("m4a_aac_fast")),
         "-i", str(listed), "-map", "0:a", "-map_chapters", "1", "-c:a", "copy",
         "-movflags", "+faststart", str(made)], check=True,
    )  # fmt: skip
    data = made.read_bytes()
    start, end = index_of(data)
    udta = next((at, stop) for kind, at, stop in boxes(data, start + 8, end) if kind == b"udta")
    return next(
        data[at:stop] for kind, at, stop in boxes(data, udta[0] + 8, udta[1]) if kind == b"chpl"
    )


def chapters_of(path: Path) -> tuple[list[str], str]:
    """The chapter titles Mutagen reads, and what ffprobe reads."""
    titles = [chapter.title for chapter in MP4(path).chapters or []]
    probed = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "chapter_tags=title", "-of", "csv=p=0",
         str(path)], capture_output=True, text=True, check=True,
    ).stdout.strip()  # fmt: skip
    return titles, probed


@pytest.mark.parametrize("where", ["after", "before"])
def test_an_m4a_keeps_its_chapters_and_other_user_data(tmp_path: Path, where: str) -> None:
    """Only the tag container of an index's ``udta`` goes (its ``meta``: the file's own
    tags and cover). A chapter list beside it stays byte for byte, before it or after it -
    one after it read by one read past the tag container, whose cover is never read -,
    and the sizes and the chunk offsets are moved by what was taken out."""
    plain_path = audio_form("m4a_aac_fast")
    covered = with_m4a_cover(tmp_path, 300 * 1024)
    chapters = chapter_box(tmp_path)

    def add(kind: bytes, payload: bytes) -> bytes | None:
        if kind != b"udta":
            return None
        return box(kind, payload + chapters if where == "after" else chapters + payload)

    source = rebuilt(covered, add, len(chapters))
    source_path = written(tmp_path, "chaptered", source, "m4a")
    assert decoded(source_path) == decoded(plain_path)
    assert chapters_of(source_path) == (["Intro"], "Intro")
    start, end = index_of(source)
    udta = next((at, stop) for kind, at, stop in boxes(source, start + 8, end) if kind == b"udta")
    meta = next(
        (at, stop) for kind, at, stop in boxes(source, udta[0] + 8, udta[1]) if kind == b"meta"
    )
    plan, needs, told = driven(source)
    assert told == [meta[1] - meta[0]]
    assert all(offset + size <= meta[0] + 16 or offset >= meta[1] for offset, size in needs)
    output = finalform.whole(plan, source)
    assert chapters in output
    path = written(tmp_path, "formed", output, "m4a")
    assert chapters_of(path) == (["Intro"], "Intro")
    assert decoded(path) == decoded(plain_path)
    tags = MP4(path).tags
    assert tags is not None and tags["©nam"] == ["Tone One"] and "covr" not in tags
    # Tags changed since go into its tag space, the chapters and the audio where they were.
    served = written(tmp_path, "served", output, "m4a")
    staged = written(tmp_path, "staged", output, "m4a")
    changed = {k: v for k, v in CHANGED.items() if k != tagging.MARKER_SILENCE}
    assert plan.prepared is not None
    assert finalform.settled(staged, served, plan.prepared, changed, None) == "in its tag space"
    assert chapters_of(staged)[0] == ["Intro"] and decoded(staged) == decoded(plain_path)


def test_an_m4a_s_audio_evidence_starts_at_its_first_chunk(tmp_path: Path) -> None:
    """Boxes between an index and its media (a ``free`` box of 8 KiB) pass through as they
    are, and what tells the file from another is read from its sound track's first chunk:
    two files that differ only in their first audio bytes give two plans that say so."""
    plain = audio_form("m4a_aac_fast").read_bytes()
    gap = box(b"free", bytes(8192))
    shifted = rebuilt(plain, lambda kind, payload: None, len(gap))
    _, end = index_of(shifted)
    source = shifted[:end] + gap + shifted[end:]
    mdat = next(at for kind, at, _ in boxes(source) if kind == b"mdat")
    assert decoded(written(tmp_path, "gap", source, "m4a")) == decoded(audio_form("m4a_aac_fast"))
    plan, needs, _ = driven(source)
    assert finalform.audio_start(plan) == mdat + 8 == _first_chunk(source)
    assert (mdat + 8, finalform.EVIDENCE) in needs
    output = finalform.whole(plan, source)
    assert gap in output
    assert decoded(written(tmp_path, "formed", output, "m4a")) == decoded(
        audio_form("m4a_aac_fast")
    )
    flipped = bytearray(source)
    flipped[mdat + 8 + 744] ^= 0x01
    assert driven(bytes(flipped))[0].head != plan.head
    # An index whose chunks lie elsewhere than its media is no file to plan.
    elsewhere = rebuilt(source, lambda kind, payload: None, -len(gap) - 64)
    with pytest.raises(Unplanned):
        planned(elsewhere)


def _first_chunk(data: bytes) -> int:
    at = data.index(b"stco") + 12
    return int.from_bytes(data[at : at + 4], "big")


def test_an_mp3_s_audio_evidence_starts_at_its_first_frame() -> None:
    """Zeros between an MP3's tag and its first frame are passed on as they are; what
    tells the file from another is read from the first frame."""
    plain = audio_form("mp3_id3").read_bytes()
    size = (plain[6] << 21) | (plain[7] << 14) | (plain[8] << 7) | plain[9]
    tag_end = 10 + size
    source = plain[:tag_end] + bytes(3000) + plain[tag_end:]
    plan, needs = planned(source)
    assert finalform.audio_start(plan) == tag_end + 3000
    assert (tag_end + 3000, finalform.EVIDENCE) in needs
    assert finalform.whole(plan, source).endswith(bytes(3000) + plain[tag_end:])
    flipped = bytearray(source)
    flipped[tag_end + 3000 + 2000] ^= 0x01
    assert planned(bytes(flipped))[0].head != plan.head


def test_a_flac_file_s_padding_can_be_given_and_is_told() -> None:
    """A play that goes on has its FLAC file made with the padding it began with: given,
    it is used as it is - the silent placeholder's size is not asked - and every plan
    says which padding it has, also one completed once its size is told."""
    source = audio_form("flac_pad").read_bytes()
    chosen, _ = planned(source)
    assert chosen.padding == finalform.RESERVE
    bumped, _ = planned(source, silent=chosen.total)  # (the silent placeholder's size)
    assert bumped.padding == finalform.RESERVE + 1 and bumped.total == chosen.total + 1
    asked: list[object] = []
    steps = finalform.planning(len(source), RECIPE, finalform.RESERVE)
    need = next(steps)
    try:
        while True:
            asked.append(need)
            need = steps.send(b"" if need[0] < 0 else source[need[0] : need[0] + need[1]])
    except StopIteration as done:
        given: Plan = done.value
    assert finalform.SILENT not in asked
    assert given.padding == finalform.RESERVE and given.digest == chosen.digest
    unsized, _ = planned(source, sized=False)
    assert unsized.padding == finalform.RESERVE
    assert finalform.sized(unsized, len(source)).padding == finalform.RESERVE
    assert planned(audio_form("mp3_id3").read_bytes())[0].padding is None
