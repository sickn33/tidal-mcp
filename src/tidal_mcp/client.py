"""Thin, typed adapter around the unofficial tidalapi package."""

from __future__ import annotations

import json
import logging
import time
from collections import Counter, OrderedDict
from collections.abc import Callable, Sequence
from contextlib import suppress
from copy import deepcopy
from pathlib import Path
from threading import RLock
from typing import Any, NoReturn, Protocol
from uuid import uuid4

import requests
import tidalapi
import tidalapi.types as tidal_types
from tidalapi.exceptions import MetadataNotAvailable, TooManyRequests
from urllib3.util.retry import Retry

from tidal_mcp.config import Settings
from tidal_mcp.exceptions import (
    AuthenticationRequiredError,
    PartialPlaylistCreationError,
    TidalClientError,
    TidalMCPError,
    TrackRadioUnavailableError,
)
from tidal_mcp.formatting import (
    _text,
    _value,
    format_album,
    format_artist,
    format_catalog_result,
    format_playlist,
    format_track,
    public_item,
)
from tidal_mcp.models import (
    ArtistShare,
    AuthStatus,
    CatalogResult,
    CollectedTracks,
    CollectionComparison,
    CommitPlaylistResult,
    ComparisonEntry,
    DuplicateTrack,
    MutationResult,
    PlaylistPage,
    PlaylistSummary,
    SearchResponse,
    SearchType,
    Track,
    TrackPage,
)

LOGGER = logging.getLogger(__name__)


class MusicClient(Protocol):
    def search(
        self,
        query: str,
        media_types: Sequence[SearchType],
        limit: int,
        offset: int,
    ) -> SearchResponse: ...

    def list_favorite_tracks(self, limit: int, offset: int) -> TrackPage: ...

    def favorite_track_window(self, limit: int, offset: int) -> TrackPage: ...

    def complete_playlist_tracks(self, playlist_id: str, max_tracks: int) -> list[Track]: ...

    def list_playlists(self, limit: int, offset: int) -> PlaylistPage: ...

    def get_playlist_tracks(self, playlist_id: str, limit: int, offset: int) -> TrackPage: ...

    def get_track_radio(self, track_id: str, limit: int) -> list[Track]: ...

    def resolve_tracks(self, track_ids: Sequence[str]) -> list[Track]: ...

    def create_playlist(
        self,
        title: str,
        description: str,
        track_ids: Sequence[str],
    ) -> CommitPlaylistResult: ...

    def execute_read(self, operation: str, params: dict[str, Any]) -> CatalogResult: ...

    def preview_mutation(self, action: str, payload: dict[str, Any]) -> dict[str, Any]: ...

    def execute_mutation(self, action: str, payload: dict[str, Any]) -> MutationResult: ...


def _sequence(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    try:
        return list(value)
    except TypeError:
        return []


def _search_bucket(result: Any, name: str) -> list[Any]:
    value = result.get(name) if isinstance(result, dict) else getattr(result, name, None)
    if hasattr(value, "items") and not isinstance(value, dict):
        value = value.items
    if isinstance(value, dict):
        value = value.get("items", [])
    return _sequence(value)


_FAVORITE_TOTAL_METHODS: dict[str, str] = {
    "tidal_list_favorite_albums": "get_albums_count",
    "tidal_list_favorite_artists": "get_artists_count",
    "tidal_list_favorite_playlists": "get_playlists_count",
    "tidal_list_favorite_videos": "get_videos_count",
}

_PROVIDER_MAX_LIMIT = 50

_CAPPED_LIMIT_OPERATIONS = frozenset(
    {
        "tidal_list_favorite_playlists",
        "tidal_list_favorite_mixes",
        "tidal_list_playlist_folders",
        "tidal_list_public_playlists",
        "tidal_list_playlists_and_favorites",
    }
)


def _fetch_size(limit: int) -> int:
    return min(limit + 1, _PROVIDER_MAX_LIMIT)


def _favorite_tracks(favorites: Any, *, limit: int, offset: int) -> Sequence[Any]:
    try:
        return favorites.tracks(
            limit=limit,
            offset=offset,
            order=tidal_types.ItemOrder.Date,
            order_direction=tidal_types.OrderDirection.Descending,
        )
    except (AttributeError, TypeError):
        return favorites.tracks(limit=limit, offset=offset, order="DATE", order_direction="DESC")


def _favorite_track_window(favorites: Any, limit: int, offset: int, total: int | None) -> TrackPage:
    tracks = []
    stop = offset + limit
    has_more = False
    for start in range(offset, stop, _PROVIDER_MAX_LIMIT):
        size = min(_PROVIDER_MAX_LIMIT, stop - start)
        rows = _favorite_tracks(favorites, limit=size, offset=start)
        tracks.extend(format_track(row) for row in rows[:size])
        end = start + size
        has_more = total is not None and end < total
        if not has_more:
            if len(rows) < size:
                break
            if end == stop:
                # Confirm a full last window independently of a stale or missing counter.
                # The lookahead is separate so it cannot slip into a sparse result page.
                has_more = bool(_favorite_tracks(favorites, limit=1, offset=end))
    return TrackPage(
        items=tracks,
        count=len(tracks),
        limit=limit,
        offset=offset,
        has_more=has_more,
        next_offset=stop if has_more else None,
    )


class _ReadRetry(Retry):
    RETRY_AFTER_STATUS_CODES = frozenset({429, 502, 503, 504})


class _TimeoutAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, settings: Settings) -> None:
        self.timeout = settings.http_timeout_seconds
        super().__init__(
            max_retries=_ReadRetry(
                total=settings.http_max_retries,
                connect=0,
                read=0,
                other=0,
                allowed_methods={"GET"},
                status_forcelist=_ReadRetry.RETRY_AFTER_STATUS_CODES,
                backoff_factor=0.25,
                backoff_max=5,
                retry_after_max=5,
                raise_on_status=False,
            )
        )

    def send(self, request: Any, **kwargs: Any) -> Any:
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = self.timeout
        return super().send(request, **kwargs)


def configure_http(session: tidalapi.Session, settings: Settings) -> None:
    transport = getattr(session, "request_session", None)
    if isinstance(transport, requests.Session):
        for prefix in ("http://", "https://"):
            transport.mount(prefix, _TimeoutAdapter(settings))


class TidalClient:
    """Authenticated TIDAL operations with stable model conversion."""

    def __init__(
        self,
        session: tidalapi.Session,
        settings: Settings | None = None,
        cache_marker_path: Path | None = None,
    ) -> None:
        self.session = session
        self._settings = settings or Settings.from_environment()
        self._cache: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._cache_lock = RLock()
        self._generation = 0
        self._marker = cache_marker_path
        self._marker_stat: tuple[int, int, int] | None = None
        configure_http(session, self._settings)

    def _cached(self, name: str, params: Any, fetch: Callable[[], Any]) -> Any:
        if not self._settings.cache_ttl_seconds:
            return fetch()
        key = json.dumps([name, params], sort_keys=True)
        with self._cache_lock:
            if self._marker is not None:
                try:
                    stat = self._marker.stat()
                    fingerprint = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
                except OSError:
                    fingerprint = None
                if fingerprint != self._marker_stat:
                    self._generation += 1
                    self._cache.clear()
                    self._marker_stat = fingerprint
            generation = self._generation
            entry = self._cache.get(key)
            if entry and time.monotonic() < entry[0]:
                self._cache.move_to_end(key)
                return deepcopy(entry[1])
        result = fetch()
        with self._cache_lock:
            if generation == self._generation:
                self._cache[key] = (
                    time.monotonic() + self._settings.cache_ttl_seconds,
                    deepcopy(result),
                )
                self._cache.move_to_end(key)
                if len(self._cache) > self._settings.cache_max_entries:
                    self._cache.popitem(last=False)
        return result

    def _invalidate(self) -> None:
        with self._cache_lock:
            self._generation += 1
            self._cache.clear()
            if self._marker is not None:
                temporary = self._marker.with_name(f".cache-{uuid4().hex}")
                try:
                    temporary.write_text(temporary.name)
                    temporary.replace(self._marker)
                except OSError:
                    with suppress(OSError):
                        temporary.unlink(missing_ok=True)

    @classmethod
    def from_session_file(
        cls,
        session_file: Path,
        settings: Settings | None = None,
        cache_marker_path: Path | None = None,
    ) -> TidalClient:
        if not session_file.exists():
            raise AuthenticationRequiredError(
                "No TIDAL session exists. Run the `tidal-auth` command first."
            )
        session = tidalapi.Session()
        client = cls(session, settings, cache_marker_path)
        try:
            loaded = session.load_session_from_file(session_file)
        except (requests.RequestException, TooManyRequests) as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) in (401, 403):
                raise AuthenticationRequiredError(
                    "The TIDAL session expired. Run the `tidal-auth` command again."
                ) from exc
            LOGGER.info("Could not reach TIDAL while loading the session (%s)", type(exc).__name__)
            raise TidalClientError(
                "TIDAL could not restore the saved session because the network request failed. "
                "Check connectivity and try again; the local session file was not changed."
            ) from exc
        except Exception as exc:
            LOGGER.info("Could not load the TIDAL session (%s)", type(exc).__name__)
            raise AuthenticationRequiredError(
                "The TIDAL session is unreadable. Run `tidal-auth` again."
            ) from exc
        if loaded is False:
            raise AuthenticationRequiredError(
                "The saved TIDAL session is unreadable or invalid. Run `tidal-auth` again."
            )

        # check_login reduces HTTP responses to a boolean. Preserve outage errors
        # before tidalapi discards their status.
        def check_response(response: requests.Response, **_: Any) -> None:
            if response.status_code == 429 or response.status_code >= 500:
                response.raise_for_status()

        transport = getattr(session, "request_session", None)
        hooks = transport.hooks["response"] if isinstance(transport, requests.Session) else []
        hooks.append(check_response)
        try:
            authenticated = session.check_login()
        except Exception as exc:
            if isinstance(exc, requests.HTTPError) and getattr(
                exc.response, "status_code", None
            ) in (401, 403):
                raise AuthenticationRequiredError(
                    "The TIDAL session expired. Run the `tidal-auth` command again."
                ) from exc
            LOGGER.info("Could not validate the TIDAL session (%s)", type(exc).__name__)
            raise TidalClientError(
                "TIDAL could not validate the saved session. Check network access and try again; "
                "do not re-authenticate unless TIDAL reports that the session expired."
            ) from exc
        finally:
            hooks.remove(check_response)
        if not authenticated:
            raise AuthenticationRequiredError(
                "The TIDAL session expired. Run the `tidal-auth` command again."
            )
        return client

    @staticmethod
    def authentication_status(session_file: Path, login_command: str) -> AuthStatus:
        if not session_file.exists():
            return AuthStatus(
                authenticated=False,
                message="No local TIDAL session found.",
                session_file=str(session_file),
                login_command=login_command,
            )
        try:
            client = TidalClient.from_session_file(session_file)
            user = client.session.user
            return AuthStatus(
                authenticated=True,
                message="The local TIDAL session is valid.",
                session_file=str(session_file),
                user_id=str(getattr(user, "id", "")) or None,
                username=(
                    str(user.username) if getattr(user, "username", None) is not None else None
                ),
                login_command=login_command,
            )
        except TidalMCPError as exc:
            return AuthStatus(
                authenticated=False,
                message=str(exc),
                session_file=str(session_file),
                login_command=login_command,
            )

    def search(
        self,
        query: str,
        media_types: Sequence[SearchType],
        limit: int,
        offset: int,
    ) -> SearchResponse:
        try:
            result = self.session.search(query, limit=limit + 1, offset=offset)
            requested = set(media_types)
            tracks = (
                [format_track(item) for item in _search_bucket(result, "tracks")]
                if SearchType.TRACKS in requested
                else []
            )
            albums = (
                [format_album(item) for item in _search_bucket(result, "albums")]
                if SearchType.ALBUMS in requested
                else []
            )
            artists = (
                [format_artist(item) for item in _search_bucket(result, "artists")]
                if SearchType.ARTISTS in requested
                else []
            )
            playlists = (
                [format_playlist(item) for item in _search_bucket(result, "playlists")]
                if SearchType.PLAYLISTS in requested
                else []
            )
            videos = (
                [public_item(item) for item in _search_bucket(result, "videos")]
                if SearchType.VIDEOS in requested
                else []
            )
        except Exception as exc:
            self._raise_operation_error("search the catalog", exc)

        has_more = any(len(items) > limit for items in (tracks, albums, artists, playlists, videos))
        return SearchResponse(
            query=query,
            limit=limit,
            offset=offset,
            tracks=tracks[:limit],
            albums=albums[:limit],
            artists=artists[:limit],
            playlists=playlists[:limit],
            videos=videos[:limit],
            has_more=has_more,
            next_offset=offset + limit if has_more else None,
        )

    def list_favorite_tracks(self, limit: int, offset: int) -> TrackPage:
        return self._cached(
            "list_favorite_tracks",
            [limit, offset],
            lambda: self._list_favorite_tracks(limit, offset),
        )

    def _list_favorite_tracks(self, limit: int, offset: int) -> TrackPage:
        try:
            favorites = self.session.user.favorites
            total = self._favorites_count(favorites, "get_tracks_count")
            return _favorite_track_window(favorites, limit, offset, total)
        except Exception as exc:
            self._raise_operation_error("list favorite tracks", exc)

    def favorite_track_window(self, limit: int, offset: int) -> TrackPage:
        """Scan bounded collection positions using a single count for all requested pages."""
        try:
            favorites = self.session.user.favorites
            total = int(favorites.get_tracks_count())
            return _favorite_track_window(favorites, limit, offset, total)
        except Exception as exc:
            self._raise_operation_error("scan favorite tracks", exc)

    def complete_playlist_tracks(self, playlist_id: str, max_tracks: int) -> list[Track]:
        """Read every track window for recommendations, checking the budget before fetching."""
        try:
            playlist = self._resolve_playlist(playlist_id)
            total = int(playlist.get_tracks_count())
            if total > max_tracks:
                raise TidalClientError(
                    f"This playlist has {total} track positions. The scan limit is "
                    f"{max_tracks}. Set max_playlist_tracks to cover the full playlist "
                    "(maximum 2000). For larger playlists use tidal_recommend_tracks with "
                    "selected seeds."
                )
            tracks = []
            for offset in range(0, total, _PROVIDER_MAX_LIMIT):
                size = min(_PROVIDER_MAX_LIMIT, total - offset)
                rows = playlist.tracks(limit=size, offset=offset)
                tracks.extend(format_track(row) for row in rows[:size])
            return tracks
        except TidalMCPError:
            raise
        except Exception as exc:
            self._raise_operation_error("read all tracks for playlist recommendations", exc)

    def list_playlists(self, limit: int, offset: int) -> PlaylistPage:
        return self._cached(
            "list_playlists", [limit, offset], lambda: self._list_playlists(limit, offset)
        )

    def _list_playlists(self, limit: int, offset: int) -> PlaylistPage:
        try:
            try:
                items = self.session.user.playlists(limit=limit + 1, offset=offset)
            except TypeError:
                items = list(self.session.user.playlists())[offset : offset + limit + 1]
            playlists = [format_playlist(item) for item in items]
        except Exception as exc:
            self._raise_operation_error("list playlists", exc)
        has_more = len(playlists) > limit
        return PlaylistPage(
            items=playlists[:limit],
            count=min(len(playlists), limit),
            limit=limit,
            offset=offset,
            has_more=has_more,
            next_offset=offset + limit if has_more else None,
        )

    def get_playlist_tracks(self, playlist_id: str, limit: int, offset: int) -> TrackPage:
        return self._cached(
            "get_playlist_tracks",
            [playlist_id, limit, offset],
            lambda: self._get_playlist_tracks(playlist_id, limit, offset),
        )

    def _get_playlist_tracks(self, playlist_id: str, limit: int, offset: int) -> TrackPage:
        try:
            playlist = self._resolve_playlist(playlist_id)
            return self._playlist_page(playlist, limit, offset)
        except Exception as exc:
            self._raise_operation_error("read that playlist", exc)

    def _resolve_playlist(self, playlist_id: str) -> Any:
        """Fetch one playlist object.

        Resolving a playlist costs a metadata request, so a single tool call resolves it once and
        reuses the object for the track count, every page, and the title instead of refetching the
        same metadata for each of them.
        """
        return self.session.playlist(playlist_id)

    def _playlist_page(self, playlist: Any, limit: int, offset: int) -> TrackPage:
        try:
            items = playlist.tracks(limit=limit + 1, offset=offset)
        except AttributeError:
            items = playlist.items(limit=limit + 1, offset=offset)
        tracks = [format_track(item) for item in items]
        return self._track_page(tracks, limit, offset)

    def collect_playlist_tracks(
        self,
        playlist_id: str,
        max_items: int,
        page_size: int = 50,
    ) -> CollectedTracks:
        """Walk every page of a playlist until the cap or the end of the collection.

        A playlist can answer a requested window with fewer items than the window holds, the same
        way the favorites endpoints do, so page length alone cannot decide when the walk ends. The
        walk therefore advances by the requested window and, when the playlist's exact track count
        is available, stops only once the window passes that count. The cap is explicit:
        `truncated` reports whether the walk stopped at the cap without reaching the end, so a
        consumer can never mistake a capped result for a complete playlist.

        The playlist is resolved once and reused for the count and every page. Resolving it per
        page re-fetches the same metadata request for no benefit, which measurably multiplies the
        network cost of a long walk.
        """
        try:
            playlist = self._resolve_playlist(playlist_id)
        except TidalMCPError:
            raise
        except Exception as exc:
            self._raise_operation_error("read that playlist", exc)
        return self._collect_playlist(playlist_id, max_items, page_size, playlist=playlist)

    def _collect_playlist(
        self,
        playlist_id: str,
        max_items: int,
        page_size: int,
        *,
        playlist: Any,
    ) -> CollectedTracks:
        """Collect pages from an already-resolved playlist object."""
        items: list[Track] = []
        offset = 0
        pages = 0
        truncated = False
        try:
            total = self._count_from_playlist(playlist)
            while True:
                window = min(page_size, max_items - len(items))
                if total is not None:
                    window = min(window, total - offset)
                if window <= 0:
                    break
                page = self._playlist_page(playlist, window, offset)
                pages += 1
                items.extend(page.items)
                advanced = page.next_offset if page.next_offset is not None else offset + window
                if advanced <= offset:
                    # Defensive: a provider cursor that does not advance would loop forever.
                    break
                offset = advanced
                if len(items) >= max_items:
                    # The cap is only a truncation when the collection continues past it. A cap
                    # that lands exactly on the end of the playlist is a complete result.
                    if total is not None:
                        truncated = offset < total
                    else:
                        truncated = bool(page.has_more and page.next_offset is not None)
                    break
                if total is None:
                    if not page.has_more or page.next_offset is None:
                        break
                    if pages >= max_items:
                        truncated = True
                        break
        except TidalMCPError:
            raise
        except Exception as exc:
            self._raise_operation_error("read that playlist", exc)
        return CollectedTracks(
            playlist_id=playlist_id,
            items=items[:max_items],
            count=min(len(items), max_items),
            max_items=max_items,
            truncated=truncated,
            pages_fetched=pages,
        )

    @staticmethod
    def _count_from_playlist(playlist: Any) -> int | None:
        """Return a resolved playlist's exact track count, or None when unavailable."""
        try:
            return int(playlist.get_tracks_count())
        except Exception as exc:
            LOGGER.info("Playlist track count unavailable (%s)", type(exc).__name__)
            return None

    def _playlist_track_count(self, playlist_id: str) -> int | None:
        """Return the playlist's exact track count, or None when TIDAL does not provide it."""
        try:
            return self._count_from_playlist(self._resolve_playlist(playlist_id))
        except Exception as exc:
            LOGGER.info("Playlist track count unavailable (%s)", type(exc).__name__)
            return None

    @staticmethod
    def _title_from_playlist(playlist: Any) -> str | None:
        """Return a resolved playlist's real title, or None when it has none."""
        name = _text(_value(playlist, "name")) or _text(_value(playlist, "title"))
        return name or None

    @staticmethod
    def _comparison_key(track: Track) -> tuple[str, str]:
        return (track.title.strip().casefold(), track.artist.strip().casefold())

    def playlist_title(self, playlist_id: str) -> str | None:
        """Return a playlist's real title, or None when TIDAL does not provide one.

        The formatter substitutes a placeholder for a nameless playlist. That placeholder is fine
        for display but not for naming an exported file, so this reads the underlying field and
        reports None instead of inventing a name.
        """
        try:
            return self._title_from_playlist(self._resolve_playlist(playlist_id))
        except Exception as exc:
            LOGGER.info("Playlist title unavailable (%s)", type(exc).__name__)
            return None

    def collect_playlist_for_export(
        self,
        playlist_id: str,
        max_items: int,
    ) -> tuple[str | None, CollectedTracks]:
        """Resolve a playlist once and return its title together with its collected tracks.

        An export needs both, and resolving the playlist separately for each would double the
        metadata requests for no benefit.
        """
        try:
            playlist = self._resolve_playlist(playlist_id)
            collected = self._collect_playlist(playlist_id, max_items, 50, playlist=playlist)
        except TidalMCPError:
            raise
        except Exception as exc:
            self._raise_operation_error("read that playlist", exc)
        return self._title_from_playlist(playlist), collected

    def compare_playlists(
        self,
        left_playlist_id: str,
        right_playlist_id: str,
        max_items: int,
    ) -> CollectionComparison:
        """Compare two playlists as sets, keyed on the normalized title and artist pair.

        A track id is not a stable identity across releases: TIDAL serves distinct ids for the same
        recording, so comparing ids would report a shared song as two different ones. `shared`
        therefore names both ids, and the counts are over distinct keys rather than raw rows so a
        duplicated track in one playlist does not inflate the result.
        """
        try:
            left_playlist = self._resolve_playlist(left_playlist_id)
            left = self._collect_playlist(left_playlist_id, max_items, 50, playlist=left_playlist)
            if left_playlist_id == right_playlist_id:
                right_playlist, right = left_playlist, left
            else:
                right_playlist = self._resolve_playlist(right_playlist_id)
                right = self._collect_playlist(
                    right_playlist_id, max_items, 50, playlist=right_playlist
                )
        except TidalMCPError:
            raise
        except Exception as exc:
            self._raise_operation_error("compare those playlists", exc)

        representatives: dict[tuple[str, str], Track] = {}

        def index(tracks: list[Track]) -> dict[tuple[str, str], list[str]]:
            grouped: dict[tuple[str, str], list[str]] = {}
            for track in tracks:
                key = self._comparison_key(track)
                representatives.setdefault(key, track)
                grouped.setdefault(key, []).append(track.id)
            return grouped

        left_index = index(left.items)
        right_index = index(right.items)

        def entry(
            key: tuple[str, str], left_ids: list[str], right_ids: list[str]
        ) -> ComparisonEntry:
            source = representatives[key]
            return ComparisonEntry(
                title=source.title,
                artist=source.artist,
                left_track_ids=left_ids,
                right_track_ids=right_ids,
            )

        shared_keys = [key for key in left_index if key in right_index]
        left_only_keys = [key for key in left_index if key not in right_index]
        right_only_keys = [key for key in right_index if key not in left_index]
        shared_keys.sort()
        left_only_keys.sort()
        right_only_keys.sort()

        return CollectionComparison(
            left_playlist_id=left_playlist_id,
            right_playlist_id=right_playlist_id,
            left_title=self._title_from_playlist(left_playlist),
            right_title=self._title_from_playlist(right_playlist),
            left_track_count=left.count,
            right_track_count=right.count,
            max_items=max_items,
            truncated=left.truncated or right.truncated,
            shared_count=len(shared_keys),
            left_only_count=len(left_only_keys),
            right_only_count=len(right_only_keys),
            shared=[entry(k, left_index[k], right_index[k]) for k in shared_keys],
            left_only=[entry(k, left_index[k], []) for k in left_only_keys],
            right_only=[entry(k, [], right_index[k]) for k in right_only_keys],
        )

    def summarize_playlist(
        self,
        playlist_id: str,
        max_items: int,
        top_artists: int,
    ) -> PlaylistSummary:
        """Derive a deterministic summary from a playlist's resolved tracks.

        Every number comes from fields the read tools already expose, so the analysis adds no new
        upstream surface. Duplicates are keyed on the normalized title and artist pair, because
        TIDAL serves distinct track ids for the same recording across releases.

        The playlist is resolved once and its title read from that same object, so the summary does
        not pay a second metadata request just to label its own output.
        """
        try:
            playlist = self._resolve_playlist(playlist_id)
            collected = self._collect_playlist(playlist_id, max_items, 50, playlist=playlist)
        except TidalMCPError:
            raise
        except Exception as exc:
            self._raise_operation_error("summarize that playlist", exc)
        title = self._title_from_playlist(playlist)

        artist_counts: Counter[str] = Counter()
        decade_counts: Counter[str] = Counter()
        representatives: dict[tuple[str, str], Track] = {}
        duplicate_ids: dict[tuple[str, str], list[str]] = {}
        duration = 0
        explicit = 0
        without_release_date = 0
        for track in collected.items:
            artist_counts[track.artist] += 1
            duration += track.duration_seconds or 0
            explicit += 1 if track.explicit else 0
            if (
                track.release_date
                and len(track.release_date) >= 4
                and track.release_date[:4].isdigit()
            ):
                decade = f"{int(track.release_date[:4]) // 10 * 10}s"
                decade_counts[decade] += 1
            else:
                without_release_date += 1
            key = (track.title.strip().casefold(), track.artist.strip().casefold())
            representatives.setdefault(key, track)
            duplicate_ids.setdefault(key, []).append(track.id)

        duplicates = [
            DuplicateTrack(
                title=representatives[key].title,
                artist=representatives[key].artist,
                occurrences=len(ids),
                track_ids=ids,
            )
            for key, ids in duplicate_ids.items()
            if len(ids) > 1
        ]
        duplicates.sort(key=lambda item: (-item.occurrences, item.title.casefold()))
        return PlaylistSummary(
            playlist_id=playlist_id,
            title=title,
            tracks_analyzed=collected.count,
            max_items=max_items,
            truncated=collected.truncated,
            total_duration_seconds=duration,
            distinct_artists=len(artist_counts),
            top_artists=[
                ArtistShare(artist=artist, track_count=count)
                for artist, count in artist_counts.most_common(top_artists)
            ],
            decade_counts=dict(sorted(decade_counts.items())),
            explicit_tracks=explicit,
            tracks_without_release_date=without_release_date,
            duplicate_tracks=duplicates,
        )

    def get_track_radio(self, track_id: str, limit: int) -> list[Track]:
        try:
            track = self.session.track(track_id)
            return [
                format_track(item, source_seed_ids=[track_id])
                for item in track.get_track_radio(limit=limit)[:limit]
            ]
        except MetadataNotAvailable as exc:
            raise TrackRadioUnavailableError(f"TIDAL has no Track Radio for {track_id}.") from exc
        except Exception as exc:
            self._raise_operation_error(f"get radio recommendations for track {track_id}", exc)

    def resolve_tracks(self, track_ids: Sequence[str]) -> list[Track]:
        return self._cached(
            "resolve_tracks", list(track_ids), lambda: self._resolve_tracks(track_ids)
        )

    def _resolve_tracks(self, track_ids: Sequence[str]) -> list[Track]:
        resolved: dict[str, Track] = {}
        for track_id in dict.fromkeys(track_ids):
            try:
                resolved[track_id] = format_track(self.session.track(track_id))
            except Exception as exc:
                self._raise_operation_error(f"resolve track {track_id}", exc)
        return [resolved[track_id] for track_id in track_ids]

    def create_playlist(
        self,
        title: str,
        description: str,
        track_ids: Sequence[str],
    ) -> CommitPlaylistResult:
        try:
            return self._create_playlist(title, description, track_ids)
        finally:
            self._invalidate()

    def _create_playlist(
        self, title: str, description: str, track_ids: Sequence[str], *parent: str
    ) -> CommitPlaylistResult:
        try:
            playlist_object = self.session.user.create_playlist(title, description, *parent)
        except Exception as exc:
            self._raise_operation_error("create the playlist", exc)

        try:
            add_result = playlist_object.add(list(track_ids)) if track_ids else []
            if isinstance(add_result, list):
                added_count = len(add_result)
            elif add_result is False:
                added_count = 0
            else:
                added_count = len(track_ids)
            try:
                playlist_object = self.session.playlist(playlist_object.id)
            except Exception:
                LOGGER.info("Could not refresh the newly-created playlist", exc_info=True)
            result = CommitPlaylistResult(
                status="success" if added_count == len(track_ids) else "partial",
                message=(
                    f"Created playlist {title!r} and added {added_count} of "
                    f"{len(track_ids)} requested tracks."
                ),
                playlist=format_playlist(playlist_object),
                tracks_requested=len(track_ids),
                tracks_added=added_count,
                warning=(
                    None
                    if added_count == len(track_ids)
                    else "TIDAL skipped one or more requested tracks."
                ),
            )
        except Exception as exc:
            LOGGER.info(
                "Playlist created but tracks could not be added (%s)",
                type(exc).__name__,
            )
            warning = "The playlist exists. Inspect it before attempting another create operation."
            try:
                refreshed = self.session.playlist(playlist_object.id)
                count = self._count_from_playlist(refreshed)
                added_count = int(refreshed.num_tracks) if count is None else count
            except Exception:
                added_count = 0
                warning = "The added track count could not be confirmed. " + warning
            result = CommitPlaylistResult(
                status="partial",
                message=(f"Created playlist {title!r}, but TIDAL failed while adding its tracks."),
                playlist=format_playlist(playlist_object),
                tracks_requested=len(track_ids),
                tracks_added=added_count,
                warning=warning,
            )
            raise PartialPlaylistCreationError(result) from exc
        return result

    @staticmethod
    def _slice(items: Sequence[Any], limit: int, offset: int) -> list[Any]:
        return list(items)[offset : offset + limit + 1]

    @staticmethod
    def _enum_value(enum_type: Any, value: str | None) -> Any:
        if value is None:
            return None
        return next(member for member in enum_type if member.value == value)

    def _ordered(
        self,
        method: Any,
        params: dict[str, Any],
        order_type: Any,
        *,
        capped: bool = False,
    ) -> list[Any]:
        limit = params["limit"]
        return list(
            method(
                limit=_fetch_size(limit) if capped else limit + 1,
                offset=params["offset"],
                order=self._enum_value(order_type, params.get("order")),
                order_direction=self._enum_value(
                    tidal_types.OrderDirection,
                    params.get("order_direction"),
                ),
            )
        )

    def _genre_items(self, params: dict[str, Any]) -> list[Any]:
        genre = next(
            item for item in self.session.genre.get_genres() if item.path == params["genre_path"]
        )
        model = {
            "tracks": tidalapi.media.Track,
            "albums": tidalapi.album.Album,
            "artists": tidalapi.artist.Artist,
            "playlists": tidalapi.playlist.Playlist,
            "videos": tidalapi.media.Video,
        }[params["kind"]]
        return self._slice(genre.items(model), params["limit"], params["offset"])

    @staticmethod
    def _page_categories(page: Any) -> list[Any]:
        return [category for category in page.categories or [] if category is not None]

    def _page_category(self, params: dict[str, Any]) -> Any:
        page = self._browse_page(params["page"])
        categories = self._page_categories(page)
        index = params["category_index"]
        if index >= len(categories):
            raise TidalClientError(
                f"Page {params['page']!r} has no category at index {index}; "
                f"it exposes {len(categories)}."
            )
        return categories[index]

    def _browse_page(self, page: str) -> Any:
        pages = {
            "home": self.session.home,
            "explore": self.session.explore,
            "for_you": self.session.for_you,
            "genres": self.session.genres,
            "hires": self.session.hires_page,
            "local_genres": self.session.local_genres,
            "mixes": self.session.mixes,
            "moods": self.session.moods,
            "videos": self.session.videos,
        }
        loader = pages.get(page)
        if loader is None:
            raise TidalClientError(f"Unsupported editorial page: {page}")
        return loader()

    def _page_category_items(self, params: dict[str, Any]) -> list[Any]:
        """Page through the concrete items of one editorial page category.

        Page categories store a mix of lazy `PageItem` wrappers and concrete catalog objects.
        Only the lazy `PageItem` wrappers are resolved, so a concrete object that happens to expose
        an unrelated `get()` is never called by accident, and the slice is taken before resolution
        so a page never dereferences more items than asked.
        """
        category = self._page_category(params)
        raw = self._slice(
            list(_sequence(getattr(category, "items", None))),
            params["limit"],
            params["offset"],
        )
        return [
            item.get() if type(item).__name__ == "PageItem" else item
            for item in raw[: params["limit"]]
        ] + raw[params["limit"] :]

    def _page_links(self, params: dict[str, Any]) -> list[Any]:
        return self._slice(
            list(_sequence(getattr(self._page_category(params), "items", None))),
            params["limit"],
            params["offset"],
        )

    def _show_more(self, params: dict[str, Any]) -> Any:
        """Load the "show more" or "view all" page for one editorial category.

        Both page generations expose their follow-up endpoint as a private `_more` record with an
        `api_path`. The version-1 `show_more()` helper and the version-2 `view_all()` helper both
        reach the same endpoint, but `view_all()` on `tidalapi 0.8.11` calls a `Session.view_all`
        method that does not exist, so the endpoint is loaded directly for both generations.

        Two upstream quirks are handled here, both measured against a live account. Personalized
        Home categories advertise paths under `home/pages/...`, but that prefix is a client-side
        navigation artifact and the API only answers the same section at `pages/...`; using the
        advertised path returns 404 for every Home section. A section whose expansion has no items
        answers with an empty `rows` list, which `tidalapi`'s page parser does not accept because
        it reads `items` instead, so an empty expansion is reported as a clear local message rather
        than an upstream failure.
        """
        category = self._page_category(params)
        more = getattr(category, "_more", None)
        api_path = getattr(more, "api_path", None)
        if not api_path:
            raise TidalClientError(
                f"Category {params['category_index']} on page {params['page']!r} has no "
                "further items."
            )
        if api_path.startswith("home/pages/"):
            api_path = api_path[len("home/") :]
        try:
            return self.session.page.get(api_path)
        except KeyError as exc:
            raise TidalClientError(
                f"Category {params['category_index']} on page {params['page']!r} has no "
                "expandable items right now."
            ) from exc

    def _mix_v2_items(self, params: dict[str, Any]) -> list[Any]:
        """Page through the tracks and videos of one current-generation mix.

        `tidalapi 0.8.11` fills `MixV2._items` while retrieving the mix but exposes no public
        accessor, unlike the legacy `Mix.items()`. The slice is applied before any wrapper is
        resolved, so a request never dereferences more items than it asked for.
        """
        items = list(_sequence(getattr(self.session.mixv2(params["mix_id"]), "_items", None)))
        raw = self._slice(items, params["limit"], params["offset"])
        return [
            item.get() if type(item).__name__ == "PageItem" else item
            for item in raw[: params["limit"]]
        ] + raw[params["limit"] :]

    def _open_page_link(self, params: dict[str, Any]) -> Any:
        links = self._page_links({**params, "limit": 1, "offset": params["link_index"]})
        if not links:
            raise TidalClientError(
                f"Page {params['page']!r} has no link at index {params['link_index']}."
            )
        return links[0].get()

    def execute_read(self, operation: str, params: dict[str, Any]) -> CatalogResult:
        """Execute one allowlisted read operation and return a stable public envelope."""
        if operation in {
            "tidal_get_track_url",
            "tidal_get_video_url",
            "tidal_get_track_playback_info",
        }:
            return self._execute_read(operation, params)
        return self._cached(operation, params, lambda: self._execute_read(operation, params))

    def _execute_read(self, operation: str, params: dict[str, Any]) -> CatalogResult:
        p = params
        if operation in _CAPPED_LIMIT_OPERATIONS and params.get("limit") is not None:
            p = {**params, "limit": min(params["limit"], _PROVIDER_MAX_LIMIT)}
        s = self.session
        favorites = s.user.favorites

        def page(values: Sequence[Any]) -> list[Any]:
            return self._slice(values, p["limit"], p["offset"])

        handlers = {
            "tidal_get_track": lambda: s.track(p["track_id"], with_album=p["with_album"]),
            "tidal_get_album": lambda: s.album(p["album_id"]),
            "tidal_get_artist": lambda: s.artist(p["artist_id"]),
            "tidal_get_playlist": lambda: s.playlist(p["playlist_id"]),
            "tidal_get_video": lambda: s.video(p["video_id"]),
            "tidal_get_mix": lambda: s.mix(p["mix_id"]),
            "tidal_get_mix_v2": lambda: s.mixv2(p["mix_id"]),
            "tidal_get_user": lambda: s.get_user(p["user_id"]),
            "tidal_get_albums_by_barcode": lambda: page(s.get_albums_by_barcode(p["barcode"])),
            "tidal_get_tracks_by_isrc": lambda: page(s.get_tracks_by_isrc(p["isrc"])),
            "tidal_get_track_radio": lambda: s.track(p["track_id"]).get_track_radio(
                limit=p["limit"] + 1
            ),
            "tidal_get_track_radio_mix": lambda: s.track(p["track_id"]).get_radio_mix(),
            "tidal_get_track_lyrics": lambda: s.track(p["track_id"]).lyrics(),
            "tidal_get_track_playback_info": lambda: s.track(p["track_id"]).get_stream(),
            "tidal_get_track_audio_resolution": lambda: (
                s.track(p["track_id"]).get_stream().get_audio_resolution()
            ),
            "tidal_get_track_url": lambda: s.track(p["track_id"]).get_url(),
            "tidal_get_video_url": lambda: s.video(p["video_id"]).get_url(),
            "tidal_get_video_image": lambda: s.video(p["video_id"]).image(p["width"], p["height"]),
            "tidal_get_album_tracks": lambda: s.album(p["album_id"]).tracks(
                limit=p["limit"] + 1,
                offset=p["offset"],
                sparse_album=p["sparse_album"],
            ),
            "tidal_get_album_items": lambda: s.album(p["album_id"]).items(
                limit=p["limit"] + 1,
                offset=p["offset"],
                sparse_album=p["sparse_album"],
            ),
            "tidal_get_album_review": lambda: s.album(p["album_id"]).review(),
            "tidal_get_album_similar": lambda: page(s.album(p["album_id"]).similar()),
            "tidal_get_album_audio_resolution": lambda: s.album(p["album_id"]).get_audio_resolution(
                p["individual_tracks"]
            ),
            "tidal_get_album_image": lambda: s.album(p["album_id"]).image(p["dimensions"]),
            "tidal_get_album_video": lambda: s.album(p["album_id"]).video(p["dimensions"]),
            "tidal_get_album_page": lambda: s.album(p["album_id"]).page(),
            "tidal_get_artist_albums": lambda: s.artist(p["artist_id"]).get_albums(
                limit=p["limit"] + 1, offset=p["offset"]
            ),
            "tidal_get_artist_ep_singles": lambda: s.artist(p["artist_id"]).get_albums_ep_singles(
                limit=p["limit"] + 1, offset=p["offset"]
            ),
            "tidal_get_artist_other_albums": lambda: s.artist(p["artist_id"]).get_albums_other(
                limit=p["limit"] + 1, offset=p["offset"]
            ),
            "tidal_get_artist_bio": lambda: s.artist(p["artist_id"]).get_bio(),
            "tidal_get_artist_radio": lambda: page(s.artist(p["artist_id"]).get_radio()),
            "tidal_get_artist_radio_mix": lambda: s.artist(p["artist_id"]).get_radio_mix(),
            "tidal_get_artist_similar": lambda: page(s.artist(p["artist_id"]).get_similar()),
            "tidal_get_artist_top_tracks": lambda: s.artist(p["artist_id"]).get_top_tracks(
                limit=p["limit"] + 1, offset=p["offset"]
            ),
            "tidal_get_artist_videos": lambda: s.artist(p["artist_id"]).get_videos(
                limit=p["limit"] + 1, offset=p["offset"]
            ),
            "tidal_get_artist_image": lambda: s.artist(p["artist_id"]).image(p["dimensions"]),
            "tidal_get_artist_page": lambda: s.artist(p["artist_id"]).page(),
            "tidal_get_playlist_items": lambda: self._ordered(
                s.playlist(p["playlist_id"]).items, p, tidal_types.ItemOrder
            ),
            "tidal_get_playlist_track_count": lambda: s.playlist(
                p["playlist_id"]
            ).get_tracks_count(),
            "tidal_get_playlist_item_count": lambda: s.playlist(p["playlist_id"]).get_items_count(),
            "tidal_get_playlist_image": lambda: s.playlist(p["playlist_id"]).image(p["dimensions"]),
            "tidal_get_playlist_wide_image": lambda: s.playlist(p["playlist_id"]).wide_image(
                p["width"], p["height"]
            ),
            "tidal_list_favorite_albums": lambda: self._ordered(
                favorites.albums, p, tidal_types.AlbumOrder
            ),
            "tidal_list_favorite_artists": lambda: self._ordered(
                favorites.artists, p, tidal_types.ArtistOrder
            ),
            "tidal_list_favorite_playlists": lambda: self._ordered(
                favorites.playlists, p, tidal_types.PlaylistOrder, capped=True
            ),
            "tidal_list_favorite_videos": lambda: self._ordered(
                favorites.videos, p, tidal_types.VideoOrder
            ),
            "tidal_list_favorite_mixes": lambda: self._ordered(
                favorites.mixes, p, tidal_types.MixOrder, capped=True
            ),
            "tidal_list_playlist_folders": lambda: favorites.playlist_folders(
                limit=_fetch_size(p["limit"]),
                offset=p["offset"],
                order=self._enum_value(tidal_types.PlaylistOrder, p.get("order")),
                order_direction=self._enum_value(
                    tidal_types.OrderDirection, p.get("order_direction")
                ),
                parent_folder_id=p["parent_folder_id"],
            ),
            "tidal_get_favorite_counts": lambda: {
                "tracks": favorites.get_tracks_count(),
                "albums": favorites.get_albums_count(),
                "artists": favorites.get_artists_count(),
                "playlists": favorites.get_playlists_count(),
                "videos": favorites.get_videos_count(),
            },
            "tidal_list_public_playlists": lambda: s.user.public_playlists(
                offset=p["offset"], limit=_fetch_size(p["limit"])
            ),
            "tidal_list_playlists_and_favorites": lambda: s.user.playlist_and_favorite_playlists(
                offset=p["offset"], limit=_fetch_size(p["limit"])
            ),
            "tidal_get_user_image": lambda: s.user.image(p["dimensions"]),
            "tidal_get_mix_items": lambda: page(s.mix(p["mix_id"]).items()),
            "tidal_get_mix_v2_items": lambda: self._mix_v2_items(p),
            "tidal_get_mix_image": lambda: s.mix(p["mix_id"]).image(p["dimensions"]),
            "tidal_get_mix_v2_image": lambda: s.mixv2(p["mix_id"]).image(p["dimensions"]),
            "tidal_browse_home": lambda: s.home(),
            "tidal_browse_explore": lambda: s.explore(),
            "tidal_browse_for_you": lambda: s.for_you(),
            "tidal_browse_genres": lambda: s.genres(),
            "tidal_browse_hires": lambda: s.hires_page(),
            "tidal_browse_local_genres": lambda: s.local_genres(),
            "tidal_browse_mixes": lambda: s.mixes(),
            "tidal_browse_moods": lambda: s.moods(),
            "tidal_browse_videos": lambda: s.videos(),
            "tidal_list_page_category_items": lambda: self._page_category_items(p),
            "tidal_list_page_links": lambda: self._page_links(p),
            "tidal_show_more_page_category": lambda: self._show_more(p),
            "tidal_open_page_link": lambda: self._open_page_link(p),
            "tidal_list_genres": lambda: page(s.genre.get_genres()),
            "tidal_get_genre_items": lambda: self._genre_items(p),
            "tidal_get_folder": lambda: s.folder(p["folder_id"]),
            "tidal_list_folder_items": lambda: s.folder(p["folder_id"]).items(
                offset=p["offset"], limit=p["limit"] + 1
            ),
        }
        handler = handlers.get(operation)
        if handler is None:
            raise TidalClientError(f"Unsupported read operation: {operation}")
        try:
            value = handler()
        except TidalClientError:
            # Local validation failures already carry a precise, safe message.
            raise
        except Exception as exc:
            self._raise_operation_error(operation.replace("tidal_", "").replace("_", " "), exc)
        warnings = []
        if operation in {"tidal_get_track_url", "tidal_get_video_url"}:
            warnings.append(
                "Playback URLs are temporary and account-scoped; no media was downloaded."
            )
        total = None
        if operation in _FAVORITE_TOTAL_METHODS and p.get("limit") is not None:
            total = self._favorites_count(favorites, _FAVORITE_TOTAL_METHODS[operation])
        fetched = None
        if operation in _CAPPED_LIMIT_OPERATIONS and p.get("limit") is not None:
            fetched = _fetch_size(p["limit"])
        return format_catalog_result(
            operation,
            value,
            limit=p.get("limit"),
            offset=p.get("offset"),
            warnings=warnings,
            total=total,
            fetched=fetched,
        )

    def preview_mutation(self, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Resolve enough public metadata to make an exact mutation human-auditable."""
        preview: dict[str, Any] = {"action": action, "parameters": payload}
        try:
            if action == "create_playlist":
                ids = payload.get("track_ids") or []
                tracks = {
                    track_id: public_item(self.session.track(track_id)).model_dump(
                        exclude_none=True
                    )
                    for track_id in dict.fromkeys(ids)
                }
                preview["tracks"] = [tracks[track_id] for track_id in ids]
            elif playlist_id := payload.get("playlist_id"):
                preview["target"] = public_item(self.session.playlist(playlist_id)).model_dump(
                    exclude_none=True
                )
            elif folder_id := payload.get("folder_id"):
                preview["target"] = public_item(self.session.folder(folder_id)).model_dump(
                    exclude_none=True
                )
        except Exception as exc:
            self._raise_operation_error(f"preview {action.replace('_', ' ')}", exc)
        return preview

    def execute_mutation(self, action: str, payload: dict[str, Any]) -> MutationResult:
        """Execute one allowlisted mutation after the server has claimed its approval token."""
        try:
            return self._execute_mutation(action, payload)
        finally:
            self._invalidate()

    def _execute_mutation(self, action: str, payload: dict[str, Any]) -> MutationResult:
        p = payload
        s = self.session
        favorites = s.user.favorites

        def playlist() -> Any:
            return s.playlist(p["playlist_id"])

        def folder() -> Any:
            return s.folder(p["folder_id"])

        handlers = {
            "create_playlist": lambda: self._create_playlist_action(p),
            "delete_playlist": lambda: playlist().delete(),
            "edit_playlist": lambda: playlist().edit(p.get("title"), p.get("description")),
            "add_tracks_to_playlist": lambda: playlist().add(
                p["track_ids"], p["allow_duplicates"], p["position"]
            ),
            "add_track_by_isrc_to_playlist": lambda: playlist().add_by_isrc(
                p["isrc"], p["allow_duplicates"], p["position"]
            ),
            "clear_playlist": lambda: playlist().clear(),
            "merge_playlist": lambda: playlist().merge(
                p["source_playlist_id"], p["allow_duplicates"], p["allow_missing"]
            ),
            "move_playlist_item_by_id": lambda: playlist().move_by_id(p["media_id"], p["position"]),
            "move_playlist_item_by_index": lambda: playlist().move_by_index(
                p["index"], p["position"]
            ),
            "move_playlist_items_by_indices": lambda: playlist().move_by_indices(
                p["indices"], p["position"]
            ),
            "remove_playlist_item_by_id": lambda: playlist().remove_by_id(p["media_id"]),
            "remove_playlist_item_by_index": lambda: playlist().remove_by_index(p["index"]),
            "remove_playlist_items_by_indices": lambda: playlist().remove_by_indices(p["indices"]),
            "remove_playlist_items_by_ids": lambda: playlist().delete_by_id(p["media_ids"]),
            "set_playlist_public": lambda: playlist().set_playlist_public(),
            "set_playlist_private": lambda: playlist().set_playlist_private(),
            "favorite_track": lambda: favorites.add_track(p["track_ids"]),
            "favorite_track_by_isrc": lambda: favorites.add_track_by_isrc(p["isrc"]),
            "unfavorite_track": lambda: favorites.remove_track(p["track_id"]),
            "favorite_album": lambda: favorites.add_album(p["album_ids"]),
            "unfavorite_album": lambda: favorites.remove_album(p["album_id"]),
            "favorite_artist": lambda: favorites.add_artist(p["artist_ids"]),
            "unfavorite_artist": lambda: favorites.remove_artist(p["artist_id"]),
            "favorite_playlist": lambda: favorites.add_playlist(
                p["playlist_ids"], p["parent_folder_id"]
            ),
            "unfavorite_playlist": lambda: favorites.remove_playlist(p["playlist_ids"]),
            "favorite_video": lambda: favorites.add_video(p["video_id"]),
            "unfavorite_video": lambda: favorites.remove_video(p["video_id"]),
            "favorite_mix": lambda: favorites.add_mixes(p["mix_ids"]),
            "unfavorite_mix": lambda: favorites.remove_mixes(p["mix_ids"]),
            "create_folder": lambda: s.user.create_folder(p["title"], p["parent_folder_id"]),
            "rename_folder": lambda: folder().rename(p["title"]),
            "delete_folder": lambda: folder().remove(),
            "add_items_to_folder": lambda: folder().add_items(p["item_trns"]),
            "move_items_to_folder": lambda: folder().move_items_to_folder(
                p["item_trns"], p["destination_folder_id"]
            ),
            "move_items_to_root": lambda: folder().move_items_to_root(p["item_trns"]),
            "remove_folder_items": lambda: favorites.remove_folders_playlists(
                p["item_trns"], p["item_type"]
            ),
        }
        try:
            value = handlers[action]()
        except KeyError as exc:
            raise TidalClientError(f"Unsupported mutation action: {action}") from exc
        except PartialPlaylistCreationError as exc:
            old = exc.result
            return MutationResult(
                status="partial",
                action=action,
                message=old.message,
                affected_ids=[old.playlist.id],
                item=public_item(old.playlist),
                details={
                    "tracks_requested": old.tracks_requested,
                    "tracks_added": old.tracks_added,
                },
                warning=old.warning,
            )
        except Exception as exc:
            self._raise_operation_error(action.replace("_", " "), exc)
        if isinstance(value, CommitPlaylistResult):
            return MutationResult(
                status=value.status,
                action=action,
                message=value.message,
                affected_ids=[value.playlist.id],
                item=public_item(value.playlist),
                details={
                    "tracks_requested": value.tracks_requested,
                    "tracks_added": value.tracks_added,
                },
                warning=value.warning,
            )
        item = (
            None
            if isinstance(value, (bool, int, float, str, list, dict, type(None)))
            else public_item(value)
        )
        return MutationResult(
            status="success",
            action=action,
            message=f"TIDAL confirmed {action.replace('_', ' ')}.",
            item=item,
            details={"result": value if item is None else True},
        )

    def _create_playlist_action(self, payload: dict[str, Any]) -> CommitPlaylistResult:
        return self._create_playlist(
            payload["title"],
            payload["description"],
            payload.get("track_ids") or [],
            payload["parent_folder_id"],
        )

    @staticmethod
    def _track_page(
        tracks: list[Track], limit: int, offset: int, *, total: int | None = None
    ) -> TrackPage:
        has_more = len(tracks) > limit or (total is not None and offset + limit < total)
        return TrackPage(
            items=tracks[:limit],
            count=min(len(tracks), limit),
            limit=limit,
            offset=offset,
            has_more=has_more,
            next_offset=offset + limit if has_more else None,
        )

    @staticmethod
    def _favorites_count(favorites: Any, method: str) -> int | None:
        try:
            return int(getattr(favorites, method)())
        except Exception as exc:
            LOGGER.info("TIDAL favorites count unavailable (%s)", type(exc).__name__)
            return None

    @staticmethod
    def _raise_operation_error(operation: str, exc: Exception) -> NoReturn:
        LOGGER.info("TIDAL operation failed: %s (%s)", operation, type(exc).__name__)
        raise TidalClientError(
            f"TIDAL could not {operation}. Try again once; if it persists, run `tidal-auth`."
        ) from exc
