"""Unit tests for `litestar_mcp.cli.inspect` offline introspection and inspector launcher."""

import re
import sys
from pathlib import Path
from typing import Annotated, Any

import msgspec
import pytest
from click.testing import CliRunner
from litestar import Litestar, get
from litestar.cli._utils import LitestarEnv
from litestar.params import FromPath, FromQuery

from litestar_mcp import (
    MCP,
    LitestarMCP,
    MCPConfig,
    MCPSkillsConfig,
    MCPTaskConfig,
    mcp_prompt,
    mcp_resource,
    mcp_tool,
    tool,
)
from litestar_mcp.cli.inspect import (
    InspectCompletionSummary,
    InspectPromptSummary,
    InspectReport,
    InspectResourceSummary,
    InspectSkillSummary,
    InspectToolSummary,
    build_inspect_report,
    build_inspector_launch_argv,
    inspect_command,
    render_inspect_json,
    run_inspector,
)
from litestar_mcp.core.serialization import from_json
from litestar_mcp.mcp.completions import mcp_completion
from litestar_mcp.mcp.elicitation import Elicit

_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _normalize_cli_output(output: str) -> str:
    stripped = _ANSI_CSI_RE.sub("", output).replace("│", " ")
    return " ".join(stripped.split())


class _TaskOutput(msgspec.Struct):
    status: str


def _write_skill(root: Path, name: str, description: str, *, tags: tuple[str, ...] = ()) -> Path:
    skill_dir = root / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    tags_yaml = "\n".join(f"  - {tag}" for tag in tags)
    tags_block = f"tags:\n{tags_yaml}\n" if tags else ""
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n{tags_block}---\n\n# {name}\n\nGuidance.\n",
        encoding="utf-8",
    )
    (skill_dir / "notes.txt").write_text("extra detail", encoding="utf-8")
    return skill_dir


def _build_full_app(skills_dir: Path) -> tuple[Litestar, LitestarMCP]:
    @get("/run-job")
    @mcp_tool(name="run_job", task_support="optional", output_schema=True)
    async def run_job(
        job_name: FromQuery[str],
        reason: Annotated[str, Elicit("Provide reason for running job")],
    ) -> _TaskOutput:
        """Execute a background-capable job with elicitation."""
        return _TaskOutput(status=f"{job_name}:{reason}")

    @get("/static-doc", media_type="text/markdown")
    @mcp_resource(name="handbook", uri="docs://handbook")
    async def handbook() -> str:
        """Return handbook markdown."""
        return "# Handbook"

    @get("/items/{item_id:str}")
    @mcp_resource(name="item_detail", uri_template="items://{item_id}")
    async def item_detail(item_id: FromPath[str]) -> dict[str, str]:
        """Return item details by identifier."""
        return {"item_id": item_id}

    @get("/review-handler")
    @mcp_prompt(name="review_handler")
    async def review_handler(topic: FromQuery[str]) -> str:
        """Review handler prompt."""
        return f"Reviewing {topic}"

    @mcp_prompt(name="standalone_summary")
    async def standalone_summary(target: str, depth: str = "short") -> str:
        """Summarize target at depth."""
        return f"{target}:{depth}"

    @mcp_completion(prompt="standalone_summary", argument="target")
    async def complete_target(value: str) -> list[str]:
        return [f"{value}-one", f"{value}-two"]

    @mcp_completion(resource_template="items://{item_id}", argument="item_id")
    async def complete_item(value: str) -> list[str]:
        return [f"{value}-1"]

    @mcp_completion
    async def fallback_completion(value: str) -> list[str]:
        return [value]

    plugin = LitestarMCP(
        MCPConfig(
            name="Inspector Test Server",
            base_path="/mcp",
            tasks=MCPTaskConfig(),
            skills=MCPSkillsConfig(paths=[skills_dir], expose_as_prompts=True),
            completions=[complete_target, complete_item, fallback_completion],
        ),
        prompts=[standalone_summary],
    )
    app = Litestar(
        route_handlers=[run_job, handbook, item_detail, review_handler],
        plugins=[plugin],
    )
    return app, plugin


def test_build_inspect_report_full_app_introspection(tmp_path: Path) -> None:
    _write_skill(tmp_path, "deploy-guide", "Deployment instructions", tags=("ops",))
    app, plugin = _build_full_app(tmp_path)

    report = build_inspect_report(app, plugin)

    assert isinstance(report, InspectReport)
    assert report.server_name == "Inspector Test Server"
    assert report.base_path == "/mcp"
    assert "2026-07-28" in report.supported_versions
    assert "2025-11-25" in report.supported_versions

    assert "tasks" not in report.capabilities_2026
    assert "io.modelcontextprotocol/tasks" in report.capabilities_2026["extensions"]
    assert "io.modelcontextprotocol/skills" in report.capabilities_2026["extensions"]
    assert report.capabilities_2026["completions"] == {}
    assert "tasks" in report.capabilities_2025
    assert report.capabilities_2025["resources"] == {"subscribe": True, "listChanged": True}

    assert report.tools == (
        InspectToolSummary(
            name="run_job",
            description="Execute a background-capable job with elicitation.",
            required_arguments=("job_name",),
            task_support="optional",
            has_output_schema=True,
            elicitation_parameters=("reason",),
        ),
    )
    assert report.resources == (
        InspectResourceSummary(
            name="handbook",
            uri="docs://handbook",
            mime_type="text/markdown",
            is_template=False,
        ),
        InspectResourceSummary(
            name="item_detail",
            uri="items://{item_id}",
            mime_type="application/json",
            is_template=True,
        ),
        InspectResourceSummary(
            name="openapi",
            uri="litestar://openapi",
            mime_type="application/json",
            is_template=False,
        ),
    )
    assert report.prompts == (
        InspectPromptSummary(
            name="deploy-guide",
            description="Deployment instructions",
            arguments=(),
            source="skill",
        ),
        InspectPromptSummary(
            name="review_handler",
            description="Review handler prompt.",
            arguments=("topic",),
            source="handler",
        ),
        InspectPromptSummary(
            name="standalone_summary",
            description="Summarize target at depth.",
            arguments=("target", "depth"),
            source="standalone",
        ),
    )
    assert report.skills == (
        InspectSkillSummary(
            name="deploy-guide",
            description="Deployment instructions",
            tags=("ops",),
            file_count=2,
        ),
    )
    assert report.completions == (
        InspectCompletionSummary(ref_type="*", target="*", argument="*"),
        InspectCompletionSummary(ref_type="ref/prompt", target="standalone_summary", argument="target"),
        InspectCompletionSummary(ref_type="ref/resource", target="items://{item_id}", argument="item_id"),
    )


def test_build_inspect_report_excludes_filtered_tools_resources_prompts_and_skills(tmp_path: Path) -> None:
    _write_skill(tmp_path, "public-skill", "Public skill", tags=("public",))
    _write_skill(tmp_path, "hidden-skill", "Hidden skill", tags=("internal",))
    _write_skill(tmp_path, "blocked-skill", "Blocked skill", tags=("public",))

    @get("/visible-tool")
    @mcp_tool(name="visible_tool")
    async def visible_tool() -> str:
        return "ok"

    @get("/hidden-tag-tool", tags=["internal"])
    @mcp_tool(name="hidden_tag_tool")
    async def hidden_tag_tool() -> str:
        return "secret"

    @get("/excluded-op-tool")
    @mcp_tool(name="excluded_op_tool")
    async def excluded_op_tool() -> str:
        return "excluded"

    @get("/visible-resource")
    @mcp_resource(name="visible_resource", uri="res://visible")
    async def visible_resource() -> str:
        return "visible"

    @get("/hidden-resource", tags=["internal"])
    @mcp_resource(name="hidden_resource", uri="res://hidden")
    async def hidden_resource() -> str:
        return "hidden"

    @get("/hidden-template/{item_id:str}")
    @mcp_resource(name="hidden_template", uri_template="tpl://{item_id}")
    async def hidden_template(item_id: FromPath[str]) -> str:
        return item_id

    @get("/visible-prompt")
    @mcp_prompt(name="visible_prompt")
    async def visible_prompt() -> str:
        return "visible"

    @get("/hidden-tag-prompt", tags=["internal"])
    @mcp_prompt(name="hidden_tag_prompt")
    async def hidden_tag_prompt() -> str:
        return "hidden"

    @mcp_prompt(name="excluded_standalone_prompt")
    async def excluded_standalone_prompt() -> str:
        return "excluded"

    plugin = LitestarMCP(
        MCPConfig(
            exclude_tags=["internal"],
            exclude_operations=[
                "excluded_op_tool",
                "hidden_template",
                "excluded_standalone_prompt",
                "blocked-skill",
                "openapi",
            ],
            skills=MCPSkillsConfig(paths=[tmp_path], expose_as_prompts=True),
        ),
        prompts=[excluded_standalone_prompt],
    )
    app = Litestar(
        route_handlers=[
            visible_tool,
            hidden_tag_tool,
            excluded_op_tool,
            visible_resource,
            hidden_resource,
            hidden_template,
            visible_prompt,
            hidden_tag_prompt,
        ],
        plugins=[plugin],
    )

    report = build_inspect_report(app, plugin)

    assert [tool.name for tool in report.tools] == ["visible_tool"]
    assert [res.name for res in report.resources] == ["visible_resource"]
    assert [prompt.name for prompt in report.prompts] == ["public-skill", "visible_prompt"]
    assert [skill.name for skill in report.skills] == ["public-skill"]


def test_inspect_command_json_output_roundtrips_with_from_json(tmp_path: Path) -> None:
    _write_skill(tmp_path, "deploy-guide", "Deployment instructions", tags=("ops",))
    app, _ = _build_full_app(tmp_path)
    env = LitestarEnv(app_path="tests.unit.cli.test_inspect:app", app=app, cwd=Path.cwd())

    runner = CliRunner()
    result = runner.invoke(inspect_command, ["--json", "--indent", "2"], obj=env)

    assert result.exit_code == 0, result.output
    parsed_dict = from_json(result.output)
    parsed_report = from_json(result.output, target_type=InspectReport)
    assert parsed_dict["server_name"] == "Inspector Test Server"
    assert parsed_report.server_name == "Inspector Test Server"
    assert parsed_report.tools[0].elicitation_parameters == ("reason",)
    assert parsed_report.tools[0].task_support == "optional"
    assert parsed_report.tools[0].has_output_schema is True
    assert render_inspect_json(parsed_report, indent=2) + "\n" == result.output


def test_inspect_command_human_readable_output_displays_all_sections(tmp_path: Path) -> None:
    _write_skill(tmp_path, "deploy-guide", "Deployment instructions", tags=("ops",))
    app, _ = _build_full_app(tmp_path)
    env = LitestarEnv(app_path="tests.unit.cli.test_inspect:app", app=app, cwd=Path.cwd())

    runner = CliRunner()
    result = runner.invoke(inspect_command, [], obj=env)

    assert result.exit_code == 0, result.output
    assert "Inspector Test Server" in result.output
    assert "run_job" in result.output
    assert "reason" in result.output
    assert "docs://handbook" in result.output
    assert "items://{item_id}" in result.output
    assert "review_handler" in result.output
    assert "standalone_summary" in result.output
    assert "deploy-guide" in result.output
    assert "ref/prompt" in result.output
    assert "ref/resource" in result.output


def test_inspect_command_handles_empty_app_without_errors() -> None:
    plugin = LitestarMCP(MCPConfig(name="Empty Server"))
    app = Litestar(plugins=[plugin], openapi_config=None)
    env = LitestarEnv(app_path="tests.unit.cli.test_inspect:app", app=app, cwd=Path.cwd())

    report = build_inspect_report(app, plugin)
    assert report.tools == ()
    assert report.resources == ()
    assert report.prompts == ()
    assert report.skills == ()
    assert report.completions == ()

    runner = CliRunner()
    text_result = runner.invoke(inspect_command, [], obj=env)
    assert text_result.exit_code == 0, text_result.output
    assert "Empty Server" in text_result.output

    json_result = runner.invoke(inspect_command, ["--json"], obj=env)
    assert json_result.exit_code == 0, json_result.output
    parsed = from_json(json_result.output, target_type=InspectReport)
    assert parsed == report


@pytest.mark.parametrize(
    ("kwargs", "npx_path", "expected"),
    [
        (
            {"app_path": "my_app:app"},
            "/usr/local/bin/npx",
            (
                "/usr/local/bin/npx",
                "--yes",
                "@modelcontextprotocol/inspector",
                sys.executable,
                "-m",
                "litestar",
                "--app",
                "my_app:app",
                "mcp",
                "stdio",
            ),
        ),
        (
            {"app_path": None, "endpoint": "http://127.0.0.1:8000/mcp"},
            "/usr/local/bin/npx",
            (
                "/usr/local/bin/npx",
                "--yes",
                "@modelcontextprotocol/inspector",
                "http://127.0.0.1:8000/mcp",
            ),
        ),
        (
            {
                "app_path": "my_app:app",
                "endpoint": "http://127.0.0.1:9000/mcp",
                "inspector_command": "custom-inspector --flag",
            },
            None,
            ("custom-inspector", "--flag", "http://127.0.0.1:9000/mcp"),
        ),
    ],
)
def test_build_inspector_launch_argv_valid_modes(
    monkeypatch: pytest.MonkeyPatch,
    kwargs: dict[str, Any],
    npx_path: str | None,
    expected: tuple[str, ...],
) -> None:
    monkeypatch.setattr("litestar_mcp.cli.inspect.shutil.which", lambda name: npx_path if name == "npx" else None)

    assert build_inspector_launch_argv(**kwargs) == expected


def test_build_inspector_launch_argv_missing_npx_raises_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("litestar_mcp.cli.inspect.shutil.which", lambda _name: None)

    with pytest.raises(RuntimeError, match="npx"):
        build_inspector_launch_argv(app_path="my_app:app")


@pytest.mark.parametrize(
    ("kwargs", "match"),
    [
        ({"app_path": None, "endpoint": None, "inspector_command": "custom-inspector"}, "Application path is required"),
        ({"app_path": "  ", "endpoint": None, "inspector_command": "custom-inspector"}, "Application path is required"),
        ({"app_path": "my_app:app", "inspector_command": "   "}, "--inspector-command cannot be empty"),
        (
            {"app_path": "my_app:app", "endpoint": "   ", "inspector_command": "custom-inspector"},
            "--endpoint cannot be empty",
        ),
    ],
)
def test_build_inspector_launch_argv_validation_errors(kwargs: dict[str, Any], match: str) -> None:
    with pytest.raises(ValueError, match=match):
        build_inspector_launch_argv(**kwargs)


def test_inspect_command_rejects_json_and_launch_inspector_together() -> None:
    runner = CliRunner()
    result = runner.invoke(inspect_command, ["--json", "--launch-inspector"], obj=None)

    assert result.exit_code == 2
    assert "cannot be used together" in _normalize_cli_output(result.output)


def test_inspect_command_launch_inspector_requires_app_path_or_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("litestar_mcp.cli.inspect.shutil.which", lambda name: "/usr/bin/npx" if name == "npx" else None)

    runner = CliRunner()
    result = runner.invoke(inspect_command, ["--launch-inspector"], obj=None)

    assert result.exit_code != 0
    assert "Application path is required" in _normalize_cli_output(result.output)


def test_inspect_command_launch_inspector_os_error_raises_click_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_missing(_argv: list[str], *, check: bool = False) -> Any:
        del check
        msg = "No such file or directory: 'missing-inspector'"
        raise FileNotFoundError(msg)

    monkeypatch.setattr("litestar_mcp.cli.inspect.subprocess.run", raise_missing)

    runner = CliRunner()
    result = runner.invoke(
        inspect_command,
        ["--launch-inspector", "--endpoint", "http://127.0.0.1:8000/mcp", "--inspector-command", "missing-inspector"],
        obj=None,
    )

    assert result.exit_code != 0
    assert isinstance(result.exception, SystemExit)
    assert "missing-inspector" in _normalize_cli_output(result.output)


def test_inspect_command_launch_inspector_executes_without_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeCompleted:
        returncode = 0

    def fake_run(argv: list[str], *, check: bool = False) -> _FakeCompleted:
        captured["argv"] = argv
        captured["check"] = check
        return _FakeCompleted()

    monkeypatch.setattr("litestar_mcp.cli.inspect.subprocess.run", fake_run)

    runner = CliRunner()
    result = runner.invoke(
        inspect_command,
        ["--launch-inspector", "--endpoint", "http://127.0.0.1:8000/mcp", "--inspector-command", "custom-inspector"],
        obj=None,
    )

    assert result.exit_code == 0, result.output
    assert captured == {"argv": ["custom-inspector", "http://127.0.0.1:8000/mcp"], "check": False}


def test_run_inspector_handles_keyboard_interrupt_and_exit_code() -> None:
    class _Completed:
        def __init__(self, returncode: int) -> None:
            self.returncode = returncode

    def raise_interrupt(_argv: list[str], *, check: bool = False) -> Any:
        del check
        raise KeyboardInterrupt

    def return_exit(_argv: list[str], *, check: bool = False) -> _Completed:
        del check
        return _Completed(4)

    assert run_inspector(["cmd"], run_process=raise_interrupt) == 0
    assert run_inspector(["cmd"], run_process=return_exit) == 4


def test_build_inspect_report_covers_standalone_tool_wrappers_and_task_opt_keys() -> None:
    mcp = MCP("Standalone App")

    @mcp.tool(name="mcp_wrapped")
    async def mcp_wrapped(
        item: str,
        approval: Annotated[bool, Elicit("Approve action?")],
    ) -> str:
        return f"{item}:{approval}"

    @tool(name="tool_instance")
    async def tool_instance(
        target: str,
        token: Annotated[str, Elicit("Provide token")],
    ) -> str:
        return f"{target}:{token}"

    @get("/required-task", mcp_tool="required_task", mcp_task_support="required")
    async def required_task() -> str:
        return "done"

    app = Litestar(route_handlers=[required_task], plugins=[mcp.plugin])
    mcp.plugin.register_tool(tool_instance)

    report = build_inspect_report(app, mcp.plugin)
    by_name = {entry.name: entry for entry in report.tools}

    assert by_name["mcp_wrapped"].elicitation_parameters == ("approval",)
    assert by_name["mcp_wrapped"].required_arguments == ("item",)
    assert by_name["tool_instance"].elicitation_parameters == ("token",)
    assert by_name["tool_instance"].required_arguments == ("target",)
    assert by_name["required_task"].task_support == "required"


@pytest.mark.parametrize(
    "symbol",
    [
        "InspectCompletionSummary",
        "InspectPromptSummary",
        "InspectReport",
        "InspectResourceSummary",
        "InspectSkillSummary",
        "InspectToolSummary",
        "build_inspect_report",
        "inspect_command",
    ],
)
def test_cli_package_resolves_inspect_exports_lazily(symbol: str) -> None:
    import litestar_mcp.cli as cli_pkg

    assert getattr(cli_pkg, symbol) is not None
