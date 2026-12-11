"""Unit tests for `litestar_mcp.cli` lazy exports and `litestar mcp dev`."""

import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Literal

import pytest
from click.testing import CliRunner
from litestar import Litestar
from litestar.cli._utils import LitestarEnv

import litestar_mcp.cli as cli_pkg
from litestar_mcp import LitestarMCP, MCPConfig
from litestar_mcp.cli.dev import (
    DevServerPlan,
    build_dev_plan,
    dev_command,
    resolve_asgi_server,
    run_dev_server,
)

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _normalize_cli_output(output: str) -> str:
    stripped = _ANSI_CSI_RE.sub("", output).replace("│", " ")
    return " ".join(stripped.split())


class _FakeProcess:
    def __init__(
        self,
        *,
        returncode: int = 0,
        wait_error: BaseException | None = None,
        timeout_on_first_wait: bool = False,
    ) -> None:
        self.returncode: int | None = None
        self._final_returncode = returncode
        self._wait_error = wait_error
        self._timeout_on_first_wait = timeout_on_first_wait
        self.terminated = False
        self.killed = False
        self.wait_calls = 0

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls += 1
        if self._wait_error is not None and self.wait_calls == 1:
            raise self._wait_error
        if self._timeout_on_first_wait and timeout is not None and not self.killed:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        if self.returncode is None:
            self.returncode = -15 if self.terminated else self._final_returncode
        return self.returncode


def test_cli_package_imports_lazily_without_asgi_servers() -> None:
    script = (
        "import sys; import litestar_mcp.cli; "
        "forbidden = ('litestar_mcp.cli.dev', 'litestar_mcp.cli.inspect', 'litestar_mcp.cli.install', "
        "'uvicorn', 'granian', 'a2a', 'litestar_mcp.queues', 'websockets', 'google.genai', 'opentelemetry'); "
        "loaded = [m for m in forbidden if any(s == m or s.startswith(f'{m}.') for s in sys.modules)]; "
        "assert not loaded, f'Unexpectedly imported: {loaded}'"
    )
    subprocess.run([sys.executable, "-c", script], check=True)  # noqa: S603


@pytest.mark.parametrize(
    "symbol",
    [
        "DevServerPlan",
        "build_dev_plan",
        "dev_command",
        "resolve_asgi_server",
        "run_dev_server",
    ],
)
def test_cli_package_resolves_dev_exports_lazily(symbol: str) -> None:
    assert symbol in cli_pkg.__all__
    assert symbol in dir(cli_pkg)
    assert getattr(cli_pkg, symbol) is not None


@pytest.mark.parametrize(
    "symbol",
    [
        "HOST_TARGETS",
        "HostTargetSpec",
        "InspectCompletionSummary",
        "InspectPromptSummary",
        "InspectReport",
        "InspectResourceSummary",
        "InspectSkillSummary",
        "InspectToolSummary",
        "InstallPlan",
        "InstallResult",
        "apply_host_install",
        "build_inspect_report",
        "inspect_command",
        "install_command",
        "plan_host_install",
        "resolve_host_config_path",
    ],
)
def test_cli_package_dir_lists_planned_exports(symbol: str) -> None:
    assert symbol in cli_pkg.__all__
    assert symbol in dir(cli_pkg)


def test_cli_package_unknown_attribute_raises_attribute_error() -> None:
    with pytest.raises(AttributeError, match="does_not_exist"):
        _ = cli_pkg.does_not_exist


@pytest.mark.parametrize(
    ("available", "preferred", "expected"),
    [
        ({"uvicorn", "granian"}, "auto", "uvicorn"),
        ({"granian"}, "auto", "granian"),
        ({"uvicorn"}, "auto", "uvicorn"),
        ({"uvicorn", "granian"}, "granian", "granian"),
        ({"uvicorn"}, "uvicorn", "uvicorn"),
    ],
)
def test_resolve_asgi_server_selection(
    monkeypatch: pytest.MonkeyPatch,
    available: set[str],
    preferred: Literal["auto", "uvicorn", "granian"],
    expected: Literal["uvicorn", "granian"],
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name in available else None)

    assert resolve_asgi_server(preferred) == expected


@pytest.mark.parametrize(
    ("available", "preferred", "match"),
    [
        (set(), "auto", "uv add uvicorn.*uv add granian"),
        ({"granian"}, "uvicorn", "uv add uvicorn"),
        ({"uvicorn"}, "granian", "uv add granian"),
    ],
)
def test_resolve_asgi_server_missing_raises_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
    available: set[str],
    preferred: Literal["auto", "uvicorn", "granian"],
    match: str,
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name in available else None)

    with pytest.raises(RuntimeError, match=match):
        resolve_asgi_server(preferred)


def test_resolve_asgi_server_invalid_name_raises_value_error() -> None:
    invalid_server: Any = "hypercorn"
    with pytest.raises(ValueError, match="Unsupported ASGI server"):
        resolve_asgi_server(invalid_server)


@pytest.mark.parametrize(
    ("server", "host", "port", "base_path", "reload", "reload_dirs", "expected_url", "expected_argv"),
    [
        (
            "uvicorn",
            "127.0.0.1",
            8000,
            "/mcp",
            True,
            (),
            "http://127.0.0.1:8000/mcp",
            (
                sys.executable,
                "-m",
                "uvicorn",
                "my_app:app",
                "--host",
                "127.0.0.1",
                "--port",
                "8000",
                "--reload",
            ),
        ),
        (
            "uvicorn",
            "::1",
            9000,
            "/api/mcp/",
            False,
            ("src", "plugins"),
            "http://[::1]:9000/api/mcp",
            (
                sys.executable,
                "-m",
                "uvicorn",
                "my_app:app",
                "--host",
                "::1",
                "--port",
                "9000",
                "--reload-dir",
                "src",
                "--reload-dir",
                "plugins",
            ),
        ),
        (
            "granian",
            "127.0.0.2",
            8080,
            "/mcp",
            True,
            ("app", "lib"),
            "http://127.0.0.2:8080/mcp",
            (
                sys.executable,
                "-m",
                "granian",
                "--interface",
                "asgi",
                "--host",
                "127.0.0.2",
                "--port",
                "8080",
                "--reload",
                "--reload-paths",
                "app",
                "--reload-paths",
                "lib",
                "my_app:app",
            ),
        ),
        (
            "granian",
            "::1",
            8443,
            "/",
            False,
            (),
            "http://[::1]:8443",
            (
                sys.executable,
                "-m",
                "granian",
                "--interface",
                "asgi",
                "--host",
                "::1",
                "--port",
                "8443",
                "my_app:app",
            ),
        ),
    ],
)
def test_build_dev_plan_server_argv_and_endpoint_url(
    monkeypatch: pytest.MonkeyPatch,
    server: Literal["auto", "uvicorn", "granian"],
    host: str,
    port: int,
    base_path: str,
    reload: bool,
    reload_dirs: tuple[str, ...],
    expected_url: str,
    expected_argv: tuple[str, ...],
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    plan = build_dev_plan(
        app_path="my_app:app",
        base_path=base_path,
        host=host,
        port=port,
        reload=reload,
        reload_dirs=reload_dirs,
        server=server,
    )

    assert isinstance(plan, DevServerPlan)
    assert plan.app_path == "my_app:app"
    assert plan.host == host
    assert plan.port == port
    assert plan.server == server
    assert plan.reload is reload
    assert plan.endpoint_url == expected_url
    assert plan.server_argv == expected_argv
    assert plan.inspector_argv is None


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"app_path": "   ", "base_path": "/mcp"}, "--app module:app"),
        ({"app_path": "my_app:app", "base_path": "/mcp", "host": "  "}, "Host cannot be empty"),
        ({"app_path": "my_app:app", "base_path": "/mcp", "port": 0}, "Invalid port"),
        ({"app_path": "my_app:app", "base_path": "/mcp", "port": 65536}, "Invalid port"),
        ({"app_path": "my_app:app", "base_path": "/mcp", "port": True}, "Invalid port"),
        (
            {
                "app_path": "my_app:app",
                "base_path": "/mcp",
                "launch_inspector": True,
                "inspector_command": "   ",
            },
            "--inspector-command cannot be empty",
        ),
    ],
)
def test_build_dev_plan_validation_errors(
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, Any],
    match: str,
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())

    with pytest.raises(ValueError, match=match):
        build_dev_plan(**kwargs)


def test_build_dev_plan_inspector_uses_npx_and_custom_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
    monkeypatch.setattr(
        "litestar_mcp.cli.dev.shutil.which", lambda name: "/usr/local/bin/npx" if name == "npx" else None
    )

    npx_plan = build_dev_plan(
        app_path="my_app:app",
        base_path="/mcp",
        launch_inspector=True,
    )
    assert npx_plan.inspector_argv == (
        "/usr/local/bin/npx",
        "--yes",
        "@modelcontextprotocol/inspector",
        "http://127.0.0.1:8000/mcp",
    )

    custom_plan = build_dev_plan(
        app_path="my_app:app",
        base_path="/mcp",
        launch_inspector=True,
        inspector_command="custom-inspector --mode dev",
    )
    assert custom_plan.inspector_argv == ("custom-inspector", "--mode", "dev")


def test_build_dev_plan_inspector_missing_npx_raises_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
    monkeypatch.setattr("litestar_mcp.cli.dev.shutil.which", lambda _name: None)

    with pytest.raises(RuntimeError, match="npx"):
        build_dev_plan(app_path="my_app:app", base_path="/mcp", launch_inspector=True)


def test_build_dev_plan_without_inspector_does_not_require_npx(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
    monkeypatch.setattr("litestar_mcp.cli.dev.shutil.which", lambda _name: None)

    plan = build_dev_plan(app_path="my_app:app", base_path="/mcp", launch_inspector=False)

    assert plan.inspector_argv is None


@pytest.mark.parametrize(
    ("wait_error", "returncode", "expected_exit", "expect_server_terminated", "expect_inspector_terminated"),
    [
        (None, 0, 0, False, True),
        (None, 2, 2, False, True),
        (KeyboardInterrupt(), 0, 0, True, True),
    ],
)
def test_run_dev_server_terminates_and_reaps_children(
    monkeypatch: pytest.MonkeyPatch,
    wait_error: BaseException | None,
    returncode: int,
    expected_exit: int,
    expect_server_terminated: bool,
    expect_inspector_terminated: bool,
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
    plan = build_dev_plan(
        app_path="my_app:app",
        base_path="/mcp",
        launch_inspector=True,
        inspector_command="fake-inspector",
    )

    server_proc = _FakeProcess(returncode=returncode, wait_error=wait_error)
    inspector_proc = _FakeProcess(returncode=0)
    spawned_argv: list[list[str]] = []

    def fake_spawn(argv: list[str]) -> _FakeProcess:
        spawned_argv.append(argv)
        return server_proc if len(spawned_argv) == 1 else inspector_proc

    result = run_dev_server(plan, spawn=fake_spawn)

    assert result == expected_exit
    assert spawned_argv == [list(plan.server_argv), ["fake-inspector"]]
    assert server_proc.terminated is expect_server_terminated
    assert inspector_proc.terminated is expect_inspector_terminated
    assert inspector_proc.wait_calls >= 1


def test_run_dev_server_kills_unresponsive_child_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
    plan = build_dev_plan(
        app_path="my_app:app",
        base_path="/mcp",
        launch_inspector=True,
        inspector_command="fake-inspector",
    )

    server_proc = _FakeProcess(returncode=0)
    inspector_proc = _FakeProcess(timeout_on_first_wait=True)

    def fake_spawn(argv: list[str]) -> _FakeProcess:
        return server_proc if "uvicorn" in argv or "granian" in argv else inspector_proc

    result = run_dev_server(plan, spawn=fake_spawn)

    assert result == 0
    assert inspector_proc.terminated is True
    assert inspector_proc.killed is True
    assert inspector_proc.wait_calls == 2


def test_run_dev_server_cleans_up_server_when_inspector_spawn_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
    plan = build_dev_plan(
        app_path="my_app:app",
        base_path="/mcp",
        launch_inspector=True,
        inspector_command="missing-inspector",
    )

    server_proc = _FakeProcess(returncode=0)

    def fake_spawn(argv: list[str]) -> _FakeProcess:
        if argv == ["missing-inspector"]:
            msg = "No such file or directory"
            raise FileNotFoundError(msg)
        return server_proc

    with pytest.raises(FileNotFoundError):
        run_dev_server(plan, spawn=fake_spawn)

    assert server_proc.terminated is True
    assert server_proc.wait_calls == 1


def test_dev_command_dry_run_outputs_endpoint_and_argv_without_spawning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "uvicorn" else None)
    monkeypatch.setattr("litestar_mcp.cli.dev.shutil.which", lambda _name: None)

    def fail_run(_plan: DevServerPlan) -> int:
        msg = "run_dev_server must not be called during --dry-run"
        raise AssertionError(msg)

    monkeypatch.setattr("litestar_mcp.cli.dev.run_dev_server", fail_run)

    app = Litestar(plugins=[LitestarMCP(MCPConfig(base_path="/mcp"))])
    env = LitestarEnv(app_path="tests.unit.cli.test_dev:app", app=app, cwd=Path.cwd())

    runner = CliRunner()
    result = runner.invoke(
        dev_command,
        ["--host", "::1", "--port", "9001", "--no-reload", "--reload-dir", "src", "--dry-run"],
        obj=env,
    )

    normalized = _normalize_cli_output(result.output)
    assert result.exit_code == 0, result.output
    assert "http://[::1]:9001/mcp" in normalized
    assert "uvicorn" in normalized
    assert "tests.unit.cli.test_dev:app" in normalized
    assert "--reload-dir src" in normalized


def test_dev_command_dry_run_with_custom_inspector_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "granian" else None)

    app = Litestar(plugins=[LitestarMCP(MCPConfig(base_path="/mcp"))])
    env = LitestarEnv(app_path="tests.unit.cli.test_dev:app", app=app, cwd=Path.cwd())

    runner = CliRunner()
    result = runner.invoke(
        dev_command,
        [
            "--server",
            "granian",
            "--inspector",
            "--inspector-command",
            "custom-inspector --port 6274",
            "--dry-run",
        ],
        obj=env,
    )

    normalized = _normalize_cli_output(result.output)
    assert result.exit_code == 0, result.output
    assert "http://127.0.0.1:8000/mcp" in normalized
    assert "granian" in normalized
    assert "custom-inspector --port 6274" in normalized


def test_dev_command_requires_app_path() -> None:
    runner = CliRunner()
    result = runner.invoke(dev_command, ["--dry-run"], obj=None)

    assert result.exit_code != 0
    assert "--app module:app" in _normalize_cli_output(result.output)


@pytest.mark.parametrize("port_arg", ["0", "70000"])
def test_dev_command_invalid_port_raises_click_error(monkeypatch: pytest.MonkeyPatch, port_arg: str) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: object())
    app = Litestar(plugins=[LitestarMCP(MCPConfig(base_path="/mcp"))])
    env = LitestarEnv(app_path="tests.unit.cli.test_dev:app", app=app, cwd=Path.cwd())

    runner = CliRunner()
    result = runner.invoke(dev_command, ["--port", port_arg, "--dry-run"], obj=env)

    assert result.exit_code != 0
    assert "Invalid port" in _normalize_cli_output(result.output)


def test_dev_command_missing_asgi_server_raises_click_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda _name: None)
    app = Litestar(plugins=[LitestarMCP(MCPConfig(base_path="/mcp"))])
    env = LitestarEnv(app_path="tests.unit.cli.test_dev:app", app=app, cwd=Path.cwd())

    runner = CliRunner()
    result = runner.invoke(dev_command, ["--dry-run"], obj=env)

    assert result.exit_code != 0
    assert "uv add uvicorn" in _normalize_cli_output(result.output)


def test_dev_command_os_error_raises_click_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "uvicorn" else None)

    def raise_missing(_argv: list[str]) -> Any:
        msg = "No such file or directory: 'uvicorn'"
        raise FileNotFoundError(msg)

    monkeypatch.setattr("litestar_mcp.cli.dev.subprocess.Popen", raise_missing)

    app = Litestar(plugins=[LitestarMCP(MCPConfig(base_path="/mcp"))])
    env = LitestarEnv(app_path="tests.unit.cli.test_dev:app", app=app, cwd=Path.cwd())

    runner = CliRunner()
    result = runner.invoke(dev_command, [], obj=env)

    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    assert "No such file or directory" in _normalize_cli_output(result.output)


def test_dev_command_propagates_non_zero_exit_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "uvicorn" else None)
    monkeypatch.setattr("litestar_mcp.cli.dev.run_dev_server", lambda _plan: 3)

    app = Litestar(plugins=[LitestarMCP(MCPConfig(base_path="/mcp"))])
    env = LitestarEnv(app_path="tests.unit.cli.test_dev:app", app=app, cwd=Path.cwd())

    runner = CliRunner()
    result = runner.invoke(dev_command, [], obj=env)

    assert result.exit_code == 3
