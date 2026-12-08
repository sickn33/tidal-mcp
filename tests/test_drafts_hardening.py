import os
from datetime import UTC, datetime, timedelta

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from tidal_mcp.drafts import DraftStore
from tidal_mcp.exceptions import DraftError


def create(store: DraftStore):
    return store.create_action(action="favorite_track", payload={}, preview={}, destructive=False)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("approval_token", "X" * 40),
        ("created_at", "invalid"),
        ("expires_at", "invalid"),
        ("created_at", "2026-01-01"),
        ("expires_at", "2026-01-01"),
    ],
)
def test_invalid_record(tmp_path, field, value):
    store = DraftStore(tmp_path, 60)
    record = create(store)
    path = tmp_path / f"{record.approval_token}.json"
    path.write_text(record.model_copy(update={field: value}).model_dump_json())
    with pytest.raises(DraftError, match="unreadable"):
        store.load_action(record.approval_token, allow_expired=True)


def test_failed_fsync_leaves_no_files(tmp_path, monkeypatch):
    def fail(_fd):
        raise OSError("fsync failed")

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="fsync failed"):
        create(DraftStore(tmp_path, 60))
    assert list(tmp_path.iterdir()) == []


def test_bounded_cleanup_and_claims(tmp_path):
    store = DraftStore(tmp_path, 60)
    record = create(store)
    expired = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    paths = []
    for index in range(80):
        token = f"{index:032d}"
        draft = record.model_copy(update={"approval_token": token, "expires_at": expired})
        store.save_action(draft)
        paths.append(tmp_path / f"{token}.json")
    store.claim(draft)
    (tmp_path / "invalid.json").touch()
    create(store)
    assert sum(path.exists() for path in paths) >= 48
    for _ in range(10):
        create(store)
    assert [path for path in paths if path.exists()] == paths[-1:]
    assert store.load_action(record.approval_token) == record


@pytest.mark.parametrize("fails", [True, False])
def test_cancelled_commit_finishes_after_auth_retry(tmp_path, monkeypatch, fails):
    import asyncio
    from threading import Event

    from tests.test_server import make_runtime
    from tidal_mcp.exceptions import TidalClientError
    from tidal_mcp.server import create_server

    runtime, fake = make_runtime(tmp_path, writes_enabled=True)
    store = runtime.draft_store
    record = store.create_action(
        action="favorite_track", payload={"track_ids": ["t-1"]}, preview={}, destructive=False
    )
    started, release, saved = Event(), Event(), Event()
    execute = fake.execute_mutation
    save = store.save_action

    def execute_blocking(action, payload):
        started.set()
        assert release.wait(5)
        if fails:
            raise OSError("connection lost")
        return execute(action, payload)

    def save_and_signal(record):
        save(record)
        if record.state in {"committed", "failed"}:
            saved.set()

    def unavailable():
        raise TidalClientError("auth unavailable")

    monkeypatch.setattr(fake, "execute_mutation", execute_blocking)
    monkeypatch.setattr(store, "save_action", save_and_signal)
    runtime.client_factory = unavailable

    async def scenario():
        server = create_server(runtime)
        args = {"approval_token": record.approval_token}
        with pytest.raises(ToolError, match="auth unavailable"):
            await server.call_tool("tidal_commit_action", args)
        assert not list(tmp_path.rglob("*.claim"))
        runtime.client_factory = lambda: fake
        request = asyncio.create_task(server.call_tool("tidal_commit_action", args))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        finally:
            release.set()
        assert await asyncio.to_thread(saved.wait, 5)
        expected_state = "failed" if fails else "committed"
        assert store.load_action(record.approval_token).state == expected_state

    asyncio.run(scenario())


def test_commit_revalidates_expiry_under_claim(tmp_path):
    store = DraftStore(tmp_path, 60)
    record = create(store)
    expired = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    store.save_action(record.model_copy(update={"expires_at": expired}))
    with pytest.raises(DraftError, match="expired"):
        store.begin_commit(record)
    assert not list(tmp_path.glob("*.claim"))


def test_commit_blocks_account_mismatch_before_claim(tmp_path):
    import asyncio
    from types import SimpleNamespace

    from tests.test_server import make_runtime
    from tidal_mcp.server import create_server

    runtime, fake = make_runtime(tmp_path, writes_enabled=True)
    fake.session = SimpleNamespace(user=SimpleNamespace(id=101))
    server = create_server(runtime)

    async def scenario():
        preview_result = await server.call_tool(
            "tidal_preview_favorite_track", {"track_ids": ["101"]}
        )
        token = preview_result.structured_content["approval_token"]
        record = runtime.draft_store.load_action(token)
        assert record.account_id == "101"

        fake.session = SimpleNamespace(user=SimpleNamespace(id=202))
        with pytest.raises(ToolError, match="different TIDAL account"):
            await server.call_tool("tidal_commit_action", {"approval_token": token})
        assert not list(runtime.settings.draft_dir.glob("*.claim"))
        assert runtime.draft_store.load_action(token).state == "pending"

        fake.session = SimpleNamespace(user=SimpleNamespace(id=101))
        committed = await server.call_tool("tidal_commit_action", {"approval_token": token})
        assert committed.structured_content["status"] == "success"

        # Replaying a committed token under another account is also blocked
        fake.session = SimpleNamespace(user=SimpleNamespace(id=202))
        with pytest.raises(ToolError, match="different TIDAL account"):
            await server.call_tool("tidal_commit_action", {"approval_token": token})

        # Replaying under the owning account still succeeds
        fake.session = SimpleNamespace(user=SimpleNamespace(id=101))
        replayed = await server.call_tool("tidal_commit_action", {"approval_token": token})
        assert replayed.structured_content["status"] == "success"

    asyncio.run(scenario())


def test_symlink_and_size_limits(tmp_path, monkeypatch):
    from tidal_mcp import drafts

    store = DraftStore(tmp_path, 60)
    record = create(store)
    path = store._path(record.approval_token)
    original = path.read_bytes()
    monkeypatch.setattr(drafts, "MAX_DRAFT_BYTES", len(original))
    store.save_action(record)
    assert store.load_action(record.approval_token) == record
    with pytest.raises(DraftError, match="size"):
        store._save_json(record.approval_token, "é" * len(original))
    assert path.read_bytes() == original
    monkeypatch.setattr(drafts, "MAX_DRAFT_READ_BYTES", len(original))
    path.write_bytes(original + b" ")
    with pytest.raises(DraftError, match="unreadable"):
        store.load_action(record.approval_token)
    path.unlink()
    path.symlink_to(tmp_path / "outside")
    with pytest.raises(DraftError, match="symlink"):
        store.load_action(record.approval_token)
    path.unlink()
    os.mkfifo(path)
    with pytest.raises(DraftError, match="unreadable"):
        store.load_action(record.approval_token)
    path.unlink()
    # Terminal state transitions bypass the pending size cap so committed results always save.
    committed = record.model_copy(update={"state": "committed"})
    store.save_action(committed)
    assert path.exists()


@pytest.mark.parametrize("state", ["committing", "committed", "failed"])
def test_terminal_retention(tmp_path, state):
    store = DraftStore(tmp_path, 60)
    record = create(store)
    now = datetime.now(UTC)
    old = now - timedelta(days=3)
    store.claim(record)
    store.save_action(record.model_copy(update={"expires_at": old.isoformat(), "state": state}))
    path = store._path(record.approval_token)
    store._cleanup_expired(now)
    assert path.exists()
    os.utime(path, (old.timestamp(), old.timestamp()))
    store._cleanup_expired(now)
    assert path.exists() == (state == "committing")
    assert store._claim_path(record.approval_token).exists() == path.exists()


def test_directory_fsync_unsupported(tmp_path, monkeypatch):
    import stat

    fsync = os.fsync
    directories = []

    def sync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            directories.append(fd)
            raise OSError("unsupported")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", sync)
    create(DraftStore(tmp_path, 60))
    assert len(directories) == 1
    with pytest.raises(OSError):
        os.fstat(directories[0])


def test_near_limit_draft_result_survives_until_cleanup(tmp_path):
    from tidal_mcp.drafts import MAX_DRAFT_BYTES
    from tidal_mcp.models import MutationResult

    store = DraftStore(tmp_path, 60)
    record = create(store)
    record.preview["padding"] = ""
    encoded_size = len(record.model_dump_json(indent=2).encode())
    record.preview["padding"] = "x" * (MAX_DRAFT_BYTES - encoded_size)
    store.save_action(record)
    path = store._path(record.approval_token)
    assert path.stat().st_size == MAX_DRAFT_BYTES
    store.begin_commit(record)
    result = MutationResult(action=record.action, status="success", message="done")
    store.save_action(record.model_copy(update={"state": "committed", "result": result}))
    assert path.stat().st_size > MAX_DRAFT_BYTES
    assert store.load_action(record.approval_token).result == result
    store._cleanup_expired(datetime.now(UTC) + timedelta(days=2))
    assert not path.exists()
    assert not store._claim_path(record.approval_token).exists()


def test_unbound_pending_draft_requires_fresh_preview(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from tests.test_server import make_runtime
    from tidal_mcp.server import create_server

    runtime, fake = make_runtime(tmp_path, writes_enabled=True)
    record = create(runtime.draft_store)
    fake.session = SimpleNamespace(user=SimpleNamespace(id=101))
    monkeypatch.setattr(runtime.draft_store, "claim", lambda _: pytest.fail("claimed draft"))
    with pytest.raises(ToolError, match="fresh preview"):
        asyncio.run(create_server(runtime).call_tool(
            "tidal_commit_action", {"approval_token": record.approval_token}
        ))
    assert runtime.draft_store.load_action(record.approval_token).state == "pending"
