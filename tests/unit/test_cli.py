"""Tests for the CLI module."""

import asyncio
import importlib.util
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any
from unittest.mock import Mock

import msgspec
import pytest
from click import Context, Group
from click.testing import CliRunner
from litestar import Controller, Litestar, Router, get, post
from litestar.cli._utils import LitestarEnv
from litestar.di import NamedDependency
from litestar.params import FromPath, FromQuery, JSONBody, QueryParameter

from litestar_mcp import LitestarMCP, MCPConfig, MCPSkillsConfig, Skill, mcp_prompt, mcp_resource, tool
from litestar_mcp._compat import make_provider
from litestar_mcp.core.serialization import from_json
from litestar_mcp.mcp.auth import IntrospectionTokenVerifier, OAuthAuthConfig, OAuthMetadataConfig
from litestar_mcp.mcp.cli import ToolExecutor, list_resources, list_tools, mcp_group
from litestar_mcp.utils import validate_tool_descriptions

if TYPE_CHECKING:
    from collections.abc import Sequence

    from litestar import Request

    from litestar_mcp.mcp.skills import SkillFile


@pytest.fixture(scope="session")
def cli_runner() -> CliRunner:
    return CliRunner()


@pytest.fixture(scope="session")
def make_env() -> Callable[..., LitestarEnv]:
    def factory(
        *,
        base_path: str = "/mcp",
        host: str | None = None,
        port: int | None = None,
    ) -> LitestarEnv:
        app = Litestar(plugins=[LitestarMCP(MCPConfig(base_path=base_path))])
        return LitestarEnv(app_path="tests.unit.test_cli:app", app=app, cwd=Path.cwd(), host=host, port=port)

    return factory


@pytest.fixture
def captured_bridge(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def fake_run_bridge(**kwargs: Any) -> int:
        captured.update(kwargs)
        return 0

    monkeypatch.setattr("litestar_mcp.mcp.bridge.run_bridge", fake_run_bridge)
    return captured


@pytest.fixture
def captured_stdio(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    def fake_run_stdio(app: Litestar, **kwargs: Any) -> int:
        captured["app"] = app
        captured.update(kwargs)
        return 0

    monkeypatch.setattr("litestar_mcp.mcp.stdio.run_stdio", fake_run_stdio)
    return captured


def test_mcp_group_help_command(cli_runner: CliRunner) -> None:
    result = cli_runner.invoke(mcp_group, ["--help"], obj=Mock(app=None))

    assert result.exit_code == 0
    assert "Manage MCP tools and resources" in result.output
    assert "list-tools" in result.output
    assert "list-resources" in result.output
    assert "list-skills" in result.output
    assert "export-tool-spec" in result.output
    assert "validate" in result.output
    assert "run" in result.output
    assert "bridge" in result.output
    assert "stdio" in result.output
    assert "dev" in result.output
    assert "inspect" in result.output
    assert "install" in result.output


def test_typed_tool_json_cli_preserves_omitted_values_and_explicit_null(cli_runner: CliRunner) -> None:
    plugin = LitestarMCP()

    async def capacity(provider_limit: Annotated[int, QueryParameter(name="size")]) -> int:
        return provider_limit

    @tool
    async def labels(
        data: list[dict[str, str]],
        capacity: NamedDependency[int],
        limit: Annotated[int, QueryParameter(name="size", ge=1)],
        label: str | None = "default",
        enabled: bool = True,
        flag: bool | None = None,
    ) -> dict[str, Any]:
        assert capacity == limit
        return {"values": [item["key"] for item in data[:limit]], "label": label, "enabled": enabled, "flag": flag}

    plugin.register_tool(
        labels,
        dependencies={"capacity": make_provider(capacity, key="capacity", scope="handler")},
    )
    app = Litestar(plugins=[plugin])
    env = LitestarEnv(app_path="tests.unit.test_cli:app", app=app, cwd=Path.cwd(), host=None, port=None)

    args = ["run", "labels", "--_mcp_param_data", '[{"key":"value"}]']
    result = cli_runner.invoke(mcp_group, [*args, "--provider_limit", "1"], obj=env)
    assert result.exit_code == 0, result.output
    assert from_json(result.output) == {"values": ["value"], "label": "default", "enabled": True, "flag": None}

    result = cli_runner.invoke(
        mcp_group,
        [*args, "--limit", "1", "--label", "null", "--enabled", "false", "--flag", "true"],
        obj=env,
    )
    assert result.exit_code == 0, result.output
    assert from_json(result.output) == {"values": ["value"], "label": None, "enabled": False, "flag": True}

    result = cli_runner.invoke(mcp_group, [*args, "--limit", "0"], obj=env)
    assert result.exit_code == 1
    assert from_json(result.output) == {
        "error": "Invalid tool arguments",
        "errors": [{"path": "/arguments/size", "message": "Must be >= 1"}],
    }


def test_mcp_stdio_passes_app_and_options(
    cli_runner: CliRunner,
    make_env: Callable[..., LitestarEnv],
    captured_stdio: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "whole-token")
    env = make_env()
    result = cli_runner.invoke(
        mcp_group,
        [
            "stdio",
            "--header",
            "X-Trace: abc",
            "--bearer-env",
            "MCP_TOKEN",
            "--header-name",
            "X-Goog-IAP-JWT-Assertion",
            "--token-prefix",
            "",
            "--sse-read-timeout",
            "45",
            "--max-message-size",
            "-1",
        ],
        obj=env,
    )

    assert result.exit_code == 0, result.output
    assert captured_stdio["app"] is env.app
    assert captured_stdio["headers"] == {"X-Trace": "abc"}
    assert captured_stdio["header_name"] == "X-Goog-IAP-JWT-Assertion"
    assert captured_stdio["token_prefix"] == ""
    assert captured_stdio["sse_read_timeout"] == 45
    assert captured_stdio["max_message_size"] == -1
    assert captured_stdio["token_provider"]() == "whole-token"


@pytest.mark.parametrize("option", ["--endpoint", "--base-url", "--timeout"])
def test_mcp_stdio_has_no_remote_options(
    cli_runner: CliRunner,
    make_env: Callable[..., LitestarEnv],
    option: str,
) -> None:
    result = cli_runner.invoke(mcp_group, ["stdio", option, "x"], obj=make_env())

    assert result.exit_code == 2
    assert "No such option" in result.output


def test_litestar_mcp_registers_mcp_group() -> None:
    plugin = LitestarMCP()
    cli = Group()

    plugin.on_cli_init(cli)

    with Context(cli) as ctx:
        assert cli.get_command(ctx, "mcp") is mcp_group


@pytest.mark.parametrize(
    ("args", "env_kwargs", "expected_endpoint"),
    (
        pytest.param((), {"base_path": "/api/mcp"}, "http://127.0.0.1:8000/api/mcp", id="configured-path"),
        pytest.param(
            (),
            {"base_path": "/api/mcp", "host": "localhost", "port": 9001},
            "http://localhost:9001/api/mcp",
            id="litestar-host-port",
        ),
        pytest.param(
            ("--base-url", "https://example.test/root/"),
            {"base_path": "/api/mcp"},
            "https://example.test/root/api/mcp",
            id="base-url-preserves-path",
        ),
        pytest.param(
            (
                "--base-url",
                "https://example.test/root/",
                "--endpoint",
                "https://remote.test/custom/mcp",
            ),
            {"base_path": "/api/mcp"},
            "https://remote.test/custom/mcp",
            id="endpoint-override",
        ),
    ),
)
def test_mcp_bridge_resolves_endpoint(
    cli_runner: CliRunner,
    make_env: Callable[..., LitestarEnv],
    captured_bridge: dict[str, Any],
    args: tuple[str, ...],
    env_kwargs: dict[str, Any],
    expected_endpoint: str,
) -> None:
    result = cli_runner.invoke(mcp_group, ["bridge", *args], obj=make_env(**env_kwargs))

    assert result.exit_code == 0
    assert captured_bridge["endpoint"] == expected_endpoint


def test_mcp_bridge_parses_headers_bearer_and_limits(
    cli_runner: CliRunner,
    make_env: Callable[..., LitestarEnv],
    captured_bridge: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "whole-token")

    result = cli_runner.invoke(
        mcp_group,
        [
            "bridge",
            "--endpoint",
            "https://example.test/api/mcp",
            "--header",
            "X-Trace: abc",
            "--bearer-env",
            "MCP_TOKEN",
            "--header-name",
            "X-Goog-IAP-JWT-Assertion",
            "--token-prefix",
            "",
            "--timeout",
            "12",
            "--sse-read-timeout",
            "45",
            "--max-message-size",
            "-1",
        ],
        obj=make_env(),
    )

    assert result.exit_code == 0
    assert captured_bridge["endpoint"] == "https://example.test/api/mcp"
    assert captured_bridge["headers"] == {"X-Trace": "abc"}
    assert captured_bridge["header_name"] == "X-Goog-IAP-JWT-Assertion"
    assert captured_bridge["token_prefix"] == ""
    assert captured_bridge["timeout"] == 12
    assert captured_bridge["sse_read_timeout"] == 45
    assert captured_bridge["max_message_size"] == -1
    assert captured_bridge["token_provider"]() == "whole-token"


def test_mcp_bridge_rejects_multiple_bearer_sources(
    cli_runner: CliRunner,
    make_env: Callable[..., LitestarEnv],
) -> None:
    result = cli_runner.invoke(
        mcp_group,
        [
            "bridge",
            "--bearer-env",
            "MCP_TOKEN",
            "--bearer-cmd",
            "dma auth token",
        ],
        obj=make_env(),
    )

    assert result.exit_code == 2
    assert "mutually exclusive" in result.output


def test_mcp_bridge_discover_option_is_removed(
    cli_runner: CliRunner,
    make_env: Callable[..., LitestarEnv],
) -> None:
    invalid_result = cli_runner.invoke(
        mcp_group,
        [
            "bridge",
            "--base-url",
            "https://example.test/something",
            "--discover",
        ],
        obj=make_env(),
    )
    help_result = cli_runner.invoke(mcp_group, ["bridge", "--help"], obj=make_env())

    assert invalid_result.exit_code == 2
    assert help_result.exit_code == 0
    assert "--discover" not in help_result.output


def test_mcp_bridge_redirects_runtime_stdout_pollution(
    cli_runner: CliRunner,
    make_env: Callable[..., LitestarEnv],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run_bridge(**kwargs: Any) -> int:
        sys.stdout.write("accidental app output\n")
        asyncio.run(kwargs["stdout"].send(b'{"jsonrpc":"2.0","id":1,"result":{}}\n'))
        return 0

    monkeypatch.setattr("litestar_mcp.mcp.bridge.run_bridge", fake_run_bridge)

    result = cli_runner.invoke(mcp_group, ["bridge"], obj=make_env())

    assert result.exit_code == 0
    assert result.stdout == '{"jsonrpc":"2.0","id":1,"result":{}}\n'
    assert "accidental app output" in result.stderr


def test_mcp_export_tool_spec_stdout_file_and_strict_bounds(
    cli_runner: CliRunner,
    tmp_path: Path,
) -> None:
    @get("/items", description="List catalog items.", opt={"mcp_tool": "list_items"}, sync_to_thread=False)
    def list_items(limit: FromQuery[int] = 10) -> list[str]:
        """List catalog items.

        Args:
            limit: Maximum number of items to return.
        """
        return []

    app = Litestar(route_handlers=[list_items], plugins=[LitestarMCP(MCPConfig())])
    env = LitestarEnv(app_path="tests.unit.test_cli:app", app=app, cwd=Path.cwd(), host=None, port=None)

    stdout_result = cli_runner.invoke(mcp_group, ["export-tool-spec"], obj=env)
    assert stdout_result.exit_code == 0, stdout_result.output
    payload = from_json(stdout_result.stdout)
    assert len(payload["tools"]) == 1
    tool_entry = payload["tools"][0]
    assert tool_entry["name"] == "list_items"
    assert tool_entry["description"] == "List catalog items."
    assert tool_entry["inputSchema"]["properties"]["limit"]["description"] == "Maximum number of items to return."
    assert tool_entry["annotations"] == {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
    }

    output_file = tmp_path / "tools.json"
    file_result = cli_runner.invoke(
        mcp_group,
        ["export-tool-spec", "--output", str(output_file), "--strict-bounds"],
        obj=env,
    )
    assert file_result.exit_code == 0, file_result.output
    file_payload = from_json(output_file.read_text(encoding="utf-8"))
    assert file_payload == payload

    @get("/verbose", description="v" * 1050, opt={"mcp_tool": "verbose_tool"}, sync_to_thread=False)
    def verbose_tool() -> dict[str, str]:
        return {"ok": "yes"}

    bad_app = Litestar(route_handlers=[verbose_tool], plugins=[LitestarMCP(MCPConfig())])
    bad_env = LitestarEnv(app_path="tests.unit.test_cli:bad_app", app=bad_app, cwd=Path.cwd(), host=None, port=None)
    strict_fail = cli_runner.invoke(mcp_group, ["export-tool-spec", "--strict-bounds"], obj=bad_env)
    assert strict_fail.exit_code != 0
    assert "verbose_tool" in strict_fail.output


def test_validate_tool_descriptions_traverses_defs_nested_items_combinators_and_cycles() -> None:
    """validate_tool_descriptions catches violations in $defs, nested properties, items, and anyOf without cycling."""
    long_param = "p" * 751
    long_output = "o" * 301
    tools = [
        {
            "name": "complex_tool",
            "description": "Valid tool description.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "payload": {"$ref": "#/$defs/InputNode"},
                    "dangling": {"$ref": "#/$defs/MissingNode"},
                    "tags": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string", "description": long_param},
                            },
                        },
                    },
                    "tuple_items": {
                        "type": "array",
                        "prefixItems": [
                            {
                                "type": "object",
                                "properties": {
                                    "prefix_field": {"type": "string", "description": long_param},
                                },
                            }
                        ],
                    },
                    "extra_map": {
                        "type": "object",
                        "additionalProperties": {
                            "type": "object",
                            "properties": {
                                "extra_field": {"type": "string", "description": long_param},
                            },
                        },
                    },
                    "choice": {
                        "anyOf": [
                            {
                                "type": "object",
                                "properties": {
                                    "branch_field": {"type": "string", "description": long_param},
                                },
                            },
                            {"type": "null"},
                        ]
                    },
                },
                "$defs": {
                    "InputNode": {
                        "type": "object",
                        "properties": {
                            "nested_text": {"type": "string", "description": long_param},
                            "parent": {"$ref": "#/$defs/InputNode"},
                        },
                    },
                    "UnreferencedNode": {
                        "type": "object",
                        "properties": {
                            "orphan_field": {"type": "string", "description": long_param},
                        },
                    },
                },
            },
            "outputSchema": {
                "type": "object",
                "properties": {
                    "result": {"$ref": "#/$defs/OutputNode"},
                },
                "$defs": {
                    "OutputNode": {
                        "type": "object",
                        "properties": {
                            "detail": {"type": "string", "description": long_output},
                        },
                    }
                },
            },
        }
    ]
    violations = validate_tool_descriptions(tools)
    assert (
        "Tool 'complex_tool' parameter 'payload.nested_text' description length 751 exceeds maximum 750" in violations
    )
    assert "Tool 'complex_tool' parameter 'tags.label' description length 751 exceeds maximum 750" in violations
    assert (
        "Tool 'complex_tool' parameter 'tuple_items.prefix_field' description length 751 exceeds maximum 750"
        in violations
    )
    assert (
        "Tool 'complex_tool' parameter 'extra_map.extra_field' description length 751 exceeds maximum 750" in violations
    )
    assert (
        "Tool 'complex_tool' parameter 'choice.branch_field' description length 751 exceeds maximum 750" in violations
    )
    assert (
        "Tool 'complex_tool' parameter 'UnreferencedNode.orphan_field' description length 751 exceeds maximum 750"
        in violations
    )
    assert "Tool 'complex_tool' output field 'result.detail' description length 301 exceeds maximum 300" in violations


def test_mcp_export_tool_spec_strict_bounds_catches_nested_msgspec_and_optional_fields(
    cli_runner: CliRunner,
) -> None:
    """export-tool-spec --strict-bounds fails with nested paths across hoisted $defs and optional branches."""
    long_param = "p" * 755
    long_output = "o" * 305

    class NestedFilter(msgspec.Struct):
        opt_cursor: Annotated[str, msgspec.Meta(description=long_param)] | None = None
        extra_tags: dict[str, Annotated[str, msgspec.Meta(description=long_param)]] = {}

    class SearchRequest(msgspec.Struct):
        filters: NestedFilter

    class SearchHit(msgspec.Struct):
        opt_snippet: Annotated[str, msgspec.Meta(description=long_output)] | None = None

    class SearchResponse(msgspec.Struct):
        hits: list[SearchHit]

    class SearchController(Controller):
        path = "/search"

        @post("/run", mcp_tool="run_search", opt={"mcp_output_schema": True}, sync_to_thread=False)
        def run_search(self, data: JSONBody[SearchRequest]) -> SearchResponse:
            """Execute search."""
            raise NotImplementedError

    app = Litestar(route_handlers=[SearchController], plugins=[LitestarMCP(MCPConfig())])
    env = LitestarEnv(app_path="tests.unit.test_cli:app", app=app, cwd=Path.cwd(), host=None, port=None)
    result = cli_runner.invoke(mcp_group, ["export-tool-spec", "--strict-bounds"], obj=env)

    assert result.exit_code != 0
    assert "data.filters.opt_cursor" in result.output
    assert "data.filters.extra_tags.*" in result.output
    assert "hits.opt_snippet" in result.output


def test_cli_list_and_run_respect_should_include_handler_filters(cli_runner: CliRunner) -> None:
    """list-tools, list-resources, and ToolExecutor filter handlers via should_include_handler."""

    @get("/public-tool", mcp_tool="public_tool", tags=["public"], sync_to_thread=False)
    def public_tool() -> dict[str, str]:
        return {"ok": "public"}

    @get("/hidden-tool", mcp_tool="hidden_tool", tags=["internal"], sync_to_thread=False)
    def hidden_tool() -> dict[str, str]:
        return {"ok": "hidden"}

    @get("/public-res", mcp_resource="public_res", tags=["public"], sync_to_thread=False)
    def public_res() -> dict[str, str]:
        return {"res": "public"}

    @get("/excluded-res", mcp_resource="excluded_res", tags=["public"], sync_to_thread=False)
    def excluded_res() -> dict[str, str]:
        return {"res": "excluded"}

    config = MCPConfig(
        exclude_tags=["internal"],
        exclude_operations=["excluded_res"],
    )
    app = Litestar(
        route_handlers=[public_tool, hidden_tool, public_res, excluded_res],
        plugins=[LitestarMCP(config=config)],
    )
    env = LitestarEnv(app_path="tests.unit.test_cli:app", app=app, cwd=Path.cwd(), host=None, port=None)
    ctx = Context(mcp_group, obj={"app": app})
    executor = ToolExecutor(name="run")

    assert executor.list_commands(ctx) == ["public_res", "public_tool"]
    assert executor.get_command(ctx, "hidden_tool") is None
    assert executor.get_command(ctx, "excluded_res") is None
    assert executor.get_command(ctx, "public_tool") is not None

    tools_out = cli_runner.invoke(mcp_group, ["list-tools"], obj=env)
    assert tools_out.exit_code == 0
    assert "public_tool" in tools_out.output
    assert "hidden_tool" not in tools_out.output

    res_out = cli_runner.invoke(mcp_group, ["list-resources"], obj=env)
    assert res_out.exit_code == 0
    assert "public_res" in res_out.output
    assert "excluded_res" not in res_out.output

    assert list_tools.help == "List all available MCP tools."
    assert list_resources.help == "List all available MCP resources."


class _StaticCLISkillSource:
    """In-memory SkillSource serving pre-built Skill definitions for CLI tests."""

    def __init__(self, skills: "Sequence[Skill]") -> None:
        self._skills = list(skills)
        self._by_name = {skill.name: skill for skill in skills}

    async def list_skills(self, request: "Request[Any, Any, Any]", /) -> "Sequence[Skill]":
        del request
        return self._skills

    async def get_skill(self, request: "Request[Any, Any, Any]", name: "str", /) -> "Skill | None":
        del request
        return self._by_name.get(name)

    async def read_file(self, request: "Request[Any, Any, Any]", skill: "Skill", file: "SkillFile", /) -> "bytes":
        del request, skill
        if file.content is None:
            msg = f"Missing inline content for {file.uri}"
            raise LookupError(msg)
        return file.content


@pytest.mark.parametrize(
    ("args", "skills_config", "use_dict_obj", "expected_substrings", "absent_substrings"),
    [
        pytest.param(
            ["list-skills"],
            MCPSkillsConfig(
                sources=[
                    _StaticCLISkillSource(
                        [
                            Skill.build("alpha", "Alpha operations skill", tags=["ops"]),
                            Skill.build("beta", "Beta docs summary", tags=["docs"]),
                        ]
                    )
                ]
            ),
            False,
            ["Discovered 2 skills:", "alpha: Alpha operations skill (ops)", "beta: Beta docs summary (docs)"],
            [],
            id="all-skills-env",
        ),
        pytest.param(
            ["list-skills", "--tag", "ops"],
            MCPSkillsConfig(
                sources=[
                    _StaticCLISkillSource(
                        [
                            Skill.build("alpha", "Alpha operations skill", tags=["ops"]),
                            Skill.build("beta", "Beta docs summary", tags=["docs"]),
                        ]
                    )
                ]
            ),
            True,
            ["Discovered 1 skills:", "alpha: Alpha operations skill (ops)"],
            ["beta"],
            id="tag-filter-dict-obj",
        ),
        pytest.param(
            ["list-skills", "--query", "beta"],
            MCPSkillsConfig(
                sources=[
                    _StaticCLISkillSource(
                        [
                            Skill.build("alpha", "Alpha operations skill", tags=["ops"]),
                            Skill.build("beta", "Beta docs summary", tags=["docs"]),
                        ]
                    )
                ]
            ),
            False,
            ["Discovered 1 skills:", "beta: Beta docs summary (docs)"],
            ["alpha"],
            id="query-filter",
        ),
        pytest.param(
            ["list-skills"],
            MCPSkillsConfig(
                sources=[
                    _StaticCLISkillSource(
                        [
                            Skill.build("multiline", "\n  First line.\nSecond line."),
                        ]
                    )
                ]
            ),
            False,
            ["Discovered 1 skills:", "multiline: First line."],
            ["Second line."],
            id="multiline-description",
        ),
        pytest.param(
            ["list-skills"],
            None,
            False,
            ["No MCP skills configured."],
            ["Discovered"],
            id="skills-unconfigured",
        ),
    ],
)
def test_cli_list_skills_outputs_and_filters(
    cli_runner: CliRunner,
    args: list[str],
    skills_config: MCPSkillsConfig | None,
    use_dict_obj: bool,
    expected_substrings: list[str],
    absent_substrings: list[str],
) -> None:
    """Litestar mcp list-skills prints visible skills, applies --tag/--query, and handles unconfigured catalogs."""
    app = Litestar(plugins=[LitestarMCP(MCPConfig(skills=skills_config))])
    obj: Any = (
        {"app": app}
        if use_dict_obj
        else LitestarEnv(app_path="tests.unit.test_cli:app", app=app, cwd=Path.cwd(), host=None, port=None)
    )

    result = cli_runner.invoke(mcp_group, args, obj=obj)

    assert result.exit_code == 0, result.output
    assert all(expected in result.output for expected in expected_substrings)
    assert all(absent not in result.output for absent in absent_substrings)


@pytest.mark.parametrize(
    ("skills", "expected_substrings", "absent_substrings"),
    [
        pytest.param(
            [
                Skill.build("public", "Public ops skill", tags=["ops"]),
                Skill.build("secret", "Hidden internal skill", tags=["internal"]),
            ],
            ["Discovered 1 skills:", "public: Public ops skill (ops)"],
            ["secret"],
            id="hides-excluded-tag",
        ),
        pytest.param(
            [
                Skill.build("secret", "Hidden internal skill", tags=["internal"]),
            ],
            ["No MCP skills discovered."],
            ["secret", "Discovered"],
            id="all-hidden-prints-empty-message",
        ),
    ],
)
def test_cli_list_skills_exclude_tags(
    cli_runner: CliRunner,
    skills: list[Skill],
    expected_substrings: list[str],
    absent_substrings: list[str],
) -> None:
    """Litestar mcp list-skills respects MCPConfig.exclude_tags and reports empty discovery cleanly."""
    config = MCPConfig(
        exclude_tags=["internal"],
        skills=MCPSkillsConfig(sources=[_StaticCLISkillSource(skills)]),
    )
    app = Litestar(plugins=[LitestarMCP(config=config)])
    env = LitestarEnv(app_path="tests.unit.test_cli:app", app=app, cwd=Path.cwd(), host=None, port=None)

    result = cli_runner.invoke(mcp_group, ["list-skills"], obj=env)

    assert result.exit_code == 0, result.output
    assert all(expected in result.output for expected in expected_substrings)
    assert all(absent not in result.output for absent in absent_substrings)


def test_cli_list_skills_missing_plugin_raises(cli_runner: CliRunner) -> None:
    """Litestar mcp list-skills raises RuntimeError when LitestarMCP is not installed on the app."""
    app = Litestar(route_handlers=[])
    env = LitestarEnv(app_path="tests.unit.test_cli:app", app=app, cwd=Path.cwd(), host=None, port=None)

    result = cli_runner.invoke(mcp_group, ["list-skills"], obj=env)

    assert result.exit_code != 0
    assert isinstance(result.exception, RuntimeError)
    assert "LitestarMCP" in str(result.exception)


def test_cli_inherits_controller_and_router_tags_and_lists_template_resources(
    cli_runner: CliRunner,
) -> None:
    """Verify CLI discovery honors inherited Router/Controller tags and includes resource URI templates."""

    class InternalController(Controller):
        path = "/internal"
        tags = ["internal"]

        @get("/secret-tool", mcp_tool="secret_tool", sync_to_thread=False)
        def secret_tool(self) -> dict[str, str]:
            return {"hidden": "yes"}

        @mcp_resource("secret_res", uri="app://internal/secret")
        @get("/secret-res", sync_to_thread=False)
        def secret_res(self) -> dict[str, str]:
            return {"hidden": "yes"}

        @mcp_prompt("secret_prompt")
        @get("/secret-prompt", sync_to_thread=False)
        def secret_prompt(self) -> str:
            return "hidden prompt"

    @mcp_resource("user_card", uri_template="app://users/{user_id}")
    @get("/users/{user_id:str}", sync_to_thread=False)
    def user_card(user_id: FromPath[str]) -> dict[str, str]:
        return {"user": user_id}

    router = Router(path="/v1", route_handlers=[InternalController, user_card])
    app = Litestar(route_handlers=[router], plugins=[LitestarMCP(MCPConfig(exclude_tags=["internal"]))])
    env = LitestarEnv(app_path="tests.unit.test_cli:app", app=app, cwd=Path.cwd(), host=None, port=None)

    tools_res = cli_runner.invoke(mcp_group, ["list-tools"], obj=env)
    res_res = cli_runner.invoke(mcp_group, ["list-resources"], obj=env)

    assert tools_res.exit_code == 0
    assert "secret_tool" not in tools_res.output
    assert res_res.exit_code == 0
    assert "secret_res" not in res_res.output
    assert "user_card" in res_res.output
    assert "app://users/{user_id}" in res_res.output


def test_validate_command_json_and_text_output(cli_runner: CliRunner) -> None:
    """Litestar mcp validate emits structured JSON and concise text summaries with accurate exit codes."""

    @get("/items", description="List catalog items.", opt={"mcp_tool": "list_items"}, sync_to_thread=False)
    def list_items(limit: FromQuery[int] = 10) -> list[str]:
        """List catalog items.

        Args:
            limit: Maximum items to return.
        """
        return []

    oauth_cfg = OAuthAuthConfig(
        verifier=IntrospectionTokenVerifier(
            introspection_url="https://auth.example.com/oauth2/introspect",
            client_id="mcp-server",
            client_secret="test-secret-placeholder",
        ),
        metadata=OAuthMetadataConfig(
            resource="https://mcp.example.com/mcp",
            authorization_servers=("https://auth.example.com",),
        ),
    )
    ready_app = Litestar(
        route_handlers=[list_items],
        plugins=[LitestarMCP(MCPConfig(oauth=oauth_cfg, allowed_hosts=["mcp.example.com"]))],
    )
    ready_env = LitestarEnv(
        app_path="tests.unit.test_cli:ready_app", app=ready_app, cwd=Path.cwd(), host=None, port=None
    )

    json_result = cli_runner.invoke(mcp_group, ["validate", "--json"], obj=ready_env)
    assert json_result.exit_code == 0, json_result.output
    payload = from_json(json_result.output)
    assert payload["ok"] is True
    assert payload["tool_count"] == 1
    assert payload["oauth_configured"] is True
    assert payload["issues"] == []

    text_result = cli_runner.invoke(mcp_group, ["validate"], obj=ready_env)
    assert text_result.exit_code == 0, text_result.output
    assert "PASS" in text_result.output
    assert "1 tool(s)" in text_result.output
    assert "OAuth configured" in text_result.output

    unprotected_app = Litestar(route_handlers=[list_items], plugins=[LitestarMCP(MCPConfig())])
    unprotected_env = LitestarEnv(
        app_path="tests.unit.test_cli:unprotected_app",
        app=unprotected_app,
        cwd=Path.cwd(),
        host=None,
        port=None,
    )
    fail_text = cli_runner.invoke(mcp_group, ["validate", "--require-oauth"], obj=unprotected_env)
    assert fail_text.exit_code == 1
    assert "FAIL" in fail_text.output
    assert "[ERROR]" in fail_text.output
    assert "oauth.not_configured" in fail_text.output
    assert "remediation:" in fail_text.output


@pytest.mark.parametrize(
    ("cli_args", "expected_code"),
    [
        pytest.param(["validate", "--strict", "--json"], "oauth.not_configured", id="strict-warning"),
        pytest.param(["validate", "--require-oauth", "--json"], "oauth.not_configured", id="require-oauth"),
        pytest.param(
            ["validate", "--require-annotations", "--json"],
            "tool.annotations_incomplete",
            id="require-annotations",
        ),
        pytest.param(["validate", "--max-tool-name-length", "5", "--json"], "tool.name_length", id="tool-name-length"),
        pytest.param(
            ["validate", "--max-tool-description-length", "10", "--json"],
            "tool.description_length",
            id="tool-description-length",
        ),
        pytest.param(
            ["validate", "--max-param-description-length", "10", "--json"],
            "tool.description_length",
            id="param-description-length",
        ),
        pytest.param(
            ["validate", "--max-output-field-description-length", "10", "--json"],
            "tool.description_length",
            id="output-description-length",
        ),
    ],
)
def test_validate_command_strict_and_require_oauth_failures(
    cli_runner: CliRunner,
    cli_args: list[str],
    expected_code: str,
) -> None:
    """Litestar mcp validate exits 1 and emits JSON findings for strict, OAuth, annotations, and bound failures."""

    class ItemResponse(msgspec.Struct):
        summary: Annotated[str, msgspec.Meta(description="Detailed item summary exceeding ten characters.")]

    @tool
    async def long_tool_name(
        query: Annotated[str, msgspec.Meta(description="Search query exceeding ten characters.")],
    ) -> dict[str, str]:
        """Tool description that definitely exceeds ten characters."""
        return {"query": query}

    @get(
        "/item-summary",
        mcp_tool="short_name",
        opt={"mcp_output_schema": True},
        sync_to_thread=False,
    )
    def item_summary() -> ItemResponse:
        """Short."""
        return ItemResponse(summary="ok")

    plugin = LitestarMCP(MCPConfig())
    plugin.register_tool(long_tool_name)
    app = Litestar(route_handlers=[item_summary], plugins=[plugin])
    env = LitestarEnv(app_path="tests.unit.test_cli:app", app=app, cwd=Path.cwd(), host=None, port=None)

    result = cli_runner.invoke(mcp_group, cli_args, obj=env)

    assert result.exit_code == 1
    payload = from_json(result.output)
    assert payload["ok"] is False
    assert payload["tool_count"] == 2
    issue_codes = {issue["code"] for issue in payload["issues"]}
    assert expected_code in issue_codes


@pytest.mark.parametrize(
    ("args_template", "expected_substrings"),
    [
        pytest.param(["dev", "--dry-run"], ["Endpoint:", "Server ("], id="dev-dry-run"),
        pytest.param(["inspect", "--json"], ['"tools"', '"completions"'], id="inspect-json"),
        pytest.param(
            ["install", "cursor", "--config-path", "{config_path}", "--dry-run"],
            ["Target: Cursor (cursor)", "Status: dry-run"],
            id="install-dry-run",
        ),
    ],
)
def test_mcp_group_new_subcommand_smoke(
    cli_runner: CliRunner,
    make_env: Callable[..., LitestarEnv],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    args_template: list[str],
    expected_substrings: list[str],
) -> None:
    """Invoke dev, inspect, and install subcommands through mcp_group."""
    if importlib.util.find_spec("uvicorn") is None and importlib.util.find_spec("granian") is None:
        monkeypatch.setattr(importlib.util, "find_spec", lambda name: object() if name == "uvicorn" else None)

    config_path = tmp_path / "mcp.json"
    args = [arg.format(config_path=config_path) for arg in args_template]

    result = cli_runner.invoke(mcp_group, args, obj=make_env())

    assert result.exit_code == 0, result.output
    assert all(expected in result.output for expected in expected_substrings)
    assert not config_path.exists()
    if args[0] == "inspect":
        payload = from_json(result.output)
        assert {"tools", "resources", "prompts", "skills", "completions"} <= set(payload)


@pytest.mark.parametrize(
    ("attr_name", "expected_command_name"),
    [
        ("dev_command", "dev"),
        ("inspect_command", "inspect"),
        ("install_command", "install"),
    ],
)
def test_mcp_cli_exports_attached_commands_and_rejects_unknown(
    attr_name: str,
    expected_command_name: str,
) -> None:
    """litestar_mcp.mcp.cli exports dev/inspect/install commands and rejects unknown attributes."""
    import litestar_mcp.mcp.cli as mcp_cli

    assert attr_name in mcp_cli.__all__
    assert attr_name in dir(mcp_cli)
    resolved = getattr(mcp_cli, attr_name)
    assert resolved.name == expected_command_name

    with pytest.raises(AttributeError, match="does_not_exist"):
        _ = mcp_cli.does_not_exist
