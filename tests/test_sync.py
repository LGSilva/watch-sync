from dataclasses import replace
from pathlib import Path

from sync import (
    MediaItem,
    MemoryStateStore,
    SQLiteStateStore,
    SyncSettings,
    find_match,
    item_match_keys,
    pair_key,
    sync_once,
)


class FakeClient:
    def __init__(self, items):
        self.items = items
        self.updated = []

    def list_items(self, sync_movies, sync_episodes):
        return list(self.items)

    def set_watched(self, item, watched):
        self.updated.append((item.item_id, watched))
        item.watched = watched


def movie(source, item_id, watched, imdb="tt123"):
    return MediaItem(
        source=source,
        item_id=item_id,
        media_type="movie",
        title="Example Movie",
        year=2024,
        watched=watched,
        provider_ids={"imdb": imdb},
    )


def initialize_pair(plex_watched=False, jellyfin_watched=False):
    plex = FakeClient([movie("plex", "p1", plex_watched)])
    jellyfin = FakeClient([movie("jellyfin", "j1", jellyfin_watched)])
    store = MemoryStateStore()
    sync_once(plex, jellyfin, SyncSettings(), store)
    plex.updated.clear()
    jellyfin.updated.clear()
    return plex, jellyfin, store


def test_initial_plex_watched_marks_jellyfin():
    plex = FakeClient([movie("plex", "p1", True)])
    jellyfin = FakeClient([movie("jellyfin", "j1", False)])
    store = MemoryStateStore()
    result = sync_once(plex, jellyfin, SyncSettings(), store)
    assert jellyfin.updated == [("j1", True)]
    assert plex.updated == []
    assert result.updated_jellyfin_watched == 1
    assert result.initialized == 1


def test_initial_jellyfin_watched_marks_plex():
    plex = FakeClient([movie("plex", "p1", False)])
    jellyfin = FakeClient([movie("jellyfin", "j1", True)])
    store = MemoryStateStore()
    result = sync_once(plex, jellyfin, SyncSettings(), store)
    assert plex.updated == [("p1", True)]
    assert jellyfin.updated == []
    assert result.updated_plex_watched == 1


def test_initial_unwatched_never_overwrites_watched():
    plex = FakeClient([movie("plex", "p1", True)])
    jellyfin = FakeClient([movie("jellyfin", "j1", False)])
    store = MemoryStateStore()
    sync_once(plex, jellyfin, SyncSettings(), store)
    assert plex.items[0].watched is True
    assert jellyfin.items[0].watched is True


def test_after_initial_plex_unwatch_propagates_to_jellyfin():
    plex, jellyfin, store = initialize_pair(True, True)
    plex.items[0].watched = False
    result = sync_once(plex, jellyfin, SyncSettings(), store)
    assert jellyfin.updated == [("j1", False)]
    assert result.updated_jellyfin_unwatched == 1
    assert plex.items[0].watched is False
    assert jellyfin.items[0].watched is False


def test_after_initial_jellyfin_unwatch_propagates_to_plex():
    plex, jellyfin, store = initialize_pair(True, True)
    jellyfin.items[0].watched = False
    result = sync_once(plex, jellyfin, SyncSettings(), store)
    assert plex.updated == [("p1", False)]
    assert result.updated_plex_unwatched == 1


def test_later_jellyfin_rewatch_propagates_after_plex_unwatch_sync():
    plex, jellyfin, store = initialize_pair(True, True)
    plex.items[0].watched = False
    sync_once(plex, jellyfin, SyncSettings(), store)
    plex.updated.clear()
    jellyfin.updated.clear()

    jellyfin.items[0].watched = True
    result = sync_once(plex, jellyfin, SyncSettings(), store)
    assert plex.updated == [("p1", True)]
    assert result.updated_plex_watched == 1


def test_both_change_to_same_state_requires_no_remote_update():
    plex, jellyfin, store = initialize_pair(False, False)
    plex.items[0].watched = True
    jellyfin.items[0].watched = True
    result = sync_once(plex, jellyfin, SyncSettings(), store)
    assert plex.updated == []
    assert jellyfin.updated == []
    assert result.already_equal == 1


def test_dry_run_does_not_initialize_state_store():
    plex = FakeClient([movie("plex", "p1", True)])
    jellyfin = FakeClient([movie("jellyfin", "j1", False)])
    store = MemoryStateStore()
    settings = replace(SyncSettings(), dry_run=True)
    result = sync_once(plex, jellyfin, settings, store)
    assert jellyfin.updated == []
    assert result.updated_jellyfin_watched == 1
    assert store.records == {}


def test_sqlite_store_persists_state(tmp_path: Path):
    database = tmp_path / "pj-watch-sync.db"
    plex_item = movie("plex", "p1", True)
    jellyfin_item = movie("jellyfin", "j1", True)
    key = pair_key(plex_item, jellyfin_item)

    store = SQLiteStateStore(database)
    store.save(key, plex_item, jellyfin_item, True, True)
    store.close()

    reopened = SQLiteStateStore(database, read_only=True)
    record = reopened.get(key)
    reopened.close()
    assert record is not None
    assert record.plex_watched is True
    assert record.jellyfin_watched is True


def test_episode_series_id_fallback():
    plex_episode = MediaItem(
        source="plex",
        item_id="p1",
        media_type="episode",
        title="Pilot",
        year=2024,
        watched=True,
        season_number=1,
        episode_number=1,
        series_title="Example Show",
        series_provider_ids={"tvdb": "999"},
    )
    jellyfin_episode = MediaItem(
        source="jellyfin",
        item_id="j1",
        media_type="episode",
        title="Pilot",
        year=2024,
        watched=False,
        season_number=1,
        episode_number=1,
        series_title="Example Show",
        series_provider_ids={"tvdb": "999"},
    )
    keys = item_match_keys(plex_episode, False)
    assert "episode:series:tvdb:999:s1:e1" in keys
    match, ambiguous = find_match(
        plex_episode,
        {key: [jellyfin_episode] for key in item_match_keys(jellyfin_episode, False)},
        False,
    )
    assert match is jellyfin_episode
    assert ambiguous is False


def test_ambiguous_match_is_skipped():
    plex_item = movie("plex", "p1", True)
    jellyfin_a = movie("jellyfin", "j1", False)
    jellyfin_b = movie("jellyfin", "j2", False)
    plex = FakeClient([plex_item])
    jellyfin = FakeClient([jellyfin_a, jellyfin_b])
    result = sync_once(plex, jellyfin, SyncSettings(), MemoryStateStore())
    assert result.ambiguous == 1
    assert jellyfin.updated == []


def test_strong_id_takes_precedence_over_title_fallback():
    plex_item = movie("plex", "p1", True, imdb="tt123")
    exact = movie("jellyfin", "j1", False, imdb="tt123")
    title_only = MediaItem(
        source="jellyfin",
        item_id="j2",
        media_type="movie",
        title="Example Movie",
        year=2024,
        watched=False,
        provider_ids={},
    )
    index = {}
    for item in (exact, title_only):
        for key in item_match_keys(item, True):
            index.setdefault(key, []).append(item)
    match, ambiguous = find_match(plex_item, index, True)
    assert match is exact
    assert ambiguous is False


class FakeRequest:
    def __init__(self, method):
        self.method = method


class FakeResponse:
    def __init__(self, status_code, url, payload=None, text="", method="GET"):
        self.status_code = status_code
        self.url = url
        self._payload = payload
        self.text = text
        self.request = FakeRequest(method)

    @property
    def ok(self):
        return 200 <= self.status_code < 400

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeJellyfinSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.headers = {}
        self.verify = True

    def mount(self, *_args, **_kwargs):
        pass

    def _request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        response = self.responses.pop(0)
        response.request = FakeRequest(method)
        response.url = url
        return response

    def get(self, url, **kwargs):
        return self._request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._request("POST", url, **kwargs)

    def delete(self, url, **kwargs):
        return self._request("DELETE", url, **kwargs)


def test_jellyfin_username_is_resolved_and_current_items_endpoint_is_used(monkeypatch):
    from sync import JellyfinClient, JellyfinSettings

    user_id = "a" * 32
    session = FakeJellyfinSession(
        [
            FakeResponse(200, "", [{"Name": "John Doe", "Id": user_id}]),
            FakeResponse(200, "", {"Items": [], "TotalRecordCount": 0}),
        ]
    )
    monkeypatch.setattr("sync.requests.Session", lambda: session)

    client = JellyfinClient(
        JellyfinSettings(
            url="http://jellyfin:8096",
            token="token",
            user_id="John Doe",
        )
    )
    assert client.user_id == user_id
    assert client.list_items(True, True) == []
    assert session.calls[0][1] == "http://jellyfin:8096/Users"
    assert session.calls[1][1] == "http://jellyfin:8096/Items"
    assert session.calls[1][2]["params"]["UserId"] == user_id


def test_jellyfin_uuid_skips_username_lookup(monkeypatch):
    from sync import JellyfinClient, JellyfinSettings

    user_id = "b" * 32
    session = FakeJellyfinSession(
        [FakeResponse(200, "", {"Items": [], "TotalRecordCount": 0})]
    )
    monkeypatch.setattr("sync.requests.Session", lambda: session)

    client = JellyfinClient(
        JellyfinSettings(
            url="http://jellyfin:8096",
            token="token",
            user_id=user_id,
        )
    )
    client.list_items(True, False)
    assert len(session.calls) == 1
    assert session.calls[0][1] == "http://jellyfin:8096/Items"
    assert session.calls[0][2]["params"]["IncludeItemTypes"] == "Movie"


def test_jellyfin_error_includes_server_response(monkeypatch):
    import pytest
    from sync import JellyfinClient, JellyfinSettings

    user_id = "c" * 32
    session = FakeJellyfinSession(
        [FakeResponse(400, "", {"message": "Invalid user id"})]
    )
    monkeypatch.setattr("sync.requests.Session", lambda: session)
    client = JellyfinClient(
        JellyfinSettings(
            url="http://jellyfin:8096",
            token="token",
            user_id=user_id,
        )
    )

    with pytest.raises(RuntimeError, match="Invalid user id"):
        client.list_items(True, True)
