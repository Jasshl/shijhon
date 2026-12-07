"""Tags for placeholders, following how Navidrome 0.65.0 reads them.

Navidrome maps every tag through ``resources/mappings.yaml``: for each tag it collects the
values of *all* aliases present in the file, in the order the aliases are listed, splits
and de-duplicates them. Its album ID is built from the first value of
``musicbrainz_albumid``, or else from the album artist, ``album``, ``albumversion`` and
``releasedate``.

So a placeholder that completes an owned album copies the owned file's album-level tags
as Navidrome sees them: for each tag, the merged values of all its aliases, written under
one Vorbis key. Nothing the owned file lacks is added (no release type, no images). Track
data (title, artists, numbers, ISRC) comes from the catalog. The mandatory check after
the scan (the album did not split) remains the final authority.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import mutagen
from mutagen.aiff import AIFF
from mutagen.dsf import DSF
from mutagen.flac import FLAC
from mutagen.id3 import COMM, ID3, TXXX, WCOP, Frames
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4FreeForm
from mutagen.oggflac import OggFLAC
from mutagen.oggopus import OggOpus
from mutagen.oggspeex import OggSpeex
from mutagen.oggvorbis import OggVorbis
from mutagen.trueaudio import TrueAudio
from mutagen.wave import WAVE

from shijhon.catalog.model import (
    CatalogRef,
    CatalogRelease,
    CatalogTrack,
    ReleaseKind,
    license_tags,
    link,
)
from shijhon.matching.normalize import credit_names, credited_names, features_in_title

Tags = dict[str, list[str]]

# Album-level tags Shijhon copies: logical name -> Navidrome 0.65.0 aliases, in order.
ALBUM_TAGS: dict[str, tuple[str, ...]] = {
    "album": ("talb", "album", "©alb", "wm/albumtitle", "iprd"),
    "albumsort": ("tsoa", "albumsort", "soal", "wm/albumsortorder"),
    "albumartist": (
        "tpe2", "albumartist", "album artist", "album_artist", "aart", "wm/albumartist",
    ),
    "albumartistsort": (
        "tso2", "txxx:albumartistsort", "albumartistsort", "soaa", "wm/albumartistsortorder",
    ),
    "albumartists": ("txxx:album artists", "albumartists"),
    "albumartistssort": ("albumartistssort",),
    "albumversion": ("albumversion", "musicbrainz_albumcomment", "musicbrainz album comment"),
    "releasedate": ("tdrl", "releasedate", "©day", "wm/year", "year"),
    "recordingdate": ("tdrc", "date", "recordingdate", "icrd", "record date"),
    "originaldate": (
        "tdor", "originaldate", "----:com.apple.itunes:originaldate", "wm/originalreleasetime",
        "tory", "originalyear", "----:com.apple.itunes:originalyear",
        "wm/originalreleaseyear", "origyear", "----:com.apple.itunes:origyear",
    ),
    "musicbrainz_albumid": (
        "txxx:musicbrainz album id", "musicbrainz_albumid", "musicbrainz album id",
        "----:com.apple.itunes:musicbrainz album id", "musicbrainz/album id",
    ),
    "musicbrainz_albumartistid": (
        "txxx:musicbrainz album artist id", "musicbrainz_albumartistid",
        "musicbrainz album artist id", "----:com.apple.itunes:musicbrainz album artist id",
        "musicbrainz/album artist id",
    ),
    "musicbrainz_releasegroupid": (
        "txxx:musicbrainz release group id", "musicbrainz_releasegroupid",
        "----:com.apple.itunes:musicbrainz release group id", "musicbrainz/release group id",
    ),
    "compilation": ("tcmp", "compilation", "cpil", "wm/iscompilation"),
    "releasetype": (
        "txxx:musicbrainz album type", "releasetype", "musicbrainz_albumtype",
        "----:com.apple.itunes:musicbrainz album type", "musicbrainz/album type",
    ),
    "genre": ("tcon", "genre", "©gen", "wm/genre", "ignr"),
    "mood": ("tmoo", "mood", "----:com.apple.itunes:mood", "wm/mood"),
    "disctotal": ("disctotal", "totaldiscs"),
    "tracktotal": ("tracktotal", "totaltracks"),
    "catalognumber": (
        "txxx:catalognumber", "catalognumber", "----:com.apple.itunes:catalognumber",
        "wm/catalogno",
    ),
    "recordlabel": (
        "tpub", "label", "publisher", "----:com.apple.itunes:label", "wm/publisher",
        "organization",
    ),
    "releasecountry": (
        "txxx:musicbrainz album release country", "releasecountry",
        "----:com.apple.itunes:musicbrainz album release country",
        "musicbrainz/album release country", "icnt",
    ),
    "releasestatus": (
        "txxx:musicbrainz album status", "releasestatus", "musicbrainz_albumstatus",
        "----:com.apple.itunes:musicbrainz album status", "musicbrainz/album status",
    ),
    "media": ("tmed", "media", "----:com.apple.itunes:media", "wm/media", "imed"),
    "grouping": ("grp1", "grouping", "©grp", "wm/contentgroupdescription"),
}  # fmt: skip

# A recording's credit under a declared open license (``catalog.model.license_tags``): each
# Vorbis key and the aliases Navidrome 0.65.0 reads it by in the other formats (ID3:
# TCOP, TXXX:LICENSE, COMM; MP4: cprt, the iTunes LICENSE atom, ©cmt).
CREDIT_TAGS: dict[str, tuple[str, ...]] = {
    "copyright": ("tcop", "copyright", "cprt", "icop"),
    "license": ("txxx:license", "license", "----:com.apple.itunes:license", "wcop"),
    "comment": ("comm", "comment", "\xa9cmt", "icmt"),
}

# Track artists: the artist tag (one display text, or several values) and the multi-valued
# artists tag, Navidrome 0.65.0's aliases in order.
ARTIST_ALIASES = ("tpe1", "artist", "\xa9art", "author", "iart")
ARTISTS_ALIASES = ("txxx:artists", "artists", "----:com.apple.itunes:artists", "wm/artists")

# The Vorbis key a placeholder uses for each logical tag (each is one of its aliases).
VORBIS_KEY = {name: name for name in ALBUM_TAGS} | {
    "recordingdate": "date",
    "recordlabel": "label",
}

# Marker tags: which catalog item a placeholder stands for, and whether the file is the
# silent placeholder itself (delivered audio carries the same markers without it).
MARKER_TRACK = "shijhon_ref"
MARKER_RELEASE = "shijhon_release"
MARKER_SILENCE = "shijhon_silence"
# A licensed release's license and source, as data (JSON: ``license``, ``license_url``,
# ``source_url``): what a rebuild of Shijhon's records from the files (``recover``) puts
# back into the release's record, so that its credit is listed again.
MARKER_CREDIT = "shijhon_credit"


class UnsupportedFormat(ValueError):
    """Shijhon cannot read this file's tags the way Navidrome does."""


# --- reading ---------------------------------------------------------------------------


def raw_tags(path: Path) -> Tags:
    """The file's tags as lower-case keys, roughly as TagLib hands them to Navidrome."""
    return raw_tags_of(mutagen.File(path), path.suffix)


def raw_tags_of(audio: Any, suffix: str = "") -> Tags:
    """``raw_tags`` of an already parsed file (music imports parse in a subprocess)."""
    if audio is None or audio.tags is None:
        if isinstance(audio, (FLAC, OggVorbis, OggOpus, MP3, MP4)):
            return {}
        raise UnsupportedFormat(suffix)
    if isinstance(audio, (FLAC, OggVorbis, OggOpus)):
        out: Tags = {}
        for key, value in audio.tags:
            out.setdefault(key.lower(), []).append(value)
        return out
    if isinstance(audio.tags, ID3):
        return _id3_raw(audio.tags)
    if isinstance(audio, MP4):
        return _mp4_raw(audio.tags)
    raise UnsupportedFormat(suffix)


def _id3_raw(tags: ID3) -> Tags:
    out: Tags = {}
    for frame in tags.values():
        texts = [str(t) for t in getattr(frame, "text", [])]
        if not texts:
            continue
        if isinstance(frame, TXXX):
            out.setdefault(f"txxx:{frame.desc.lower()}", []).extend(texts)
            out.setdefault(frame.desc.lower(), []).extend(texts)
            continue
        out.setdefault(frame.FrameID.lower(), []).extend(texts)
        if frame.FrameID in ("TRCK", "TPOS"):
            _, _, total = texts[0].partition("/")
            if total:
                key = "tracktotal" if frame.FrameID == "TRCK" else "disctotal"
                out.setdefault(key, []).append(total)
    return out


def _mp4_raw(tags: Mapping[str, object]) -> Tags:
    out: Tags = {}
    for key, raw_values in tags.items():
        lowered = key.lower()
        values = raw_values if isinstance(raw_values, list) else [raw_values]  # cpil is a bool
        if lowered in ("trkn", "disk"):
            _, total = values[0]  # type: ignore[misc]
            name = "tracktotal" if lowered == "trkn" else "disctotal"
            if total:
                out.setdefault(name, []).append(str(total))
            continue
        texts = [_mp4_text(v) for v in values]
        texts = [t for t in texts if t]
        if not texts:
            continue
        out.setdefault(lowered, []).extend(texts)
        if lowered.startswith("----:"):
            out.setdefault(lowered.rsplit(":", 1)[-1], []).extend(texts)
    return out


def _mp4_text(value: object) -> str:
    if isinstance(value, MP4FreeForm):
        return bytes(value).decode("utf-8", "replace")
    if isinstance(value, bool):
        return "1" if value else ""
    return str(value)


def mapped(raw: Tags, aliases: Iterable[str]) -> list[str]:
    """Navidrome's merge: values of every alias present, in alias order, de-duplicated."""
    values: list[str] = []
    for alias in aliases:
        for value in raw.get(alias, []):
            if value.strip() and value not in values:
                values.append(value)
    return values


def album_tags_of(path: Path) -> Tags:
    """The album-level tags of an owned file, as logical name -> merged values."""
    from shijhon.music_imports import tagmap  # (it reads this module)

    return tagmap.album_tags_at(path)


# --- building placeholder tags ---------------------------------------------------------


def listed_artists(
    names: tuple[str, ...], refs: tuple[CatalogRef, ...], credit: str, title: str = ""
) -> list[str] | None:
    """The individual artists written as ``artists``/``albumartists`` (Navidrome then
    credits each of them, not the joined credit as one artist): the catalog's names when
    it lists more than one, else the credit's parts when the catalog names as many artist
    items (``credited_names``); None for one artist."""
    if names:
        return list(names) if len(names) > 1 else None
    return credited_names(credit, len(refs), title) or None


def track_artists(track: CatalogTrack, release: CatalogRelease) -> list[str] | None:
    """A track's individual artists (``listed_artists``); a track credited exactly as its
    album, with none of its own, has the album's."""
    listed = listed_artists(track.artists, track.artist_refs, track.artist, track.title)
    if listed is None and track.artist == release.artist and not track.artist_refs:
        listed = listed_artists(release.artists, release.artist_refs, release.artist, track.title)
    return listed


def needs_credits(track: CatalogTrack) -> bool:
    """Whether a track's credit may name several artists the catalog listed with neither
    their names nor their items: its artist items are worth asking for (not with a
    featured artist in its title, which keeps the credit whole: ``credited_names``)."""
    return (
        not track.artists
        and not track.artist_refs
        and len(credit_names(track.artist)) > 1
        and not features_in_title(track.title)
    )


def catalog_album_tags(release: CatalogRelease) -> Tags:
    """Album tags for a catalog-only album (no owned files to copy from)."""
    tags: Tags = {"album": [release.title], "albumartist": [release.artist]}
    if artists := listed_artists(release.artists, release.artist_refs, release.artist):
        tags["albumartists"] = artists
    if release.release_date:
        tags["releasedate"] = [release.release_date]
        tags["recordingdate"] = [release.release_date]
    tags["releasetype"] = [release.kind.value]
    if release.kind is ReleaseKind.COMPILATION:
        tags["compilation"] = ["1"]
    if release.clean:
        # Otherwise a clean edition would share the explicit edition's album ID.
        tags["albumversion"] = ["Clean"]
    genres = [g for g in release.genres if g.lower() != "music"]
    if genres:
        tags["genre"] = genres
    if release.label:
        tags["recordlabel"] = [release.label]
    if release.tracks:
        total = len(release.tracks)
        if release.incomplete and release.track_count:
            # A track of it could not be read: the album has as many as the catalog says.
            total = max(total, release.track_count)
        tags["tracktotal"] = [str(total)]
        tags["disctotal"] = [str(max(t.disc for t in release.tracks))]
    return tags


def placeholder_tags(
    album_tags: Tags, track: CatalogTrack, release: CatalogRelease
) -> dict[str, list[str]]:
    """Vorbis comments for one placeholder: album tags plus catalog track data."""
    comments: dict[str, list[str]] = {
        VORBIS_KEY[name]: values for name, values in album_tags.items() if name in VORBIS_KEY
    }
    comments["title"] = [track.title]
    comments["artist"] = [track.artist]
    if artists := track_artists(track, release):
        comments["artists"] = artists
    comments["tracknumber"] = [str(track.number)]
    comments["discnumber"] = [str(track.disc)]
    if track.isrc:
        comments["isrc"] = [track.isrc]
    if track.explicit:
        comments["itunesadvisory"] = ["1"]
    elif track.clean or release.clean:  # a clean track or edition
        comments["itunesadvisory"] = ["2"]
    # A release with a declared open license: its credit, in the fields players and
    # tagging tools read for it (``license_tags``; ``CREDIT_TAGS`` for other formats).
    comments.update(license_tags(track, release))
    if release.license:
        credit = {"license": release.license, "license_url": release.license_url,
                  "source_url": release.source_url}  # fmt: skip
        comments[MARKER_CREDIT] = [json.dumps(credit, separators=(",", ":"))]
    comments[MARKER_TRACK] = [str(track.ref)]
    comments[MARKER_RELEASE] = [str(release.ref)]
    comments[MARKER_SILENCE] = ["1"]
    return comments


def write_flac(
    path: Path, comments: Mapping[str, list[str]], *, not_size: int | None = None
) -> None:
    """Write the comments (nothing else stays). ``not_size``: the file never ends up that
    size - the size of the file it will replace at the same path, so that a scan which
    read the new file can be told from one that did not."""
    audio = FLAC(path)
    audio.clear_pictures()
    if audio.tags is None:
        audio.add_tags()
    assert audio.tags is not None
    audio.tags.clear()
    for key, values in comments.items():
        audio[key] = list(values)
    audio.save(deleteid3=True)
    _another_size(path, not_size)


def _another_size(path: Path, not_size: int | None) -> None:
    """A FLAC file of ``not_size`` gets a byte more padding (its tags and audio as they are)."""
    if not_size is not None and path.stat().st_size == not_size:
        FLAC(path).save(padding=lambda info: max(info.padding, 0) + 1)


def flac_samples(path: Path) -> int:
    """The length of a FLAC file in samples."""
    return int(FLAC(path).info.total_samples)


def read_vorbis(path: Path) -> dict[str, list[str]]:
    audio = FLAC(path)
    out: dict[str, list[str]] = {}
    for key, value in audio.tags or []:
        out.setdefault(key.lower(), []).append(value)
    return out


@dataclass(frozen=True)
class Marker:
    track: str
    release: str
    silence: bool  # the silent placeholder, not delivered audio
    raw: Tags


def marker_of(path: Path) -> Marker | None:
    """Shijhon's markers in a placeholder or delivered file, if any."""
    if path.suffix.lower() == ".mka":  # (as delivered audio is written: ``write_delivered``)
        from shijhon.music_imports import tagmap  # (it reads this module)

        try:
            raw = tagmap.matroska_tags_at(str(path))
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
    else:
        try:
            raw = raw_tags(path)
        except UnsupportedFormat:
            try:  # delivered audio of another family (``write_delivered``)
                from shijhon.music_imports import tagmap  # (it reads this module)

                raw = tagmap.raw(mutagen.File(path))
            except (UnsupportedFormat, mutagen.MutagenError):
                return None
        except mutagen.MutagenError:
            return None
    track = raw.get(MARKER_TRACK)
    release = raw.get(MARKER_RELEASE)
    if not track or not release:
        return None
    return Marker(track[0], release[0], bool(raw.get(MARKER_SILENCE)), raw)


def placeholder_comments_from(raw: Tags, song: Mapping[str, object]) -> dict[str, list[str]]:
    """Rebuild a placeholder's Vorbis comments from a delivered file's tags and Navidrome's
    record of the song (used by recovery when the silent file is not on disk)."""
    comments: dict[str, list[str]] = {}
    for name, aliases in ALBUM_TAGS.items():
        values = mapped(raw, aliases)
        if values:
            comments[VORBIS_KEY[name]] = values
    comments["title"] = [str(song.get("title", ""))]
    comments["artist"] = [str(song.get("artist", ""))]
    comments["tracknumber"] = [str(song.get("trackNumber") or 0)]
    comments["discnumber"] = [str(song.get("discNumber") or 1)]
    isrc = mapped(raw, ("tsrc", "isrc", "----:com.apple.itunes:isrc"))
    if isrc:
        comments["isrc"] = isrc
    for name, aliases in CREDIT_TAGS.items():  # (a credit the file carried stays)
        if values := mapped(raw, aliases):
            comments[name] = values
    for marker in (MARKER_TRACK, MARKER_RELEASE, MARKER_CREDIT):
        if raw.get(marker):
            comments[marker] = raw[marker][:1]
    comments[MARKER_SILENCE] = ["1"]
    return comments


# --- tags for delivered audio written in place of a placeholder -------------------

# Vorbis key -> MP4 atom. Keys without an entry become iTunes freeform atoms.
_MP4_ATOMS = {
    "title": "\xa9nam",
    "artist": "\xa9ART",
    "album": "\xa9alb",
    "albumartist": "aART",
    "genre": "\xa9gen",
    "albumsort": "soal",
    "albumartistsort": "soaa",
    "grouping": "\xa9grp",
    "copyright": "cprt",
    "comment": "\xa9cmt",
}
_MP4_FREEFORM = {
    "musicbrainz_albumid": "MusicBrainz Album Id",
    "musicbrainz_albumartistid": "MusicBrainz Album Artist Id",
    "musicbrainz_releasegroupid": "MusicBrainz Release Group Id",
    "releasetype": "MusicBrainz Album Type",
    "releasecountry": "MusicBrainz Album Release Country",
    "releasestatus": "MusicBrainz Album Status",
    "originaldate": "ORIGINALDATE",
    "isrc": "ISRC",
}
_MP4_SKIP = {"tracknumber", "tracktotal", "discnumber", "disctotal", "compilation",
             "date", "releasedate"}  # fmt: skip


# Delivered audio's containers, by family: Vorbis comments, ID3, MPEG-4 here; APEv2 (Monkey's
# Audio, WavPack, Musepack), ASF (WMA) and Matroska (an ffmpeg stream copy) as music imports
# write them (``tagmap``) - every one whose tags Navidrome 0.65.0 reads as Shijhon writes them.
_VORBIS = (FLAC, OggVorbis, OggOpus, OggFLAC, OggSpeex)
_ID3_FILES = (MP3, WAVE, AIFF, DSF, TrueAudio)
DELIVERED_SUFFIXES = frozenset(
    {".flac", ".m4a", ".mp4", ".mp3", ".ogg", ".opus", ".oga", ".spx", ".wav", ".aiff",
     ".dsf", ".tta", ".ape", ".wv", ".mpc", ".wma", ".mka"}
)  # fmt: skip


def write_delivered(
    path: Path,
    comments: Mapping[str, list[str]],
    *,
    not_size: int | None = None,
    fileobj: Any = None,
    padding: Any = None,
) -> None:
    """Replace a delivered file's own tags with the placeholder's (same logical values).
    ``not_size``: as for :func:`write_flac` (a FLAC file that replaces the placeholder at
    its path). ``fileobj``: the file, open for reading and writing, instead of ``path``
    (a music import's file, never opened by name). ``padding``: how much padding follows
    the tags, stated by the caller (Mutagen's callback: ``delivery/finalform.py``; None:
    Mutagen's own choice) - for the formats served in final form."""
    comments = {k: v for k, v in comments.items() if k != MARKER_SILENCE}
    stated = {} if padding is None else {"padding": padding}
    if fileobj is None and path.suffix.lower() == ".mka":
        _write_matroska(path, comments)
        return
    audio = mutagen.File(fileobj if fileobj is not None else path)
    if isinstance(audio, _VORBIS):
        if isinstance(audio, FLAC):
            audio.clear_pictures()
        if audio.tags is None:
            audio.add_tags()
        assert audio.tags is not None
        audio.tags.clear()
        for key, values in comments.items():
            audio[key] = list(values)
        _save(audio, fileobj, **stated)
        if isinstance(audio, FLAC) and fileobj is None:
            _another_size(path, not_size)
        return
    if isinstance(audio, MP4):
        _write_mp4(audio, comments, fileobj, **stated)
        return
    if isinstance(audio, _ID3_FILES):
        _write_id3(audio, comments, fileobj, **stated)
        return
    from shijhon.music_imports import tagmap  # (it reads this module)

    kind = tagmap.family(audio)
    if kind in ("ape", "asf"):
        tags = tagmap.ensure_tags(audio)
        tagmap.write(audio, tags, kind, comments)
        _save(audio, fileobj)
        return
    raise UnsupportedFormat(path.suffix)


def _write_matroska(path: Path, comments: Mapping[str, list[str]]) -> None:
    """Matroska, which Mutagen does not write: a stream copy with the placeholder's tags
    (``tagmap.matroska_tagged``) takes the file's place."""
    import os
    import subprocess
    import uuid

    from shijhon.music_imports import tagmap  # (it reads this module)

    copy = path.with_name(f".{uuid.uuid4().hex}.mka")
    try:
        tagmap.matroska_tagged(str(path), str(copy), comments)
        os.replace(copy, path)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise UnsupportedFormat(f"{path.suffix} ({type(exc).__name__})") from None
    finally:
        copy.unlink(missing_ok=True)


def _save(audio: Any, fileobj: Any, **options: Any) -> None:
    if fileobj is None:
        audio.save(**options)
    else:
        fileobj.seek(0)
        audio.save(fileobj, **options)


def _write_mp4(
    audio: Any, comments: Mapping[str, list[str]], fileobj: Any = None, **options: Any
) -> None:
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    assert tags is not None
    tags.clear()
    for key, values in comments.items():
        if key in _MP4_SKIP:
            continue
        if key == "itunesadvisory":
            tags["rtng"] = [int(values[0])]
            continue
        atom = _MP4_ATOMS.get(key)
        if atom is not None:
            tags[atom] = list(values)
        else:
            name = _MP4_FREEFORM.get(key, key.upper())
            tags[f"----:com.apple.iTunes:{name}"] = [MP4FreeForm(v.encode()) for v in values]
    write_mp4_dates(tags, comments)
    number = int((comments.get("tracknumber") or ["0"])[0] or 0)
    total = int((comments.get("tracktotal") or ["0"])[0] or 0)
    tags["trkn"] = [(number, total)]
    disc = int((comments.get("discnumber") or ["0"])[0] or 0)
    discs = int((comments.get("disctotal") or ["0"])[0] or 0)
    tags["disk"] = [(disc, discs)]
    if comments.get("compilation", ["0"])[0] not in ("", "0"):
        tags["cpil"] = True
    _save(audio, fileobj, **options)


def write_mp4_dates(tags: Any, comments: Mapping[str, Sequence[str]]) -> None:
    """Keep recording and release dates separate in the names TagLib reads.

    TagLib reads ©day as DATE ahead of RECORDINGDATE for the song's year. With both
    dates, RELEASEDATE keeps the album identity; without a release date, RECORDINGDATE
    alone preserves its absence. Shared by deliveries and imports joining an album.
    """
    recording = comments.get("date")
    released = comments.get("releasedate")
    if recording:
        tags["----:com.apple.iTunes:RECORDINGDATE"] = [MP4FreeForm(v.encode()) for v in recording]
    if released:
        tags["\xa9day"] = list(recording or released)
        if recording:
            tags["----:com.apple.iTunes:RELEASEDATE"] = [MP4FreeForm(v.encode()) for v in released]


_ID3_FRAMES = {
    "title": "TIT2",
    "artist": "TPE1",
    "album": "TALB",
    "albumartist": "TPE2",
    "releasedate": "TDRL",
    "date": "TDRC",
    "originaldate": "TDOR",
    "genre": "TCON",
    "compilation": "TCMP",
    "isrc": "TSRC",
    "albumsort": "TSOA",
    "albumartistsort": "TSO2",
    "label": "TPUB",
    "media": "TMED",
    "grouping": "GRP1",
    "copyright": "TCOP",
}
_ID3_TXXX = {
    "musicbrainz_albumid": "MusicBrainz Album Id",
    "musicbrainz_albumartistid": "MusicBrainz Album Artist Id",
    "musicbrainz_releasegroupid": "MusicBrainz Release Group Id",
    "releasetype": "MusicBrainz Album Type",
    "releasecountry": "MusicBrainz Album Release Country",
    "releasestatus": "MusicBrainz Album Status",
}


def _ascii_url(text: str) -> str | None:
    """An http(s) address in ASCII form (its host IDNA-encoded, its path and query
    percent-encoded, as httpx writes it); None for anything else."""
    try:
        url = httpx.URL(text)
    except (httpx.InvalidURL, ValueError, TypeError, UnicodeError):
        return None
    written = str(url)
    if url.scheme not in ("http", "https") or not url.host or not written.isascii():
        return None
    return written


def _write_id3(
    audio: Any, comments: Mapping[str, list[str]], fileobj: Any = None, **options: Any
) -> None:
    if audio.tags is None:
        audio.add_tags()
    tags = audio.tags
    assert tags is not None
    tags.clear()
    for key, values in comments.items():
        if key in ("tracknumber", "tracktotal", "discnumber", "disctotal"):
            continue
        frame_id = _ID3_FRAMES.get(key)
        if frame_id is not None:
            tags.add(Frames[frame_id](encoding=3, text=list(values)))
        elif key == "comment":
            tags.add(COMM(encoding=3, lang="eng", desc="", text=list(values)))
        else:
            if key == "license" and (address := _ascii_url(values[0])) is not None:
                # (Where ID3 keeps a copyright notice's address: what Creative Commons
                # and tagging tools write a license's address to. An ID3 address is
                # ASCII: the international one written as its encoded form there, and
                # as it is in the text fields.)
                tags.add(WCOP(url=address))
            desc = _ID3_TXXX.get(key, key.upper())
            tags.add(TXXX(encoding=3, desc=desc, text=list(values)))
    for key, total_key, frame_id in (
        ("tracknumber", "tracktotal", "TRCK"),
        ("discnumber", "disctotal", "TPOS"),
    ):
        if comments.get(key):
            text = comments[key][0] + (
                f"/{comments[total_key][0]}" if comments.get(total_key) else ""
            )
            tags.add(Frames[frame_id](encoding=3, text=[text]))
    _save(audio, fileobj, v2_version=4, **options)


def credit_of(raw: Tags) -> dict[str, str]:
    """A licensed release's license and source as a file's marker carries them
    (``MARKER_CREDIT``); empty for a file without one or one that cannot be read."""
    try:
        found = json.loads((raw.get(MARKER_CREDIT) or ["{}"])[0])
    except ValueError:
        return {}
    license = found.get("license") if isinstance(found, dict) else None
    if not isinstance(license, str) or not license.strip():
        return {}
    # (Checked as a catalog's answer is: the addresses become links on the dashboard. One
    # that is no proper address is left out; the license's name is kept.)
    credit = {"license": license.strip()[:80]}
    for name in ("license_url", "source_url"):
        if (address := link(found.get(name))) is not None:
            credit[name] = address
    return credit
