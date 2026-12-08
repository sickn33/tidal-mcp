"""Environment-backed configuration and private local storage paths."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from platformdirs import user_data_path

TRUE_VALUES = {"1", "true", "yes", "on"}


def _env_bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in TRUE_VALUES


def _env_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        parsed = int(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return parsed


def _env_float(name: str, default: float, *, minimum: float, maximum: float) -> float:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        parsed = float(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not minimum <= parsed <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return parsed


@dataclass(frozen=True, slots=True)
class Settings:
    """Runtime settings for the local MCP server."""

    data_dir: Path
    session_file: Path
    export_dir: Path | None = None
    writes_enabled: bool = False
    draft_ttl_seconds: int = 900

    http_timeout_seconds: float = 30.0
    http_max_retries: int = 2
    cache_ttl_seconds: float = 30.0
    cache_max_entries: int = 256

    @classmethod
    def from_environment(cls) -> Settings:
        data_dir_value = os.environ.get("TIDAL_MCP_DATA_DIR")
        data_dir = (
            Path(data_dir_value).expanduser()
            if data_dir_value
            else Path(user_data_path("tidal-local-mcp", appauthor=False))
        )
        session_value = os.environ.get("TIDAL_MCP_SESSION_FILE")
        session_file = (
            Path(session_value).expanduser() if session_value else data_dir / "session.json"
        )
        export_value = os.environ.get("TIDAL_MCP_EXPORT_DIR")
        return cls(
            data_dir=data_dir,
            session_file=session_file,
            export_dir=Path(export_value).expanduser() if export_value else None,
            http_timeout_seconds=_env_float(
                "TIDAL_MCP_HTTP_TIMEOUT_SECONDS", 30, minimum=0.001, maximum=600
            ),
            http_max_retries=_env_int("TIDAL_MCP_HTTP_MAX_RETRIES", 2, minimum=0, maximum=10),
            cache_ttl_seconds=_env_float(
                "TIDAL_MCP_CACHE_TTL_SECONDS", 30, minimum=0, maximum=3600
            ),
            cache_max_entries=_env_int(
                "TIDAL_MCP_CACHE_MAX_ENTRIES", 256, minimum=1, maximum=65536
            ),
            writes_enabled=_env_bool("TIDAL_MCP_ENABLE_WRITES"),
            draft_ttl_seconds=_env_int(
                "TIDAL_MCP_DRAFT_TTL_SECONDS",
                900,
                minimum=60,
                maximum=3600,
            ),
        )

    @property
    def draft_dir(self) -> Path:
        return self.data_dir / "drafts"

    @property
    def resolved_export_dir(self) -> Path:
        """Where playlist exports are written.

        Defaults to a subdirectory of the private data directory so an export never lands in the
        repository or in a shared temporary location. An operator can point it elsewhere, but the
        server only ever writes inside the resolved directory.
        """
        return self.export_dir or (self.data_dir / "exports")


def ensure_private_directory(path: Path) -> Path:
    """Create a local data directory privately without chmod-ing an existing parent."""
    existed = path.exists()
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not existed:
        path.chmod(0o700)
    return path


def secure_file(path: Path) -> None:
    """Force a file containing credentials or approvals to owner-only access."""
    path.chmod(0o600)
