"""Unit tests for ACP optional extra packaging and client filesystem/terminal handlers."""

import contextlib
import os
import signal
import sys
import time
from pathlib import Path
from typing import Any

import anyio
import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

from litestar_mcp.acp import handlers as acp_handlers_module
from litestar_mcp.acp.handlers import (
    FilesystemHandler,
    SubprocessTerminalHandler,
    TerminalHandler,
    WorkspaceFilesystemHandler,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_pyproject_declares_acp_extra_and_includes_in_all() -> None:
    pyproject_data: dict[str, Any] = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    optional_deps: dict[str, list[str]] = pyproject_data["project"]["optional-dependencies"]
    assert optional_deps["acp"] == ["websockets>=15.0"]
    assert "websockets>=15.0" in optional_deps["all"]


def test_handlers_satisfy_runtime_protocols(tmp_path: Path) -> None:
    fs_handler = WorkspaceFilesystemHandler(tmp_path)
    terminal_handler = SubprocessTerminalHandler(tmp_path)
    assert isinstance(fs_handler, FilesystemHandler)
    assert isinstance(terminal_handler, TerminalHandler)
    assert fs_handler.root == tmp_path.resolve()
    assert fs_handler.allow_write is True
    assert terminal_handler.cwd == tmp_path.resolve()


@pytest.mark.parametrize(
    ("kwargs",),
    [
        ({"max_read_bytes": -1},),
        ({"max_write_bytes": -1},),
        ({"max_read_bytes": True},),
        ({"max_write_bytes": False},),
    ],
)
def test_workspace_fs_invalid_init_raises(tmp_path: Path, kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        WorkspaceFilesystemHandler(tmp_path, **kwargs)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("rel_path", "line", "limit", "expected"),
    [
        ("sample.txt", None, None, "line1\nline2\nline3\nline4\n"),
        ("sample.txt", 2, 2, "line2\nline3\n"),
        ("sample.txt", 3, None, "line3\nline4\n"),
        ("sample.txt", None, 2, "line1\nline2\n"),
        ("sample.txt", 1, 0, ""),
        ("sample.txt", 10, 2, ""),
    ],
)
async def test_workspace_fs_read_text_file_happy_paths(
    tmp_path: Path,
    rel_path: str,
    line: int | None,
    limit: int | None,
    expected: str,
) -> None:
    sample = tmp_path / "sample.txt"
    sample.write_text("line1\nline2\nline3\nline4\n", encoding="utf-8")
    handler = WorkspaceFilesystemHandler(tmp_path)

    assert await handler.read_text_file(rel_path, line=line, limit=limit) == expected
    if line is None and limit is None:
        assert await handler.read_text_file(str(sample)) == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("target_rel", "content"),
    [
        ("direct.txt", "hello world"),
        ("nested/deep/file.txt", "nested content\n"),
    ],
)
async def test_workspace_fs_write_text_file_happy_paths(tmp_path: Path, target_rel: str, content: str) -> None:
    handler = WorkspaceFilesystemHandler(tmp_path)
    await handler.write_text_file(target_rel, content)
    assert (tmp_path / target_rel).read_text(encoding="utf-8") == content


@pytest.mark.anyio
async def test_workspace_fs_allow_write_false_blocks_writes(tmp_path: Path) -> None:
    existing = tmp_path / "readonly.txt"
    existing.write_text("original", encoding="utf-8")
    handler = WorkspaceFilesystemHandler(tmp_path, allow_write=False)

    assert handler.allow_write is False
    assert await handler.read_text_file("readonly.txt") == "original"
    with pytest.raises(PermissionError, match="disabled"):
        await handler.write_text_file("readonly.txt", "modified")
    assert existing.read_text(encoding="utf-8") == "original"


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["traversal", "absolute_outside", "symlink_file", "symlink_parent_dir"])
async def test_workspace_fs_blocks_escapes_and_symlinks(tmp_path: Path, case: str) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_text("top-secret", encoding="utf-8")

    handler = WorkspaceFilesystemHandler(workspace)

    if case == "traversal":
        target = "../outside/secret.txt"
    elif case == "absolute_outside":
        target = str(outside_file)
    elif case == "symlink_file":
        link_file = workspace / "link.txt"
        link_file.symlink_to(outside_file)
        target = "link.txt"
    else:
        link_dir = workspace / "linked_dir"
        link_dir.symlink_to(outside)
        target = "linked_dir/new_subdir/created.txt"

    with pytest.raises(PermissionError):
        await handler.read_text_file(target)

    with pytest.raises(PermissionError):
        await handler.write_text_file(target, "overwrite")

    assert outside_file.read_text(encoding="utf-8") == "top-secret"
    assert not (outside / "new_subdir").exists()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("line", "limit"),
    [
        (0, None),
        (-1, None),
        (None, -1),
        (True, None),
        (None, False),
    ],
)
async def test_workspace_fs_read_invalid_slice_args(tmp_path: Path, line: int | None, limit: int | None) -> None:
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    handler = WorkspaceFilesystemHandler(tmp_path)
    with pytest.raises(ValueError):
        await handler.read_text_file("a.txt", line=line, limit=limit)


@pytest.mark.anyio
@pytest.mark.parametrize("bad_path", ["", "bad\x00path.txt"])
async def test_workspace_fs_rejects_empty_and_nul_paths(tmp_path: Path, bad_path: str) -> None:
    handler = WorkspaceFilesystemHandler(tmp_path)
    with pytest.raises(ValueError):
        await handler.read_text_file(bad_path)
    with pytest.raises(ValueError):
        await handler.write_text_file(bad_path, "data")


@pytest.mark.anyio
async def test_workspace_fs_enforces_read_and_write_byte_limits(tmp_path: Path) -> None:
    file_path = tmp_path / "data.txt"
    file_path.write_text("0123456789", encoding="utf-8")
    handler = WorkspaceFilesystemHandler(tmp_path, max_read_bytes=5, max_write_bytes=5)

    with pytest.raises(ValueError, match="maximum readable size"):
        await handler.read_text_file("data.txt")

    with pytest.raises(ValueError, match="maximum writable size"):
        await handler.write_text_file("data.txt", "exceeds-limit")

    assert file_path.read_text(encoding="utf-8") == "0123456789"


@pytest.mark.parametrize(
    ("kwargs",),
    [
        ({"max_terminals": 0},),
        ({"max_terminals": -2},),
        ({"max_output_bytes": -1},),
    ],
)
def test_subprocess_terminal_invalid_init_raises(tmp_path: Path, kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        SubprocessTerminalHandler(tmp_path, **kwargs)


@pytest.mark.anyio
async def test_subprocess_terminal_create_output_wait_and_release(tmp_path: Path) -> None:
    async with SubprocessTerminalHandler(tmp_path) as handler:
        tid = await handler.create(
            sys.executable,
            args=["-c", "import sys; print('stdout-ok'); print('stderr-ok', file=sys.stderr)"],
        )
        exit_result = await handler.wait_for_exit(tid)
        assert exit_result.exit_code == 0
        assert exit_result.signal is None

        out = await handler.output(tid)
        assert "stdout-ok" in out.output
        assert "stderr-ok" in out.output
        assert out.truncated is False
        assert out.exit_code == 0
        assert out.signal is None

        await handler.release(tid)
        with pytest.raises(KeyError):
            await handler.output(tid)


@pytest.mark.anyio
async def test_subprocess_terminal_nonzero_exit_code(tmp_path: Path) -> None:
    async with SubprocessTerminalHandler(tmp_path) as handler:
        tid = await handler.create(sys.executable, args=["-c", "import sys; sys.exit(7)"])
        exit_result = await handler.wait_for_exit(tid)
        assert exit_result.exit_code == 7
        assert exit_result.signal is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("output_byte_limit", "payload_expr"),
    [
        (32, "'A' * 200"),
        (16, "'é' * 30"),
        (0, "'hello'"),
    ],
)
async def test_subprocess_terminal_output_truncation(
    tmp_path: Path,
    output_byte_limit: int,
    payload_expr: str,
) -> None:
    async with SubprocessTerminalHandler(tmp_path, max_output_bytes=1024) as handler:
        tid = await handler.create(
            sys.executable,
            args=["-c", f"import sys; sys.stdout.write({payload_expr}); sys.stdout.flush()"],
            output_byte_limit=output_byte_limit,
        )
        await handler.wait_for_exit(tid)
        result = await handler.output(tid)
        assert result.truncated is True
        assert len(result.output.encode("utf-8")) <= output_byte_limit


@pytest.mark.anyio
async def test_subprocess_terminal_command_allowlist(tmp_path: Path) -> None:
    async with SubprocessTerminalHandler(tmp_path, command_allowlist=(sys.executable,)) as handler:
        tid = await handler.create(sys.executable, args=["-c", "print('allowed')"])
        exit_result = await handler.wait_for_exit(tid)
        assert exit_result.exit_code == 0

        with pytest.raises(PermissionError, match="command_allowlist"):
            await handler.create("echo", args=["blocked"])


@pytest.mark.anyio
async def test_subprocess_terminal_env_allowlist_filters_inherited_and_agent_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ACP_TEST_INHERITED_ALLOWED", "keep-me")
    monkeypatch.setenv("ACP_TEST_INHERITED_BLOCKED", "drop-me")

    allowlist = ("PATH", "ACP_TEST_INHERITED_ALLOWED", "ACP_TEST_AGENT_ALLOWED")
    async with SubprocessTerminalHandler(tmp_path, env_allowlist=allowlist) as handler:
        tid = await handler.create(
            sys.executable,
            args=[
                "-c",
                (
                    "import json, os; "
                    "keys = ['ACP_TEST_INHERITED_ALLOWED', 'ACP_TEST_INHERITED_BLOCKED', "
                    "'ACP_TEST_AGENT_ALLOWED', 'ACP_TEST_AGENT_BLOCKED']; "
                    "print(json.dumps({k: os.environ.get(k) for k in keys}))"
                ),
            ],
            env={
                "ACP_TEST_AGENT_ALLOWED": "agent-ok",
                "ACP_TEST_AGENT_BLOCKED": "agent-nope",
            },
        )
        await handler.wait_for_exit(tid)
        out = await handler.output(tid)
        assert '"ACP_TEST_INHERITED_ALLOWED": "keep-me"' in out.output
        assert '"ACP_TEST_INHERITED_BLOCKED": null' in out.output
        assert '"ACP_TEST_AGENT_ALLOWED": "agent-ok"' in out.output
        assert '"ACP_TEST_AGENT_BLOCKED": null' in out.output
    assert os.environ.get("ACP_TEST_INHERITED_ALLOWED") == "keep-me"


@pytest.mark.anyio
async def test_subprocess_terminal_max_terminals_and_release(tmp_path: Path) -> None:
    async with SubprocessTerminalHandler(tmp_path, max_terminals=1) as handler:
        tid1 = await handler.create(sys.executable, args=["-c", "import time; time.sleep(30)"])
        with pytest.raises(RuntimeError, match="Maximum active terminals"):
            await handler.create(sys.executable, args=["-c", "print('second')"])

        await handler.release(tid1)
        tid2 = await handler.create(sys.executable, args=["-c", "print('after-release')"])
        exit_result = await handler.wait_for_exit(tid2)
        assert exit_result.exit_code == 0


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["traversal", "absolute_outside", "symlink_escape"])
async def test_subprocess_terminal_cwd_containment(tmp_path: Path, case: str) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    subdir = workspace / "sub"
    subdir.mkdir()

    async with SubprocessTerminalHandler(workspace) as handler:
        ok_tid = await handler.create(sys.executable, args=["-c", "import os; print(os.getcwd())"], cwd="sub")
        await handler.wait_for_exit(ok_tid)
        ok_out = await handler.output(ok_tid)
        assert str(subdir.resolve()) in ok_out.output

        if case == "traversal":
            bad_cwd = "../outside"
        elif case == "absolute_outside":
            bad_cwd = str(outside)
        else:
            link = workspace / "escape_link"
            link.symlink_to(outside)
            bad_cwd = "escape_link"

        with pytest.raises(PermissionError):
            await handler.create(sys.executable, args=["-c", "print('nope')"], cwd=bad_cwd)


@pytest.mark.anyio
async def test_subprocess_terminal_kill_and_idempotent_aclose(tmp_path: Path) -> None:
    handler = SubprocessTerminalHandler(tmp_path)
    tid = await handler.create(sys.executable, args=["-c", "import time; time.sleep(30)"])
    await handler.kill(tid)

    snap = await handler.output(tid)
    assert snap.exit_code is None
    assert snap.signal is not None

    tid2 = await handler.create(sys.executable, args=["-c", "import time; time.sleep(30)"])
    await handler.aclose()
    await handler.aclose()

    with pytest.raises(KeyError):
        await handler.output(tid)
    with pytest.raises(KeyError):
        await handler.wait_for_exit(tid2)


@pytest.mark.anyio
@pytest.mark.parametrize("method", ["output", "wait_for_exit", "kill", "release"])
async def test_subprocess_terminal_unknown_id_raises_key_error(tmp_path: Path, method: str) -> None:
    async with SubprocessTerminalHandler(tmp_path) as handler:
        with pytest.raises(KeyError):
            await getattr(handler, method)("nonexistent-terminal-id")


@pytest.mark.anyio
@pytest.mark.parametrize("action", ["wait_for_exit", "kill"])
async def test_subprocess_terminal_returns_promptly_when_grandchild_holds_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """wait_for_exit, kill, and output stay bounded when a grandchild inherits stdout after child exit."""
    monkeypatch.setattr(acp_handlers_module, "_RELEASE_GRACE_SECONDS", 0.2)
    grandchild_pids: list[int] = []
    child_tail = "time.sleep(10)" if action == "kill" else "sys.exit(0)"
    child_code = (
        "import subprocess, sys, time; "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'], close_fds=False); "
        "print(f'GPID={p.pid}', flush=True); "
        f"{child_tail}"
    )

    try:
        async with SubprocessTerminalHandler(tmp_path) as handler:
            tid = await handler.create(sys.executable, args=["-c", child_code])
            if action == "kill":
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    snap = await handler.output(tid)
                    if "GPID=" in snap.output:
                        break
                    await anyio.sleep(0.02)

            started = time.monotonic()
            with anyio.fail_after(1.5):
                if action == "wait_for_exit":
                    exit_result = await handler.wait_for_exit(tid)
                    assert exit_result.exit_code == 0
                else:
                    await handler.kill(tid)
            elapsed = time.monotonic() - started
            assert elapsed < 1.5

            out_started = time.monotonic()
            snap = await handler.output(tid)
            assert (time.monotonic() - out_started) < 0.2
            grandchild_pids.extend(
                int(line.removeprefix("GPID=")) for line in snap.output.splitlines() if line.startswith("GPID=")
            )
            assert grandchild_pids
            await handler.release(tid)
    finally:
        for pid in grandchild_pids:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
