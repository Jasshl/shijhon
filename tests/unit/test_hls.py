"""HLS playlists read (``delivery.hls``): what is fetched of a media playlist - byte ranges
with and without their offsets, keys and IVs, the key in force where an initialization
section is declared, playlists in several parts refused -, addresses resolved against the
playlist's whole address, which variant of a master playlist (what it does not tell kept
unknown), and what is refused, promptly, with a reason that names no address."""

from __future__ import annotations

import time

import pytest

from shijhon.delivery import hls
from shijhon.delivery.mpd import OutOfRange, Part, Unsupported

URL = "https://lists.example/a/out.m3u8?sig=secret"
HEAD = "#EXTM3U\n#EXT-X-VERSION:7\n#EXT-X-TARGETDURATION:6\n"


def media(*lines: str, end: bool = True) -> bytes:
    return (HEAD + "\n".join(lines) + ("\n#EXT-X-ENDLIST\n" if end else "\n")).encode()


def test_segments_resolve_against_the_playlist_and_ranges_follow_each_other() -> None:
    plan = hls.plan(
        media(
            '#EXT-X-MAP:URI="init.mp4",BYTERANGE="700"',
            "#EXTINF:6.0,", "#EXT-X-BYTERANGE:1000@700", "all.mp4",
            "#EXTINF:6.0,", "#EXT-X-BYTERANGE:500", "all.mp4",
            "#EXTINF:2.5,", "https://cdn.example/x/last.mp4",
        ),
        URL,
    )  # fmt: skip
    assert plan.init == Part("https://lists.example/a/init.mp4", 0, 699)
    assert [s.part for s in plan.segments] == [
        Part("https://lists.example/a/all.mp4", 700, 1699),
        Part("https://lists.example/a/all.mp4", 1700, 2199),
        Part("https://cdn.example/x/last.mp4"),
    ]
    assert plan.seconds == 14.5 and plan.ranges and plan.layout == "with a map, byte ranges"


def test_a_range_without_an_offset_needs_the_one_before_it() -> None:
    with pytest.raises(Unsupported, match="without its offset"):
        hls.plan(media("#EXTINF:6,", "#EXT-X-BYTERANGE:500", "a.ts"), URL)


def test_keys_ivs_and_sequence_numbers() -> None:
    plan = hls.plan(
        media(
            "#EXT-X-MEDIA-SEQUENCE:7",
            '#EXT-X-KEY:METHOD=AES-128,URI="k1"',
            "#EXTINF:6,", "a.ts",
            '#EXT-X-KEY:METHOD=AES-128,URI="k2",IV=0x1F',
            "#EXTINF:6,", "b.ts",
            "#EXT-X-KEY:METHOD=NONE",
            "#EXTINF:6,", "c.ts",
        ),
        URL,
    )  # fmt: skip
    first, second, third = plan.segments
    assert first.key == hls.Key("https://lists.example/a/k1") and first.sequence == 7
    assert hls.iv_of(first.key, first.sequence) == (7).to_bytes(16, "big")
    assert second.key is not None and second.key.iv == (0x1F).to_bytes(16, "big")
    assert third.key is None and third.sequence == 9
    assert plan.layout == "TS or packed audio, AES-128"


def test_a_key_in_a_data_address() -> None:
    address = "data:text/plain;base64,AAECAwQFBgcICQoLDA0ODw=="
    plan = hls.plan(media(f'#EXT-X-KEY:METHOD=AES-128,URI="{address}"', "#EXTINF:6,", "a.ts"), URL)
    key = plan.segments[0].key
    assert key is not None and hls.inline_key(key.url) == bytes(range(16))
    with pytest.raises(Unsupported, match="16 bytes"):
        hls.inline_key("data:text/plain;base64,AAEC")


@pytest.mark.parametrize(
    ("lines", "end", "said"),
    [
        (['#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://x"', "#EXTINF:6,", "a.ts"], True,
         "protected audio (SAMPLE-AES)"),
        (['#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="https://x/k"', "#EXTINF:6,", "a.mp4"], True,
         "protected audio (SAMPLE-AES-CTR)"),
        (['#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="skd://x"', "#EXTINF:6,", "a.ts"], True,
         "protected audio"),
        (["#EXTINF:6,", "a.ts"], False, "a live playlist"),
        (["#EXTINF:6,", "a.ts", "#EXT-X-GAP", "#EXTINF:6,", "b.ts"], True, "a gap"),
        (["#EXTINF:6,", "ftp://x/a.ts"], True, "not http(s)"),
        (['#EXT-X-KEY:METHOD=AES-128,URI="k"', '#EXT-X-MAP:URI="i.mp4"', "#EXTINF:6,",
          "a.mp4"], True, "an encrypted initialization section without its IV"),
        (["#EXT-X-MEDIA-SEQUENCE:-1", "#EXTINF:6,", "a.ts"], True,
         "media sequence number out of range"),
        ([f"#EXT-X-MEDIA-SEQUENCE:{2**64}", "#EXTINF:6,", "a.ts"], True,
         "media sequence number out of range"),
        ([f"#EXT-X-MEDIA-SEQUENCE:{2**64 - 1}", "#EXTINF:6,", "a.ts", "#EXTINF:6,", "b.ts"],
         True, "media sequence number out of range"),
        (['#EXT-X-KEY:METHOD=AES-128,URI="k",KEYFORMAT="identity"',
          '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://x",KEYFORMAT="com.apple.streamingkeydelivery"',
          "#EXTINF:6,", "a.ts"], True, "protected audio (SAMPLE-AES)"),
        ([], True, "without segments"),
    ],
)  # fmt: skip
def test_refusals_name_no_address(lines: list[str], end: bool, said: str) -> None:
    with pytest.raises(Unsupported) as failure:
        hls.plan(media(*lines, end=end), URL)
    assert said in str(failure.value) and "example" not in str(failure.value)


def test_too_many_segments_and_too_large_a_playlist() -> None:
    many = [line for n in range(hls.MAX_SEGMENTS + 1) for line in ("#EXTINF:1,", f"s{n}.ts")]
    with pytest.raises(Unsupported, match="segments"):
        hls.plan(media(*many), URL)
    with pytest.raises(Unsupported, match="over 1 MiB"):
        hls.plan(media("#" + "x" * hls.MAX_PLAYLIST_BYTES), URL)


def test_bounds_end_the_reading_promptly_whatever_the_playlist_holds() -> None:
    """A playlist of nearly 1 MiB of segments, keys, parts or variants is refused as soon
    as a count is past its bound - in milliseconds on a quiet machine, never quadratically."""
    many_segments = "".join(f"#EXTINF:1,\ns{n}\n" for n in range(60_000))
    many_keys = "".join(
        f'#EXT-X-KEY:METHOD=AES-128,URI="k{n}"\n#EXTINF:1,\ns{n}\n' for n in range(20_000)
    )
    many_attributes = "#EXT-X-KEY:" + ",".join(f"A{n}=x" for n in range(100_000)) + ",\n"
    malformed = "#EXT-X-KEY:METHOD=" + " " * 900_000 + 'x"\n'
    many_variants = "".join(
        f'#EXT-X-STREAM-INF:BANDWIDTH={n + 1},CODECS="mp4a.40.2"\nv{n}\n' for n in range(15_000)
    )
    for text, said in (
        (many_segments, "segments"), (many_keys, "keys"),
        (many_attributes, "attribute list"), (malformed, "attribute list"),
    ):  # fmt: skip
        data = (HEAD + text).encode()[: hls.MAX_PLAYLIST_BYTES]
        began = time.perf_counter()
        with pytest.raises(Unsupported, match=said):
            hls.plan(data, URL)
        assert time.perf_counter() - began < 2.0  # (backtracking would take far longer)
    data = ("#EXTM3U\n" + many_variants).encode()[: hls.MAX_PLAYLIST_BYTES]
    began = time.perf_counter()
    with pytest.raises(Unsupported, match="variants and renditions"):
        hls.chosen(data, URL, ("any", "lossless"))
    assert time.perf_counter() - began < 2.0  # (backtracking would take far longer)


def test_the_key_in_force_where_an_initialization_section_is_declared_is_its_own() -> None:
    plan = hls.plan(
        media(
            '#EXT-X-KEY:METHOD=AES-128,URI="map-key",IV=0x01',
            '#EXT-X-MAP:URI="init.mp4"',
            '#EXT-X-KEY:METHOD=AES-128,URI="media-key",IV=0x02',
            "#EXTINF:6,", "a.mp4",
        ),
        URL,
    )  # fmt: skip
    assert plan.init_key == hls.Key("https://lists.example/a/map-key", (1).to_bytes(16, "big"))
    assert plan.segments[0].key == hls.Key(
        "https://lists.example/a/media-key", (2).to_bytes(16, "big")
    )
    # A clear initialization section, then encrypted segments.
    plan = hls.plan(
        media(
            '#EXT-X-MAP:URI="init.mp4"',
            '#EXT-X-KEY:METHOD=AES-128,URI="k"',
            "#EXTINF:6,", "a.mp4",
        ),
        URL,
    )  # fmt: skip
    assert plan.init_key is None and plan.segments[0].key is not None


@pytest.mark.parametrize(
    ("lines", "said"),
    [
        (["#EXTINF:6,", "a.ts", "#EXT-X-DISCONTINUITY", "#EXTINF:6,", "b.ts"], "a discontinuity"),
        (['#EXT-X-MAP:URI="i1.mp4"', "#EXTINF:6,", "a.mp4", '#EXT-X-MAP:URI="i2.mp4"',
          "#EXTINF:6,", "b.mp4"], "another initialization section"),
    ],
)  # fmt: skip
def test_a_playlist_in_several_parts_is_refused(lines: list[str], said: str) -> None:
    with pytest.raises(Unsupported, match=f"a playlist in several parts \\({said}\\)"):
        hls.plan(media(*lines), URL)


def test_what_does_not_part_a_playlist() -> None:
    """A discontinuity before the first segment, or at the end; the same initialization
    section declared again."""
    plan = hls.plan(
        media(
            "#EXT-X-DISCONTINUITY",
            '#EXT-X-MAP:URI="i.mp4"',
            "#EXTINF:6,", "a.mp4",
            '#EXT-X-MAP:URI="i.mp4"',
            "#EXTINF:6,", "b.mp4",
            "#EXT-X-DISCONTINUITY",
        ),
        URL,
    )  # fmt: skip
    assert len(plan.segments) == 2 and plan.init is not None


@pytest.mark.parametrize(
    ("text", "said"),
    [
        ("#EXTM3U x\n#EXTINF:6,\na.ts\n#EXT-X-ENDLIST\n", "first line"),
        (HEAD + "a.ts\n#EXT-X-ENDLIST\n", "without its duration"),
        (HEAD + "#EXTINF:6x,\na.ts\n#EXT-X-ENDLIST\n", "duration"),
        (HEAD + "#EXTINF:-6,\na.ts\n#EXT-X-ENDLIST\n", "duration"),
        (HEAD + "#EXTINF:6,\na.ts\n#EXT-X-MEDIA-SEQUENCE:3\n#EXT-X-ENDLIST\n",
         "after the segments"),
        (HEAD + '#EXT-X-KEY:URI="k"\n#EXTINF:6,\na.ts\n#EXT-X-ENDLIST\n', "without its method"),
        (HEAD + '#EXT-X-KEY:METHOD=NONE,METHOD=NONE\n#EXTINF:6,\na.ts\n#EXT-X-ENDLIST\n',
         "named twice"),
        (HEAD + '#EXT-X-KEY:METHOD=NONE,,URI="k"\n#EXTINF:6,\na.ts\n#EXT-X-ENDLIST\n',
         "attribute list"),
        (HEAD + '#EXT-X-KEY:METHOD="NONE\n#EXTINF:6,\na.ts\n#EXT-X-ENDLIST\n', "attribute list"),
        (HEAD + "#EXT-X-SKIP:SKIPPED-SEGMENTS=10\n#EXTINF:6,\na.ts\n#EXT-X-ENDLIST\n",
         "a delta playlist"),
        (HEAD + '#EXT-X-DEFINE:NAME="p",VALUE="x"\n#EXTINF:6,\na.ts\n#EXT-X-ENDLIST\n',
         "variables"),
        (HEAD + "#EXTINF:6,\n{$p}/a.ts\n#EXT-X-ENDLIST\n", "variables"),
        (HEAD + '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="a"\n#EXTINF:6,\na.ts\n'
         "#EXT-X-ENDLIST\n", "master and media"),
    ],
)  # fmt: skip
def test_what_does_not_follow_the_grammar_is_refused(text: str, said: str) -> None:
    with pytest.raises(Unsupported) as failure:
        hls.plan(text.encode(), URL)
    assert said in str(failure.value) and "example" not in str(failure.value)


def test_a_master_with_media_tags_or_variables_is_refused() -> None:
    master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,CODECS="mp4a.40.2"\nv.m3u8\n'
    with pytest.raises(Unsupported, match="master and media"):
        hls.chosen((master + "#EXTINF:6,\na.ts\n").encode(), URL, ("any", "lossless"))
    with pytest.raises(Unsupported, match="variables"):
        hls.chosen(
            (master + '#EXT-X-DEFINE:NAME="p",VALUE="x"\n').encode(), URL, ("any", "lossless")
        )


def test_addresses_resolve_against_the_playlist_s_whole_address() -> None:
    url = "https://media.example/api/media?kind=list"
    plan = hls.plan(media("#EXTINF:6,", "?part=1", "#EXTINF:6,", "../seg/2.ts"), url)
    assert [s.part.url for s in plan.segments] == [
        "https://media.example/api/media?part=1",
        "https://media.example/seg/2.ts",
    ]
    master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=128000,CODECS="mp4a.40.2"\n?variant=1\n'
    choice = hls.chosen(master.encode(), url, ("any", "lossless"))
    assert choice is not None and choice.url == "https://media.example/api/media?variant=1"


def test_quoted_attributes_keep_their_commas() -> None:
    master = (
        '#EXTM3U\n#EXT-X-STREAM-INF:CODECS="mp4a.40.2,ac-3",BANDWIDTH=200000,NAME="a, b"\nv.m3u8\n'
    )
    choice = hls.chosen(master.encode(), URL, ("any", "lossless"))
    assert choice is not None and choice.offer.codec == "mp4a.40.2"
    assert choice.offer.bandwidth == 200000


MASTER = (
    "#EXTM3U\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=2000000,CODECS="avc1.4d401f,mp4a.40.2",RESOLUTION=1280x720\n'
    "video.m3u8\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=330000,AVERAGE-BANDWIDTH=321000,CODECS="mp4a.40.2"\n'
    "aac320.m3u8\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=200000,CODECS="mp4a.40.5"\n'
    "he.m3u8\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=900000,CODECS="fLaC"\n'
    "flac.m3u8\n"
    '#EXT-X-STREAM-INF:BANDWIDTH=640000,CODECS="ec-3"\n'
    "atmos.m3u8\n"
)


@pytest.mark.parametrize(
    ("quality", "wanted"),
    [
        (("any", "lossless"), "flac.m3u8"),
        (("any", "320"), "aac320.m3u8"),
        (("any", "256"), "he.m3u8"),
    ],
)
def test_a_master_playlist_s_best_audio_within_the_range(
    quality: tuple[str, str], wanted: str
) -> None:
    choice = hls.chosen(MASTER.encode(), URL, quality)
    assert choice is not None and choice.url.endswith("/a/" + wanted)
    assert "avc1" not in " ".join(choice.offered)  # (video variants are not offered)


def test_no_variant_in_range_and_no_playable_audio() -> None:
    with pytest.raises(OutOfRange, match="lossless to lossless"):
        hls.chosen(MASTER.replace('"fLaC"', '"mp4a.40.2"').encode(), URL, ("lossless", "lossless"))
    only = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=640000,CODECS="ec-3"\natmos.m3u8\n'
    assert hls.chosen(only.encode(), URL, ("any", "lossless")) is not None  # (E-AC-3 plays)
    only = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=640000,CODECS="dtsc"\ndts.m3u8\n'
    with pytest.raises(Unsupported, match=r"Opus, AC-3 or E-AC-3 audio \(dtsc\)"):
        hls.chosen(only.encode(), URL, ("any", "lossless"))
    video = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=640x360\nv.m3u8\n"
    with pytest.raises(Unsupported, match="no audio-only variant"):
        hls.chosen(video.encode(), URL, ("any", "lossless"))


def test_a_variant_that_names_no_codec_is_audio_of_a_codec_not_told() -> None:
    text = "#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=128000\nsong.m3u8\n"
    choice = hls.chosen(text.encode(), URL, ("any", "lossless"))
    assert choice is not None and choice.offer.kind is None and not choice.offer.told


def test_a_rendition_s_bandwidth_is_its_audio_only_variant_s() -> None:
    text = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="hi",NAME="hi",URI="hi.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="lo",NAME="lo",URI="lo.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=3000000,CODECS="avc1.64001f,mp4a.40.2",AUDIO="lo",'
        "RESOLUTION=1920x1080\nv.m3u8\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=260000,CODECS="mp4a.40.2",AUDIO="hi"\nhi.m3u8\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=100000,CODECS="mp4a.40.2",AUDIO="lo"\nlo.m3u8\n'
    )
    choice = hls.chosen(text.encode(), URL, ("192", "320"))
    assert choice is not None and choice.url.endswith("/hi.m3u8")


def test_a_group_s_rate_or_codec_is_not_given_to_what_it_may_not_be() -> None:
    """Two renditions in a group: the audio-only variant's rate may be either's, so
    neither has it; a variant that uses a group without naming codecs leaves its codec
    untold."""
    text = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="g",NAME="a",DEFAULT=YES,URI="a.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="g",NAME="b",URI="b.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=260000,CODECS="mp4a.40.2",AUDIO="g"\nv1.m3u8\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=900000,AUDIO="g",RESOLUTION=640x360\nv2.m3u8\n'
    )
    choice = hls.chosen(text.encode(), URL, ("any", "lossless"))
    assert choice is not None and choice.url.endswith("/v1.m3u8")  # (the known one)
    assert choice.offered == ("mp4a.40.2 260k", "? ?k", "? ?k")


def test_a_rendition_whose_rate_is_not_told_is_not_ruled_out_by_it() -> None:
    """An AAC rendition used only by a video variant: its rate is not told (not 0), so a
    range from 192 kbit/s does not rule it out; a known one in the range comes first."""
    text = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="main",DEFAULT=YES,URI="main.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=3000000,CODECS="avc1.64001f,mp4a.40.2",AUDIO="aud",'
        "RESOLUTION=1920x1080\nv.m3u8\n"
    )
    choice = hls.chosen(text.encode(), URL, ("192", "320"))
    assert choice is not None and choice.url.endswith("/main.m3u8")
    assert choice.offer.kind == "aac" and choice.offer.bandwidth is None
    assert choice.offered == ("mp4a.40.2 ?k",)
    known = text + '#EXT-X-STREAM-INF:BANDWIDTH=256000,CODECS="mp4a.40.2"\nsong.m3u8\n'
    choice = hls.chosen(known.encode(), URL, ("192", "320"))
    assert choice is not None and choice.url.endswith("/song.m3u8")


def test_a_group_of_several_codecs_tells_no_rendition_s_codec() -> None:
    """RFC 8216 lets one group hold renditions of different codecs: none of them is given
    a codec the playlist does not tie to it."""
    text = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="stereo",DEFAULT=YES,URI="aac.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="surround",URI="ec3.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=3000000,CODECS="avc1.64001f,mp4a.40.2",AUDIO="aud",'
        "RESOLUTION=1920x1080\nv1.m3u8\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=3500000,CODECS="avc1.64001f,ec-3",AUDIO="aud",'
        "RESOLUTION=1920x1080\nv2.m3u8\n"
    )
    choice = hls.chosen(text.encode(), URL, ("any", "lossless"))
    assert choice is not None and choice.url.endswith("/aac.m3u8")  # (the default)
    assert choice.offer.kind is None and not choice.offer.told


def test_a_master_with_a_protected_session_key_is_refused() -> None:
    text = (
        "#EXTM3U\n"
        '#EXT-X-SESSION-KEY:METHOD=SAMPLE-AES,URI="skd://x",'
        'KEYFORMAT="com.apple.streamingkeydelivery"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=128000,CODECS="mp4a.40.2"\nsong.m3u8\n'
    )
    with pytest.raises(Unsupported, match="protected audio"):
        hls.chosen(text.encode(), URL, ("any", "lossless"))


def test_a_media_playlist_is_no_choice() -> None:
    assert hls.chosen(media("#EXTINF:6,", "a.ts"), URL, ("any", "lossless")) is None


def test_a_playlist_is_told_by_its_first_bytes() -> None:
    assert hls.listed(b"#EXTM3U\n")
    assert hls.listed(b"\xef\xbb\xbf  \r\n#EXTM3U\n#EXT-X-VERSION:3")
    assert not hls.listed(b"<?xml version")
    assert not hls.listed(b"fLaC\x00\x00")
    # As they come: decided as soon as they can be.
    assert hls.verdict(b"f") is False and hls.verdict(b"fLaC") is False
    assert hls.verdict(b"#") is None and hls.verdict(b"#EXT") is None
    assert hls.verdict(b"\xef\xbb\xbf ") is None and hls.verdict(b"#EXTM3U") is True


def test_containers_by_their_first_bytes() -> None:
    assert hls.container(b"\x00\x00\x00\x18ftypiso6") == "mp4"
    assert hls.container(b"\x47" + b"\x00" * 187 + b"\x47") == "mpegts"
    assert hls.container(b"\xff\xf1\x50\x80") == "aac"
    assert hls.container(b"\xff\xfb\x90\x00") == "mp3"
    assert hls.container(b"\x0b\x77\x00\x00\x00\x40") == "ac3"  # (bitstream ID 8)
    assert hls.container(b"\x0b\x77\x00\x00\x00\x80") == "eac3"  # (16)
    assert hls.container(b"ID3\x04") is None


def test_packed_audio_s_timestamp_tag_is_taken_off() -> None:
    tag = b"ID3\x04\x00\x00\x00\x00\x00\x05" + b"PRIV!"
    assert hls.without_id3(tag + b"\xff\xf1rest") == b"\xff\xf1rest"
    assert hls.without_id3(b"\xff\xf1rest") == b"\xff\xf1rest"
    assert hls.without_id3(b"ID3\x04\x00\x00\x80\x00\x00\x05xxxxx") == (
        b"ID3\x04\x00\x00\x80\x00\x00\x05xxxxx"
    )  # (not a synchsafe size: not a tag)


def test_decryption_refuses_what_is_not_whole_blocks() -> None:
    with pytest.raises(ValueError):
        hls.decrypted(b"x" * 15, bytes(16), bytes(16))


def test_tags_are_told_by_their_whole_names_at_a_line_s_start() -> None:
    """A comment that mentions a master tag leaves a media playlist one; a master playlist
    with media directives in it (skipped segments, a key, a map) is refused."""
    plan = hls.plan(media("# see #EXT-X-STREAM-INF: in the master", "#EXTINF:6,", "a.ts"), URL)
    assert len(plan.segments) == 1
    assert (
        hls.chosen(
            media("# see #EXT-X-STREAM-INF:", "#EXTINF:6,", "a.ts"), URL, ("any", "lossless")
        )
        is None
    )
    master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=1,CODECS="mp4a.40.2"\nv.m3u8\n'
    for directive in (
        "#EXT-X-SKIP:SKIPPED-SEGMENTS=3",
        '#EXT-X-KEY:METHOD=AES-128,URI="k"',
        '#EXT-X-MAP:URI="i.mp4"',
    ):
        with pytest.raises(Unsupported, match="master and media"):
            hls.chosen((master + directive + "\n").encode(), URL, ("any", "lossless"))


def test_a_variable_in_a_key_s_address_is_refused() -> None:
    with pytest.raises(Unsupported, match="variables"):
        hls.plan(media('#EXT-X-KEY:METHOD=AES-128,URI="{$host}/k"', "#EXTINF:6,", "a.ts"), URL)


def test_a_byte_order_mark_cut_short_tells_nothing_yet() -> None:
    assert hls.verdict(b"\xef") is None and hls.verdict(b"\xef\xbb") is None
    assert hls.verdict(b"\xef\xbb\xbf#EXT") is None
    assert hls.verdict(b"\xef\xbb\xbf#EXTM3U") is True
    assert hls.verdict(b"\xef\xbc") is False  # (not a byte order mark)
