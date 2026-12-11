"""Unit tests for `litestar_mcp.cli.install` atomic JSON and TOML host config writer."""

import importlib
import os
import re
import sys
from pathlib import Path
from typing import Any, Literal

import pytest
from click.testing import CliRunner
from litestar import Litestar
from litestar.cli._utils import LitestarEnv

import litestar_mcp.cli as cli_pkg
from litestar_mcp import LitestarMCP, MCPConfig
from litestar_mcp.cli.install import (
    HOST_TARGETS,
    HostTargetName,
    InstallPlan,
    InstallResult,
    apply_host_install,
    install_command,
    plan_host_install,
    resolve_host_config_path,
)
from litestar_mcp.core.serialization import decode_json

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _normalize_cli_output(output: str) -> str:
    stripped = _ANSI_CSI_RE.sub("", output).replace("│", " ")
    return " ".join(stripped.split())


def _load_toml_parser() -> Any:
    try:
        return importlib.import_module("tomllib")
    except ImportError:
        return importlib.import_module("tomli")


@pytest.mark.parametrize(
    ("target", "platform_name", "expected_parts"),
    [
        ("claude-code", "linux", (".claude.json",)),
        ("claude-code", "darwin", (".claude.json",)),
        ("claude-code", "win32", (".claude.json",)),
        ("claude-desktop", "linux", (".config", "Claude", "claude_desktop_config.json")),
        ("claude-desktop", "darwin", ("Library", "Application Support", "Claude", "claude_desktop_config.json")),
        ("claude-desktop", "win32", ("AppData", "Roaming", "Claude", "claude_desktop_config.json")),
        ("cursor", "linux", (".cursor", "mcp.json")),
        ("cursor", "darwin", (".cursor", "mcp.json")),
        ("gemini-cli", "linux", (".gemini", "settings.json")),
        ("antigravity", "linux", (".gemini", "antigravity", "mcp_config.json")),
    ],
)
def test_resolve_host_config_path_user_scope(
    tmp_path: Path,
    target: HostTargetName,
    platform_name: str,
    expected_parts: tuple[str, ...],
) -> None:
    home_dir = tmp_path / "home"
    resolved = resolve_host_config_path(target, scope="user", home=home_dir, platform_name=platform_name)

    assert resolved == home_dir.joinpath(*expected_parts)


def test_resolve_host_config_path_windows_uses_appdata_when_home_omitted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    appdata_dir = tmp_path / "RoamingAppData"
    monkeypatch.setenv("APPDATA", str(appdata_dir))

    resolved = resolve_host_config_path("claude-desktop", scope="user", platform_name="win32")

    assert resolved == appdata_dir / "Claude" / "claude_desktop_config.json"


@pytest.mark.parametrize(
    ("target", "expected_parts"),
    [
        ("claude-code", (".mcp.json",)),
        ("cursor", (".cursor", "mcp.json")),
        ("gemini-cli", (".gemini", "settings.json")),
    ],
)
def test_resolve_host_config_path_project_scope(
    tmp_path: Path,
    target: HostTargetName,
    expected_parts: tuple[str, ...],
) -> None:
    project_dir = tmp_path / "repo"
    resolved = resolve_host_config_path(target, scope="project", cwd=project_dir)

    assert resolved == project_dir.joinpath(*expected_parts)


@pytest.mark.parametrize("target", ["claude-desktop", "antigravity"])
def test_resolve_host_config_path_rejects_unsupported_project_scope(
    tmp_path: Path,
    target: HostTargetName,
) -> None:
    with pytest.raises(ValueError, match="does not support project scope"):
        resolve_host_config_path(target, scope="project", cwd=tmp_path)


def test_resolve_host_config_path_explicit_override(tmp_path: Path) -> None:
    explicit = tmp_path / "custom" / "mcp.json"
    assert resolve_host_config_path("claude-desktop", config_path=str(explicit)) == explicit


@pytest.mark.parametrize(
    ("runner", "expected_command", "expected_args"),
    [
        ("litestar", "litestar", ["--app", "my_app:app", "mcp", "stdio"]),
        ("uv", "uv", ["run", "litestar", "--app", "my_app:app", "mcp", "stdio"]),
        ("python", sys.executable, ["-m", "litestar", "--app", "my_app:app", "mcp", "stdio"]),
    ],
)
def test_plan_host_install_stdio_runners(
    tmp_path: Path,
    runner: Literal["litestar", "uv", "python"],
    expected_command: str,
    expected_args: list[str],
) -> None:
    config_file = tmp_path / "mcp.json"
    plan = plan_host_install(
        target="claude-code",
        server_name="my-app",
        mode="stdio",
        runner=runner,
        app_path="my_app:app",
        config_path=config_file,
    )

    assert isinstance(plan, InstallPlan)
    assert plan.entry == {"command": expected_command, "args": expected_args}
    assert plan.changed is True
    assert plan.existed is False


def test_plan_host_install_bridge_mode(tmp_path: Path) -> None:
    config_file = tmp_path / "claude_desktop_config.json"
    plan = plan_host_install(
        target="claude-desktop",
        server_name="remote-mcp",
        mode="bridge",
        runner="uv",
        app_path="my_app:app",
        base_url="https://api.example.com/",
        base_path="/custom-mcp",
        headers={"X-Client": "desktop"},
        env_vars={"LOG_LEVEL": "info"},
        config_path=config_file,
    )

    assert plan.entry == {
        "command": "uv",
        "args": [
            "run",
            "litestar",
            "--app",
            "my_app:app",
            "mcp",
            "bridge",
            "--endpoint",
            "https://api.example.com/custom-mcp",
            "--header",
            "X-Client: desktop",
        ],
        "env": {"LOG_LEVEL": "info"},
    }


@pytest.mark.parametrize(
    ("target", "expected_entry"),
    [
        ("claude-code", {"type": "http", "url": "https://api.example.com/mcp", "headers": {"X-API": "1"}}),
        ("cursor", {"type": "http", "url": "https://api.example.com/mcp", "headers": {"X-API": "1"}}),
        ("gemini-cli", {"httpUrl": "https://api.example.com/mcp", "headers": {"X-API": "1"}}),
        ("antigravity", {"serverUrl": "https://api.example.com/mcp", "headers": {"X-API": "1"}}),
    ],
)
def test_plan_host_install_http_host_url_keys(
    tmp_path: Path,
    target: HostTargetName,
    expected_entry: dict[str, Any],
) -> None:
    plan = plan_host_install(
        target=target,
        server_name="remote",
        mode="http",
        endpoint="https://api.example.com/mcp",
        headers={"X-API": "1"},
        config_path=tmp_path / "config.json",
    )

    assert plan.entry == expected_entry


def test_plan_host_install_http_rejects_claude_desktop_without_force(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="Use --mode bridge"):
        plan_host_install(
            target="claude-desktop",
            server_name="remote",
            mode="http",
            endpoint="https://api.example.com/mcp",
            config_path=tmp_path / "claude_desktop_config.json",
        )

    forced_plan = plan_host_install(
        target="claude-desktop",
        server_name="remote",
        mode="http",
        endpoint="https://api.example.com/mcp",
        force=True,
        config_path=tmp_path / "claude_desktop_config.json",
    )
    assert forced_plan.entry == {"type": "http", "url": "https://api.example.com/mcp"}


def test_json_merge_idempotency_backup_and_dry_run(tmp_path: Path) -> None:
    config_file = tmp_path / "nested" / "settings.json"

    dry_plan = plan_host_install(
        target="gemini-cli",
        server_name="app-one",
        mode="http",
        endpoint="http://127.0.0.1:8000/mcp",
        config_path=config_file,
    )
    dry_result = apply_host_install(dry_plan, dry_run=True)

    assert dry_result == InstallResult(
        target="gemini-cli",
        server_name="app-one",
        config_path=str(config_file),
        status="dry-run",
        backup_path=None,
    )
    assert not config_file.exists()
    assert not config_file.parent.exists()

    config_file.parent.mkdir(parents=True)
    initial_bytes = b'{\n  "theme": "dark",\n  "mcpServers": {\n    "existing": {\n      "httpUrl": "https://other.example/mcp"\n    }\n  }\n}\n'
    config_file.write_bytes(initial_bytes)

    first_plan = plan_host_install(
        target="gemini-cli",
        server_name="app-one",
        mode="http",
        endpoint="http://127.0.0.1:8000/mcp",
        config_path=config_file,
    )
    first_result = apply_host_install(first_plan, backup=True)

    assert first_result.status == "updated"
    assert first_result.backup_path == str(config_file.with_name("settings.json.bak"))
    assert first_result.backup_path is not None
    assert Path(first_result.backup_path).read_bytes() == initial_bytes

    merged = decode_json(config_file.read_text(encoding="utf-8"))
    assert merged["theme"] == "dark"
    assert merged["mcpServers"]["existing"] == {"httpUrl": "https://other.example/mcp"}
    assert merged["mcpServers"]["app-one"] == {"httpUrl": "http://127.0.0.1:8000/mcp"}

    second_plan = plan_host_install(
        target="gemini-cli",
        server_name="app-one",
        mode="http",
        endpoint="http://127.0.0.1:8000/mcp",
        config_path=config_file,
    )
    assert second_plan.changed is False

    second_result = apply_host_install(second_plan, backup=True)
    assert second_result.status == "unchanged"
    assert second_result.backup_path is None


def test_apply_host_install_creates_new_file_without_backup_and_supports_no_backup(tmp_path: Path) -> None:
    config_file = tmp_path / "new_dir" / "mcp.json"
    create_plan = plan_host_install(
        target="cursor",
        server_name="my-app",
        mode="stdio",
        app_path="my_app:app",
        config_path=config_file,
    )
    create_result = apply_host_install(create_plan, backup=True)

    assert create_result.status == "created"
    assert create_result.backup_path is None
    assert not config_file.with_name("mcp.json.bak").exists()

    update_plan = plan_host_install(
        target="cursor",
        server_name="my-app",
        mode="http",
        endpoint="http://127.0.0.1:9000/mcp",
        config_path=config_file,
    )
    update_result = apply_host_install(update_plan, backup=False)

    assert update_result.status == "updated"
    assert update_result.backup_path is None
    assert not config_file.with_name("mcp.json.bak").exists()


@pytest.mark.parametrize(
    ("raw_content", "expected_match"),
    [
        ("{not valid json", "Malformed JSON"),
        ('["array-root"]', "Expected a JSON object at root"),
        ('{"mcpServers": "not-an-object"}', "Expected 'mcpServers' to be a JSON object"),
    ],
)
def test_malformed_json_fails_without_modifying_disk(
    tmp_path: Path,
    raw_content: str,
    expected_match: str,
) -> None:
    config_file = tmp_path / "mcp.json"
    config_file.write_text(raw_content, encoding="utf-8")

    with pytest.raises(ValueError, match=expected_match):
        plan_host_install(
            target="claude-code",
            server_name="my-app",
            mode="stdio",
            app_path="my_app:app",
            config_path=config_file,
        )

    assert config_file.read_text(encoding="utf-8") == raw_content


def test_toml_create_dotted_server_name_and_roundtrip_parse(tmp_path: Path) -> None:
    toml_file = tmp_path / "config.toml"
    plan = plan_host_install(
        target="claude-code",
        server_name="my-app.dev",
        mode="stdio",
        runner="litestar",
        app_path="my_app:app",
        env_vars={"API_MODE": "local"},
        config_path=toml_file,
    )

    assert plan.config_format == "toml"
    assert '[mcp_servers."my-app.dev"]' in plan.rendered_content
    assert '[mcp_servers."my-app.dev".env]' in plan.rendered_content

    result = apply_host_install(plan)
    assert result.status == "created"

    toml_parser = _load_toml_parser()
    parsed = toml_parser.loads(toml_file.read_text(encoding="utf-8"))
    assert parsed["mcp_servers"]["my-app.dev"] == {
        "command": "litestar",
        "args": ["--app", "my_app:app", "mcp", "stdio"],
        "env": {"API_MODE": "local"},
    }


def test_toml_update_replaces_existing_server_and_subtables_preserving_comments_and_other_tables(
    tmp_path: Path,
) -> None:
    toml_file = tmp_path / "config.toml"
    original_toml = (
        "# Global preferences\n"
        'profile = "default"\n'
        "\n"
        "[model]\n"
        'provider = "gemini"\n'
        "temperature = 0.2\n"
        "\n"
        '[mcp_servers."my-app"]\n'
        'command = "old-cmd"\n'
        'args = ["--old"]\n'
        "\n"
        '[mcp_servers."my-app".env]\n'
        'STALE = "1"\n'
        "\n"
        '[mcp_servers."my-app".headers]\n'
        'X-Old = "true"\n'
        "\n"
        "# Keep sibling server intact\n"
        "[mcp_servers.other]\n"
        'command = "npx"\n'
        'args = ["-y", "other-mcp"]\n'
    )
    toml_file.write_text(original_toml, encoding="utf-8")

    plan = plan_host_install(
        target="claude-code",
        server_name="my-app",
        mode="http",
        endpoint="https://mcp.example.com/mcp",
        headers={"X-Tenant": "acme"},
        config_path=toml_file,
    )
    result = apply_host_install(plan)
    assert result.status == "updated"

    updated_text = toml_file.read_text(encoding="utf-8")
    assert "# Global preferences" in updated_text
    assert "# Keep sibling server intact" in updated_text
    assert "STALE" not in updated_text
    assert "old-cmd" not in updated_text

    toml_parser = _load_toml_parser()
    parsed = toml_parser.loads(updated_text)
    assert parsed["profile"] == "default"
    assert parsed["model"] == {"provider": "gemini", "temperature": 0.2}
    assert parsed["mcp_servers"]["other"] == {"command": "npx", "args": ["-y", "other-mcp"]}
    assert parsed["mcp_servers"]["my-app"] == {
        "type": "http",
        "url": "https://mcp.example.com/mcp",
        "headers": {"X-Tenant": "acme"},
    }

    second_plan = plan_host_install(
        target="claude-code",
        server_name="my-app",
        mode="http",
        endpoint="https://mcp.example.com/mcp",
        headers={"X-Tenant": "acme"},
        config_path=toml_file,
    )
    assert second_plan.changed is False


def test_toml_allows_new_file_and_fails_closed_on_existing_when_toml_parser_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("litestar_mcp.cli.install._load_toml_module", lambda: None)
    empty_toml_file = tmp_path / "new.toml"
    new_plan = plan_host_install(
        target="claude-code",
        server_name="my-app",
        mode="stdio",
        app_path="my_app:app",
        config_path=empty_toml_file,
        config_format="toml",
    )
    assert '[mcp_servers."my-app"]' in new_plan.rendered_content

    existing_toml_file = tmp_path / "existing.toml"
    existing_toml_file.write_text('[model]\nname = "demo"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="tomli"):
        plan_host_install(
            target="claude-code",
            server_name="my-app",
            mode="stdio",
            app_path="my_app:app",
            config_path=existing_toml_file,
            config_format="toml",
        )


@pytest.mark.parametrize(
    "original_toml",
    [
        ('[mcp_servers]\n"my-app" = { command = "old", args = ["--old"] }\nother = { command = "npx" }\n'),
        ('[mcp_servers]\n"my-app".command = "old"\n"my-app".args = [\n  "--old",\n]\nother.command = "npx"\n'),
        ('mcp_servers."my-app".command = "old"\nmcp_servers.other.command = "npx"\n'),
    ],
    ids=["inline-table-under-section", "dotted-key-under-section", "root-dotted-key"],
)
def test_toml_rewrites_existing_inline_table_and_dotted_key_entries(
    tmp_path: Path,
    original_toml: str,
) -> None:
    toml_file = tmp_path / "config.toml"
    toml_file.write_text(original_toml, encoding="utf-8")

    plan = plan_host_install(
        target="claude-code",
        server_name="my-app",
        mode="stdio",
        app_path="my_app:app",
        config_path=toml_file,
    )
    result = apply_host_install(plan)
    assert result.status == "updated"

    toml_parser = _load_toml_parser()
    parsed = toml_parser.loads(toml_file.read_text(encoding="utf-8"))
    assert parsed["mcp_servers"]["my-app"] == {
        "command": "litestar",
        "args": ["--app", "my_app:app", "mcp", "stdio"],
    }
    assert parsed["mcp_servers"]["other"]["command"] == "npx"


def test_toml_rejects_root_inline_servers_table_without_modifying_disk(tmp_path: Path) -> None:
    toml_file = tmp_path / "inline_root.toml"
    original_toml = 'mcp_servers = { other = { command = "npx" } }\n'
    toml_file.write_text(original_toml, encoding="utf-8")

    with pytest.raises(ValueError, match="Cannot merge into inline table"):
        plan_host_install(
            target="claude-code",
            server_name="my-app",
            mode="stdio",
            app_path="my_app:app",
            config_path=toml_file,
        )

    assert toml_file.read_text(encoding="utf-8") == original_toml


@pytest.mark.parametrize(
    ("url_kwargs", "match"),
    [
        ({"endpoint": "ftp://example.com/mcp"}, "Invalid endpoint"),
        ({"endpoint": "file:///etc/passwd"}, "Invalid endpoint"),
        ({"endpoint": "javascript:alert(1)"}, "Invalid endpoint"),
        ({"endpoint": "http:///mcp"}, "Invalid endpoint"),
        ({"endpoint": "not-a-url"}, "Invalid endpoint"),
        ({"base_url": "ftp://example.com"}, "Invalid base_url"),
        ({"base_url": "https:///"}, "Invalid base_url"),
    ],
)
def test_plan_host_install_rejects_invalid_http_urls(
    tmp_path: Path,
    url_kwargs: dict[str, Any],
    match: str,
) -> None:
    with pytest.raises(ValueError, match=match):
        plan_host_install(
            target="claude-code",
            server_name="remote",
            mode="http",
            config_path=tmp_path / "mcp.json",
            **url_kwargs,
        )


@pytest.mark.parametrize("symlink_role", ["target-valid", "target-dangling", "backup"])
def test_apply_host_install_rejects_symlinked_target_and_backup_paths(
    tmp_path: Path,
    symlink_role: Literal["target-valid", "target-dangling", "backup"],
) -> None:
    config_file = tmp_path / "mcp.json"
    real_target = tmp_path / "dotfiles" / "mcp.json"
    real_target.parent.mkdir(parents=True)
    real_target.write_text('{"mcpServers": {}}\n', encoding="utf-8")

    if symlink_role == "target-valid":
        config_file.symlink_to(real_target)
        plan = plan_host_install(
            target="claude-code",
            server_name="my-app",
            mode="stdio",
            app_path="my_app:app",
            config_path=config_file,
        )
        with pytest.raises(ValueError, match="symlinked configuration path"):
            apply_host_install(plan)
        assert real_target.read_text(encoding="utf-8") == '{"mcpServers": {}}\n'
    elif symlink_role == "target-dangling":
        config_file.symlink_to(tmp_path / "missing-target.json")
        plan = plan_host_install(
            target="claude-code",
            server_name="my-app",
            mode="stdio",
            app_path="my_app:app",
            config_path=config_file,
        )
        with pytest.raises(ValueError, match="symlinked configuration path"):
            apply_host_install(plan)
    else:
        config_file.write_text('{"mcpServers": {}}\n', encoding="utf-8")
        bak_file = config_file.with_name("mcp.json.bak")
        bak_file.symlink_to(real_target)
        plan = plan_host_install(
            target="claude-code",
            server_name="my-app",
            mode="stdio",
            app_path="my_app:app",
            config_path=config_file,
        )
        with pytest.raises(ValueError, match="symlinked backup path"):
            apply_host_install(plan, backup=True)
        assert real_target.read_text(encoding="utf-8") == '{"mcpServers": {}}\n'
        assert config_file.read_text(encoding="utf-8") == '{"mcpServers": {}}\n'


def test_malformed_toml_fails_without_modifying_disk(tmp_path: Path) -> None:
    toml_file = tmp_path / "broken.toml"
    broken_content = "[model\nbroken = true\n"
    toml_file.write_text(broken_content, encoding="utf-8")

    with pytest.raises(ValueError, match="Malformed TOML"):
        plan_host_install(
            target="claude-code",
            server_name="my-app",
            mode="stdio",
            app_path="my_app:app",
            config_path=toml_file,
        )

    assert toml_file.read_text(encoding="utf-8") == broken_content


def test_security_bearer_env_never_expands_secret_value(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    secret_value = "test-token-placeholder-super-secret"
    monkeypatch.setenv("SECRET_VAR", secret_value)
    assert os.environ["SECRET_VAR"] == secret_value

    config_file = tmp_path / "mcp.json"
    plan = plan_host_install(
        target="claude-code",
        server_name="secured-app",
        mode="stdio",
        app_path="my_app:app",
        bearer_env="SECRET_VAR",
        config_path=config_file,
    )

    assert plan.entry["args"] == ["--app", "my_app:app", "mcp", "stdio", "--bearer-env", "SECRET_VAR"]
    assert secret_value not in plan.rendered_content


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"server_name": "   "}, "Server name cannot be empty"),
        ({"server_name": "bad\nname"}, "newline or NUL"),
        ({"bearer_env": "123_INVALID"}, "Invalid --bearer-env identifier"),
        ({"bearer_env": "BAD\nVAR"}, "newline or NUL"),
        ({"headers": {"X-Test": "ok\nX-Injected: evil"}}, "newline or NUL"),
        ({"headers": {"X-Bad\rName": "val"}}, "newline or NUL"),
        ({"env_vars": {"MY_ENV": "line1\nline2"}}, "newline or NUL"),
        ({"env_vars": {"BAD\x00KEY": "value"}}, "newline or NUL"),
        ({"mode": "http", "bearer_env": "SECRET_VAR"}, "--bearer-env is only supported"),
        ({"mode": "http", "env_vars": {"A": "1"}}, "--env is only supported"),
    ],
)
def test_plan_host_install_rejects_injection_and_invalid_inputs(
    tmp_path: Path,
    kwargs: dict[str, Any],
    match: str,
) -> None:
    params: dict[str, Any] = {
        "target": "claude-code",
        "server_name": "my-app",
        "config_path": tmp_path / "mcp.json",
    }
    params.update(kwargs)

    with pytest.raises(ValueError, match=match):
        plan_host_install(**params)


def test_install_command_cli_runner_dry_run_and_write(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("MCP_SECRET", "test-token-placeholder")
    config_file = tmp_path / "claude.json"
    runner = CliRunner()

    dry_result = runner.invoke(
        install_command,
        [
            "claude-code",
            "--config-path",
            str(config_file),
            "--name",
            "billing",
            "--app-path",
            "billing.main:app",
            "--runner",
            "uv",
            "--bearer-env",
            "MCP_SECRET",
            "--header",
            "X-Env: staging",
            "--env",
            "DEBUG=1",
            "--dry-run",
        ],
    )

    assert dry_result.exit_code == 0, dry_result.output
    assert "Status: dry-run" in dry_result.output
    assert "billing" in dry_result.output
    assert "test-token-placeholder" not in dry_result.output
    assert not config_file.exists()

    write_result = runner.invoke(
        install_command,
        [
            "claude-code",
            "--config-path",
            str(config_file),
            "--name",
            "billing",
            "--app-path",
            "billing.main:app",
            "--runner",
            "uv",
            "--bearer-env",
            "MCP_SECRET",
            "--header",
            "X-Env: staging",
            "--env",
            "DEBUG=1",
        ],
    )

    assert write_result.exit_code == 0, write_result.output
    assert "Status: created" in write_result.output
    parsed = decode_json(config_file.read_text(encoding="utf-8"))
    assert parsed["mcpServers"]["billing"] == {
        "command": "uv",
        "args": [
            "run",
            "litestar",
            "--app",
            "billing.main:app",
            "mcp",
            "stdio",
            "--bearer-env",
            "MCP_SECRET",
            "--header",
            "X-Env: staging",
        ],
        "env": {"DEBUG": "1"},
    }


def test_install_command_uses_litestar_env_app_path_and_base_path(tmp_path: Path) -> None:
    app = Litestar(plugins=[LitestarMCP(MCPConfig(base_path="/api/mcp"))])
    env = LitestarEnv(app_path="demo.app:app", app=app, cwd=tmp_path)
    config_file = tmp_path / "cursor.json"

    runner = CliRunner()
    result = runner.invoke(
        install_command,
        [
            "cursor",
            "--mode",
            "bridge",
            "--base-url",
            "https://service.local",
            "--config-path",
            str(config_file),
        ],
        obj=env,
    )

    assert result.exit_code == 0, result.output
    parsed = decode_json(config_file.read_text(encoding="utf-8"))
    assert parsed["mcpServers"]["litestar-mcp"] == {
        "command": "litestar",
        "args": [
            "--app",
            "demo.app:app",
            "mcp",
            "bridge",
            "--endpoint",
            "https://service.local/api/mcp",
        ],
    }


@pytest.mark.parametrize(
    ("cli_args", "expected_text"),
    [
        (["claude-desktop", "--mode", "http"], "Use --mode bridge"),
        (["claude-code", "--header", "InvalidHeaderNoColon"], "Name: value"),
        (["claude-code", "--env", "INVALID_ENV"], "KEY=VALUE"),
        (["claude-code", "--header", "X-Bad: line1\nline2"], "newline or NUL"),
    ],
)
def test_install_command_error_exits_non_zero(
    tmp_path: Path,
    cli_args: list[str],
    expected_text: str,
) -> None:
    config_file = tmp_path / "err.json"
    runner = CliRunner()
    result = runner.invoke(install_command, [*cli_args, "--config-path", str(config_file)])

    assert result.exit_code != 0
    assert expected_text in _normalize_cli_output(result.output)


def test_cli_package_resolves_install_exports_lazily() -> None:
    assert cli_pkg.HOST_TARGETS is HOST_TARGETS
    assert cli_pkg.install_command is install_command
    assert cli_pkg.plan_host_install is plan_host_install
    assert cli_pkg.apply_host_install is apply_host_install
    assert cli_pkg.resolve_host_config_path is resolve_host_config_path
