"""Unit tests for Google AI Studio Build app introspection and safe export writers."""

import json
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any, cast

import msgspec
import pytest
from litestar import Litestar, get, post
from litestar.openapi.config import OpenAPIConfig
from litestar.params import FromPath, FromQuery

from litestar_mcp import MCP, LitestarMCP, MCPConfig, MCPSkillsConfig, mcp_prompt
from litestar_mcp.mcp.ui.a2ui import A2UI_MIME_TYPE, a2ui_tool_meta
from litestar_mcp.mcp.ui.aistudio import (
    AIStudioExportConfig,
    AIStudioExportResult,
    AIStudioExportSpec,
    AIStudioSurfaceLink,
    export_aistudio_project,
    inspect_app_for_aistudio,
    render_aistudio_files,
)

_EXPECTED_PROJECT_FILES = (
    ".env.example",
    "README.md",
    "index.html",
    "metadata.json",
    "package.json",
    "server.ts",
    "src/App.tsx",
    "src/catalog/generatedCatalog.ts",
    "src/components/A2UISurfaceRenderer.tsx",
    "src/components/ToolWorkbench.tsx",
    "src/index.css",
    "src/main.tsx",
    "src/mocks/mcpMocks.ts",
    "src/types/mcp.ts",
    "tsconfig.json",
    "vite.config.ts",
)


class _OrderSummary(msgspec.Struct):
    total: int
    status: str


def _write_sample_skill_dir(root: Path) -> Path:
    skill_dir = root / "skills" / "order-triage"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: order-triage\ndescription: Guide order troubleshooting\n---\n\nInspect order status.\n",
        encoding="utf-8",
    )
    return root / "skills"


def _build_full_litestar_app(tmp_path: Path) -> Litestar:
    skills_root = _write_sample_skill_dir(tmp_path)

    @post(
        "/orders/summary",
        mcp_tool="get_order_summary",
        mcp_output_schema=True,
        mcp_tool_meta=a2ui_tool_meta(
            resource_uri="a2ui://orders/dashboard",
            mcp_app_resource_uri="ui://orders/fallback",
            structured_content_surface_id="orders-dashboard",
        ),
        sync_to_thread=False,
    )
    def get_order_summary(order_id: FromQuery[str]) -> _OrderSummary:
        """Fetch an order summary for the interactive dashboard."""
        return _OrderSummary(total=len(order_id), status="ok")

    @post(
        "/orders/app-action",
        mcp_tool="refresh_orders_panel",
        mcp_tool_meta=a2ui_tool_meta(
            resource_uri="a2ui://orders/dashboard",
            visibility=["app"],
            mcp_app_visibility=["app"],
        ),
        sync_to_thread=False,
    )
    def refresh_orders_panel() -> dict[str, str]:
        """App-only UI action tool."""
        return {"refreshed": "true"}

    @get(
        "/resources/static",
        mcp_resource="static_config",
        mcp_resource_uri="litestar://config",
        sync_to_thread=False,
    )
    def read_static_config() -> dict[str, str]:
        """Static configuration resource."""
        return {"env": "demo"}

    @get(
        "/resources/orders/{order_id:str}",
        mcp_resource="order_template",
        mcp_resource_template="litestar://orders/{order_id}",
        sync_to_thread=False,
    )
    def read_order_template(order_id: FromPath[str]) -> dict[str, str]:
        """Templated order resource."""
        return {"order_id": order_id}

    @get(
        "/ui/a2ui/orders",
        mcp_resource="orders_a2ui",
        mcp_resource_uri="a2ui://orders/dashboard",
        sync_to_thread=False,
    )
    def orders_a2ui_surface() -> list[dict[str, Any]]:
        """A2UI layout surface for orders."""
        return []

    @get(
        "/ui/html/orders",
        mcp_resource="orders_html",
        mcp_resource_uri="ui://orders/fallback",
        mcp_resource_mime_type="text/html;profile=mcp-app",
        sync_to_thread=False,
    )
    def orders_html_surface() -> str:
        """SEP-1865 HTML fallback for orders."""
        return "<html><body>Orders</body></html>"

    @get(
        "/ui/a2ui/standalone",
        mcp_resource="standalone_a2ui",
        mcp_resource_uri="a2ui://standalone/inspector",
        sync_to_thread=False,
    )
    def standalone_a2ui_surface() -> list[dict[str, Any]]:
        """Standalone unlinked A2UI surface."""
        return []

    @get(
        "/ui/html/standalone",
        mcp_resource="standalone_ui",
        mcp_resource_uri="ui://standalone/frame",
        mcp_resource_mime_type="text/html;profile=mcp-app",
        sync_to_thread=False,
    )
    def standalone_ui_surface() -> str:
        """Standalone unlinked SEP-1865 HTML surface."""
        return "<html><body>Standalone</body></html>"

    @mcp_prompt(name="summarize_orders", description="Summarize recent orders.")
    def summarize_orders(customer: str) -> str:
        return f"Summary for {customer}"

    plugin = LitestarMCP(
        config=MCPConfig(
            base_path="/api-mcp",
            skills=MCPSkillsConfig(paths=[skills_root]),
        ),
        prompts=[summarize_orders],
    )
    return Litestar(
        route_handlers=[
            get_order_summary,
            refresh_orders_panel,
            read_static_config,
            read_order_template,
            orders_a2ui_surface,
            orders_html_surface,
            standalone_a2ui_surface,
            standalone_ui_surface,
        ],
        plugins=[plugin],
        openapi_config=OpenAPIConfig(
            title="Orders MCP App",
            version="1.0.0",
            description="Orders analytics MCP server.",
        ),
    )


def _build_standalone_mcp_app() -> MCP:
    mcp = MCP(
        "Standalone Studio App",
        instructions="Standalone MCP instructions.",
        config=MCPConfig(base_path="/mcp"),
    )

    @mcp.tool(
        name="ping_tool",
        meta=a2ui_tool_meta(
            resource_uri="a2ui://ping/panel",
            structured_content_surface_id="ping-panel",
        ),
    )
    def ping_tool(message: str) -> dict[str, str]:
        """Ping tool."""
        return {"echo": message}

    @mcp.resource("a2ui://ping/panel", mime_type=A2UI_MIME_TYPE)
    def ping_surface() -> list[dict[str, Any]]:
        """Ping A2UI surface."""
        return []

    @mcp.prompt(name="ping_prompt", description="Generate a ping prompt.")
    def ping_prompt(target: str) -> str:
        return f"Ping {target}"

    return mcp


def test_inspect_app_for_aistudio_full_litestar_app(tmp_path: Path) -> None:
    app = _build_full_litestar_app(tmp_path)

    spec = inspect_app_for_aistudio(app)

    assert isinstance(spec, AIStudioExportSpec)
    assert spec.app_name == "Orders MCP App"
    assert spec.description == "Orders analytics MCP server."
    assert spec.base_path == "/api-mcp"

    tool_map = {entry["name"]: entry for entry in spec.tools}
    assert set(tool_map) == {"get_order_summary", "refresh_orders_panel"}
    assert "inputSchema" in tool_map["get_order_summary"]
    assert "outputSchema" in tool_map["get_order_summary"]
    assert tool_map["get_order_summary"]["_meta"]["org.a2ui/ui"] == {
        "resourceUri": "a2ui://orders/dashboard",
        "mimeType": A2UI_MIME_TYPE,
        "structuredContentSurfaceId": "orders-dashboard",
    }
    assert tool_map["get_order_summary"]["_meta"]["ui"] == {
        "resourceUri": "ui://orders/fallback",
    }

    resource_uris = {entry.get("uri") or entry.get("uriTemplate"): entry for entry in spec.resources}
    assert set(resource_uris) == {
        "litestar://config",
        "litestar://orders/{order_id}",
        "a2ui://orders/dashboard",
        "ui://orders/fallback",
        "a2ui://standalone/inspector",
        "ui://standalone/frame",
    }
    assert resource_uris["a2ui://orders/dashboard"]["mimeType"] == A2UI_MIME_TYPE
    assert resource_uris["ui://orders/fallback"]["mimeType"] == "text/html;profile=mcp-app"

    assert len(spec.prompts) == 1
    assert spec.prompts[0]["name"] == "summarize_orders"

    assert len(spec.skills) == 1
    assert spec.skills[0]["uri"] == "skill://order-triage/SKILL.md"
    assert spec.skills[0]["frontmatter"]["name"] == "order-triage"

    surface_by_key = {(surface.tool_name, surface.surface_id): surface for surface in spec.surfaces}
    assert len(spec.surfaces) == 4
    assert surface_by_key[("get_order_summary", "orders-dashboard")] == AIStudioSurfaceLink(
        surface_id="orders-dashboard",
        tool_name="get_order_summary",
        a2ui_uri="a2ui://orders/dashboard",
        mcp_app_uri="ui://orders/fallback",
        structured_content_surface_id="orders-dashboard",
    )
    assert surface_by_key[("refresh_orders_panel", "orders-dashboard")] == AIStudioSurfaceLink(
        surface_id="orders-dashboard",
        tool_name="refresh_orders_panel",
        a2ui_uri="a2ui://orders/dashboard",
        mcp_app_uri=None,
        structured_content_surface_id=None,
    )
    assert surface_by_key[(None, "standalone-inspector")] == AIStudioSurfaceLink(
        surface_id="standalone-inspector",
        tool_name=None,
        a2ui_uri="a2ui://standalone/inspector",
        mcp_app_uri=None,
        structured_content_surface_id=None,
    )
    assert surface_by_key[(None, "standalone-frame")] == AIStudioSurfaceLink(
        surface_id="standalone-frame",
        tool_name=None,
        a2ui_uri=None,
        mcp_app_uri="ui://standalone/frame",
        structured_content_surface_id=None,
    )

    filtered_spec = inspect_app_for_aistudio(
        app,
        config=AIStudioExportConfig(
            app_name="Custom Name",
            description="Custom Desc",
            include_app_only_tools=False,
        ),
    )
    assert filtered_spec.app_name == "Custom Name"
    assert filtered_spec.description == "Custom Desc"
    assert [tool["name"] for tool in filtered_spec.tools] == ["get_order_summary"]


@pytest.mark.asyncio
async def test_inspect_app_for_aistudio_inside_running_loop_uses_preloaded_skills(tmp_path: Path) -> None:
    app = _build_full_litestar_app(tmp_path)

    spec = inspect_app_for_aistudio(app)

    assert len(spec.skills) == 1
    assert spec.skills[0]["frontmatter"]["name"] == "order-triage"


def test_inspect_app_for_aistudio_supports_standalone_mcp_and_plugin_and_rejects_invalid(tmp_path: Path) -> None:
    mcp_app = _build_standalone_mcp_app()
    standalone_spec = inspect_app_for_aistudio(mcp_app)

    assert standalone_spec.app_name == "Standalone Studio App"
    assert standalone_spec.description == "Standalone MCP instructions."
    assert [tool["name"] for tool in standalone_spec.tools] == ["ping_tool"]
    assert [res["uri"] for res in standalone_spec.resources] == ["a2ui://ping/panel"]
    assert [prompt["name"] for prompt in standalone_spec.prompts] == ["ping_prompt"]
    assert standalone_spec.surfaces == (
        AIStudioSurfaceLink(
            surface_id="ping-panel",
            tool_name="ping_tool",
            a2ui_uri="a2ui://ping/panel",
            mcp_app_uri=None,
            structured_content_surface_id="ping-panel",
        ),
    )

    litestar_app = _build_full_litestar_app(tmp_path)
    plugin = litestar_app.plugins.get(LitestarMCP)
    plugin_spec = inspect_app_for_aistudio(plugin)
    assert len(plugin_spec.tools) == 2

    plain_app = Litestar(route_handlers=[])
    with pytest.raises(RuntimeError, match="LitestarMCP"):
        inspect_app_for_aistudio(plain_app)

    with pytest.raises(TypeError, match="Expected Litestar, LitestarMCP, or MCP"):
        inspect_app_for_aistudio(cast("Any", "not-an-app"))


def test_export_aistudio_project_directory_no_secret_leak_and_overwrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-token-placeholder")
    monkeypatch.setenv("MCP_BEARER_TOKEN", "test-token-placeholder")

    app = _build_full_litestar_app(tmp_path)
    out_dir = tmp_path / "app-dir"

    result = export_aistudio_project(
        app,
        out_dir,
        config=AIStudioExportConfig(extra_files={"docs/NOTES.txt": "hello studio"}),
    )

    assert isinstance(result, AIStudioExportResult)
    assert result.output_path == out_dir.resolve()
    assert result.output_format == "dir"
    assert result.tool_count == 2
    assert result.resource_count == 6
    assert result.prompt_count == 1
    assert result.skill_count == 1
    assert result.surface_count == 4
    assert set(_EXPECTED_PROJECT_FILES).issubset(set(result.files_written))
    assert "docs/NOTES.txt" in result.files_written

    assert all((out_dir / rel_path).is_file() for rel_path in _EXPECTED_PROJECT_FILES)

    assert (out_dir / "docs/NOTES.txt").read_text(encoding="utf-8") == "hello studio"

    pkg = json.loads((out_dir / "package.json").read_text(encoding="utf-8"))
    assert pkg["name"] == "orders-mcp-app"
    metadata = json.loads((out_dir / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["name"] == "Orders MCP App"
    assert metadata["description"] == "Orders analytics MCP server."

    env_lines = (out_dir / ".env.example").read_text(encoding="utf-8").splitlines()
    assert env_lines == ["MCP_SERVER_URL=", "MCP_BEARER_TOKEN=", "GEMINI_API_KEY="]

    assert all(
        "test-token-placeholder" not in (out_dir / rel_path).read_text(encoding="utf-8")
        for rel_path in result.files_written
    )

    assert '@import "tailwindcss";' in (out_dir / "src/index.css").read_text(encoding="utf-8")

    with pytest.raises(FileExistsError):
        export_aistudio_project(app, out_dir, overwrite=False)

    overwritten = export_aistudio_project(app, out_dir, overwrite=True)
    assert overwritten.output_format == "dir"


def test_export_aistudio_project_zip_is_reproducible_and_validates_paths(tmp_path: Path) -> None:
    app = _build_full_litestar_app(tmp_path)
    zip_one = tmp_path / "app-one.zip"
    zip_two = tmp_path / "app-two.zip"

    result_one = export_aistudio_project(app, zip_one, output_format="auto")
    result_two = export_aistudio_project(app, zip_two, output_format="auto")

    assert result_one.output_format == "zip"
    assert result_one.output_path == zip_one.resolve()
    assert result_two.output_format == "zip"
    assert result_two.files_written == result_one.files_written
    assert set(_EXPECTED_PROJECT_FILES).issubset(set(result_one.files_written))

    with zipfile.ZipFile(zip_one, "r") as zf:
        names = zf.namelist()
        assert names == sorted(names)
        assert set(_EXPECTED_PROJECT_FILES).issubset(set(names))
        assert all(
            not entry_name.startswith("/") and "\\" not in entry_name and ".." not in PurePosixPath(entry_name).parts
            for entry_name in names
        )

    assert zip_one.read_bytes() == zip_two.read_bytes()

    with pytest.raises(FileExistsError):
        export_aistudio_project(app, zip_one, overwrite=False)

    re_exported = export_aistudio_project(app, zip_one, overwrite=True)
    assert re_exported.output_path == zip_one.resolve()

    existing_dir = tmp_path / "existing-dir"
    existing_dir.mkdir()
    with pytest.raises(IsADirectoryError):
        export_aistudio_project(app, existing_dir, output_format="zip")


@pytest.mark.parametrize(
    "bad_path",
    [
        "../evil.txt",
        "/abs/path.txt",
        "src/../../evil.txt",
        "src\\evil.txt",
        "a\x00b.txt",
        "C:/evil.txt",
        "",
        ".",
        "./evil.txt",
        "src/",
    ],
)
def test_export_aistudio_project_rejects_path_traversal_before_writing(
    tmp_path: Path,
    bad_path: str,
) -> None:
    mcp_app = _build_standalone_mcp_app()
    spec = inspect_app_for_aistudio(mcp_app)

    with pytest.raises(ValueError):
        render_aistudio_files(spec, extra_files={bad_path: "x"})

    dir_target = tmp_path / "should-not-exist-dir"
    with pytest.raises(ValueError):
        export_aistudio_project(
            mcp_app,
            dir_target,
            config=AIStudioExportConfig(extra_files={bad_path: "x"}),
        )
    assert not dir_target.exists()

    zip_target = tmp_path / "should-not-exist.zip"
    with pytest.raises(ValueError):
        export_aistudio_project(
            mcp_app,
            zip_target,
            config=AIStudioExportConfig(extra_files={bad_path: "x"}),
        )
    assert not zip_target.exists()


def test_export_aistudio_project_rejects_symlink_traversal(tmp_path: Path) -> None:
    mcp_app = _build_standalone_mcp_app()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    target_dir = tmp_path / "target"
    target_dir.mkdir()
    (target_dir / "src").symlink_to(outside_dir, target_is_directory=True)

    with pytest.raises(ValueError, match="symlink"):
        export_aistudio_project(mcp_app, target_dir, overwrite=True)

    assert list(outside_dir.iterdir()) == []

    symlink_root = tmp_path / "symlink-root"
    symlink_root.symlink_to(outside_dir, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        export_aistudio_project(mcp_app, symlink_root, overwrite=True)

    assert list(outside_dir.iterdir()) == []
