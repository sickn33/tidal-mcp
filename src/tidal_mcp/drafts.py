"""Private, short-lived approval records for remote write operations."""

from __future__ import annotations

import os
import re
import secrets
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock

from tidal_mcp.config import ensure_private_directory, secure_file
from tidal_mcp.exceptions import DraftError
from tidal_mcp.models import ActionDraftRecord, MutationResult

MAX_DRAFT_BYTES = 512 * 1024
MAX_DRAFT_READ_BYTES = 2 * 1024 * 1024

TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


class DraftStore:
    """Persist approval drafts atomically with owner-only permissions."""

    def __init__(self, root: Path, ttl_seconds: int) -> None:
        self.root = root
        self.ttl_seconds = ttl_seconds
        self._cleanup_lock = Lock()
        self._entries: Iterator[os.DirEntry[str]] | None = None

    def _cleanup_expired(self, now: datetime) -> None:
        with self._cleanup_lock:
            if self._entries is None:
                self._entries = os.scandir(self.root)
            for _ in range(32):
                entry = next(self._entries, None)
                if entry is None:
                    self._entries = None
                    break
                path = Path(entry.path)
                if path.suffix != ".json":
                    continue
                try:
                    record = self.load_action(path.stem, allow_expired=True)
                    expires = datetime.fromisoformat(record.expires_at)
                    if record.state == "committing" or expires > now:
                        continue
                    if record.state == "pending":
                        self.claim(record)
                    else:
                        # Terminal saves retain their claim. A slow commit may finish after expiry.
                        modified = datetime.fromtimestamp(path.stat().st_mtime, UTC)
                        if (now - max(expires, modified)).total_seconds() < max(
                            self.ttl_seconds, 86400
                        ):
                            continue
                except (DraftError, FileNotFoundError):
                    continue
                try:
                    path.unlink(missing_ok=True)
                finally:
                    self._claim_path(path.stem).unlink(missing_ok=True)


    def create_action(
        self,
        *,
        action: str,
        payload: dict[str, object],
        preview: dict[str, object],
        destructive: bool,
        account_id: str | None = None,
    ) -> ActionDraftRecord:
        now = datetime.now(UTC)
        record = ActionDraftRecord(
            approval_token=secrets.token_urlsafe(32),
            action=action,
            payload=payload,
            preview=preview,
            destructive=destructive,
            account_id=account_id,
            created_at=now.isoformat(),
            expires_at=(now + timedelta(seconds=self.ttl_seconds)).isoformat(),
        )
        self.save_action(record)
        self._cleanup_expired(now)
        return record

    def load_action(
        self,
        approval_token: str,
        *,
        allow_expired: bool = False,
    ) -> ActionDraftRecord:
        path = self._path(approval_token)
        if path.is_symlink():
            raise DraftError("The approval draft is a symlink.")
        if not path.exists():
            raise DraftError("Unknown approval token. Create a fresh action preview.")
        if not path.is_file():
            raise DraftError("The approval draft is unreadable. Create a fresh preview.")
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor, "rb") as handle:
                content = handle.read(MAX_DRAFT_READ_BYTES + 1)
            if len(content) > MAX_DRAFT_READ_BYTES:
                raise ValueError("Draft exceeds size limit")
            record = ActionDraftRecord.model_validate_json(content)
            if record.approval_token != approval_token:
                raise ValueError("Approval token mismatch")
            created = datetime.fromisoformat(record.created_at)
            expires = datetime.fromisoformat(record.expires_at)
            if created.utcoffset() is None or expires.utcoffset() is None:
                raise ValueError("Draft timestamps must include a timezone")
        except Exception as exc:
            raise DraftError("The approval draft is unreadable. Create a fresh preview.") from exc
        if not allow_expired and expires <= datetime.now(UTC):
            raise DraftError("The approval draft expired. Create a fresh action preview.")
        return record

    def save_action(self, record: ActionDraftRecord) -> None:
        self._save_json(
            record.approval_token,
            record.model_dump_json(indent=2),
            enforce_size_limit=record.state == "pending",
        )

    def _save_json(
        self, approval_token: str, content: str, *, enforce_size_limit: bool = True
    ) -> None:
        data = content.encode("utf-8")
        if enforce_size_limit and len(data) > MAX_DRAFT_BYTES:
            raise DraftError("Draft exceeds size limit.")
        ensure_private_directory(self.root)
        destination = self._path(approval_token)
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.root,
                prefix=".draft-",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary = Path(handle.name)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            secure_file(temporary)
            os.replace(temporary, destination)
            try:
                dir_fd = os.open(self.root, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass  # Some filesystems do not support syncing directories.
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()

    def claim(self, record: ActionDraftRecord) -> None:
        """Atomically reserve a draft across threads and server processes."""
        ensure_private_directory(self.root)
        claim_path = self._claim_path(record.approval_token)
        try:
            descriptor = os.open(claim_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise DraftError(
                "This draft is already being committed or was interrupted. Inspect TIDAL before "
                "creating a fresh preview."
            ) from exc
        else:
            os.close(descriptor)
            secure_file(claim_path)

    def begin_commit(self, record: ActionDraftRecord) -> ActionDraftRecord:
        self.claim(record)
        try:
            # Authentication or cleanup may have outlasted the approval window.
            self.load_action(record.approval_token)
            return self.mark_action_committing(record)
        except Exception:
            self._claim_path(record.approval_token).unlink(missing_ok=True)
            raise

    def mark_action_committing(self, record: ActionDraftRecord) -> ActionDraftRecord:
        updated = record.model_copy(update={"state": "committing"})
        self.save_action(updated)
        return updated

    def mark_action_committed(
        self,
        record: ActionDraftRecord,
        result: MutationResult,
    ) -> ActionDraftRecord:
        updated = record.model_copy(update={"state": "committed", "result": result})
        self.save_action(updated)
        return updated

    def mark_action_failed(
        self,
        record: ActionDraftRecord,
        message: str,
    ) -> ActionDraftRecord:
        updated = record.model_copy(update={"state": "failed", "failure_message": message})
        self.save_action(updated)
        return updated

    def _path(self, approval_token: str) -> Path:
        if not TOKEN_PATTERN.fullmatch(approval_token):
            raise DraftError("Invalid approval token format.")
        return self.root / f"{approval_token}.json"

    def _claim_path(self, approval_token: str) -> Path:
        if not TOKEN_PATTERN.fullmatch(approval_token):
            raise DraftError("Invalid approval token format.")
        return self.root / f"{approval_token}.claim"
