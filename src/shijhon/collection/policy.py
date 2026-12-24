# ruff: noqa: S608 -- SQL identifiers are constants or validated; values are bound.
"""The library policy, shared by both native and REST queries.

Each account has one built-in library, **Your library**: what the account keeps.

- **Imported music files**, and the songs its imports were linked to: their whole albums
  (every original while the library's originals are shared, ``legacy_shared``).
- **Favorites**: a favorited song joins as that song; a favorited album joins whole. A
  favorited artist adds nothing (the artists list shows it, below).
- **Explicit adds** (``collection_reasons`` 'add': the dashboard's Search catalog and New
  releases, an agent's ``add_to_library``): their whole albums.
- **Hand choices** on the Collection page win, per song; a song added by hand brings its
  whole album.

Plays, ratings, playlists (also imported ones), Shijhon's publications, preparations,
downloads, shares, bookmarks and queues add nothing. Taking a reason back (an unstar)
takes out what it brought, unless another reason or a hand choice holds it.

The lists of an app read the library at three levels (``levels``): songs (bit 1: song
lists, shuffle, genres, searches' songs), albums (bit 2) and artists (bit 4). With the
account's albums list ``whole`` (the default), an album is listed only when it is held as
an album - own files, a favorited album, an explicit add, a hand-added album - and the
artists list holds the artists of those albums and the artists the account favorited
(``favorite_artists``: by each artist's own ID, as the lists' artist edges have it).
With ``any``, every album and artist with a song in the library is listed.

Custom libraries hold hand choices only, at every level. Another account's actions never
change an account's library."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping

from shijhon.collection.contracts import CollectionError, Predicate

_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z_0-9]*\Z")
_EXPRESSION = re.compile(r"(?:[A-Za-z_][A-Za-z_0-9]*\.)?[A-Za-z_][A-Za-z_0-9]*\Z")
_PLACE = re.compile(r"@(owner|library|profile|selected)\b")
# Credit of an import whose song the library already had (``music_imports/overlap.py``):
# the importer's own import, also when that song is a catalog song Shijhon added.
LINK_GLOB = "link:*"
# The selection of Your library, as ``collection_preferences.active_profile_id`` says it.
LIBRARY = "library"
LIBRARY_NAME = "Your library"
# Levels of a song in a selection (``levels``): which lists show it.
SONGS, ALBUMS, ARTISTS = 1, 2, 4
EVERY_LEVEL = SONGS | ALBUMS | ARTISTS
# The level each kind of the list cache's edges reads (``query_index``).
EDGE_LEVEL = "CASE e.kind WHEN 'album' THEN 2 WHEN 'artist' THEN 4 ELSE 1 END"


def own_sql(track: str, credit: str) -> str:
    """Whether a song is the owner's own import: an original credited to them (or every
    original while originals are shared, ``legacy_shared``; ``lp`` is the library policy)
    or a song their import was linked to. ``track``/``credit``: the aliases of
    ``collection_tracks`` and the owner's ``collection_originals`` row (LEFT JOINed, so
    never NULL: ``NOT`` of it must stay true or false)."""
    return (
        f"(({track}.original=1 AND (lp.mode='legacy_shared' OR {credit}.owner_id IS NOT NULL))"
        f" OR coalesce({credit}.provenance_id,'') GLOB '{LINK_GLOB}')"
    )


def library_profile_id(owner_id: str) -> str:
    """The membership profile of the account's Your library: its hand choices."""
    return "library-" + hashlib.sha256(owner_id.encode()).hexdigest()[:32]


def real_audio_predicate(
    library_id: str, *, song_expression: str = "id", database: str = "main"
) -> Predicate:
    """The songs of the library whose audio is in it, for an account that gets real audio
    only ([placeholders] real_audio_accounts): an owned or imported file, or a placeholder
    whose delivered audio is in place - never a silent placeholder (also not one an owned
    recording plays for: that recording is listed itself), nor a file in the placeholder
    folder that no placeholder row tells of (one being written, or left by a stop). The
    placeholder rows are read in the same snapshot as the list they select from.
    Independent of the account's library choices."""
    if not _IDENTIFIER.fullmatch(database) or not _EXPRESSION.fullmatch(song_expression):
        raise CollectionError("Invalid collection query identifier.")
    return Predicate(
        f"EXISTS (SELECT 1 FROM {database}.collection_tracks ct "
        f"WHERE ct.library_id=? AND ct.song_id={song_expression} AND ct.present=1 "
        f"AND NOT EXISTS (SELECT 1 FROM {database}.placeholders p "
        "WHERE p.song_id=ct.song_id AND p.state<>'delivered') "
        f"AND (ct.original=1 OR EXISTS (SELECT 1 FROM {database}.placeholders p "
        "WHERE p.song_id=ct.song_id AND p.state='delivered')) "
        f"AND EXISTS (SELECT 1 FROM {database}.collection_index ci "
        "WHERE ci.library_id=ct.library_id AND ci.generation<>'' AND ci.updated_at>0))",
        (library_id,),
    )


def _fill(
    template: str, values: Mapping[str, str | None], keys: Mapping[str, str] | None = None
) -> Predicate:
    """``template`` with its ``@owner``, ``@library``, ``@profile`` and ``@selected``
    bound: as parameters in their order, or as the SQL expressions ``keys`` gives (then the
    subquery has no parameters)."""
    if keys is not None:
        return Predicate(_PLACE.sub(lambda m: keys[m.group(1)], template), ())
    params = tuple(values[m.group(1)] for m in _PLACE.finditer(template))
    return Predicate(_PLACE.sub("?", template), params)


def _checked(database: str) -> str:
    if not _IDENTIFIER.fullmatch(database):
        raise CollectionError("Invalid collection query identifier.")
    return database


def kept_albums_sql(database: str = "main") -> str:
    """The albums of ``@library`` that ``@owner``'s Your library holds as albums, as one
    uncorrelated subquery (SQLite reads it once per statement): those with one of its
    imports (every original while the originals are shared; a song its import was linked
    to), the albums it favorited, the albums of its explicit adds, and the albums of songs
    it added by hand (``@profile``: Your library's membership profile)."""
    d = _checked(database)
    return (
        f"SELECT r.album_id FROM {d}.collection_tracks r JOIN {d}.collection_library_policy rp"
        " ON rp.library_id=r.library_id WHERE r.library_id=@library AND r.original=1"
        " AND r.present=1 AND rp.mode='legacy_shared'"
        f" UNION SELECT r.album_id FROM {d}.collection_originals ro JOIN {d}.collection_tracks r"
        " ON r.library_id=ro.library_id AND r.track_key=ro.track_key"
        " WHERE ro.owner_id=@owner AND ro.library_id=@library AND r.present=1"
        f" AND (r.original=1 OR ro.provenance_id GLOB '{LINK_GLOB}')"
        f" UNION SELECT f.item_id FROM {d}.collection_favorites f"
        " WHERE f.owner_id=@owner AND f.library_id=@library AND f.kind='album'"
        # An explicit add: the album verified when it was added, and the album its release
        # is now (its placeholders, the owned album it matched, its songs in the index).
        f" UNION SELECT k.album_id FROM {d}.collection_reasons k"
        " WHERE k.owner_id=@owner AND k.library_id=@library AND k.reason='add'"
        " AND k.album_id<>''"
        f" UNION SELECT r.album_id FROM {d}.collection_reasons k JOIN {d}.releases r"
        " ON r.ref=k.item WHERE k.owner_id=@owner AND k.library_id=@library"
        " AND k.reason='add'"
        f" UNION SELECT m.album_id FROM {d}.collection_reasons k JOIN {d}.album_matches m"
        " ON m.release_ref=k.item AND m.outcome='complete'"
        " WHERE k.owner_id=@owner AND k.library_id=@library AND k.reason='add'"
        # Look up the account's adds by release. With no table statistics SQLite
        # can instead read every track in the library, even for an empty list.
        f" UNION SELECT r.album_id FROM {d}.collection_reasons k"
        f" CROSS JOIN {d}.collection_tracks r INDEXED BY collection_tracks_release"
        " ON r.release_key=k.item AND r.library_id=k.library_id"
        " WHERE k.owner_id=@owner AND k.library_id=@library AND k.reason='add'"
        f" UNION SELECT r.album_id FROM {d}.collection_membership hm JOIN {d}.collection_tracks r"
        " ON r.library_id=hm.library_id AND r.track_key=hm.track_key"
        " WHERE hm.owner_id=@owner AND hm.library_id=@library AND hm.profile_id=@profile"
        " AND hm.saved=1"
    )


def favorites_sql(kind: str, database: str = "main") -> str:
    """The IDs of ``@owner``'s favorites of a kind (song, album, artist), one subquery."""
    assert kind in ("song", "album", "artist")
    return (
        f"SELECT f.item_id FROM {_checked(database)}.collection_favorites f"
        f" WHERE f.owner_id=@owner AND f.library_id=@library AND f.kind='{kind}'"
    )


def chosen_albums_sql(database: str = "main", profile: str = "@selected") -> str:
    """The albums with a song ``@owner`` added by hand to the custom library ``profile``
    (an SQL expression of its ID), as one subquery."""
    d = _checked(database)
    return (
        f"SELECT r.album_id FROM {d}.collection_membership hm JOIN {d}.collection_tracks r"
        " ON r.library_id=hm.library_id AND r.track_key=hm.track_key"
        " WHERE hm.owner_id=@owner AND hm.library_id=@library AND hm.saved=1"
        f" AND hm.profile_id={profile}"
    )


def kept_albums(
    owner_id: str, library_id: str, *, database: str = "main", keys: Mapping[str, str] | None = None
) -> Predicate:
    """``kept_albums_sql`` bound."""
    return _fill(
        kept_albums_sql(database),
        {"owner": owner_id, "library": library_id, "profile": library_profile_id(owner_id)},
        keys,
    )


def levels(
    owner_id: str,
    library_id: str,
    *,
    song_expression: str = "id",
    database: str = "main",
    profile_id: str | None = None,
) -> Predicate:
    """The levels (``SONGS`` | ``ALBUMS`` | ``ARTISTS``) at which the account's selection
    holds a song, as one SQL integer (0: not at all), inside the caller's SQLite snapshot.

    Intersect current native permissions BEFORE counts/order/pagination. When
    ``profile_id`` is omitted, SQL resolves the active selection inside the same read
    transaction as the native list/count; no Python pre-read races activation. Your
    library (``library``) by its rule and its hand choices, a custom library by its hand
    choices (every level). Explicit foreign/archived/missing profiles fail closed. Values
    are always bound; the only SQL interpolation is validated [alias.]column and database
    identifiers."""
    if not _IDENTIFIER.fullmatch(database) or not _EXPRESSION.fullmatch(song_expression):
        raise CollectionError("Invalid collection query identifier.")
    d = database
    selection = (
        f"(SELECT COALESCE(@selected,(SELECT active_profile_id FROM {d}.collection_preferences"
        f" WHERE owner_id=@owner),'{LIBRARY}'))"
    )
    # Per song a few index lookups: the selection (and whether it is a custom library),
    # the albums list choice and the rule's sets are each read once per statement.
    held = "COALESCE(s.choice,s.kept OR s.favorite)"
    template = (
        f"COALESCE((SELECT CASE WHEN s.selected='{LIBRARY}' THEN CASE WHEN {held}"
        " THEN CASE WHEN s.every OR s.kept THEN 7 ELSE 1 END ELSE 0 END"
        " WHEN s.custom IS NOT NULL THEN 7*(COALESCE(s.custom_choice,s.custom_album)=1)"
        " ELSE 0 END FROM (SELECT cv.id AS selected,cv.custom AS custom,"
        "COALESCE(cv.every,0) AS every,"
        f"ct.album_id IN ({kept_albums_sql(d)}) AS kept,"
        f"(SELECT m.saved FROM {d}.collection_membership m WHERE m.owner_id=@owner"
        " AND m.profile_id=@profile AND m.library_id=ct.library_id"
        " AND m.track_key=ct.track_key) AS choice,"
        f"ct.song_id IN ({favorites_sql('song', d)}) AS favorite,"
        f"(SELECT mc.saved FROM {d}.collection_membership mc WHERE mc.owner_id=@owner"
        " AND mc.profile_id=cv.id AND mc.library_id=ct.library_id"
        " AND mc.track_key=ct.track_key) AS custom_choice,"
        f"ct.album_id IN ({chosen_albums_sql(d, selection)}) AS custom_album"
        " FROM (SELECT v.id,(SELECT 1 FROM "
        f"{d}.collection_profiles cp WHERE cp.owner_id=@owner AND cp.id=v.id"
        " AND cp.kind='custom' AND cp.archived=0) AS custom,"
        f"(SELECT p.album_list='any' FROM {d}.collection_preferences p"
        f" WHERE p.owner_id=@owner) AS every FROM (SELECT {selection} AS id) v) cv"
        f" JOIN {d}.collection_tracks ct WHERE ct.library_id=@library"
        f" AND ct.song_id={song_expression} AND ct.present=1"
        f" AND EXISTS (SELECT 1 FROM {d}.collection_index ci WHERE ci.library_id=@library"
        " AND ci.generation<>'' AND ci.updated_at>0)"
        # (No policy for the library: nothing, fail closed.)
        f" AND EXISTS (SELECT 1 FROM {d}.collection_library_policy lp"
        " WHERE lp.library_id=@library)) s),0)"
    )
    return _fill(
        template,
        {
            "owner": owner_id,
            "library": library_id,
            "profile": library_profile_id(owner_id),
            "selected": profile_id,
        },
    )


def favorite_artists(
    owner_id: str, library_id: str, *, database: str = "main", profile_id: str | None = None
) -> Predicate:
    """The artists the account's artists list shows because it favorited them, as one
    subquery of Navidrome artist IDs: with Your library selected and its albums list
    ``whole`` (with ``any`` the artists of the songs it keeps are listed, favorited or not;
    a custom library holds its hand choices only). Each artist is matched by its own ID,
    wherever it is credited - an album artist, a song's artist, a participant - never by
    the artist of a song it shares. No policy for the library: none (fail closed)."""
    d = _checked(database)
    return _fill(
        f"SELECT f.item_id FROM {d}.collection_favorites f"
        " WHERE f.owner_id=@owner AND f.library_id=@library AND f.kind='artist'"
        f" AND COALESCE(@selected,(SELECT active_profile_id FROM {d}.collection_preferences"
        f" WHERE owner_id=@owner),'{LIBRARY}')='{LIBRARY}'"
        f" AND COALESCE((SELECT p.album_list FROM {d}.collection_preferences p"
        " WHERE p.owner_id=@owner),'whole')='whole'"
        f" AND EXISTS (SELECT 1 FROM {d}.collection_library_policy lp"
        " WHERE lp.library_id=@library)",
        {"owner": owner_id, "library": library_id, "profile": None, "selected": profile_id},
    )


def predicate(
    owner_id: str,
    library_id: str,
    *,
    song_expression: str = "id",
    database: str = "main",
    profile_id: str | None = None,
) -> Predicate:
    """Whether the account's selection holds a song (its song level, ``levels``)."""
    found = levels(
        owner_id,
        library_id,
        song_expression=song_expression,
        database=database,
        profile_id=profile_id,
    )
    return Predicate(f"(({found.sql}) & {SONGS})<>0", found.params)
