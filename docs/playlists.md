# Playlists

To keep an existing ordered track list as it is, including repeated songs,
[import it](playlist-imports.md): paste artist/title lines or upload a playlist file,
review the matches, then publish.

## Agents

The main way to make playlists is your own AI agent, connected over MCP
([agent access](agent-access.md)). It chooses the songs itself, from a request such as
"make a calm evening playlist from my library", publishes them to Navidrome, and can
refresh or change the playlist later. It needs no AI connection on the server.

**Your playlists** on the **Playlists** page lists all of your account's Shijhon
playlists, each tagged with how it was made: by an agent (named), described, imported or
as a discovery mix. If you dismiss a failure on **Home**, you can still retry the
request here.

The rest of this page covers the dashboard's own tools: discovery mixes from your
listening history, described playlists made by [server AI](#server-ai), which is
optional, and preparing a playlist's audio. The [detailed rules](reference/playlists.md)
cover how these choose, publish and retry.

## Describe a playlist

Open **Playlists → Describe a playlist** in the dashboard. It needs
[server AI](#server-ai). Enter the instructions, the number of
tracks (1–100) and the most tracks per artist (1–10), then choose **Create playlist**.
A playlist with enough songs goes straight to Navidrome. To look at it first, check **Review a
preview before publication** under **Advanced**, and nothing is published until you choose
**Publish playlist**. Signing in connects your Navidrome account. If you disconnect it,
connect it again on **Playlists**.

The name is optional. Left blank, Shijhon chooses a short title from your instructions
and the chosen music, and refreshes keep that title. A name you enter is kept exactly.

Shijhon asks the AI for artists and titles, looks them up in your library and the
catalog, and has the AI choose and order only songs it found. An album or version named
in the instructions has to match: a version that cannot be verified fails rather than
taking a different remaster. If too few songs fit, you can review a shorter selection.
When the instructions ask for flow, the AI is asked for an order that uses tempo, key and energy where they are
known. With [AudioMuse-AI](sound-analysis.md) connected, facts about how songs sound are
one more hint beside the AI's own knowledge of the music.

Two options, **Use my listening history** and **Use my library as context**, are off by
default. History gives the AI up to 100 artist/title listening counts, without a timeline,
from the source of listening history chosen under [discovery
playlists](#discovery-playlists). Library context shares a sample of up to 100 songs from
your library. With both off, the AI sees your instructions, its own suggestions, the songs
found for this request with their [facts](#facts-as-hints), and the songs of any
[references](#reference-playlists-and-songs).

The request's page shows what the AI worked with and what it chose:

- the references it compared with, each with a short profile (typical energy and tempo,
  years, genres, tags);
- a one-sentence goal for the playlist;
- for each song, the AI's reason, whether it fits, partly fits or doesn't fit, where it
  comes from (your files, added by Shijhon or the catalog), whether sound analysis
  suggested it, and its year, genres, tags and key;
- with sound facts, each song's energy and tempo beside the reference's. Energy is a
  percentile in your library.

When an administrator has set a [daily cap on
adding](how-it-works.md#the-daily-cap-on-adding), a playlist is published without the
songs whose releases would pass your cap, and its page says how many were left out.

Requests are one-off by default. Check **Save these instructions for reuse** to refresh
the playlist by hand from its page. With that box checked, a **Regular refresh** every
day or every week also works, starting after the first publication. **Pause refreshes**
stops future refreshes. On the dashboard, you can pause a playlist an agent created and
discard its preview, even after the agent's connection is revoked. A retry
publishes the same selection again instead of choosing different music or creating a
second playlist.

### Reference playlists and songs

A description can relate to music you already have: "like my Velvet Orbit playlist but
more energetic". In the dashboard, **Compare with your playlists** lists your own
Navidrome playlists; choose up to three. Without a choice there, a playlist named in the
instructions is used, such as `my Driftwood playlist` or a name in quotes. The request
shows the references used and whether they were found by name.

**Leave out songs already in the reference** is checked by default and keeps the songs of
the playlists you chose out of the new one. Songs of a playlist found by name are not
removed, but the AI is asked to avoid repeating them unless the instructions ask for
them. References are read again at every refresh, so refreshes follow their current
songs. The [detailed rules](reference/playlists.md#references) cover how names are
matched, how many songs are read and what agents need.

### Facts as hints

For reference songs and candidates, the AI also sees a few facts in case they help:

- year and genres, as your library or the catalog gives them;
- up to five community tags, from MusicBrainz or Last.fm as chosen on **Playlists**;
- tempo, key, energy and mood percentiles from [sound analysis](sound-analysis.md) with
  AudioMuse-AI, when it is set up and has analyzed the song's audio;
- where the song comes from: your own files, added to the library by Shijhon, or the
  catalog (not in the library yet).

Facts are approximate, many songs have none, and the AI's own knowledge of the music comes
first. A missing fact never excludes a song, and an unavailable source never fails the
playlist. With sound analysis set up and **Use my library as context** on, the AI can also
describe the sound it wants. Library songs that match that description, or sound like the
reference songs, then join the candidates, labeled as suggested by sound analysis.

### Your edits to a refreshed playlist

Songs you remove from a refreshed playlist stay out of its later refreshes,
and the AI is told you removed them, so it can avoid similar choices. Songs you add are
shown to the AI as examples of what you want, but the refresh replaces them too. Your
edits teach only that playlist's refreshes, and each refresh's result shows what it
learned. A comment or visibility you set stays.

Renaming the playlist in Navidrome stops the next refresh: give it its earlier name, or
pause its refreshes to keep the new name.

The request page of a described playlist and the page of a discovery mix list the songs
Shijhon remembers from your edits. **Forget learned edits** (also the agents'
`forget_edits` refresh action) clears them for that playlist: removed songs can be
suggested again and added songs stop guiding the AI. Your playlist in Navidrome does not
change, and edits made since its last refresh are learned again at the next one.

## Discovery playlists

On **Home**, start a mix under **Made for you** or create your own from songs and
artists you choose. **Discover Weekly** looks for new lead artists across your
tastes. It favors lesser-known artists and allows familiar guests. **Daily Mix**
adds new finds to familiar music. **On Repeat** picks songs you play often,
**Rediscover** brings back old favorites and **Hidden Gems** finds unheard songs
by artists you know.

For a custom mix, choose how adventurous to be, limit songs per artist or exclude
genres. Refresh it by hand, daily or weekly. Each mix keeps the same
playlist in your apps and learns from [your edits](#your-edits-to-a-refreshed-playlist).
Choose **Review before publishing** to play songs and remove or replace a pick.
A brief for AI curation needs [server AI](#server-ai).

**Keep this week’s mix** saves a separate playlist that stays as published.
Open **Previous editions** to keep an older selection or restore it to the mix.
On **Home**, **Find that song again** searches your plays and published mixes by
date, song, artist or album. You can play a song or open the edition it was in.

**New from your artists** picks one song per [new release](collection.md#new-releases),
up to 30. By default it covers the last 30 days and drops played songs at the next
refresh. Choose **Weekly list** in **Discovery → Settings** to keep played songs for
the week. An empty week keeps the previous playlist.

From a song’s menu, start a mix, choose **Love** or hide the song for 30 days or
indefinitely. **More like this** and **Suggest less like this** apply to its lead
artist. You can undo your choices under **Your taste**.

Under **Your taste → Exclude from my taste**, choose a song or a playlist’s current
songs. Past and future plays and skips of those songs stay in your history and stop
shaping suggestions wherever you play them. Refresh the exclusion after editing the
playlist, or undo it to count those listens again.

**Discovery → Settings** lets you turn off learning from listening or ratings, try
genre preferences and choose how much of a playlist counts as done. The defaults are
80% for discovery mixes and 90% for described playlists and agents. Below that, your
apps keep the previous playlist. You can publish the shorter selection or adjust the
rules. New from your artists has no minimum.

Shijhon uses the plays it sees by default. You can switch to Navidrome's play counts
or enter a ListenBrainz username. Similar songs come from ListenBrainz by default,
with Navidrome filling gaps, and tags come from MusicBrainz. The source of similar
songs also drives [radio and similar artists](how-it-works.md#radio-and-similar-artists).

Discovery mixes can also find related artists outside your library through
Navidrome, your catalog and [recommendation adapters](reference/playlists.md#candidates).
Choosing Navidrome for similar songs skips other providers’ related lists.

Last.fm can serve all three, but it answers only an API key whose account has Last.fm Pro.
For its listening history, also enter your Last.fm username. By default, Shijhon uses the
Last.fm API key configured in Navidrome. If that key is unavailable, set **Last.fm API key
source** to **An API key** and enter your own. When Last.fm refuses the key, the page says
so and names the free choices.

## Prepare a playlist's audio

After publication, open **Downloads** to prepare the audio of a native playlist in the
server library, so its songs are ready before anyone plays them. This works for any native
playlist your account owns. The page works with your dashboard sign-in and asks for no
password. Downloads keep their own copy of that sign-in, which **Disconnect downloads**
deletes until you choose **Connect downloads** again. Preparing audio does not edit the playlist, add releases or choose new recordings. Songs you own or
that are already downloaded need nothing fetched. A playlist can have as many entries as
a playlist import (50,000 by default).

Running playlists appear first. Open the failure count to see which songs failed
and why. You can retry them once preparation ends. **Cancel** stops queued and
waiting songs and lets transfers under way finish. Completed files remain. After a restart, unfinished
preparation is paused: review it and choose **Resume**.

This prepares files on the server and does not put copies on your devices: use your
app's own offline-save feature afterward. The limits, and how apps' own downloads are
handled, are in [Add-ons](add-ons.md#downloads-and-playlist-preparation).

## Server AI

Server AI is an optional AI model that Shijhon calls itself, on your machine or through
a remote API. Playlists described on the dashboard and their scheduled refreshes need it,
and it can curate discovery mixes. Without it, Shijhon chooses a mix's songs from
listening and similarity evidence. An agent you connect works without it. The brief and
the candidate songs are sent to the model, never account credentials or your listening
timeline. An AI failure stops the run instead of publishing a mix that ignores the brief.

Each account chooses in **Connection and AI settings → Server AI**: no AI, the
administrator's default model, or another model the administrator approved. The choice
applies on all of that account's devices, to described playlists, discovery curation and
future refreshes.

Administrators configure the connection in the same section: the API base URL and key,
the default model and up to 50 other models people can choose (one per line). Saving
changes the shared service for all accounts, and **No AI** turns it off. Approve only
models whose access and cost the installation can support.

The API has to accept `POST <base>/chat/completions` with `response_format: json_schema`,
which most providers and local AI servers do. Use a base such as
`https://your-endpoint.example/v1`. Public addresses need HTTPS. For AI on this machine or
your network, an administrator turns on **Allow AI on this machine or your network**
(`playlists.allow_private_api`). With Docker, the machine itself is
`host.docker.internal`, such as `http://host.docker.internal:11434/v1`, and the AI service
has to listen on more than `127.0.0.1` for the container to reach it.

The connection can also be Codex CLI or Claude Code on the server. They need more setup
([local AI runners](reference/local-ai-runners.md)). History and run time limits are set
in the configuration file ([limits](reference/playlists.md#limits)).

## Privacy and current scope

Playlist connections, imported history, requests and their results belong to your
Navidrome account and are not shared with other accounts. Shijhon keeps the reusable
authorization Navidrome gives at your latest sign-in, never your password, and Downloads
keep a copy of it. Secret fields are never shown again once saved. **Forget my playlist
settings and imported history** removes the connections, imported history, settings
and runs of that account's Shijhon playlists. Its local play log, Navidrome playlists
and library files remain. Forgetting the settings also deletes both authorizations and disconnects Downloads, which pauses unfinished
preparation until you sign in again and choose **Connect downloads** and then **Resume**.
The [detailed rules](reference/playlists.md#privacy-and-storage) say how this is stored.
