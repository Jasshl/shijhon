# Agent access

Shijhon has an MCP server that AI agents can connect to. A connected agent can make and
change playlists from a request such as "make a calm evening playlist from the library" or
"refresh the running mix". With permissions of their own, it can also add albums from the
catalog to the library and, for an administrator, look after the installation.

## Turn on agent access

Agents need an address where they can reach Shijhon. An administrator enters it on the
dashboard as the **Agent address** under **Server → Agent access**, and restarts Shijhon.
It can also be set in the configuration file as `agents.public_url`, or with
`SHIJHON_AGENTS__PUBLIC_URL`. Changing the address later signs connected agents out.

The address has to be HTTPS, with two exceptions:

- On the machine Shijhon runs on, `http://127.0.0.1:4533` works.
- On a home network, an administrator can turn on **Plain HTTP on a home network**
  (`agents.private_http`) and use an address such as `http://192.168.1.20:4533`. The
  Navidrome password at sign-in and the agent's tokens then travel unencrypted on that
  network. Some agent apps refuse plain HTTP anyway.

Agent apps that run in the cloud connect from their provider's servers, so for them
Shijhon has to be reachable from the internet over HTTPS.

### An HTTPS address with Tailscale

[Tailscale](https://tailscale.com) gives a machine an HTTPS address without a domain or
certificate of its own. With Tailscale running on the machine Shijhon runs on:

```sh
sudo tailscale serve --bg 4533
```

Shijhon is then at `https://<machine>.<tailnet>.ts.net` for devices on the same tailnet.
That is the address to enter on the dashboard. For agent apps that run in the cloud,
`sudo tailscale funnel --bg 4533` makes the address reachable from the internet. Funnel has
to be allowed for the tailnet first
([Tailscale Funnel](https://tailscale.com/kb/1223/funnel)).

### With a reverse proxy

The proxy has to keep the `Host` header and send these paths to Shijhon, including the
two at the root of the address:

- `/shijhon/mcp`
- `/shijhon/agents/*`
- `/.well-known/oauth-protected-resource/shijhon/mcp`
- `/.well-known/oauth-authorization-server/shijhon/agents`

Keep query strings, authorization headers and form bodies out of its logs.

When Shijhon is [under a path of your address](deployment.md#under-a-path-of-your-address),
such as `/music`, the first two paths are under it, and the two at the root hold it after
their beginning, where the OAuth standards put them:

- `/music/shijhon/mcp`
- `/music/shijhon/agents/*`
- `/.well-known/oauth-protected-resource/music/shijhon/mcp`
- `/.well-known/oauth-authorization-server/music/shijhon/agents`

The agent address on the dashboard stays `https://music.example.com`, without the path.
Agents add `https://music.example.com/music/shijhon/mcp`, as **AI agents** shows it.

## Connect an agent

1. Open **Playlists** on the dashboard. **AI agents** shows the address to add, such as
   `https://music.example.com/shijhon/mcp`. While agent access is off, administrators see
   a line there that links to **Agent access**, and other accounts see nothing of it.
2. Add that address in the agent app as an MCP server. Apps often call it a connector or a
   custom connector.
3. The app opens Shijhon's sign-in in the browser. Sign in with a Navidrome account and
   choose what the agent may do.

The agent never gets the password. Each account's connected agents are listed on
**Playlists**, where they can be revoked. The playlists an agent makes are listed under
**Your playlists** on the same page, tagged with the agent's name. Agents that support skills can use the
[playlist skill](../skills/shijhon-playlists/SKILL.md).

## Agent capabilities

What an agent can do depends on the [permissions](#permissions) it was given at sign-in.
With the right ones, an agent can:

- make playlists from songs it chooses in the library and the catalog, and later replace,
  reorder or remove their songs while each playlist keeps its ID. Songs not yet in the
  library join it. Shijhon never refreshes these playlists on its own,
  but an agent app's scheduled tasks can. Songs removed in a music app stay out of later
  versions.
- list all the account's Shijhon playlists, including those made on the dashboard or by
  another agent, and publish or discard previews. Reading the songs of a playlist it
  didn't make needs the library permission, and the history permission when listening
  history chose them.
- create and manage [discovery mixes](playlists.md#discovery-playlists), and
  [import playlists](playlist-imports.md) and complete their missing songs later.
- read facts about songs as hints: year, genres, Last.fm tags and, with
  [sound analysis](sound-analysis.md), tempo, key and energy. It can also ask which songs
  people listen to together with up to five songs. ListenBrainz answers that (unless an
  administrator turned it off), and so does Last.fm when the account has a Last.fm key.
  Song and artist names are sent to them, and what else each service receives is listed
  under [privacy and security](privacy-and-security.md#network).
- read the [new releases](how-it-works.md#new-releases) of the artists the account
  follows, once the account turned that on.
- [prepare a playlist's audio](playlists.md#prepare-a-playlists-audio) on the server.
- search the catalog and add whole albums from it to the account's library, or a limited
  number of an artist's releases. They join the account's Shijhon library like an album
  the account rated or put into a playlist
  ([what brings music in](collection.md#what-brings-music-in)).
- for a Navidrome administrator, act on the albums of the Library page one at a time
  (change a completed album's edition, leave an album with only its own songs, or check
  one again), and read a summary of the server's status without changing anything.

## Permissions

Permissions are chosen at sign-in and can be changed by connecting again.

| Permission | What it allows |
|---|---|
| Make and change playlists (`create`) | Create playlists and change the account's Shijhon playlists |
| Check playlists (`status`) | List the account's Shijhon playlists and check their progress |
| Library (`library`) | Read the library and playlists, including the songs of Shijhon playlists the agent didn't make, song facts, and the songs listened together with songs |
| Listening history (`history`) | Read Last.fm listening counts, which discovery mixes also need. With the library permission, read the new releases of the artists the account follows, which come from its favorites and plays |
| Downloads (`downloads`) | Prepare playlist audio on the server |
| AI model (`settings`) | Choose the account's model for [server AI](playlists.md#server-ai) |
| Add to the library (`add`) | Search the catalog and add albums and artists' releases to the account's library |
| Server administration (`admin`) | For Navidrome administrators: decide how partly owned albums are completed, as the Library page does, and read the server's status |

Shijhon's instructions tell agents to use history or the library only when a request asks
for it.

Adding to the library and server administration change more than playlists do. Adding
writes whole albums into the library, which can use the server's disk once their audio is
played or prepared. Server administration acts for everyone who uses the installation.
The sign-in page therefore leaves both unselected, even when the agent app asks for them,
and grants them only when you select them. Server administration is offered only to a
Navidrome administrator. If the account later stops being one, its agents are refused
server administration.

When an administrator has set a [daily cap on adding](how-it-works.md#the-daily-cap-on-adding),
the albums an agent adds count for its account like the account's own additions.

## Revoking an agent

An agent is revoked on **Playlists**. That stops its unfinished work: imports it started,
the scheduled refreshes of playlists and discovery mixes it made, albums it was still
adding and review-list actions it started. What it already published, added or settled
stays. Its published playlists can still be paused on the dashboard, where their previews
can also be discarded. If you publish an agent's import or discovery mix on the dashboard,
or ask for a new selection of it, that is your own work. It goes on after the agent is
revoked.

Changing your Navidrome password does not revoke agents. Your first sign-in with the new
password, on the dashboard or while connecting an agent, signs out your other dashboard
sessions, but connected agents keep their access until you revoke them. That sign-in counts
on Navidrome's own check of the password, also while Navidrome's limit on failed logins
refuses Shijhon's checks of your account for a short while after the change. Choosing the
new agent's permissions uses the saved sign-in, so it may then ask you to try again in a
minute.

The [detailed rules](reference/agent-tools.md) cover each tool, its limits and how
requests recover after a lost answer.
