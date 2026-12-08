"""MCP Python SDK v2 server for safe, local TIDAL access."""

from __future__ import annotations

import asyncio
import inspect
import logging
from threading import Lock
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from tidal_mcp.catalog import (
    MUTATION_TOOL_SPECS,
    READ_TOOL_SPECS,
    MutationToolSpec,
    ReadToolSpec,
)
from tidal_mcp.discovery import recommend_for_playlist, recommend_tracks, search_favorite_tracks
from tidal_mcp.exceptions import DraftError, TidalMCPError
from tidal_mcp.exports import write_derived_export, write_export
from tidal_mcp.models import (
    ActionDraft,
    AuthStatus,
    CatalogResult,
    CollectedTracks,
    CollectionComparison,
    DerivedExportResult,
    ExportResult,
    FavoriteTrackSearch,
    MutationResult,
    PlaylistPage,
    PlaylistRecommendations,
    PlaylistSummary,
    RecommendationFilters,
    RecommendationResponse,
    SearchResponse,
    SearchType,
    TrackPage,
)
from tidal_mcp.prompts import register_prompts
from tidal_mcp.runtime import Runtime

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)
LOCAL_PREVIEW = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)
LOCAL_EXPORT = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)
SAFE_COMMIT = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=True,
    open_world_hint=True,
)


def _as_tool_error(exc: TidalMCPError) -> ToolError:
    return ToolError(str(exc))


def _tool_signature(
    spec: ReadToolSpec | MutationToolSpec, result_type: type[Any]
) -> inspect.Signature:
    parameters = [
        inspect.Parameter(
            parameter.name,
            inspect.Parameter.KEYWORD_ONLY,
            default=parameter.default,
            annotation=parameter.annotation,
        )
        for parameter in spec.params
    ]
    return inspect.Signature(parameters=parameters, return_annotation=result_type)


def _make_read_handler(runtime: Runtime, spec: ReadToolSpec) -> Any:
    async def handler(**kwargs: Any) -> CatalogResult:
        try:
            return await asyncio.to_thread(
                (await runtime.connected_client()).execute_read, spec.name, kwargs
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    handler.__name__ = spec.name
    handler.__doc__ = spec.description
    handler.__signature__ = _tool_signature(spec, CatalogResult)
    return handler


def _client_account_id(client: Any) -> str | None:
    user = getattr(getattr(client, "session", None), "user", None)
    raw = getattr(user, "id", None)
    return str(raw) if raw not in (None, "") else None


def _make_preview_handler(runtime: Runtime, spec: MutationToolSpec) -> Any:
    async def handler(**kwargs: Any) -> ActionDraft:
        payload = {key: value for key, value in kwargs.items() if value is not None}
        if spec.action == "create_playlist":
            payload.setdefault("track_ids", [])
        if spec.action == "edit_playlist" and not ({"title", "description"} & payload.keys()):
            raise ToolError("Provide at least one of title or description for a playlist edit.")
        try:
            client = await runtime.connected_client()
            preview = await asyncio.to_thread(
                client.preview_mutation,
                spec.action,
                payload,
            )
            record = await asyncio.to_thread(
                runtime.draft_store.create_action,
                action=spec.action,
                payload=payload,
                preview=preview,
                destructive=spec.destructive,
                account_id=_client_account_id(client),
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc
        return ActionDraft(
            approval_token=record.approval_token,
            action=record.action,
            payload=record.payload,
            preview=record.preview,
            created_at=record.created_at,
            expires_at=record.expires_at,
            writes_enabled=runtime.settings.writes_enabled,
            destructive=record.destructive,
            next_step=(
                "After the user approves this exact preview, call tidal_commit_action with "
                "approval_token."
                if runtime.settings.writes_enabled
                else "Remote writes are disabled. Restart with TIDAL_MCP_ENABLE_WRITES=1 only "
                "after the user explicitly enables mutations."
            ),
        )

    handler.__name__ = spec.name
    handler.__doc__ = spec.description + " This preview changes only a private local draft file."
    handler.__signature__ = _tool_signature(spec, ActionDraft)
    return handler


def create_server(runtime: Runtime | None = None) -> MCPServer:
    active_runtime = runtime or Runtime.from_settings()
    server = MCPServer(
        "tidal_mcp",
        title="TIDAL MCP",
        description="Local-first catalog, library, recommendation, and approved-playlist tools.",
        instructions=(
            "Use read-only tools freely when relevant. Never claim mood filtering is performed by "
            "TIDAL. Every remote mutation requires user approval of its exact preview before "
            "using the commit token."
        ),
        version="1.6.0",
    )

    @server.tool(title="Check TIDAL authentication", annotations=READ_ONLY)
    async def tidal_auth_status() -> AuthStatus:
        """Check the local TIDAL session without exposing OAuth credentials."""
        return await asyncio.to_thread(active_runtime.auth_status)

    @server.tool(title="Search the TIDAL catalog", annotations=READ_ONLY)
    async def tidal_search(
        query: Annotated[
            str,
            Field(min_length=1, max_length=200, description="Artist, album, track, or phrase."),
        ],
        media_types: Annotated[
            list[SearchType] | None,
            Field(
                min_length=1,
                max_length=5,
                description="Catalog result types to return; defaults to tracks.",
            ),
        ] = None,
        limit: Annotated[int, Field(ge=1, le=50, description="Results per requested type.")] = 20,
        offset: Annotated[int, Field(ge=0, le=10_000)] = 0,
    ) -> SearchResponse:
        """Search TIDAL. This tool reads public catalog metadata and changes nothing."""
        try:
            return await asyncio.to_thread(
                (await active_runtime.connected_client()).search,
                query,
                media_types or [SearchType.TRACKS],
                limit,
                offset,
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    @server.tool(title="List favorite TIDAL tracks", annotations=READ_ONLY)
    async def tidal_list_favorite_tracks(
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
        offset: Annotated[int, Field(ge=0, le=100_000)] = 0,
    ) -> TrackPage:
        """List saved tracks ordered from most recently added, with pagination metadata."""
        try:
            return await asyncio.to_thread(
                (await active_runtime.connected_client()).list_favorite_tracks,
                limit,
                offset,
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    @server.tool(title="Search your saved TIDAL tracks", annotations=READ_ONLY)
    async def tidal_search_favorite_tracks(
        query: Annotated[str, Field(min_length=1, max_length=200)],
        scan_limit: Annotated[int, Field(ge=1, le=500)] = 100,
        offset: Annotated[int, Field(ge=0)] = 0,
    ) -> FavoriteTrackSearch:
        """Find saved tracks by title, primary artist, or album. All words must match.

        Search ignores case and accents. Each call checks up to scan_limit collection positions
        in newest-saved order. Follow next_offset even when a window has zero matches.
        """
        try:
            return await asyncio.to_thread(
                search_favorite_tracks,
                await active_runtime.connected_client(),
                query,
                scan_limit,
                offset,
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    @server.tool(title="List TIDAL playlists", annotations=READ_ONLY)
    async def tidal_list_playlists(
        limit: Annotated[int, Field(ge=1, le=50)] = 20,
        offset: Annotated[int, Field(ge=0, le=100_000)] = 0,
    ) -> PlaylistPage:
        """List the authenticated user's playlists without changing them."""
        try:
            return await asyncio.to_thread(
                (await active_runtime.connected_client()).list_playlists, limit, offset
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    @server.tool(title="Read tracks from a TIDAL playlist", annotations=READ_ONLY)
    async def tidal_get_playlist_tracks(
        playlist_id: Annotated[str, Field(min_length=1, max_length=100)],
        limit: Annotated[int, Field(ge=1, le=50)] = 50,
        offset: Annotated[int, Field(ge=0, le=100_000)] = 0,
    ) -> TrackPage:
        """Read one playlist page by exact TIDAL playlist ID."""
        try:
            return await asyncio.to_thread(
                (await active_runtime.connected_client()).get_playlist_tracks,
                playlist_id,
                limit,
                offset,
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    @server.tool(title="Collect every track in a playlist", annotations=READ_ONLY)
    async def tidal_collect_playlist_tracks(
        playlist_id: Annotated[str, Field(min_length=1, max_length=100)],
        max_items: Annotated[
            int,
            Field(
                ge=1,
                le=2000,
                description=(
                    "Hard cap on collected tracks. The walk stops here and reports truncated."
                ),
            ),
        ] = 500,
    ) -> CollectedTracks:
        """Walk a playlist's pages and return the tracks, instead of paging by hand.

        The walk follows the page cursor until the end of the playlist or `max_items`. A short or
        empty page never ends the walk early. `truncated` is true when the cap was reached before
        the end, so a capped result is never mistaken for the complete playlist.
        """
        try:
            return await asyncio.to_thread(
                (await active_runtime.connected_client()).collect_playlist_tracks,
                playlist_id,
                max_items,
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    @server.tool(title="Summarize a TIDAL playlist", annotations=READ_ONLY)
    async def tidal_summarize_playlist(
        playlist_id: Annotated[str, Field(min_length=1, max_length=100)],
        max_items: Annotated[int, Field(ge=1, le=2000)] = 500,
        top_artists: Annotated[int, Field(ge=1, le=25)] = 5,
    ) -> PlaylistSummary:
        """Derive a summary of a playlist: duration, top artists, decades, duplicates.

        Every field is computed from metadata the read tools already return. Release-date decades
        count only tracks that carry a parseable year, and `tracks_without_release_date` reports the
        rest instead of silently folding them into a bucket. Duplicates are keyed on the normalized
        title and artist pair, because TIDAL serves distinct track ids for the same recording.
        """
        try:
            return await asyncio.to_thread(
                (await active_runtime.connected_client()).summarize_playlist,
                playlist_id,
                max_items,
                top_artists,
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    @server.tool(title="Compare two TIDAL playlists", annotations=READ_ONLY)
    async def tidal_compare_playlists(
        left_playlist_id: Annotated[str, Field(min_length=1, max_length=100)],
        right_playlist_id: Annotated[str, Field(min_length=1, max_length=100)],
        max_items: Annotated[int, Field(ge=1, le=2000)] = 500,
    ) -> CollectionComparison:
        """Report the shared, left-only, and right-only tracks of two playlists.

        Tracks are matched on the normalized title and artist pair, not on track id, because TIDAL
        serves distinct ids for the same recording across releases. Counts are over distinct
        matches, so a duplicated track in one playlist does not inflate the result.
        """
        try:
            return await asyncio.to_thread(
                (await active_runtime.connected_client()).compare_playlists,
                left_playlist_id,
                right_playlist_id,
                max_items,
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    @server.tool(title="Export a TIDAL playlist to a local file", annotations=LOCAL_EXPORT)
    async def tidal_export_playlist(
        playlist_id: Annotated[str, Field(min_length=1, max_length=100)],
        format: Annotated[
            Literal["json", "m3u"],
            Field(description="json keeps full metadata; m3u lists titles and TIDAL URLs."),
        ] = "json",
        max_items: Annotated[int, Field(ge=1, le=2000)] = 500,
        name: Annotated[
            str | None,
            Field(
                default=None,
                max_length=120,
                description=(
                    "Optional file name without directories. Unsafe characters are replaced."
                ),
            ),
        ] = None,
    ) -> ExportResult:
        """Write a playlist to a file inside the private export directory.

        It sanitizes the requested name to a single path segment and refuses an existing
        destination. A temporary file holds the complete export before publication.
        The export contains public metadata and TIDAL URLs.
        """
        try:
            title, collected = await asyncio.to_thread(
                (await active_runtime.connected_client()).collect_playlist_for_export,
                playlist_id,
                max_items,
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc
        try:
            return await asyncio.to_thread(
                write_export,
                export_dir=active_runtime.settings.resolved_export_dir,
                playlist_id=playlist_id,
                title=title,
                tracks=collected.items,
                export_format=format,
                name=name,
                truncated=collected.truncated,
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    @server.tool(title="Export a derived TIDAL analysis", annotations=LOCAL_EXPORT)
    async def tidal_export_analysis(
        kind: Annotated[
            Literal["summary", "comparison"],
            Field(
                description=(
                    "summary writes one playlist's derived metrics; comparison writes the set "
                    "comparison of two playlists."
                )
            ),
        ],
        playlist_id: Annotated[str, Field(min_length=1, max_length=100)],
        right_playlist_id: Annotated[
            str | None,
            Field(
                default=None,
                max_length=100,
                description="Required only when kind is comparison.",
            ),
        ] = None,
        max_items: Annotated[int, Field(ge=1, le=2000)] = 500,
        top_artists: Annotated[int, Field(ge=1, le=25)] = 5,
        name: Annotated[
            str | None,
            Field(
                default=None,
                max_length=120,
                description=(
                    "Optional file name without directories. Unsafe characters are replaced."
                ),
            ),
        ] = None,
    ) -> DerivedExportResult:
        """Write a playlist summary or a two-playlist comparison to a JSON file.

        The derived result is computed by the same code the read tools use, then written through
        the same private, non-overwriting writer as a playlist export, so this adds no new way to
        reach the filesystem. JSON only: a derived result is structured analysis, not a track list,
        so an M3U would carry no meaning.
        """
        if kind == "comparison" and not right_playlist_id:
            raise ToolError("Provide right_playlist_id when kind is comparison.")
        try:
            if kind == "summary":
                summary = await asyncio.to_thread(
                    (await active_runtime.connected_client()).summarize_playlist,
                    playlist_id,
                    max_items,
                    top_artists,
                )
                payload = summary.model_dump(exclude_none=True)
                suggested = summary.title or "tidal-summary"
            else:
                comparison = await asyncio.to_thread(
                    (await active_runtime.connected_client()).compare_playlists,
                    playlist_id,
                    right_playlist_id,
                    max_items,
                )
                payload = comparison.model_dump(exclude_none=True)
                left = comparison.left_title or "left"
                right = comparison.right_title or "right"
                suggested = f"{left} vs {right}"
            return await asyncio.to_thread(
                write_derived_export,
                export_dir=active_runtime.settings.resolved_export_dir,
                kind=kind,
                suggested_name=name or suggested,
                payload=payload,
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    @server.tool(title="Recommend TIDAL tracks", annotations=READ_ONLY)
    async def tidal_recommend_tracks(
        seed_track_ids: Annotated[
            list[str],
            Field(min_length=1, max_length=10, description="One to ten exact TIDAL track IDs."),
        ],
        limit_per_seed: Annotated[int, Field(ge=1, le=25)] = 10,
        max_results: Annotated[int, Field(ge=1, le=100)] = 30,
        filters: RecommendationFilters | None = None,
    ) -> RecommendationResponse:
        """Get Track Radio candidates, deduplicate them, and apply deterministic metadata filters.

        Mood or acoustic character are not claimed as API-level filters. The returned metadata can
        be assessed by the calling model, while year, duration, explicitness, exclusions, and
        per-artist diversity are enforced here.
        """
        try:
            return await asyncio.to_thread(
                recommend_tracks,
                await active_runtime.connected_client(),
                seed_track_ids,
                limit_per_seed,
                max_results,
                filters,
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    @server.tool(title="Recommend additions to a TIDAL playlist", annotations=READ_ONLY)
    async def tidal_recommend_for_playlist(
        playlist_id: Annotated[str, Field(min_length=1, max_length=100)],
        seed_count: Annotated[int, Field(ge=1, le=5)] = 3,
        limit_per_seed: Annotated[int, Field(ge=1, le=25)] = 15,
        max_results: Annotated[int, Field(ge=1, le=100)] = 20,
        max_playlist_tracks: Annotated[int, Field(ge=1, le=2000)] = 500,
        filters: RecommendationFilters | None = None,
    ) -> PlaylistRecommendations:
        """Suggest new tracks from Track Radio using seeds spread across the playlist.

        Checks the whole visible track list and excludes existing IDs and matching ISRCs. A
        playlist above max_playlist_tracks returns an error before radio lookup. Each suggestion
        includes its source seed IDs. Seeds without a radio are listed in unavailable_seed_ids.
        """
        try:
            return await asyncio.to_thread(
                recommend_for_playlist,
                await active_runtime.connected_client(),
                playlist_id,
                max_playlist_tracks,
                seed_count,
                limit_per_seed,
                max_results,
                filters,
            )
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    pending_commits: set[asyncio.Future[Any]] = set()

    async def commit_action(
        approval_token: str, *, required_action: str | None = None
    ) -> MutationResult:
        if not active_runtime.settings.writes_enabled:
            raise ToolError(
                "Remote writes are disabled. Set TIDAL_MCP_ENABLE_WRITES=1 and restart the server "
                "only after the user explicitly enables mutations."
            )
        try:
            store = active_runtime.draft_store
            record = await asyncio.to_thread(store.load_action, approval_token, allow_expired=True)
            if required_action is not None and record.action != required_action:
                raise DraftError(
                    f"This token approves {record.action}, not {required_action}. "
                    "Use tidal_commit_action."
                )
            if record.state == "committed" and record.result is not None:
                if record.account_id is not None:
                    client = await active_runtime.connected_client()
                    if _client_account_id(client) != record.account_id:
                        raise DraftError(
                            "This approval draft belongs to a different TIDAL account. "
                            "Create a fresh preview under the active account."
                        )
                return record.result
            record = await asyncio.to_thread(store.load_action, approval_token)
            if record.state == "committing":
                raise DraftError(
                    "This draft was interrupted while committing. Inspect TIDAL before retrying "
                    "to avoid duplicating the mutation."
                )
            if record.state == "failed":
                raise DraftError(
                    "This draft previously failed and cannot be retried safely. Inspect TIDAL and "
                    "create a fresh preview if needed."
                )
            client = await active_runtime.connected_client()
            active_account = _client_account_id(client)
            if record.account_id is None and active_account is not None:
                raise DraftError(
                    "This approval draft is missing its TIDAL account. "
                    "Create a fresh preview under the active account."
                )
            if active_account != record.account_id:
                raise DraftError(
                    "This approval draft belongs to a different TIDAL account. "
                    "Create a fresh preview under the active account."
                )

            def execute_commit() -> MutationResult:
                committing = store.begin_commit(record)
                try:
                    result = client.execute_mutation(committing.action, committing.payload)
                except Exception as exc:
                    store.mark_action_failed(
                        committing, "TIDAL did not confirm whether the mutation completed."
                    )
                    raise DraftError(
                        "TIDAL did not confirm the write. Inspect the target before creating a "
                        "fresh preview; this token is locked to prevent duplicate effects."
                    ) from exc
                store.mark_action_committed(committing, result)
                return result

            task = asyncio.create_task(asyncio.to_thread(execute_commit))
            observer = asyncio.gather(task, return_exceptions=True)
            pending_commits.add(observer)
            observer.add_done_callback(pending_commits.discard)
            return await asyncio.shield(task)
        except TidalMCPError as exc:
            raise _as_tool_error(exc) from exc

    @server.tool(title="Commit an approved TIDAL action", annotations=SAFE_COMMIT)
    async def tidal_commit_action(
        approval_token: Annotated[
            str,
            Field(min_length=32, max_length=128, description="Token from an exact preview."),
        ],
    ) -> MutationResult:
        """Commit one exact action draft; a successful replay returns the stored result."""
        return await commit_action(approval_token)

    @server.tool(title="Commit approved playlist creation", annotations=SAFE_COMMIT)
    async def tidal_commit_create_playlist(
        approval_token: Annotated[
            str,
            Field(min_length=32, max_length=128, description="Token from playlist preview."),
        ],
    ) -> MutationResult:
        """Backward-compatible commit alias restricted to create_playlist drafts."""
        return await commit_action(approval_token, required_action="create_playlist")

    for spec in READ_TOOL_SPECS:
        server.tool(
            name=spec.name,
            title=spec.title,
            description=spec.description,
            annotations=READ_ONLY,
        )(_make_read_handler(active_runtime, spec))

    for spec in MUTATION_TOOL_SPECS:
        server.tool(
            name=spec.name,
            title=spec.title,
            description=spec.description,
            annotations=LOCAL_PREVIEW,
        )(_make_preview_handler(active_runtime, spec))

    register_prompts(server, active_runtime)
    return server


_default_mcp: MCPServer | None = None
_default_lock = Lock()


def _get_default_mcp() -> MCPServer:
    global _default_mcp
    with _default_lock:
        if _default_mcp is None:
            _default_mcp = create_server()
        return _default_mcp


def __getattr__(name: str) -> MCPServer:
    if name == "mcp":
        return _get_default_mcp()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def main() -> None:
    logging.getLogger("tidalapi").setLevel(logging.WARNING)
    _get_default_mcp().run()
