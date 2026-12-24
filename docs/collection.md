# Your collection

Open **Collection** in Shijhon to choose your music. Each account has its own library,
**Your library**, while the music files stay shared. It holds what you keep:

- the music you import, and the songs your imports were linked to,
- the songs you favorite, each song on its own,
- the albums you favorite, whole,
- the albums you add, here, in **Search catalog** or through a
  connected agent, whole.

Playing, rating and putting music into playlists add nothing, and neither do imported
playlists, the **Downloads** page, app downloads, shares or bookmarks. Favoriting an artist
adds no music, but shows the artist in your apps' artist list. When you take back a
favorite, what it brought in leaves again unless something else keeps it.

On this page you can add albums and songs to Your library and remove them. A song you add
brings its whole album, and what you remove stays out, even when something would otherwise
bring it back in. For a named selection that changes only when you change it, make a
[custom library](#optional-custom-libraries).

The page says which library your music apps and the native website show. Under
**Change**, choosing a library lets you look at it without changing your apps, and **Use
in my apps** switches your apps to it. The switch applies to your whole account on every
device, and other accounts keep their own choices.

**Change** also sets what album lists in your apps show while they use Your library. By
default they show the albums
you keep as albums, and their artists together with the artists you favorited, so a
favorite song shows among your songs without its album. Choose **Every album with a song
you keep** to list those albums too. An album opened in an app always shows all its songs.

Right after installation or an upgrade, apps can say for a few minutes that the library
is being prepared. Music added to your folder later shows up by itself, and **More → Refresh
music** shows it at once.

Until an administrator completes personal library setup in **Collection → Import music**,
the library's existing music files are shared and count as every account's imports. After
that setup, new accounts start with an empty library. Another account's music, plays and
choices do not change yours, and someone else's imports enter Your library when you add
them.

A favorite counts even when made in Navidrome directly. Shijhon picks those up when it
reads your favorites, at most every five minutes while you use your apps, the native website
or this page. When an administrator has set a
[daily cap on adding](how-it-works.md#the-daily-cap-on-adding), the Collection page says
how many catalog releases you have added within 24 hours as you near it, and at the cap,
from when you can add more. The [detailed rules](reference/library-visibility.md#collection-rules)
list every action.

## Import your files

Once an administrator has [turned on music uploads](deployment.md#music-imports), choose
**Import music** in Collection to add your own music files. The steps, the supported
formats and what happens to music the library already has are in
[Import music files](music-imports.md). Importing never changes the library your apps
use, and music the library already has is linked to your import instead of added again.

Music-file imports are separate from **Import a playlist**, which takes a playlist as text
or as a playlist file such as M3U or CSV ([details](playlist-imports.md)).

## Find and choose music

Albums and artists start in a grid with their artwork, and List gives a compact view.
Search across artist, album and song names, then filter and sort the results.
**Source** and **Sort** are under **More filters**. In Earlier additions, **Sort → Most
played and liked** puts what you play and favorite first, to help you decide what to keep.

- **Show → In this library**, the default, lists the music in the library you picked.
- **Show → Not in this library** lists the music you collected that the picked library
  does not hold. Music you collected is what your libraries hold or held, and everything
  you played, rated or put into a playlist. An album or artist appears when at least one
  of its songs is outside the library, and its count includes only those songs.
- **Show → Recently played** lists the catalog music you played in the last 90 days that
  Your library does not hold, last played first, to keep what you liked.
- **Show → Everything on the server** lists all music in the library, also what other
  accounts imported or collected, so you can add it to your libraries. It is for browsing
  only, not a library your apps can use.
- **Source → Imported** shows only imported files and the songs your imports were linked
  to. **Source → From the catalog** shows every other song.

Some music you collected needs preparing before apps can show it, such as catalog songs
the cleanup removed or recent additions not indexed yet. **Prepare and add** reuses or
restores them when you approve the change. Music that cannot be restored stays out of apps
and is counted as skipped, and missing original files need importing again. Everything on
the server shows only music that is there now.

In **Not in this library**, select rows or **Select every match** to choose the matching
songs, or use a row's button to choose its whole album or artist. Adding a song brings
its whole album, except songs you removed from that library. Added songs leave this view,
and **Undo** brings them back where nothing has changed them since.

A partly included album shows how many of its songs are in the library, and how many are
imported and from the catalog. **Choose songs** opens an album's or artist's songs to
choose them one by one. It keeps the Show filter, so switch to **Not in this library** to
see the songs a library lacks. Song rows include the album name to tell versions apart.
**All songs**, or going back to albums or artists, leaves that list, and **Reset
filters** clears the filters.

An album opened in a music app shows its complete track list, and opening it adds
nothing. Library lists, synchronization, shuffle and search in apps use the library you
chose for them. Shuffle can play songs whose audio is not downloaded yet, as albums do.
A search also shows a catalog song or album when its copy in the server's library is
outside the library you chose. It appears once, and playing or opening it uses that copy.

## Search the catalog

In **Search catalog**, look up a song, album or artist. Open an artist to browse
releases or follow them if you use **New releases**. You can play a song and
open its album when the catalog lists one. Choose **Add to my library** on the
album. Your app shows it after its next sync.

An album added this way joins Your library whole, and it counts toward the [daily cap on adding](how-it-works.md#the-daily-cap-on-adding) when an
administrator set one. Music with a declared open license shows its license and credit,
and **Licenses and credits**, under **More**, lists all such albums in the library.

## Bulk changes

Every library can be changed, Your library and your own imports included. A removed import
stays out of that library and keeps its file. Removing music from a
library never deletes or moves files, and favorites, playlists and listening history stay.
Large changes open a review first, while small ones start at once and offer Undo. **Back
to browsing** returns to the view you came from, and each library lists its own **Recent
changes**. A change to a whole artist covers only the music it has at that time, and its
future releases need a choice of their own.

**Select this page** selects the rows shown, and a selection stays across pages, up to
1,000 rows. **Select every match** takes all matching pages instead, or the whole
collection when no filter is set. Changing the library, Show, view or filters clears the
selection. A bar at the bottom counts what is selected and offers **Add to …** and
**Remove from …**.

The review shows exactly which songs match, how many groups they form and how many will
change visibility. Confirm to start the change in the background. Its progress stays
under **Recent changes**, also after you leave the page, and **Retry** resumes an approved
change. **Undo this change** restores the earlier choices where they have not changed
again. Songs with newer choices are skipped and counted, so Undo cannot overwrite later
work.

## Optional custom libraries

Choose **Change**, then **Create custom library**, and start from a copy of Your
library, an empty selection or a copy of another library. Rename it,
choose its songs, and switch apps to it with **Use in my apps** when it is ready. A
library started empty opens on **Not in this library**, ready for choosing its music,
and the library your apps use stays as it was.

A copy holds what its source held when you made it. Later imports, favorites, plays and
changes to the source do not change it, and a song the source left out stays out. A
custom library changes only when you change it, with one exception. Like every album in a
library, its albums take in songs that join them later, such as those Shijhon adds to
complete an album. **Archive** keeps a custom library's choices, and **Restore** brings it
back. Switch apps to another library before archiving the one they use.

## New releases

Turn on **Discovery → New releases** to see recent releases from your artists at the top of
the newest albums in your apps. The page shows whom you follow and why. Choose
**Always follow** or **Stop following** to override the automatic choices.

To hear one song from each release, make a [New from your artists
mix](playlists.md#discovery-playlists). Favorite an album to keep it in Your library.
