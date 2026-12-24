"""Discovery creation retries reuse durable work and refused rules remain editable."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import pytest
from starlette.requests import Request

from shijhon.config import PlaylistSettings
from shijhon.dashboard.auth import Session
from shijhon.dashboard.playlists import Pages, version
from shijhon.playlists.history import History
from shijhon.playlists.model import Definition, PlaylistError
from shijhon.playlists.repository import Repository
from shijhon.store import Store
from shijhon.taste.steering import Settings
from tests.harness.dashboard import forms
from tests.unit.test_collection_workspace import Dashboard
from tests.unit.test_playlists import connection

pytestmark = pytest.mark.anyio


@pytest.fixture
async def discovery(tmp_path):
    store = await Store.open(tmp_path / "state.db")
    repo = Repository(store)
    owner = connection()
    await repo.connect(owner)

    async def connected(owner_id, guard=None):
        return await repo.connection(owner_id)

    async def choices(owner_id):
        return SimpleNamespace(model="", default_model="", allowed_models=[])

    async def describing(connection, *, is_admin):
        return "missing"  # (no server AI)

    service = SimpleNamespace(
        repo=repo,
        connection=connected,
        ai_choices=choices,
        describing=describing,
        changes=anyio.Lock(),
        notify=lambda: None,
        settings=SimpleNamespace(allow_cli=False, history_days=90),
        oauth=None,
        history=History(None, PlaylistSettings()),  # type: ignore[arg-type]
        requests=SimpleNamespace(tokens=AsyncMock(return_value=[]), library="1"),
    )
    dashboard = Dashboard(None)
    dashboard.services.playlists = service
    dashboard.services.catalog = dashboard.services.radio = None  # no catalog: no radio
    dashboard.agent_access = lambda: ("", False)  # no agent address
    dashboard.env.filters.update(when=lambda value: "Today", day=lambda value: "Today")
    original_render = dashboard._render

    async def render(name, session, **context):
        return await original_render(name, session, is_admin=session.is_admin, **context)

    dashboard._render = render
    session = Session("test", "Listener", "csrf", 9999999999, owner.user_id)
    yield Pages(dashboard), session, repo
    await store.close()


def post(form, mix=""):
    request = Request({"type": "http", "method": "POST", "path_params": {"mix": mix}})
    request.state.form = form
    return request


async def test_creation_double_submit_and_later_retry_reuse_one_mix_and_run(discovery):
    pages, session, repo = discovery
    html = (await pages.render(session)).body.decode()
    form = forms(html)["/shijhon/playlists"]
    assert len(form["request_key"]) == 32
    form.update(name="Evening paths", ai="true", brief="Gentle invented songs")
    responses = []

    async def submit():
        responses.append(await pages.index(post(form), session))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(submit)
        tasks.start_soon(submit)
    assert all(response.status_code == 303 for response in responses)
    assert responses[0].headers["location"] == responses[1].headers["location"]
    ident = responses[0].headers["location"].rsplit("/", 1)[1]
    runs = await repo.runs(ident)
    assert len(runs) == 1
    assert runs[0]["data"] == {"enable_after": False, "publish_after_generation": True}
    # Retrying after completion and rule edits still refers to the original creation.
    await repo.update(runs[0]["id"], "published", {})
    await repo.store.execute(
        "UPDATE playlist_mixes SET definition=? WHERE id=?",
        [Definition(name="Changed later").model_dump_json(), ident],
    )
    retry = await pages.index(post(form), session)
    assert retry.headers["location"] == responses[0].headers["location"]
    assert len(await repo.runs(ident)) == 1
    changed = await pages.index(post({**form, "name": "Different input"}), session)
    assert "already used with different input" in changed.body.decode()
    assert len(await repo.mixes(session.user_id)) == 1


@pytest.mark.parametrize("editing", [False, True])
async def test_refused_mix_rules_keep_brief_values_and_unchecked_choices(discovery, editing):
    pages, session, repo = discovery
    ident = ""
    original = Definition(
        name="Saved rules", ai=True, brief="Old brief", review_before_publishing=True
    )
    if editing:
        ident = await repo.create(session.user_id, original)
    form = {
        "request_key": "keep-this-request",
        "publication_mode": "direct",
        "name": "Unfinished & personal",
        "count": "0",
        "unfamiliar_percent": "25",
        "max_per_artist": "4",
        "exclude_days": "8",
        "repeat_days": "11",
        "refresh": "daily",
        "brief": "A quiet <evening> with strings",
        "version": version(original.model_dump_json()),
    }
    response = await (
        pages.detail(post(form, ident), session) if editing else pages.index(post(form), session)
    )
    html = response.body.decode()
    submitted = forms(html)[f"/shijhon/playlists{('/' + ident) if editing else ''}"]
    for field in (
        "name",
        "count",
        "unfamiliar_percent",
        "max_per_artist",
        "exclude_days",
        "repeat_days",
        "refresh",
    ):
        assert submitted[field] == form[field]
    assert "A quiet &lt;evening&gt; with strings</textarea>" in html
    assert "ai" not in submitted and "review_before_publishing" not in submitted
    if not editing:
        assert submitted["request_key"] == form["request_key"]
    else:
        assert (await repo.mix(ident, session.user_id))["definition"] == original.model_dump_json()


async def test_discovery_keys_are_owner_scoped_and_failed_creation_rolls_back(discovery):
    _pages, session, repo = discovery
    for key in ("", "short", "x" * 129):
        with pytest.raises(PlaylistError, match="Reload"):
            await repo.create_discovery(session.user_id, key, Definition())
    spec = Definition(review_before_publishing=True)
    first = await repo.create_discovery(session.user_id, "same-key", spec, enable_after=True)
    other = connection(user_id="another-owner")
    await repo.connect(other)
    second = await repo.create_discovery(other.user_id, "same-key", spec, enable_after=True)
    assert first != second
    assert (await repo.runs(first))[0]["data"] == {
        "enable_after": True,
        "publish_after_generation": False,
    }
    # The durable key and run share the mix's transaction; a failed insert leaves neither.
    await repo.store.execute(
        "CREATE TRIGGER refuse_discovery_run BEFORE INSERT ON playlist_runs"
        " BEGIN SELECT RAISE(ABORT, 'injected run failure'); END"
    )
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError, match="injected run failure"):
        await repo.create_discovery(session.user_id, "failed-key", spec)
    assert len(await repo.mixes(session.user_id)) == 1
    assert not await repo.store.fetchone(
        "SELECT id FROM playlist_discovery_requests WHERE request_key='failed-key'"
    )


async def test_the_owner_s_runs_of_an_agent_s_discovery_mix_are_the_owner_s_work(discovery):
    """What the owner publishes or asks for on the dashboard is the owner's work
    (``Requests.guard``), also on a mix an agent made and may have been disconnected since,
    whose own runs and refreshes need that agent."""
    pages, session, repo = discovery
    spec = Definition(name="Agent discoveries", mode="discovery", count=4)
    ident = await repo.create_discovery(session.user_id, "agent-key-1", spec, creator="grant-1")
    first = (await repo.runs(ident))[0]
    assert "actor" not in first["data"]  # the agent's, while its grant lasts
    first["data"]["selected"] = [{"id": "one", "title": "Valley", "artist": "Sorrels"}]
    await repo.update(first["id"], "preview", first["data"])
    published = await pages.action(post({"action": "publish", "run": first["id"]}, ident), session)
    assert published.status_code == 303
    assert (await repo.run(first["id"]))["data"]["actor"] == ""
    await repo.update(first["id"], "published", (await repo.run(first["id"]))["data"])
    asked = await pages.action(post({"action": "preview"}, ident), session)
    assert asked.status_code == 303
    assert (await repo.runs(ident))[0]["data"]["actor"] == ""


async def test_empty_rolling_inbox_needs_clear_confirmation_and_supports_recheck(discovery):
    pages, session, repo = discovery
    spec = Definition(name="New from your artists", new_from_artists=True, cadence="daily")
    ident = await repo.create_discovery(session.user_id, "clear-inbox", spec)
    first = (await repo.runs(ident))[0]
    data = {"definition": spec.model_dump(), "selected": [], "clear_inbox": True}
    await repo.update(first["id"], "preview", data)
    html = (await pages.render(session, mix=await repo.mix(ident, session.user_id))).body.decode()
    assert "Clear this inbox in my apps" in html and "1970" not in html
    form = {"action": "publish", "run": first["id"]}
    assert (await pages.action(post(form, ident), session)).status_code == 200
    assert (await repo.run(first["id"]))["state"] == "preview"
    assert (await pages.action(post({**form, "clear": "yes"}, ident), session)).status_code == 303
    await repo.update(first["id"], "uncertain", data)
    assert (
        await pages.action(post({**form, "action": "recheck"}, ident), session)
    ).status_code == 303
    assert (await repo.run(first["id"]))["state"] == "publishing"


async def test_short_review_approves_only_the_displayed_length(discovery):
    pages, session, repo = discovery
    spec = Definition(count=4)
    ident = await repo.create_discovery(session.user_id, "few-songs", spec)
    first = (await repo.runs(ident))[0]
    data = {
        "definition": spec.model_dump(),
        "short": True,
        "minimum": 4,
        "loosen": "Allow three per artist",
        "selected": [{"id": "one", "title": "Valley", "artist": "Sorrels"}],
    }
    await repo.update(first["id"], "preview", data)
    mix = await repo.mix(ident, session.user_id)
    html = (await pages.render(session, mix=mix)).body.decode()
    assert "Publish 1 song" in html and "Allow three per artist" in html
    assert "Found 1 of 4 songs" in html
    form = {"run": first["id"], "action": "publish"}
    for stale in ("", "2"):
        result = await pages.action(post({**form, "confirm_count": stale}, ident), session)
        assert "Check the shorter selection" in result.body.decode()
        assert (await repo.run(first["id"]))["state"] == "preview"
    assert (
        await pages.action(post({**form, "confirm_count": "1"}, ident), session)
    ).status_code == 303
    assert (await repo.run(first["id"]))["data"]["confirm_short"] is True


async def test_mix_rules_and_song_edits_are_local_to_their_mix(discovery):
    from shijhon.playlists.edits import remember, remembered

    pages, session, repo = discovery
    fields = forms((await pages.render(session)).body.decode())["/shijhon/playlists"]
    assert fields["unfamiliar_percent"] == "50"
    fields.update(name="Midnight")
    fields.update(
        seed_artists="Lake Avenue\nSwallow",
        seed_songs="Lake Avenue | Island\nSwallow | Fog | Land",
        exclude_genres="Blues",
        unfamiliar_percent="85",
    )
    result = await pages.index(post(fields), session)
    assert result.status_code == 303
    ident = result.headers["location"].rsplit("/", 1)[1]
    mix = await repo.mix(ident, session.user_id)
    spec = Definition.model_validate_json(mix["definition"])
    assert spec.seed_artists == ["Lake Avenue", "Swallow"] and spec.exclude_genres == ["Blues"]
    assert spec.seed_songs[1].album == "Land" and spec.unfamiliar_percent == 85
    held = (await repo.runs(ident))[0]
    await repo.update(
        held["id"],
        "published",
        {"selected": [{"id": "one", "artist": "Lake Avenue", "title": "Island"}]},
    )
    form = {"position": "0", "action": "leave", "run": held["id"]}
    assert (await pages.action(post(form, ident), session)).status_code == 303
    await remember(repo.store, ident, held["id"], [], [])
    assert (await remembered(repo.store, ident)).ids == {"one"}
    assert "Leaves at the next refresh" in (await pages.render(session, mix=mix)).body.decode()
    assert (
        await pages.action(post({**form, "action": "undo_leave"}, ident), session)
    ).status_code == 303
    assert not (await remembered(repo.store, ident)).ids
    deleted = await pages.action(
        post({"action": "delete", "version": version(mix["definition"])}, ident), session
    )
    assert deleted.status_code == 303 and not await repo.mixes(session.user_id)


@pytest.mark.parametrize(("mode", "cadence"), [("rolling", "daily"), ("weekly", "weekly")])
async def test_release_mix_needs_opt_in_and_uses_account_schedule(discovery, mode, cadence):
    pages, session, repo = discovery
    service = pages.service
    status = SimpleNamespace(enabled=False)
    service.new_releases = SimpleNamespace(status=AsyncMock(return_value=status))
    service.taste = SimpleNamespace(
        steering=SimpleNamespace(settings=AsyncMock(return_value=Settings(new_music=mode)))
    )
    form = {
        "name": "New from your artists",
        "new_from_artists": "true",
        "publication_mode": "direct",
        "request_key": "listener-release",
        "origin": "discovery",
        "refresh": cadence,
    }
    disabled = await pages.index(post(form), session)
    assert "Turn on release checks on New releases first." in disabled.body.decode()
    assert await repo.mixes(session.user_id) == []
    status.enabled = True
    created = await pages.index(post(form), session)
    assert created.status_code == 303
    ident = created.headers["location"].rsplit("/", 1)[1]
    definition = Definition.model_validate_json(
        (await repo.mix(ident, session.user_id))["definition"]
    )
    assert definition.new_from_artists and definition.cadence == cadence
    assert (await repo.runs(ident))[0]["data"]["enable_after"]


@pytest.mark.parametrize(
    "key", ["daily_mix", "discover_weekly", "on_repeat", "rediscover", "hidden_gems"]
)
async def test_editing_preset_preserves_its_rules_until_custom_is_selected(discovery, key):
    from shijhon.playlists.presets import preset_definition

    pages, session, repo = discovery
    spec = preset_definition(key)
    ident = await repo.create_discovery(session.user_id, f"start-{key}", spec, enable_after=True)

    async def form():
        mix = await repo.mix(ident, session.user_id)
        html = (await pages.render(session, mix=mix)).body.decode()
        assert "Use custom rules" in html
        return forms(html)[f"/shijhon/playlists/{ident}"]

    fields = await form()
    assert fields["preset"] == key and fields["refresh"] == spec.cadence
    if key != "daily_mix":  # The picker disables the dial where it does not apply.
        fields.pop("unfamiliar_percent")
    assert (await pages.detail(post(fields, ident), session)).status_code == 303
    mix = await repo.mix(ident, session.user_id)
    assert Definition.model_validate_json(mix["definition"]) == spec
    fields = await form()
    fields.update(preset="", refresh="manual", seed_artists="Quiet Valley", unfamiliar_percent="70")
    assert (await pages.detail(post(fields, ident), session)).status_code == 303
    mix = await repo.mix(ident, session.user_id)
    changed = Definition.model_validate_json(mix["definition"])
    assert not changed.preset and changed.seed_artists == ["Quiet Valley"]
    assert changed.unfamiliar_percent == 70 and changed.cadence == "manual"
    assert not (await repo.runs(ident))[0]["data"]["enable_after"]


async def test_paused_refresh_cannot_be_reenabled_by_a_stale_preview(discovery):
    pages, session, repo = discovery
    spec = Definition(name="Listening again", cadence="weekly", review_before_publishing=True)
    ident = await repo.create_discovery(session.user_id, "stale-paused", spec, enable_after=True)
    run = (await repo.runs(ident))[0]
    run["data"].update(
        definition=spec.model_dump(),
        selected=[{"id": "one", "title": "Valley", "artist": "Sorrels"}],
    )
    await repo.update(run["id"], "preview", run["data"])

    async def preview():
        mix = await repo.mix(ident, session.user_id)
        html = (await pages.render(session, mix=mix)).body.decode()
        return forms(html)[f"/shijhon/playlists/{ident}/action"]

    stale = await preview()
    assert stale["original_refresh"] == stale["refresh"] == "weekly"
    await pages.action(post({"action": "pause"}, ident), session)
    action = {"action": "publish", "run": run["id"]}
    changed = await pages.action(post({**stale, **action}, ident), session)
    assert "refresh schedule changed" in changed.body.decode()
    assert (await repo.run(run["id"]))["state"] == "preview"
    fresh = await preview()
    assert fresh["original_refresh"] == fresh["refresh"] == "manual"
    result = await pages.action(post({**fresh, **action, "refresh": "weekly"}, ident), session)
    assert result.status_code == 303
    assert (await repo.run(run["id"]))["data"]["enable_after"]


async def test_home_includes_an_older_review_and_recent_plays_only_for_the_owner(discovery):
    from shijhon.dashboard.home import recent
    from shijhon.dashboard.playlists import LISTED

    pages, session, repo = discovery
    owner = session.user_id
    ident = await repo.create_discovery(owner, "older-pending", Definition(name="Earlier"))
    run = (await repo.runs(ident))[0]
    await repo.update(run["id"], "preview", {"selected": []})
    for i in range(LISTED + 2):
        await repo.create(owner, Definition(name=f"Newer {i}"))
    listed = await pages.listing(owner, home=True)
    assert listed[0]["id"] == ident and listed[0]["attention"]
    assert listed[1]["name"] == f"Newer {LISTED + 1}"
    assert not await pages.listing("elsewhere", home=True)
    await repo.store.execute(
        "INSERT INTO collection_tracks (library_id,track_key,song_id,release_key,album_id,"
        "artist_id,title,album,artist,search_text,original,generation,indexed_at) "
        "VALUES ('1','first','t1','release','album','artist','Blue','Quiet','Lakes','',1,'g',0)"
    )
    for when in (1, 2):
        await repo.store.execute(
            "INSERT INTO taste_plays(owner_id,played_at,song_id,via) VALUES (?,?,'t1','scrobble')",
            [owner, when],
        )
    tracks = await recent(pages.service, owner)
    assert len(tracks) == 1 and tracks[0]["title"] == "Blue" and tracks[0]["played"] == 2
    assert not await recent(pages.service, "elsewhere")


async def test_recent_plays_do_not_scan_unrelated_songs(discovery):
    from shijhon.dashboard.home import recent

    pages, session, repo = discovery
    owner = session.user_id
    async with repo.store.transaction() as db:
        await db.executemany(
            "INSERT INTO collection_tracks (library_id,track_key,song_id,release_key,album_id,"
            "artist_id,title,album,artist,search_text,original,generation,indexed_at)"
            " VALUES ('1',?,?,'r','a','artist',?,'Quiet','Lakes','',1,'g',0)",
            [(f"k{i}", f"s{i}", f"Blue {i}") for i in range(3000)],
        )
        await db.execute(
            "INSERT INTO taste_plays(owner_id,played_at,song_id,via)"
            " VALUES (?,3,'s4','scrobble'),(?,2,'s5','scrobble'),('other',6,'s6','scrobble')",
            [owner, owner],
        )
        await db.execute(
            "INSERT INTO collection_history(owner_id,library_id,track_key,added_at,played_at)"
            " VALUES (?,'1','k4',0,1),(?,'1','k8',0,3)",
            [owner, owner],
        )
    # Count SQLite instructions, independent of how busy the machine is.
    steps = 0

    def progress():
        nonlocal steps
        steps += 1000
        return 0

    await repo.store.conn.set_progress_handler(progress, 1000)
    try:
        tracks = await recent(pages.service, owner)
    finally:
        await repo.store.conn.set_progress_handler(None, 0)
    assert [(t["id"], t["played"]) for t in tracks] == [("s4", 3), ("s8", 3), ("s5", 2)]
    assert steps < 5000


async def test_failure_pages_only_cover_current_runs_in_this_library(discovery):
    from shijhon.dashboard.playlists import LISTED

    pages, session, repo = discovery
    owner = session.user_id

    async def failed(key, mode="discovery"):
        spec = Definition(name=key, mode=mode, cadence="manual", review_before_publishing=True)
        mix = await repo.create(owner, spec)
        await repo.store.execute(
            "INSERT INTO playlist_runs(id,mix,created,state) VALUES (?,?,1,'failed')",
            [key, mix],
        )
        return mix

    older = await failed("superseded")
    await repo.store.execute(
        "INSERT INTO playlist_runs(id,mix,created,state) VALUES ('new',?,2,'published')", [older]
    )
    imported = await failed("import", "import")
    await repo.store.execute(
        "INSERT INTO playlist_imports(id,owner,library,request_key,input_hash,input)"
        " VALUES (?,?,'2','test','hash','{}')",
        [imported, owner],
    )
    legacy = await failed("Mix 0")
    await repo.store.execute(
        "UPDATE playlist_mixes SET definition=? WHERE id=?", ['{"name":"Mix 0"}', legacy]
    )
    for i in range(1, LISTED + 1):
        await failed(f"Mix {i}")
    first = await pages.failures(owner, 0, 3)
    last = await pages.failures(owner, LISTED, 3)
    assert first[0]["total"] == LISTED + 1 and len(first) == 3
    assert len(last) == 1 and last[0]["name"] == "Mix 0"
    assert last[0]["href"] == f"/playlists/{legacy}"
    assert last[0]["latest"] == first[0]["id"]
    assert await pages.dismiss_failures(owner, last[0]["latest"], through=True) == LISTED + 1
    assert not await pages.failures(owner, 0, 3)
    first_page = (await pages.render(session)).body.decode()
    assert f"/playlists?offset={LISTED}#yours" in first_page
    request = Request(
        {"type": "http", "method": "GET", "query_string": f"offset={LISTED}".encode()}
    )
    last_page = (await pages.index(request, session)).body.decode()
    assert "/playlists?offset=0#yours" in last_page
    assert f'href="/shijhon/playlists/{legacy}"' in last_page
    pages.service.requests.library = "2"
    visible = await pages.failures(owner, 0, 3)
    assert len(visible) == 1 and visible[0]["href"] == f"/playlists/import/{imported}"
