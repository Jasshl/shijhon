"""Generated tones in the layouts add-ons deliver: with and without tags of their own,
padding, a cover, an index before or after the audio. Invented audio only (ffmpeg), cached
like the other tones (``tests.harness.library.tone``)."""

from __future__ import annotations

import subprocess
import uuid
from pathlib import Path

from tests.harness.library import cover_image
from tests.harness.paths import cache_dir, file_lock

# Tags a delivered file has of its own (they go when it is served as the song's file).
_OLD = [
    "-metadata", "title=Old Title", "-metadata", "artist=Old Artist",
    "-metadata", "album=Old Album", "-metadata", "genre=Old Genre",
]  # fmt: skip
_BARE = ["-map_metadata", "-1"]
_COVER = ["-map", "0:a", "-map", "1:v", "-c:v", "copy", "-disposition:v", "attached_pic"]

# name -> (suffix, whether a cover is muxed in, ffmpeg's output arguments)
FORMS: dict[str, tuple[str, bool, list[str]]] = {
    "mp3_plain": (
        "mp3", False,
        ["-c:a", "libmp3lame", "-b:a", "128k", "-write_xing", "0", "-id3v2_version", "0", *_BARE],
    ),
    "mp3_id3": (
        "mp3", True,
        [*_COVER, "-c:a", "libmp3lame", "-b:a", "128k", "-id3v2_version", "3", *_OLD],
    ),
    "mp3_xing": (
        "mp3", False,
        ["-c:a", "libmp3lame", "-q:a", "4", "-write_xing", "1", "-id3v2_version", "0", *_BARE],
    ),
    "mp3_xing_id3": (
        "mp3", False,
        ["-c:a", "libmp3lame", "-q:a", "4", "-write_xing", "1", "-id3v2_version", "4", *_OLD],
    ),
    "mp3_id3v1": (
        "mp3", False,
        ["-c:a", "libmp3lame", "-b:a", "128k", "-write_id3v1", "1", *_OLD],  # (and ID3v2)
    ),
    "flac_nopad": ("flac", False, ["-c:a", "flac", *_BARE, "-metadata_header_padding", "0"]),
    "flac_pad": ("flac", False, ["-c:a", "flac", *_OLD]),
    "flac_pic": ("flac", True, [*_COVER, "-c:a", "flac", *_OLD]),
    "m4a_aac_fast": (
        "m4a", False,
        ["-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", *_OLD],
    ),
    "m4a_aac_end": ("m4a", False, ["-c:a", "aac", "-b:a", "128k", *_OLD]),
    "m4a_aac_end_bare": ("m4a", False, ["-c:a", "aac", "-b:a", "128k", *_BARE]),
    "m4a_alac_fast": ("m4a", False, ["-c:a", "alac", "-movflags", "+faststart", *_OLD]),
    "m4a_alac_end": ("m4a", False, ["-c:a", "alac", *_OLD]),
    "m4a_aac_fast_pic": (
        "m4a", True,
        [*_COVER, "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", *_OLD],
    ),
    "opus": ("opus", False, ["-c:a", "libopus", "-b:a", "96k", *_OLD]),
    "vorbis": ("ogg", False, ["-c:a", "vorbis", "-strict", "-2", "-b:a", "128k", *_OLD]),
    # Served and kept as before: not written into on the way out.
    "adts": ("aac", False, ["-c:a", "aac", "-b:a", "128k", "-f", "adts"]),
    "ogg_flac": ("oga", False, ["-c:a", "flac", "-f", "ogg", *_OLD]),
    "matroska": ("mka", False, ["-c:a", "flac", *_OLD]),
    "wav": ("wav", False, ["-c:a", "pcm_s16le", *_BARE]),
}  # fmt: skip

# Each of those served in final form, as Navidrome names a file of it.
FINAL = {
    "mp3_plain": "mp3", "mp3_id3": "mp3", "mp3_xing": "mp3", "mp3_xing_id3": "mp3",
    "mp3_id3v1": "mp3", "flac_nopad": "flac", "flac_pad": "flac", "flac_pic": "flac",
    "m4a_aac_fast": "m4a", "m4a_aac_end": "m4a", "m4a_aac_end_bare": "m4a",
    "m4a_alac_fast": "m4a", "m4a_alac_end": "m4a", "m4a_aac_fast_pic": "m4a",
    "opus": "opus", "vorbis": "ogg",
}  # fmt: skip
UNCHANGED = ("adts", "ogg_flac", "matroska", "wav")


def audio_form(name: str, frequency: int = 440, seconds: float = 3) -> Path:
    """A cached tone in the layout ``name`` (callers copy it before changing it)."""
    suffix, cover, args = FORMS[name]
    folder = cache_dir() / "test-audio"
    path = folder / f"form-{name}-{frequency}-{seconds:g}.{suffix}"
    if path.exists():
        return path
    picture = ["-i", str(cover_image())] if cover else []
    with file_lock(folder / ".lock"):
        if not path.exists():
            partial = folder / f"partial-{uuid.uuid4().hex}.{suffix}"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i",
                 f"sine=frequency={frequency}:sample_rate=44100:duration={seconds:g}",
                 *picture, "-ac", "2", *args, str(partial)],
                check=True,
            )  # fmt: skip
            partial.replace(path)
    return path


def decoded(path: Path) -> str:
    """The MD5 of a file's decoded audio (its first audio stream), as ffmpeg reads it; an
    error of the decoder fails."""
    done = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-i", str(path), "-map", "0:a:0", "-f", "md5", "-"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert not done.stderr.strip(), done.stderr
    return done.stdout.strip()
