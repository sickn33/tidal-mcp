"""Runtime dependency container used by production and tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from weakref import WeakValueDictionary

from tidal_mcp.client import MusicClient, TidalClient
from tidal_mcp.config import Settings
from tidal_mcp.drafts import DraftStore
from tidal_mcp.models import AuthStatus


@dataclass(slots=True)
class Runtime:
    settings: Settings
    client_factory: Callable[[], MusicClient]
    auth_status_checker: Callable[[], AuthStatus]
    draft_store: DraftStore
    _client: MusicClient | None = field(default=None, init=False, repr=False)
    _fingerprint: tuple[int, int, int] | None = field(default=None, init=False, repr=False)
    _client_lock: Lock = field(default_factory=Lock, init=False, repr=False)

    _async_locks: WeakValueDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = field(
        default_factory=WeakValueDictionary, init=False, repr=False
    )

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> Runtime:
        resolved = settings or Settings.from_environment()
        project_dir = Path(__file__).resolve().parents[2]
        login_command = f"uv run --directory {project_dir} tidal-auth"
        return cls(
            settings=resolved,
            client_factory=lambda: TidalClient.from_session_file(
                resolved.session_file, resolved, resolved.draft_dir / ".cache-gen"
            ),
            auth_status_checker=lambda: TidalClient.authentication_status(
                resolved.session_file,
                login_command,
            ),
            draft_store=DraftStore(resolved.draft_dir, resolved.draft_ttl_seconds),
        )

    def client(self) -> MusicClient:
        with self._client_lock:
            try:
                stat = self.settings.session_file.stat()
                fingerprint = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
            except FileNotFoundError:
                fingerprint = None
            if fingerprint != self._fingerprint:
                self._client = None
                self._fingerprint = fingerprint
            if self._client is None:
                self._client = self.client_factory()
            return self._client

    async def connected_client(self) -> MusicClient:
        """Restore the session once without blocking other MCP requests on first use."""
        lock = self._async_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())
        async with lock:
            return await asyncio.to_thread(self.client)

    def auth_status(self) -> AuthStatus:
        return self.auth_status_checker()
