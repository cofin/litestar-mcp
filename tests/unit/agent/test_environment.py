"""Unit tests for AgentEnvironment and LocalEnvironment workspace isolation."""

from pathlib import Path
from typing import cast

import anyio
import pytest

from litestar_mcp.agent.environment import (
    AgentEnvironment,
    EnvironmentAccessError,
    EnvironmentScope,
    LocalEnvironment,
)
from litestar_mcp.core.context import ToolContext


@pytest.mark.parametrize("scope", ["shared", "user", "session"])
@pytest.mark.anyio
async def test_local_environment_scope_isolation(tmp_path: Path, scope: EnvironmentScope) -> None:
    """LocalEnvironment derives distinct scoped roots per scope mode and satisfies AgentEnvironment."""
    env_a = LocalEnvironment(tmp_path, scope=scope)
    env_b = LocalEnvironment(tmp_path, scope=scope)
    env_a_other_session = LocalEnvironment(tmp_path, scope=scope)

    assert isinstance(env_a, AgentEnvironment)
    initially_unset = env_a.workspace_root is None
    assert initially_unset

    ctx_a = ToolContext(user={"id": "alice"}, session_id="s1")
    ctx_b = ToolContext(user={"id": "bob"}, session_id="s2")
    ctx_a_s2 = ToolContext(user={"id": "alice"}, session_id="s2")

    root_a = await env_a.initialize(ctx=ctx_a)
    root_b = await env_b.initialize(ctx=ctx_b)
    root_a_s2 = await env_a_other_session.initialize(ctx=ctx_a_s2)
    resolved_tmp = Path(await anyio.Path(tmp_path).resolve())

    assert env_a.workspace_root == root_a
    assert await anyio.Path(root_a).is_dir()

    if scope == "shared":
        assert root_a == resolved_tmp / "shared"
        assert root_b == root_a
        assert root_a_s2 == root_a
    elif scope == "user":
        assert root_a.parent == resolved_tmp / "users"
        assert root_b != root_a
        assert root_a_s2 == root_a
    else:
        assert root_a.parent.parent == resolved_tmp / "sessions"
        assert root_b != root_a
        assert root_a_s2 != root_a
        assert root_a_s2.parent == root_a.parent


@pytest.mark.anyio
async def test_local_environment_defaults_anonymous_owner_and_default_session(tmp_path: Path) -> None:
    """Initializing without ToolContext defaults owner to anonymous and session to default."""
    env = LocalEnvironment(tmp_path, scope="session")
    root = await env.initialize(ctx=None)
    resolved_tmp = Path(await anyio.Path(tmp_path).resolve())

    assert root == resolved_tmp / "sessions" / "anonymous" / "default"
    await env.release()
    assert env.workspace_root is None
    assert await anyio.Path(root).exists()


@pytest.mark.anyio
async def test_local_environment_read_write_list_and_release_cleanup(tmp_path: Path) -> None:
    """LocalEnvironment supports text/bytes I/O, listing, cleanup_on_release, and fails closed after release."""
    env = LocalEnvironment(tmp_path, scope="session", cleanup_on_release=True)
    ctx = ToolContext(user={"id": "alice"}, session_id="work-1")

    async with env:
        scoped_root = await env.initialize(ctx=ctx)
        await env.write_text("notes/hello.txt", "hello world")
        await env.write_bytes("bin/data.bin", b"\x00\x01\x02")

        assert await env.list_files() == ["bin/data.bin", "notes/hello.txt"]
        assert await env.list_files("notes") == ["notes/hello.txt"]
        assert await env.read_text("notes/hello.txt") == "hello world"
        assert await env.read_bytes("bin/data.bin") == b"\x00\x01\x02"
        assert await anyio.Path(scoped_root).exists()

    assert env.workspace_root is None
    assert not await anyio.Path(scoped_root).exists()
    assert await anyio.Path(tmp_path).exists()

    with pytest.raises(EnvironmentAccessError):
        env.resolve_path("notes/hello.txt")
    with pytest.raises(EnvironmentAccessError):
        await env.read_text("notes/hello.txt")
    with pytest.raises(EnvironmentAccessError):
        await env.read_bytes("bin/data.bin")
    with pytest.raises(EnvironmentAccessError):
        await env.write_text("notes/new.txt", "x")
    with pytest.raises(EnvironmentAccessError):
        await env.write_bytes("bin/new.bin", b"x")
    with pytest.raises(EnvironmentAccessError):
        await env.list_files()


@pytest.mark.anyio
async def test_local_environment_pre_init_access_raises(tmp_path: Path) -> None:
    """All workspace operations raise EnvironmentAccessError before initialize()."""
    env = LocalEnvironment(tmp_path)

    with pytest.raises(EnvironmentAccessError):
        env.resolve_path("file.txt")
    with pytest.raises(EnvironmentAccessError):
        await env.read_text("file.txt")
    with pytest.raises(EnvironmentAccessError):
        await env.read_bytes("file.txt")
    with pytest.raises(EnvironmentAccessError):
        await env.write_text("file.txt", "data")
    with pytest.raises(EnvironmentAccessError):
        await env.write_bytes("file.txt", b"data")
    with pytest.raises(EnvironmentAccessError):
        await env.list_files()


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "../outside",
        "nested/../../outside",
        "/abs/path",
        "bad\\path",
        "x\x00y",
    ],
)
@pytest.mark.anyio
async def test_local_environment_rejects_traversal_and_malformed_paths(tmp_path: Path, bad_path: str) -> None:
    """resolve_path and file operations reject traversal, absolute, backslash, empty, and NUL paths."""
    env = LocalEnvironment(tmp_path, scope="shared")
    await env.initialize()

    with pytest.raises(EnvironmentAccessError):
        env.resolve_path(bad_path)
    with pytest.raises(EnvironmentAccessError):
        await env.read_bytes(bad_path)
    with pytest.raises(EnvironmentAccessError):
        await env.write_bytes(bad_path, b"payload")


@pytest.mark.anyio
async def test_local_environment_rejects_symlinks_and_oversized_io(tmp_path: Path) -> None:
    """LocalEnvironment blocks symlinked files, symlinked parent dirs, and payloads exceeding max_file_bytes."""
    outside_dir = tmp_path / "outside"
    outside_file = outside_dir / "secret.txt"

    def _prepare_outside() -> None:
        outside_dir.mkdir()
        outside_file.write_text("top-secret", encoding="utf-8")

    await anyio.to_thread.run_sync(_prepare_outside)

    root_dir = tmp_path / "env_root"
    env = LocalEnvironment(root_dir, scope="shared", max_file_bytes=8)
    workspace = await env.initialize()

    def _create_symlinks_and_oversized() -> None:
        (workspace / "link.txt").symlink_to(outside_file)
        (workspace / "link_dir").symlink_to(outside_dir)
        (workspace / "preexisting_large.bin").write_bytes(b"0123456789")

    await anyio.to_thread.run_sync(_create_symlinks_and_oversized)

    await env.write_bytes("ok.bin", b"12345678")
    assert await env.read_bytes("ok.bin") == b"12345678"
    assert await env.list_files() == ["ok.bin", "preexisting_large.bin"]

    with pytest.raises(EnvironmentAccessError):
        env.resolve_path("link.txt")
    with pytest.raises(EnvironmentAccessError):
        await env.read_bytes("link.txt")
    with pytest.raises(EnvironmentAccessError):
        env.resolve_path("link_dir/secret.txt")
    with pytest.raises(EnvironmentAccessError):
        await env.read_text("link_dir/secret.txt")
    with pytest.raises(EnvironmentAccessError):
        await env.write_bytes("link.txt", b"1234")
    with pytest.raises(EnvironmentAccessError):
        await env.write_bytes("too_big.bin", b"123456789")
    with pytest.raises(EnvironmentAccessError):
        await env.read_bytes("preexisting_large.bin")


@pytest.mark.parametrize(
    ("user_id", "session_id"),
    [
        ("../../admin", "../other"),
        ("..", ".."),
        (".", "."),
    ],
)
@pytest.mark.anyio
async def test_local_environment_percent_encodes_untrusted_session_and_owner_ids(
    tmp_path: Path,
    user_id: str,
    session_id: str,
) -> None:
    """Untrusted and dot-only owner/session identifiers stay strictly nested beneath users/ and sessions/<owner>/."""
    ctx = ToolContext(user={"id": user_id}, session_id=session_id)
    base_resolved = Path(await anyio.Path(tmp_path).resolve())

    user_env = LocalEnvironment(tmp_path, scope="user")
    user_root = await user_env.initialize(ctx=ctx)
    users_dir = base_resolved / "users"
    assert user_root.is_relative_to(users_dir)
    assert user_root != users_dir
    assert user_root.name not in {".", ".."}

    session_env = LocalEnvironment(tmp_path, scope="session")
    session_root = await session_env.initialize(ctx=ctx)
    sessions_dir = base_resolved / "sessions"
    owner_dir = session_root.parent
    assert owner_dir.is_relative_to(sessions_dir)
    assert owner_dir != sessions_dir
    assert owner_dir.name not in {".", ".."}
    assert session_root.is_relative_to(owner_dir)
    assert session_root != owner_dir
    assert session_root.name not in {".", ".."}


@pytest.mark.anyio
async def test_local_environment_constructor_and_symlink_root_validation(tmp_path: Path) -> None:
    """Invalid scope, max_file_bytes, create=False missing root, or symlinked root fail clearly."""
    with pytest.raises(ValueError, match="Unsupported environment scope"):
        LocalEnvironment(tmp_path, scope=cast("EnvironmentScope", "invalid"))
    with pytest.raises(ValueError, match="max_file_bytes"):
        LocalEnvironment(tmp_path, max_file_bytes=0)
    with pytest.raises(ValueError, match="max_file_bytes"):
        LocalEnvironment(tmp_path, max_file_bytes=True)
    with pytest.raises(EnvironmentAccessError):
        LocalEnvironment("")

    missing_env = LocalEnvironment(tmp_path, scope="shared", create=False)
    with pytest.raises(EnvironmentAccessError):
        await missing_env.initialize()

    real_root = tmp_path / "real_root"
    symlink_root = tmp_path / "sym_root"
    users_parent = tmp_path / "root_with_sym_users"

    def _prepare_symlink_roots() -> None:
        real_root.mkdir()
        symlink_root.symlink_to(real_root)
        users_parent.mkdir()
        (users_parent / "users").symlink_to(real_root)

    await anyio.to_thread.run_sync(_prepare_symlink_roots)

    symlink_env = LocalEnvironment(symlink_root, scope="shared")
    with pytest.raises(EnvironmentAccessError):
        await symlink_env.initialize()

    sym_users_env = LocalEnvironment(users_parent, scope="user")
    with pytest.raises(EnvironmentAccessError):
        await sym_users_env.initialize(ctx=ToolContext(user={"id": "alice"}))
