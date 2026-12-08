from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
import requests
from tidalapi.exceptions import MetadataNotAvailable

from tests.test_client import FakeSession, api_playlist, api_track
from tests.test_extended_client import CategoryNode, Node, PageItemNode, UniversalSession
from tidal_mcp.client import TidalClient
from tidal_mcp.config import Settings, ensure_private_directory, secure_file
from tidal_mcp.exceptions import (
    AuthenticationRequiredError,
    TidalClientError,
    TrackRadioUnavailableError,
)
from tidal_mcp.runtime import Runtime


def test_cache_lru_ttl_and_deduplication(monkeypatch):
    now = [1.0]
    monkeypatch.setattr("tidal_mcp.client.time.monotonic", lambda: now[0])
    session = FakeSession()
    session.track = Mock(wraps=session.track)
    settings = replace(Settings.from_environment(), cache_max_entries=2, cache_ttl_seconds=10)
    client = TidalClient(session, settings)
    ids = ["a", "b", "a"]
    result = client.resolve_tracks(ids)
    assert [t.id for t in result] == ids
    assert session.track.call_args_list == [call("a"), call("b")]
    result.clear()
    client.resolve_tracks(["c"])
    assert len(client.resolve_tracks(ids)) == 3
    client.resolve_tracks(["d"])
    client.resolve_tracks(["c"])
    assert session.track.call_count == 5
    now[0] += 10
    client.resolve_tracks(["c"])
    assert session.track.call_count == 6
    session.track.reset_mock()
    preview = client.preview_mutation("create_playlist", {"track_ids": ids})
    assert [t["id"] for t in preview["tracks"]] == ids
    assert session.track.call_args_list == [call("a"), call("b")]


def test_inflight_read_and_write_errors_invalidate():
    session = FakeSession()
    client = TidalClient(session)

    def read_with_intervening_write(identifier):
        with pytest.raises(TidalClientError):
            client.execute_mutation("unknown", {})
        return api_track(identifier)

    session.track = Mock(side_effect=read_with_intervening_write)
    client.resolve_tracks(["a"])
    session.track.side_effect = api_track
    client.resolve_tracks(["a"])
    with pytest.raises(TidalClientError):
        client.create_playlist("x", "", [])
    client.resolve_tracks(["a"])
    assert session.track.call_count == 3


@pytest.mark.parametrize(
    "operation", ["tidal_get_track_url", "tidal_get_video_url", "tidal_get_track_playback_info"]
)
def test_playback_reads_always_refresh(operation):
    session = UniversalSession()
    method = "video" if operation == "tidal_get_video_url" else "track"
    fetch = Mock(wraps=getattr(session, method))
    setattr(session, method, fetch)
    client = TidalClient(session)
    for _ in range(2):
        client.execute_read(operation, {method + "_id": "1"})
    assert fetch.call_count == 2


def test_transport_defaults_and_retry_policy(monkeypatch):
    transport = requests.Session()
    settings = replace(Settings.from_environment(), http_timeout_seconds=7.5, http_max_retries=3)
    TidalClient(SimpleNamespace(request_session=transport), settings)
    adapter = transport.get_adapter("https://example.test")
    parent_send = Mock()
    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", parent_send)
    adapter.send("request", timeout=None)
    adapter.send("request", timeout=2)
    assert parent_send.call_args_list == [call("request", timeout=7.5), call("request", timeout=2)]
    retry = adapter.max_retries
    assert retry.total == 3
    assert retry.parse_retry_after("9999") == 5
    for status in (429, 502, 503, 504):
        assert retry.is_retry("GET", status)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert not retry.is_retry(method, status, has_retry_after=True)
    assert not retry.is_retry("GET", 413, has_retry_after=True)


def test_settings_paths_environment_and_storage(monkeypatch, tmp_path):
    for key, value in {
        "DATA_DIR": str(tmp_path),
        "SESSION_FILE": str(tmp_path / "auth"),
        "EXPORT_DIR": str(tmp_path / "out"),
        "ENABLE_WRITES": "on",
        "HTTP_TIMEOUT_SECONDS": "0.25",
        "CACHE_MAX_ENTRIES": "5",
    }.items():
        monkeypatch.setenv("TIDAL_MCP_" + key, value)
    settings = Settings.from_environment()
    assert settings.http_timeout_seconds == 0.25 and settings.cache_max_entries == 5
    assert settings.writes_enabled and settings.session_file == tmp_path / "auth"
    assert settings.resolved_export_dir == tmp_path / "out"
    assert replace(settings, export_dir=None).resolved_export_dir == tmp_path / "exports"
    for _ in range(2):
        assert ensure_private_directory(settings.draft_dir) == tmp_path / "drafts"
    settings.session_file.touch()
    secure_file(settings.session_file)
    assert settings.session_file.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("HTTP_TIMEOUT_SECONDS", "nan"),
        ("CACHE_TTL_SECONDS", "no"),
        ("HTTP_MAX_RETRIES", "11"),
        ("CACHE_MAX_ENTRIES", "no"),
    ],
)
def test_invalid_config(monkeypatch, key, value):
    monkeypatch.setenv("TIDAL_MCP_" + key, value)
    with pytest.raises(ValueError, match=key):
        Settings.from_environment()


def test_runtime_reloads_after_credential_replacement_and_logout(tmp_path, monkeypatch):
    monkeypatch.setenv("TIDAL_MCP_DATA_DIR", str(tmp_path))
    runtime = Runtime.from_settings()
    assert not runtime.auth_status().authenticated
    with pytest.raises(AuthenticationRequiredError):
        runtime.client()
    factory = Mock(side_effect=[object(), object(), AuthenticationRequiredError("removed")])
    runtime.client_factory = factory
    path = runtime.settings.session_file
    path.write_text("a")
    first = runtime.client()
    assert asyncio.run(runtime.connected_client()) is first
    replacement = tmp_path / "new"
    replacement.write_text("b")
    replacement.replace(path)
    assert asyncio.run(runtime.connected_client()) is not first
    path.unlink()
    with pytest.raises(AuthenticationRequiredError):
        runtime.client()
    assert factory.call_count == 3


@pytest.mark.parametrize("add_result", [[1], False, RuntimeError("failed")])
def test_folder_creation_preserves_actual_counts_and_identity(add_result):
    session = UniversalSession()
    playlist = api_playlist("new-id")
    playlist.add = Mock(
        side_effect=add_result if isinstance(add_result, Exception) else None,
        return_value=add_result,
    )
    session.user.create_playlist = Mock(return_value=playlist)
    session.playlist = Mock(return_value=playlist)
    result = TidalClient(session).execute_mutation(
        "create_playlist",
        {"title": "new", "description": "", "parent_folder_id": "folder", "track_ids": ["1", "2"]},
    )
    session.user.create_playlist.assert_called_once_with("new", "", "folder")
    assert result.status == "partial" and result.affected_ids == ["new-id"]
    assert result.details["tracks_added"] == (
        2 if isinstance(add_result, Exception) else len(add_result or [])
    )


def test_lookahead_is_lazy_for_categories_and_mixes():
    session = UniversalSession()
    lookahead = PageItemNode("lazy")
    lookahead.get = Mock(side_effect=AssertionError)
    category = CategoryNode()
    category.items = [Node("shown"), lookahead]
    session.home = lambda: SimpleNamespace(categories=[category])
    session.mixv2 = lambda _: SimpleNamespace(_items=category.items)
    client = TidalClient(session)
    for operation, params in [
        ("tidal_list_page_category_items", {"page": "home", "category_index": 0}),
        ("tidal_get_mix_v2_items", {"mix_id": "mix"}),
    ]:
        result = client.execute_read(operation, {**params, "limit": 1, "offset": 0})
        assert result.has_more and [item.id for item in result.items] == ["shown"]
    lookahead.get.assert_not_called()


def test_playlist_snapshots_counts_and_error_paths():
    session = FakeSession()
    playlist = api_playlist()
    playlist.items = Mock(return_value=[api_track("1")])
    playlist.tracks = playlist.items
    playlist.get_tracks_count = Mock(return_value=1)
    session.playlist = Mock(return_value=playlist)
    client = TidalClient(session)
    result = client.compare_playlists("id", "id", 10)
    assert result.shared_count == 1
    playlist.items.assert_called_once()
    session.playlist.assert_called_once_with("id")
    assert client.compare_playlists("id", "other", 10).shared_count == 1
    assert client._playlist_track_count("id") == 1
    assert client.playlist_title("id") == "Playlist"
    assert len(client.complete_playlist_tracks("id", 1)) == 1
    with pytest.raises(TidalClientError, match="scan limit"):
        client.complete_playlist_tracks("id", 0)
    playlist.get_tracks_count.side_effect = ValueError
    with pytest.raises(TidalClientError):
        client.complete_playlist_tracks("id", 1)
    session.playlist.side_effect = RuntimeError
    assert client.playlist_title("id") is None
    assert client._playlist_track_count("id") is None
    with pytest.raises(TidalClientError):
        client.compare_playlists("id", "other", 10)
    session.track = Mock(side_effect=MetadataNotAvailable())
    with pytest.raises(TrackRadioUnavailableError):
        client.get_track_radio("id", 1)


def test_favorite_scan_with_stale_count():
    session = FakeSession()
    favorites = session.user.favorites
    favorites.get_tracks_count = Mock(return_value=0)
    favorites.tracks = lambda limit, **_: [api_track("1")] * limit
    client = TidalClient(session)
    result = client.favorite_track_window(51, 0)
    assert result.count == 51 and result.has_more
    favorites.get_tracks_count.side_effect = ValueError
    with pytest.raises(TidalClientError):
        client.favorite_track_window(51, 0)


def test_shared_marker_invalidates_reads(tmp_path):
    marker = tmp_path / "drafts" / ".cache-gen"
    session = FakeSession()
    session.track = Mock(wraps=session.track)
    reader = TidalClient(session, cache_marker_path=marker)
    writer = TidalClient(FakeSession(), cache_marker_path=marker)
    writer._invalidate()
    marker.parent.mkdir()
    reader.resolve_tracks(["a"])
    writer._invalidate()
    first_token = marker.read_text()
    reader.resolve_tracks(["a"])
    reader.resolve_tracks(["a"])
    writer._invalidate()
    assert marker.read_text() != first_token
    reader.resolve_tracks(["a"])
    marker.unlink()
    reader.resolve_tracks(["a"])
    assert session.track.call_count == 4


@pytest.mark.parametrize("status", [200, 401, 403, 429, 503])
def test_check_login_http_status(monkeypatch, tmp_path, status):
    path = tmp_path / "session"
    path.touch()
    transport = requests.Session()
    response = requests.Response()
    response.status_code = status

    def validate():
        requests.hooks.dispatch_hook("response", transport.hooks, response)
        response.raise_for_status()
        return response.ok

    session = SimpleNamespace(
        request_session=transport, load_session_from_file=lambda _: True, check_login=validate
    )
    monkeypatch.setattr("tidal_mcp.client.tidalapi.Session", lambda: session)
    if status == 200:
        assert TidalClient.from_session_file(path).session is session
    else:
        error = AuthenticationRequiredError if status in (401, 403) else TidalClientError
        with pytest.raises(error) as caught:
            TidalClient.from_session_file(path)
        assert type(caught.value) is error
    assert not transport.hooks["response"]


def test_rejected_load_skips_login_check(tmp_path, monkeypatch):
    path = tmp_path / "session"
    path.touch()
    session = SimpleNamespace(load_session_from_file=Mock(return_value=False), check_login=Mock())
    monkeypatch.setattr("tidal_mcp.client.tidalapi.Session", lambda: session)
    with pytest.raises(AuthenticationRequiredError, match="unreadable"):
        TidalClient.from_session_file(path)
    response = requests.Response()
    response.status_code = 401
    session.load_session_from_file.side_effect = requests.HTTPError(response=response)
    with pytest.raises(AuthenticationRequiredError, match="expired"):
        TidalClient.from_session_file(path)
    session.check_login.assert_not_called()


def test_sparse_scan_stops_at_page_budget():
    client = TidalClient(FakeSession())
    client._playlist_page = Mock(
        side_effect=lambda _, window, offset: SimpleNamespace(
            items=[], has_more=True, next_offset=offset + window
        )
    )
    result = client.collect_playlist_tracks("id", 3)
    assert result.truncated and result.pages_fetched == 3


@pytest.mark.parametrize("refreshed", [True, False])
def test_partial_create_reconciles_count_or_warns(refreshed):
    session = UniversalSession()
    playlist = api_playlist("created")
    playlist.add = Mock(side_effect=RuntimeError)
    session.user.create_playlist = Mock(return_value=playlist)
    playlist.get_tracks_count = Mock(return_value=1)
    session.playlist = Mock(return_value=playlist, side_effect=None if refreshed else OSError)
    result = TidalClient(session).execute_mutation(
        "create_playlist",
        {"title": "test", "description": "", "parent_folder_id": "root", "track_ids": ["1", "2"]},
    )
    assert result.affected_ids == ["created"]
    if refreshed:
        assert result.details["tracks_added"] == 1
    else:
        assert "could not be confirmed" in result.warning


def test_concurrent_runtime_initialization_queues_before_thread_pool(monkeypatch):
    runtime = Runtime.from_settings()
    runtime.client_factory = Mock(return_value=object())

    async def exercise():
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def thread_call(fn):
            calls.append(fn)
            entered.set()
            await release.wait()
            return fn()

        monkeypatch.setattr(asyncio, "to_thread", thread_call)
        tasks = [asyncio.create_task(runtime.connected_client()) for _ in range(4)]
        await entered.wait()
        assert len(calls) == 1
        release.set()
        clients = await asyncio.gather(*tasks)
        assert all(client is clients[0] for client in clients)

    for _ in range(2):
        asyncio.run(exercise())
    runtime.client_factory.assert_called_once()
