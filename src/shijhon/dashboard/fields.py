"""Settings pages generated from the settings definitions (``config.py``).

Each field's type, limits and built-in default decide its control and its checks; the table
below only adds words (label, help, unit, group). A setting without an entry still appears,
in its section's last group (under "Advanced settings", perhaps under its "Rarely changed"),
with a label made from its key and the field's description as its help: settings added
elsewhere show up without new dashboard code.

Numbers are text fields: a comma or a dot is the decimal separator ("4,5" and "4.5"),
spaces are ignored, and the value and its default are written by one formatter (a dot, no
trailing zeros).
"""

from __future__ import annotations

import math
import re
import types
import typing
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

import annotated_types
from pydantic import BaseModel, SecretStr
from pydantic.fields import FieldInfo


class Invalid(ValueError):
    """A value the field does not accept; the message says what to enter."""


@dataclass(frozen=True)
class Meta:
    label: str
    help: str = ""
    group: str = ""
    unit: str | None = None  # None: from the key's suffix (_seconds: "s")
    spoken: str | None = None  # the unit for screen readers ("seconds")
    options: Mapping[str, str] = field(default_factory=dict)  # choice labels
    choices: str | None = None  # "sources": a choice of the add-ons by name
    short: bool = False  # a short code (a region)
    max_length: int | None = None  # a text's length at most
    pattern: str | None = None  # a text's extra check
    pattern_error: str = ""
    cross: str = ""  # the row's message when a rule across settings fails ({other} values)
    cross_notice: str = ""
    percent: bool = False  # a share from 0 to 1 shown as a whole percentage
    # Another setting shown in this row, after this one's control and the word ``joiner``
    # (two ends of a range: "from [any] to [lossless]"); it has no row of its own.
    pair: str = ""
    joiner: str = ""


@dataclass(frozen=True)
class Group:
    key: str
    title: str
    help: str = ""
    # Under the page's "Advanced settings", collapsed: settings few people change. A section's
    # last group takes the settings the words table does not know, so it is one of these.
    more: bool = False
    # One level deeper, under "Rarely changed" inside "Advanced settings" (with ``more``):
    # the inner workings that virtually nobody needs to change.
    rare: bool = False


# The ends of a DASH quality range.
_QUALITIES = {
    "128": "128 kb/s",
    "192": "192 kb/s",
    "256": "256 kb/s",
    "320": "320 kb/s",
    "lossless": "Lossless",
}

# Each section's groups in page order: those most people change first, then the ones under
# "Advanced settings": those an advanced user may want, then (``rare``) the inner workings
# under its "Rarely changed". A group's key stays as it is (a catalog adapter names
# "connection", "albums" or "advanced" for its own settings, so the catalog's "advanced"
# stays under "Advanced settings" itself).
GROUPS: dict[str, list[Group]] = {
    "delivery": [
        Group(
            "sources",
            "Songs from add-ons",
            "When an app plays a song you don't own, Shijhon asks your add-ons for its audio,"
            " in the plan on the Add-ons page.",
        ),
        Group(
            "bulk",
            "Downloads and playlist preparation",
            "Whole songs fetched into the library, for app downloads and for playlists"
            " prepared on the Downloads page. These limits are for all users together.",
        ),
        Group(
            "dash",
            "DASH and HLS links",
            "Some add-ons link to a DASH or HLS stream instead of a file. Shijhon joins its"
            " segments into one file without converting the audio (this needs ffmpeg).",
        ),
        Group("timing", "Waiting for audio", more=True),
        Group(
            "ready",
            "Ready check",
            "For the add-ons the plan on the Add-ons page asks whether they have a song ready.",
            more=True,
        ),
        Group(
            "fallbacks",
            "Another recording",
            "When an add-on sends another recording than the catalog's, the next one is asked.",
            more=True,
        ),
        Group(
            "cooldown",
            "Add-ons that fail",
            "An add-on that keeps failing cools down: it is passed over for a while, so apps"
            " don't wait for it. Songs an add-on lacked, or just failed to play, can also skip"
            " it for a while.",
            more=True,
        ),
        Group(
            "warm",
            "Opening the next songs",
            "When a song starts playing, Shijhon opens the next songs in the app's queue (or"
            " the album) at the add-ons, so they start quickly.",
            more=True,
        ),
        Group(
            "limits",
            "Limits per user",
            "Keep one user's apps from tying up the add-ons for everyone. Over a limit,"
            " requests wait their turn; the song being played never waits.",
            more=True,
        ),
        Group("joining", "Joining DASH streams", more=True),
        Group(
            "downloads",
            "Saved audio",
            "Songs fetched whole, and streamed songs when they are kept, replace their silent"
            " placeholder for a while. Whether streams are kept, how long and how much is set"
            " on the Cleanup page.",
            more=True,
        ),
        # Rarely changed: how these features work inside.
        Group("slow", "Slow add-ons", more=True, rare=True),
        Group("ahead", "Apps that fetch ahead", more=True, rare=True),
        Group("warm_more", "How the next songs are opened", more=True, rare=True),
        Group(
            "addons",
            "Limits per add-on",
            "Limits on what Shijhon sends each add-on, for all users together; add-ons at one"
            " address count separately. An add-on can be given other limits on the Add-ons"
            " page.",
            more=True,
            rare=True,
        ),
        Group("joining_more", "Fetching and keeping DASH streams", more=True, rare=True),
        Group("advanced", "Connections to the add-ons", more=True, rare=True),
    ],
    "fill": [
        # The page's main switch, beside the sentence that says what it does.
        Group("main", "Completing albums"),
        Group("albums", "Completed albums", more=True),
        # Rarely changed: how matching works inside.
        Group(
            "matching",
            "Matching",
            "Albums are matched with a catalog release when an app opens them, and in the"
            " background.",
            more=True,
            rare=True,
        ),
        Group(
            "background",
            "Background matching",
            "Albums an app opens while it syncs, failed matches and the background check are"
            " matched in the background.",
            more=True,
            rare=True,
        ),
        Group(
            "pace",
            "Background check",
            "The paced check of every album in your library while completing albums is on.",
            more=True,
            rare=True,
        ),
    ],
    "cleanup": [Group("cleanup", "Cleanup settings")],
    "agents": [Group("address", "Address")],
    "notifications": [
        Group("address", "Where notifications go"),
        Group(
            "events",
            "What is reported",
            "Each is sent once when it begins, not again while it lasts, and at most once an"
            " hour about the same thing.",
            more=True,
        ),
    ],
    "audiomuse": [
        Group("connection", "Connection"),
        Group("advanced", "Requests and reading the analysis", more=True),
    ],
    "listenbrainz": [
        Group("listenbrainz", "ListenBrainz"),
        Group("advanced", "Requests to ListenBrainz", more=True),
    ],
    "catalog": [
        Group("connection", "Connection"),
        Group("albums", "Albums and songs"),
        Group("artists", "Artist pictures and credits", more=True),
        Group("covers", "Covers", more=True),
        Group(
            "cover_cache",
            "Cover cache and fetching ahead",
            "Resized covers are kept on disk, and the first covers of a page with catalog"
            " items are fetched before the app asks for them.",
            more=True,
            rare=True,
        ),
        Group(
            "releases",
            "New releases",
            "Each person can follow their favorite and most played artists on their New"
            " releases page. Their new releases then lead the newest albums in their apps.",
            more=True,
        ),
        Group("advanced", "Requests to the catalog", more=True),
    ],
}

_WRITE_ONLY = "Write-only: stored on the server and never shown."

# The words of each setting; a section's settings appear in this order.
META: dict[str, dict[str, Meta]] = {
    "delivery": {
        "bulk_downloads": Meta(
            "Songs fetched at once",
            "Whole songs fetched at the same time. More wait their turn, and playback goes"
            " first. 0: no limit.",
            "bulk",
            unit="songs",
        ),
        "addon_downloads": Meta(
            "Songs fetched per add-on",
            "Whole songs fetched from one add-on at the same time. Add-ons that share an"
            " account or worker share this limit; set exceptions and shared groups on the"
            " Add-ons page. 0: no limit.",
            "bulk",
            unit="songs",
        ),
        "budget_seconds": Meta(
            "Default step and download time",
            "A new step's time in the plan: how long its add-ons try before the next step's"
            " join them (each step's time is set on the Add-ons page). It is also how long an"
            " add-on without a time of its own has for a download or a song prepared ahead,"
            " when nobody waits and the add-ons are asked one at a time.",
            "sources",
            cross="Must be at most the longest wait ({max_wait_seconds} s), or apps give up"
            " before an add-on has had its time.",
            cross_notice="is above the longest wait.",
        ),
        "dash": Meta(
            "Play DASH links",
            "Off: an add-on's DASH link is not played, and the next add-on is asked. HLS links"
            " still play.",
            "dash",
        ),
        "quality_default": Meta(
            "Lowest quality for listeners",
            "Compressed audio (MP3, AAC, Opus…) needs at least this bitrate and 44.1 kHz."
            " Lossless audio (FLAC, ALAC…) needs only the 44.1 kHz, and with Lossless nothing"
            " else is accepted. A song whose file is below it plays from the add-ons when"
            " they have it, and such a file does not play for a catalog song. Each person can"
            " choose their own on their Audio quality page; this applies to those who haven't.",
            "sources",
            options={
                "any": "Any",
                "128": "Compressed 128 kb/s",
                "160": "Compressed 160 kb/s",
                "192": "Compressed 192 kb/s",
                "256": "Compressed 256 kb/s",
                "320": "Compressed 320 kb/s",
                "lossless": "Lossless only",
            },
        ),
        "dash_quality_from": Meta(
            "DASH and HLS quality: from",
            "The highest quality a stream offers within this range is played. A stream with"
            " none in the range is not played, and the next add-on is asked.",
            "dash",
            options=_QUALITIES | {"any": "Any"},
            pair="dash_quality_to",
            joiner="to",
            cross="Must be at most the other end ({dash_quality_to}).",
            cross_notice="is above the other end of the range.",
        ),
        "dash_quality_to": Meta("DASH and HLS quality: to", "", "dash", options=_QUALITIES),
        "ready_checks": Meta(
            "Ask which add-ons have the song ready",
            "Set on the Add-ons page.",
            "ready",
        ),
        "ready_handover_seconds": Meta(
            "Ready add-on takes over after",
            "Set on the Add-ons page.",
            "ready",
        ),
        "max_wait_seconds": Meta(
            "Longest wait",
            "The most an app waits for a song's first audio, whatever the routing and the"
            " steps' times. Keep it below the apps' own timeouts.",
            "timing",
            cross="Must be at least the time for a new step ({budget_seconds} s), or apps give"
            " up before an add-on has had its time.",
            cross_notice="is below the time for a new step.",
        ),
        "availability_timeout_seconds": Meta(
            "Ready check timeout",
            "How long add-ons have to answer whether they have a song ready.",
            "ready",
        ),
        "seek_timeout_seconds": Meta(
            "Seek timeout", "How long a jump within a playing song may take.", "timing"
        ),
        "ahead_window_seconds": Meta(
            "Fetch-ahead detection",
            "Some apps fetch the next songs as soon as one starts. A song requested this soon"
            " after another on the same app, and not reported as playing, counts as fetched"
            " ahead: such songs go to the plan's first add-on, one at a time, after the song"
            " being played has started. 0: off.",
            "ahead",
        ),
        "prepare_when_not_ready": Meta(
            "Prepare for next time",
            "When add-ons are asked whether they have a song ready (on the Add-ons page) and"
            " none has, one of them is asked to prepare it for the next play.",
            "ready",
        ),
        "length_tolerance_seconds": Meta(
            "Length difference allowed",
            "Audio whose length differs from the catalog's by more than these seconds, or by"
            " this share of the song's length if that is larger, is taken as another"
            " recording, and the next add-on is asked. Both 0: no check.",
            "fallbacks",
            pair="length_tolerance_percent",
            joiner="or",
        ),
        "length_tolerance_percent": Meta(
            "Length difference as a share",
            "The same limit, as a share of the song's length.",
            "fallbacks",
            unit="%",
            spoken="percent",
        ),
        "cooldown_seconds": Meta(
            "Cooldown",
            "How long an add-on that cools down is passed over.",
            "cooldown",
        ),
        "cooldown_errors": Meta(
            "Failures before cooldown",
            "An add-on cools down after this many errors in a row (server errors, no"
            " connection, broken answers; a missing song or a slow answer is not an error),"
            " or after this many timeouts with no audio delivered in between. It cools down"
            " again after each further one until it delivers audio. 0 errors: errors never"
            " cool it down.",
            "cooldown",
            unit="errors",
            pair="cooldown_timeouts",
            joiner="or",
        ),
        "cooldown_timeouts": Meta(
            "Timeouts before cooldown",
            "An add-on cools down after this many timeouts with no audio delivered in"
            " between, and again after each further one until it delivers.",
            "cooldown",
            unit="timeouts",
        ),
        "slow_after": Meta(
            "Slow after",
            "An add-on still trying when another one has sent the song counts as slow, toward"
            " its cooldown, once it is past its step's time and this many times its usual time"
            " to first audio. An add-on with no usual time yet is slow once it is past its"
            " step's time. The last step, which has no time of its own, counts the default"
            " step and download time as its time."
            " Each add-on can have its own value in its settings.",
            "slow",
            unit="times usual",
            spoken="times its usual time",
        ),
        "miss_hours": Meta(
            "Songs an add-on lacks",
            "A song an add-on didn't have isn't asked of it again for this long. 0: off.",
            "cooldown",
        ),
        "retry_skip_seconds": Meta(
            "Retries skip failed add-ons",
            "When an app retries a song that just failed, the add-ons that failed or lacked"
            " it within this time are skipped. 0: every retry asks them all.",
            "cooldown",
        ),
        "warm_ahead_depth": Meta(
            "Next songs opened",
            "How many of the next songs are opened when one starts playing. 0: off.",
            "warm",
            unit="songs",
        ),
        "warm_ahead_jobs": Meta(
            "Plays at once",
            "How many playing songs have their next songs opened at the same time, for all"
            " listeners together. More wait their turn; songs being played always go first.",
            "warm_more",
            unit="plays",
        ),
        "warm_ahead_delay_seconds": Meta(
            "Wait before opening",
            "How long after a song's first audio the next ones are opened.",
            "warm_more",
        ),
        "warm_ahead_budget_seconds": Meta(
            "Time to open one", "How long opening one of the next songs may take.", "warm_more"
        ),
        "prefetch_memory_seconds": Meta(
            "Remembered for",
            "An app that fetches the next songs itself gets none opened for it, for this long"
            " after it last did.",
            "ahead",
        ),
        "download_timeout_seconds": Meta(
            "Download timeout", "How long fetching one whole song may take.", "timing"
        ),
        "keep_streamed_audio": Meta(
            "Keep streamed songs",
            "Every song Shijhon receives in full while an app streams it replaces its silent"
            " placeholder, as a downloaded song does. Shijhon reads a song on to its end while"
            " the app stays connected, also one the app only loaded ahead; a song the app"
            " left before then isn't kept. The limits below apply to it too.",
            "downloads",
        ),
        "stream_conversions": Meta(
            "Conversions while streaming",
            "When an app asks for MP3, Opus or AAC (or a lower bitrate) that Navidrome would"
            " convert, Shijhon converts the song as it arrives, so it starts at once. This"
            " many at most run at the same time; past them, the song is downloaded first and"
            " Navidrome converts it. 0: always download first.",
            "sources",
            unit="songs",
        ),
        "delivered_days": Meta(
            "Kept unused for",
            "A saved song goes back to its silent placeholder after this many days unused."
            " 0: no age limit.",
            "downloads",
        ),
        "delivered_gb": Meta(
            "Size limit",
            "When saved songs take more than this in all, the least recently used go back"
            " first. 0: no size limit.",
            "downloads",
            unit="GB",
            spoken="gigabytes",
        ),
        "user_routings": Meta(
            "Songs looked up per user",
            "Songs one user's apps look up at the add-ons at the same time. 0: no limit.",
            "limits",
            unit="songs",
        ),
        "user_downloads": Meta(
            "Songs fetched per user",
            "Whole songs fetched for one user at the same time: app downloads, playlist"
            " preparation and plays that need converting. Ordinary streaming doesn't count."
            " 0: no limit.",
            "limits",
            unit="songs",
        ),
        "user_downloads_per_hour": Meta(
            "Hourly download quota",
            "Whole songs one user may start fetching in an hour. A share link counts as a"
            " user. This counts Shijhon's own fetches, not what an add-on account has left."
            " 0: off.",
            "limits",
            unit="songs",
        ),
        "user_download_burst": Meta(
            "Quota burst",
            "With an hourly quota: how many fetches may start right away after a quiet while;"
            " the rest are spread evenly over the hour. 0: the whole hour's quota at once."
            " Ignored while the quota is off.",
            "limits",
            unit="songs",
        ),
        "addon_requests_per_second": Meta(
            "Requests a second",
            "Requests sent to one add-on each second: lookups, links and ready checks. Add-ons"
            " at one address count separately. More wait their turn. 0: no limit.",
            "addons",
            unit="/s",
            spoken="requests a second",
        ),
        "addon_request_burst": Meta(
            "Requests at once",
            "How many requests may go at once after a quiet moment, before the rate above applies.",
            "addons",
            unit="requests",
        ),
        "addon_audio_openings": Meta(
            "Songs opened at once",
            "Songs whose audio one add-on is asked for at the same time. The song being"
            " played never waits. 0: no limit.",
            "addons",
            unit="songs",
        ),
        "addon_preparations": Meta(
            "New preparations per add-on",
            "Songs one add-on may be asked to prepare at the same time, for downloads and"
            " playlists, when it hasn't confirmed their audio is ready. Each counts until the"
            " add-on starts sending audio; for an add-on without a cache check, every song"
            " does. Add-ons that share an account or worker share this limit. 0: no limit.",
            "addons",
            unit="songs",
        ),
        "dash_start": Meta(
            "DASH songs start",
            "At once: a song plays from its first segments. When joined: it plays once all its"
            " segments are joined into one file. Either way the app is sent the FLAC, MP3 or"
            " M4A file that goes into the library.",
            "joining",
            options={"at_once": "At once", "complete": "When joined"},
        ),
        "dash_segments_at_once": Meta(
            "Segments at once",
            "How many of a song's segments are fetched at the same time.",
            "joining_more",
            unit="segments",
        ),
        "dash_joins_at_once": Meta(
            "Songs joined at once",
            "DASH songs fetched and joined at the same time, for all listeners together. More"
            " wait their turn; the songs being played never wait.",
            "joining_more",
            unit="songs",
        ),
        "dash_cache_mb": Meta(
            "Joined files kept",
            "Space for joined files, kept for later plays and seeks. Past this size, the least"
            " recently used go first. 0: only the newest is kept.",
            "joining_more",
        ),
        "request_timeout_seconds": Meta(
            "Add-on request timeout",
            "How long one request to an add-on may take outside a play, or as long as the"
            " add-on's time for a download when that is longer. In a song's start an app waits"
            " for, the add-on's requests for the song may take until the app stops waiting.",
            "advanced",
        ),
        "pin_ttl_seconds": Meta(
            "Link reuse",
            "How long a song keeps the add-on and link it played from, for seeks and repeats.",
            "advanced",
        ),
    },
    "fill": {
        "enabled": Meta(
            "Complete partly owned albums",
            "Off: albums you own part of show only your songs, and nothing is added to"
            " complete them. Songs added already stay.",
            "main",
        ),
        "complete_lists": Meta(
            "Complete albums in lists",
            "Album lists and searches also show a completed album's full song count and"
            " length. Off: they show the songs in your library until the missing ones are"
            " added.",
            "albums",
        ),
        "refresh_track_lists": Meta(
            "Read track lists again",
            "The background check reads the track lists of releases in your library again,"
            " each about once a month and once a week while it is new. It adds tracks the"
            " catalog has added since and corrects the lengths of songs that have no audio"
            " yet.",
            "albums",
        ),
        "open_budget_seconds": Meta(
            "Wait for a match on first view",
            "How long an album opened for the first time waits for its catalog match. After"
            " that it shows only your songs, and the match goes on in the background.",
            "matching",
        ),
        "sync_albums": Meta(
            "Albums before background matching",
            "An app that opens this many unmatched albums within this time is syncing: those"
            " albums show your songs at once and are matched in the background.",
            "background",
            unit="albums",
            pair="sync_seconds",
            joiner="within",
        ),
        "sync_seconds": Meta(
            "Counted within", "The time window for the count above.", "background"
        ),
        "retry_hours": Meta(
            "Retry after a failure",
            "A match that failed is tried again after this long, then after twice as long"
            " each time.",
            "background",
        ),
        "background_pause_seconds": Meta(
            "Pause between background matches",
            "The pause between albums matched in the background, and after each track list"
            " change the background check writes.",
            "background",
        ),
        "pass_start_seconds": Meta(
            "First check after",
            "How long after Shijhon starts the background check first runs.",
            "pace",
        ),
        "pass_interval_hours": Meta(
            "Check repeats every",
            "How often the background check looks again for new albums and failed matches.",
            "pace",
        ),
        "pass_requests_per_second": Meta(
            "Catalog requests per second",
            "The most requests the background check sends the catalog each second.",
            "pace",
            unit="per s",
            spoken="requests per second",
        ),
    },
    "search": {
        "budget_seconds": Meta(
            "Wait for the catalog",
            "How long a search or an artist page waits for the catalog. The answer goes out"
            " as soon as the catalog replies; after this time, your library's results are"
            " shown alone. The lookup goes on, so the same search asked again has them.",
            "settings",
        ),
        "radio_max_age_days": Meta(
            "Refresh radios after",
            "A radio and an artist's similar artists are saved, so they answer at once the"
            " next time. A saved one older than this is still shown, and made again in the"
            " background with what is similar now.",
            "settings",
        ),
        "radio_varied_picks": Meta(
            "Vary the songs of a radio",
            "When an app asks a radio for fewer songs than it has, they are picked at random"
            " from its most similar songs, so an app asking for a few at a time does not get"
            " the same ones each time. An app asking for all of them gets the same songs, in"
            " an order that may change. Off: always the radio's first songs, in order.",
            "settings",
        ),
    },
    "cleanup": {
        "mode": Meta(
            "Cleanup",
            "Once a day, whole releases that Shijhon added and nobody has used are taken out"
            " of the library again. Dry run only lists them. A release taken out comes back"
            " when one of its songs is used.",
            "cleanup",
            options={"off": "Off", "dry_run": "Dry run", "on": "On"},
        ),
        "unused_days": Meta(
            "Taken out after",
            "A release nobody has used is taken out this many days after it was added.",
            "cleanup",
        ),
        "catalog_albums": Meta(
            "Take out catalog albums",
            "Catalog albums added to your library when one of their songs was used.",
            "cleanup",
        ),
        "fills": Meta(
            "Take out songs added to your albums",
            "The songs added to complete a partly owned album. Once they are taken out, the"
            " album is still shown complete, and they are added again when one is used.",
            "cleanup",
        ),
    },
    "playlists": {
        "allow_private_api": Meta(
            "Allow AI on this machine or your network",
            "Lets Shijhon connect to AI on this machine or your network.",
        ),
    },
    "agents": {
        "public_url": Meta(
            "Agent address",
            "The address agents reach this Shijhon at, without a path, such as"
            " https://music.example.com. Agents connect to it with /shijhon/mcp added, after"
            " Shijhon's path prefix if it has one. Empty:"
            " agent access is off. Changing it signs connected agents out: they connect again"
            " at the new address.",
            "address",
            max_length=200,
        ),
        "private_http": Meta(
            "Plain HTTP on a home network",
            "Accept an http:// address on your own network, such as 192.168.x.x, a Tailscale"
            " 100.x.x.x address or a name your network knows. Sign-in passwords and agent"
            " tokens then travel unencrypted on that network.",
            "address",
        ),
    },
    "notifications": {
        "urls": Meta(
            "Apprise addresses",
            "One or more Apprise addresses, separated by spaces, such as ntfy://, discord://,"
            " tgram:// or mailto:// addresses; Apprise's documentation lists every service it"
            " can send to. Empty: nothing is sent. "
            + _WRITE_ONLY
            + " The addresses hold their services' tokens, so they are never shown or logged.",
            "address",
        ),
        "addon_sign_in": Meta(
            "An add-on needs sign-in",
            "An add-on says its operator must sign in again. The notification has the link to"
            " its page for that when the add-on gave a plain one; a link with a query or a"
            " user name stays on the Add-ons page.",
            "events",
        ),
        "cleanup_blocked": Meta(
            "The cleanup is blocked",
            "The cleanup took nothing out because what it reads as Navidrome's records does not"
            " match the library, or the library may not be written now.",
            "events",
        ),
        "usage_export": Meta(
            "The usage export is out of date",
            "The cleanup asked for a new usage export and none arrived.",
            "events",
        ),
        "import_review": Meta(
            "A music import waits for review",
            "Someone's import is checked and waits for their review. The notification names"
            " the account, not the music.",
            "events",
        ),
        "playlist_refresh": Meta(
            "A playlist refresh failed",
            "A scheduled refresh failed, which pauses that playlist's refreshes. The"
            " notification names the account, not the playlist.",
            "events",
        ),
        "snapshot_skipped": Meta(
            "An upgrade went on without a snapshot",
            "Shijhon upgraded its database at a start without the snapshot it takes first,"
            " because the snapshot could not be written. The notification names the schemas"
            " and why.",
            "events",
        ),
    },
    "audiomuse": {
        "url": Meta(
            "AudioMuse-AI address",
            "Where AudioMuse-AI answers, for example http://audiomuse:8000. Empty: sound"
            " analysis is off.",
            "connection",
        ),
        "token": Meta(
            "API token",
            "AudioMuse-AI's API token. " + _WRITE_ONLY + " It is sent only to the address above.",
            "connection",
        ),
        "server": Meta(
            "Server name in AudioMuse-AI",
            "The name or ID AudioMuse-AI gives this Shijhon among its media servers. Empty: its"
            " default server.",
            "connection",
        ),
        "reach": Meta(
            "Where AudioMuse-AI runs",
            "An address on this machine or your local network is refused unless chosen here."
            " In a container, the Docker host is on the local network.",
            "connection",
            options={"public": "Internet", "private": "Local network", "loopback": "This machine"},
        ),
        "timeout_seconds": Meta(
            "Request timeout", "How long one request to AudioMuse-AI may take.", "advanced"
        ),
        "sync_hours": Meta(
            "Read the analysis every",
            "How often Shijhon reads AudioMuse-AI's analysis of your songs. It also reads it"
            " once after starting, if the last read is older than this.",
            "advanced",
        ),
    },
    "listenbrainz": {
        "enabled": Meta(
            "Ask ListenBrainz",
            "Radio and similar artists, discovery mixes and agents use the songs and artists"
            " ListenBrainz's listeners play together, for accounts that chose ListenBrainz or"
            " Last.fm for similar songs on the Playlists page. It also gives MusicBrainz tags and"
            " ListenBrainz listening history to the accounts that chose them. Off: nothing is"
            " asked of ListenBrainz, and those accounts get Last.fm's or Navidrome's answers"
            " alone.",
            "listenbrainz",
        ),
        "token": Meta(
            "User token",
            "Optional. A ListenBrainz user token (on your ListenBrainz settings page): songs"
            " that ListenBrainz does not find by their exact names are then also looked up"
            " with its metadata lookup, which needs one. Used for everyone; it is sent only to"
            " ListenBrainz, never with anyone's account or listening. " + _WRITE_ONLY,
            "listenbrainz",
        ),
        "timeout_seconds": Meta(
            "Request timeout",
            "How long one request to ListenBrainz may take, its wait for a turn (it is asked"
            " at most once a second) and its answer together. A radio for someone with"
            " Last.fm never waits for ListenBrainz.",
            "advanced",
        ),
    },
    "catalog": {
        # Its choices are the installed catalog adapters; an adapter's own settings follow
        # it, with the words the adapter declares (``sections.fields_of``).
        "kind": Meta(
            "Catalog",
            "Where apps' searches, artist pages and album track lists get the music beyond"
            " your library: one of your add-ons that supplies a catalog, or an installed"
            " catalog adapter, the legacy way.",
            "connection",
        ),
        "twins": Meta(
            "Clean and explicit versions",
            "Which version of an album or song is shown when the catalog has both.",
            "albums",
            options={"explicit": "Explicit", "clean": "Clean", "both": "Both"},
        ),
        "user_releases_per_day": Meta(
            "Releases a user may add each day",
            "How many catalog releases one account may add to the library within 24 hours,"
            " in any way: from an app, a playlist, an import or an agent. Navidrome"
            " administrators are not counted, and neither are songs added to complete an album"
            " someone owns part of."
            " At the limit, catalog results are still shown and music in the library plays"
            " as usual. 0: no limit.",
            "albums",
            unit="releases",
        ),
        "artwork_size": Meta(
            "Cover size in the library",
            "The size of the cover saved with each catalog album added to your library.",
            "covers",
            unit="px",
        ),
        "cover_sizes": Meta(
            "Cover sizes for apps",
            "A cover an app asks for is fetched at the next of these sizes up: image servers"
            " tend to answer common sizes faster. Empty: the exact size asked for.",
            "cover_cache",
            unit="px",
        ),
        "artist_pictures": Meta(
            "Pictures for artists without one",
            "When Navidrome finds no picture for an artist in your library, the catalog"
            " artist's picture is set in Navidrome, as you could set one there yourself. A"
            " picture you replace or remove in Navidrome stays your choice, and Shijhon's"
            " goes when Navidrome's external services find one. Off: the pictures Shijhon"
            " set are removed.",
            "artists",
        ),
        "artist_lists": Meta(
            "Each artist of a joined credit",
            'When a file names several artists in one text ("A, B"), Navidrome shows them'
            " as one artist. When a catalog lists the song's artists and their names are"
            " exactly that text, Shijhon adds the list to the file, so each artist gets a"
            " page and a picture; the text the file shows stays as it is. Off: the files"
            " Shijhon changed, those still as it left them, are given back as they were.",
            "artists",
        ),
        "artist_lists_library": Meta(
            "Also fix files in your music folder",
            "With the setting above, also the files in your music folder, not only your"
            " imports and Shijhon's own songs. Your music folder must be writable for"
            " Shijhon (it is read-only in the standard setup; Diagnostics says when it is)."
            " Only the lists of artists are added, every change is recorded and can be"
            " undone: off, the files Shijhon changed, those still as it left them, are"
            " given back as they were.",
            "artists",
        ),
        "artist_lists_catalogs": Meta(
            "More catalogs for artist lists",
            "Other catalogs also asked for the lists of artists above, after the catalog in"
            " use: the names of installed catalog adapters, separated by commas, such as"
            " musicbrainz. Each is used with its adapter's default settings and asked at the"
            " background check's pace. One that is not installed or cannot be used is noted in"
            " the log and passed over. Empty: none.",
            "artists",
        ),
        "artwork_cache_mb": Meta(
            "Cover cache",
            "Disk space for resized covers. Past this size, the oldest go first. 0: none kept"
            " on disk.",
            "cover_cache",
        ),
        "artwork_cache_days": Meta(
            "Covers kept for", "How long a resized cover is kept on disk.", "cover_cache"
        ),
        "prefetch_covers": Meta(
            "Covers fetched ahead",
            "How many covers of the first catalog items on an artist page or in search results"
            " are fetched in the background, before the app asks for them. 0: none.",
            "cover_cache",
        ),
        "prefetch_parallel": Meta(
            "Covers fetched at once",
            "How many of those covers are fetched at the same time.",
            "cover_cache",
        ),
        "prefetch_burst_pages": Meta(
            "Pages before the pause",
            "An app shown this many pages with catalog items within this time is paging"
            " through them: no covers are fetched ahead for it meanwhile.",
            "cover_cache",
            unit="pages",
            pair="prefetch_burst_seconds",
            joiner="within",
        ),
        "prefetch_burst_seconds": Meta(
            "Pages counted within", "The time window for the count above.", "cover_cache"
        ),
        "new_releases_days": Meta(
            "A release is new for",
            "How long after its release date a followed artist's release leads the newest"
            " albums. 0: nobody can turn new releases on, and nothing is checked or shown.",
            "releases",
        ),
        "new_releases_most_played": Meta(
            "Most played artists followed",
            "Besides the artists of a person's favorites, this many of the artists they"
            " played most in the last 90 days are followed. 0: their favorites alone.",
            "releases",
            unit="artists",
        ),
        "new_releases_artists_per_day": Meta(
            "Artists checked a day",
            "How many artists one person's daily check asks the catalog about, those not"
            " looked at for the longest first. Someone who follows more is covered over"
            " several days.",
            "releases",
            unit="artists",
        ),
        "cache_seconds": Meta(
            "Answers reused for", "How long a catalog answer is kept and reused.", "advanced"
        ),
        "timeout_seconds": Meta(
            "Request timeout", "How long one request to the catalog may take.", "advanced"
        ),
    },
}

_SUFFIXES = (
    ("_per_second", "per s", "per second"),
    ("_mb", "MB", "megabytes"),
    ("_seconds", "s", "seconds"),
    ("_minutes", "min", "minutes"),
    ("_hours", "h", "hours"),
    ("_days", "days", "days"),
)


def spoken_unit(label: str, spoken: str) -> str:
    """The unit a screen reader hears after a setting's label: none when the label already
    has its words ("Requests a second" needs no "(requests a second)", "Songs opened at
    once" no "(songs)")."""
    said = set(re.findall(r"\w+", label.casefold()))
    if all(word in said for word in re.findall(r"\w+", spoken.casefold())):
        return ""
    return spoken


def counted(number: str, unit: str) -> str:
    """A number and its unit, a counted noun in the singular for one: "1 song", "4 songs",
    "1 switch", "2 /s", "30 s"."""
    if number == "1" and unit.isalpha() and len(unit) > 3 and unit.endswith("s"):
        unit = unit[:-2] if unit.endswith(("ches", "shes", "sses", "xes")) else unit[:-1]
    return f"{number} {unit}".strip()


def format_number(value: float | int) -> str:
    """A dot as the decimal separator, no trailing zeros and no rounding: 4.5, 9, 0.8,
    1800, 0.1234567 (the shortest text that reads back as the same number)."""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    text = format(Decimal(repr(float(value))), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def parse_number(raw: str, *, whole: bool) -> float | int:
    """A number typed with a comma or a dot as the decimal separator."""
    text = "".join(raw.split())  # spaces, also between digit groups
    if text.count(",") == 1 and "." not in text:
        text = text.replace(",", ".")
    if not re.fullmatch(r"[+-]?(\d+(\.\d*)?|\.\d+)", text):
        raise Invalid("Enter a whole number, e.g. 3." if whole else "Enter a number, e.g. 4.5.")
    number = float(text)
    if not math.isfinite(number):
        raise Invalid("Enter a number, e.g. 4.5.")
    if whole:
        if not number.is_integer():
            raise Invalid("Enter a whole number, e.g. 3.")
        return int(number)
    return number


@dataclass(frozen=True)
class SettingField:
    section: str
    key: str
    kind: str  # decimal | whole | switch | select | text | secret | path | mapping
    meta: Meta
    builtin: Any
    optional: bool = False
    low: float | None = None
    low_open: bool = False
    high: float | None = None
    high_open: bool = False
    values: tuple[str, ...] = ()  # a select's values (a Literal's)
    scale: float = 1  # shown as the value times this (a share as a percentage: 100)

    @property
    def id(self) -> str:
        return f"{self.section}-{self.key}".replace("_", "-")

    @property
    def unit(self) -> str:
        if self.meta.unit is not None:
            return self.meta.unit
        for suffix, unit, _ in _SUFFIXES:
            if self.key.endswith(suffix):
                return unit
        return ""

    @property
    def spoken(self) -> str:
        if self.meta.spoken is not None:
            return self.meta.spoken
        for suffix, unit, spoken in _SUFFIXES:
            if self.key.endswith(suffix) and self.unit == unit:
                return spoken
        return ""

    @property
    def editable(self) -> bool:
        return self.kind != "mapping"

    def options(self) -> list[tuple[str, str]]:
        return [
            (value, self.meta.options.get(value, value.replace("_", " ").capitalize()))
            for value in self.values
        ]

    def rule(self) -> str:
        """The accepted range in words: "from 1 to 60", "above 0", "at least 2"."""
        low = None if self.low is None else format_number(self.low)
        high = None if self.high is None else format_number(self.high)
        if low is not None and high is not None:
            if not self.low_open and not self.high_open:
                return f"from {low} to {high}"
            return (
                f"{'above' if self.low_open else 'from'} {low},"
                f" {'below' if self.high_open else 'up to'} {high}"
            )
        if low is not None:
            return f"above {low}" if self.low_open else f"of at least {low}"
        if high is not None:
            return f"below {high}" if self.high_open else f"of at most {high}"
        return ""

    def _range_message(self) -> str:
        if self.scale == 100:
            return f"Enter a percentage {self.rule()}, e.g. 25."
        noun = "a whole number" if self.kind == "whole" else "a number"
        rule = self.rule()
        return f"Enter {noun} {rule}." if rule else f"Enter {noun}."

    def notice(self, message: str) -> str:
        """The page notice's rule for this field (after its label)."""
        if message.startswith("Enter "):
            return "must be " + message.removeprefix("Enter ").rstrip(".") + "."
        return message[0].lower() + message[1:] if message else message

    def parse(self, raw: str | None) -> Any:
        """The value of the submitted text; raises :class:`Invalid`. Secrets are handled by
        the caller (an empty field keeps the current one)."""
        text = (raw or "").strip()
        if self.kind in ("decimal", "whole"):
            if not text:
                if self.optional:
                    return None
                raise Invalid(self._range_message())
            try:
                number = parse_number(text, whole=self.kind == "whole")
            except Invalid:
                if self.scale != 1:
                    raise Invalid(self._range_message()) from None
                raise
            if self.low is not None and (
                number <= self.low if self.low_open else number < self.low
            ):
                raise Invalid(self._range_message())
            if self.high is not None and (
                number >= self.high if self.high_open else number > self.high
            ):
                raise Invalid(self._range_message())
            return number / self.scale if self.scale != 1 else number
        if self.kind == "switch":
            return text == "true"
        if self.kind == "numbers":  # "100, 150, 200" (empty: none)
            parts = [part for part in re.split(r"[\s,;]+", text) if part]
            if not all(re.fullmatch(r"[0-9]+", part) and int(part) > 0 for part in parts):
                raise Invalid("Enter whole numbers above 0, separated by commas.")
            return sorted({int(part) for part in parts})  # as the setting keeps them
        if self.kind == "names":  # "first, second" (empty: none), each a plain name
            parts = [part.lower() for part in re.split(r"[\s,;]+", text) if part]
            if not all(re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", part) for part in parts):
                raise Invalid("Enter names of letters, digits, '-' and '_', separated by commas.")
            return list(dict.fromkeys(parts))  # each once, in the order given
        if self.kind == "select":
            if text not in self.values:
                raise Invalid("Choose one of the listed values.")
            return text
        if self.kind == "path":
            return Path(text) if text else None
        if self.meta.pattern and not re.fullmatch(self.meta.pattern, text):
            raise Invalid(self.meta.pattern_error or "Enter a valid value.")
        return text

    def show(self, value: Any) -> str:
        """The field's text for a value (never a secret's)."""
        if value is None or self.kind in ("secret", "mapping"):
            return ""
        if self.kind in ("decimal", "whole"):
            return format_number(self._shown(value))
        if self.kind in ("numbers", "names"):
            return ", ".join(str(v) for v in value)
        return str(value)

    def _shown(self, value: float) -> float:
        return round(value * self.scale, 9) if self.scale != 1 else value

    def describe(self, value: Any) -> str:
        """A value in words, for "Default …" lines."""
        if self.kind == "secret":
            return "set" if value is not None else "not set"
        if self.kind == "mapping":
            return f"{len(value)} set" if value else "none"
        if self.kind == "switch":
            return "On" if value else "Off"
        if self.kind == "numbers":
            return f"{', '.join(str(v) for v in value)} {self.unit}".strip() if value else "none"
        if self.kind == "names":
            return ", ".join(value) if value else "none"
        if self.kind == "select":
            return dict(self.options()).get(str(value), str(value))
        if value is None or value == "":
            return "None"
        if self.kind in ("decimal", "whole"):
            return counted(format_number(self._shown(value)), self.unit)
        return str(value)


def _label(key: str) -> str:
    for suffix, _, _ in _SUFFIXES:
        if key.endswith(suffix) and key != suffix.lstrip("_"):
            key = key.removesuffix(suffix)
            break
    return key.replace("_", " ").capitalize()


def _bounds(info: FieldInfo) -> dict[str, Any]:
    bounds: dict[str, Any] = {}
    for item in info.metadata:
        if isinstance(item, annotated_types.Ge):
            bounds.update(low=float(item.ge), low_open=False)  # type: ignore[arg-type]
        elif isinstance(item, annotated_types.Gt):
            bounds.update(low=float(item.gt), low_open=True)  # type: ignore[arg-type]
        elif isinstance(item, annotated_types.Le):
            bounds.update(high=float(item.le), high_open=False)  # type: ignore[arg-type]
        elif isinstance(item, annotated_types.Lt):
            bounds.update(high=float(item.lt), high_open=True)  # type: ignore[arg-type]
    return bounds


def _kind(annotation: Any) -> tuple[str, bool, tuple[str, ...]]:
    """(kind, optional, select values) of a field's type."""
    optional = False
    args = typing.get_args(annotation)
    if typing.get_origin(annotation) in (typing.Union, types.UnionType) and type(None) in args:
        optional = True
        rest = [arg for arg in args if arg is not type(None)]
        annotation = rest[0] if len(rest) == 1 else annotation
    origin = typing.get_origin(annotation)
    if origin is Literal:
        return "select", optional, tuple(str(value) for value in typing.get_args(annotation))
    if origin in (dict, Mapping) or annotation is dict:
        return "mapping", optional, ()
    if origin in (list, tuple) and typing.get_args(annotation)[:1] == (int,):
        return "numbers", optional, ()  # "100, 150, 200"
    if origin in (list, tuple) and typing.get_args(annotation)[:1] == (str,):
        return "names", optional, ()  # "first, second"
    if annotation is bool:
        return "switch", optional, ()
    if annotation is int:
        return "whole", optional, ()
    if annotation is float:
        return "decimal", optional, ()
    if annotation is SecretStr:
        return "secret", optional, ()
    if annotation is Path:
        return "path", optional, ()
    return "text", optional, ()


def section_fields(
    section: str,
    model: type[BaseModel],
    *,
    extra: Mapping[str, Meta] | None = None,
    after: str | None = None,
) -> list[SettingField]:
    """Every field of a configuration section, in the words table's order first. ``extra``:
    words for settings the table does not know (a catalog adapter's own), placed after
    the setting ``after``."""
    words = {**META.get(section, {}), **(extra or {})}
    groups = GROUPS.get(section) or [Group("settings", "Settings")]
    fallback = groups[-1].key
    found = []
    for key, info in model.model_fields.items():
        kind, optional, values = _kind(info.annotation)
        meta = words.get(key) or Meta(_label(key), info.description or "", fallback)
        if not meta.group:
            meta = Meta(**{**meta.__dict__, "group": fallback})
        bounds = _bounds(info)
        scale = 1.0
        if meta.percent:  # a share (0 to 1) typed as a percentage (12.5 accepted too)
            kind, scale = "decimal", 100.0
            bounds = {k: v * scale if k in ("low", "high") else v for k, v in bounds.items()}
        found.append(
            SettingField(
                section,
                key,
                kind,
                meta,
                info.get_default(call_default_factory=True),
                optional,
                values=values,
                scale=scale,
                **bounds,
            )
        )
    order = list(META.get(section, {}))
    if extra:
        at = order.index(after) + 1 if after in order else len(order)
        order[at:at] = [key for key in extra if key not in order]
    found.sort(key=lambda f: order.index(f.key) if f.key in order else len(order))
    return found


def grouped(section: str, fields: list[SettingField]) -> list[tuple[Group, list[SettingField]]]:
    groups = GROUPS.get(section) or [Group("settings", "Settings")]
    keys = {group.key for group in groups}
    result = []
    for group in groups:
        members = [
            f
            for f in fields
            if f.meta.group == group.key or (group is groups[-1] and f.meta.group not in keys)
        ]
        if members:
            result.append((group, members))
    return result
