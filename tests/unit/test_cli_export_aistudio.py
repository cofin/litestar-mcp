"""Unit tests for the litestar mcp export-aistudio CLI command and UI/root exports."""

import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest
from click.testing import CliRunner
from litestar import Litestar, get
from litestar.cli._utils import LitestarEnv

import litestar_mcp
import litestar_mcp.mcp.ui as ui_pkg
from litestar_mcp import (
    A2UI_EXTENSION,
    A2UI_MIME_TYPE,
    A2UIConfig,
    LitestarMCP,
    MCPConfig,
    UISurface,
    a2ui_tool_meta,
    a2ui_tool_result,
    export_aistudio_project,
    mcp_prompt,
    mcp_resource,
)
from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp.cli import mcp_group
from litestar_mcp.mcp.ui import a2ui as a2ui_mod
from litestar_mcp.mcp.ui import aistudio as aistudio_mod
from litestar_mcp.mcp.ui import builder as builder_mod
from litestar_mcp.mcp.ui.builder import Text, register_dual_ui_surface


def _build_demo_env() -> LitestarEnv:
    @mcp_prompt(name="summarize_items")
    def summarize_items(topic: str = "items") -> str:
        """Summarize workspace items."""
        return f"Summarize {topic}"

    plugin = LitestarMCP(MCPConfig(a2ui=A2UIConfig(enabled=True)), prompts=[summarize_items])
    surface = UISurface(
        surface_id="demo-panel",
        title="Demo Panel",
        root=Text(id="heading", text="Demo Studio", variant="h1"),
    )
    dual_meta = register_dual_ui_surface(plugin, surface)

    @get("/items", mcp_tool="list_items", opt={"mcp_meta": dual_meta}, sync_to_thread=False)
    def list_items() -> dict[str, list[str]]:
        """List sample items for the studio surface."""
        return {"items": ["alpha", "beta"]}

    @get("/guide", sync_to_thread=False)
    @mcp_resource(uri="app://guide", name="app_guide")
    def read_guide() -> str:
        """Read application guide."""
        return "Demo guide"

    app = Litestar(route_handlers=[list_items, read_guide], plugins=[plugin])
    return LitestarEnv(app_path="tests.unit.test_cli_export_aistudio:app", app=app, cwd=Path.cwd())


def test_mcp_group_help_lists_export_aistudio() -> None:
    """`litestar mcp --help` lists export-aistudio alongside export-tool-spec."""
    runner = CliRunner()
    result = runner.invoke(mcp_group, ["--help"], obj=Mock(app=None))

    assert result.exit_code == 0, result.output
    assert "export-aistudio" in result.output
    assert "export-tool-spec" in result.output


def test_export_aistudio_cli_writes_directory_project(tmp_path: Path) -> None:
    """`litestar mcp export-aistudio` writes a complete React/Vite AI Studio Build directory."""
    runner = CliRunner()
    output_dir = tmp_path / "studio-app"
    env = _build_demo_env()

    result = runner.invoke(
        mcp_group,
        [
            "export-aistudio",
            "--output",
            str(output_dir),
            "--app-name",
            "Demo Studio",
            "--description",
            "Exported studio workspace",
        ],
        obj=env,
    )

    assert result.exit_code == 0, result.output
    assert "dir" in result.output
    assert (output_dir / "package.json").is_file()
    assert (output_dir / "metadata.json").is_file()
    assert (output_dir / ".env.example").is_file()
    assert (output_dir / "server.ts").is_file()
    assert (output_dir / "src" / "index.css").is_file()
    assert (output_dir / "src" / "catalog" / "generatedCatalog.ts").is_file()

    metadata = decode_json((output_dir / "metadata.json").read_text(encoding="utf-8"))
    assert metadata["name"] == "Demo Studio"
    assert metadata["description"] == "Exported studio workspace"

    non_empty_conflict = runner.invoke(
        mcp_group,
        ["export-aistudio", "--output", str(output_dir), "--app-name", "Demo Studio"],
        obj=env,
    )
    assert non_empty_conflict.exit_code == 1
    assert "already exists" in non_empty_conflict.output

    overwrite_dir_result = runner.invoke(
        mcp_group,
        ["export-aistudio", "--output", str(output_dir), "--overwrite"],
        obj=env,
    )
    assert overwrite_dir_result.exit_code == 0, overwrite_dir_result.output


def test_export_aistudio_cli_writes_zip_and_enforces_overwrite(tmp_path: Path) -> None:
    """`litestar mcp export-aistudio` writes a valid .zip archive and rejects overwrites without --overwrite."""
    runner = CliRunner()
    zip_path = tmp_path / "studio-app.zip"
    env = _build_demo_env()

    create_result = runner.invoke(mcp_group, ["export-aistudio", "-o", str(zip_path)], obj=env)
    assert create_result.exit_code == 0, create_result.output
    assert zip_path.is_file()
    with zipfile.ZipFile(zip_path) as archive:
        names = set(archive.namelist())
    assert {"package.json", "metadata.json", ".env.example", "server.ts", "src/catalog/generatedCatalog.ts"} <= names

    conflict_result = runner.invoke(mcp_group, ["export-aistudio", "-o", str(zip_path)], obj=env)
    assert conflict_result.exit_code == 1
    assert "already exists" in conflict_result.output

    overwrite_result = runner.invoke(
        mcp_group,
        ["export-aistudio", "-o", str(zip_path), "--format", "zip", "--overwrite"],
        obj=env,
    )
    assert overwrite_result.exit_code == 0, overwrite_result.output


def test_export_aistudio_cli_converts_export_errors_to_click_exception(tmp_path: Path) -> None:
    """`litestar mcp export-aistudio` exits 1 with a Click error when exporting to an invalid target."""
    runner = CliRunner()
    existing_dir = tmp_path / "existing-dir"
    existing_dir.mkdir()
    env = _build_demo_env()

    result = runner.invoke(
        mcp_group,
        ["export-aistudio", "-o", str(existing_dir), "--format", "zip"],
        obj=env,
    )
    assert result.exit_code == 1
    assert "Error" in result.output
    assert "Output path exists" in result.output


@pytest.mark.parametrize(
    ("symbol_name", "expected_object"),
    [
        ("A2UI_EXTENSION", a2ui_mod.A2UI_EXTENSION),
        ("A2UI_MIME_TYPE", a2ui_mod.A2UI_MIME_TYPE),
        ("A2UIConfig", a2ui_mod.A2UIConfig),
        ("a2ui_tool_meta", a2ui_mod.a2ui_tool_meta),
        ("a2ui_tool_result", a2ui_mod.a2ui_tool_result),
        ("UISurface", builder_mod.UISurface),
        ("export_aistudio_project", aistudio_mod.export_aistudio_project),
    ],
)
def test_root_package_exposes_a2ui_and_aistudio_symbols(symbol_name: str, expected_object: object) -> None:
    """Root `litestar_mcp` exposes eager A2UI exports and lazy UI/AI Studio exports in __all__ and dir()."""
    assert symbol_name in litestar_mcp.__all__
    assert symbol_name in dir(litestar_mcp)
    assert getattr(litestar_mcp, symbol_name) is expected_object
    assert A2UI_EXTENSION == a2ui_mod.A2UI_EXTENSION
    assert A2UI_MIME_TYPE == a2ui_mod.A2UI_MIME_TYPE
    assert A2UIConfig is a2ui_mod.A2UIConfig
    assert a2ui_tool_meta is a2ui_mod.a2ui_tool_meta
    assert a2ui_tool_result is a2ui_mod.a2ui_tool_result
    assert UISurface is builder_mod.UISurface
    assert export_aistudio_project is aistudio_mod.export_aistudio_project


@pytest.mark.parametrize(
    "symbol_name",
    [
        *a2ui_mod.__all__,
        *builder_mod.__all__,
        *aistudio_mod.__all__,
    ],
)
def test_ui_package_exposes_all_a2ui_builder_and_aistudio_symbols(symbol_name: str) -> None:
    """`litestar_mcp.mcp.ui` exposes all symbols from a2ui, builder, and aistudio cleanly."""
    assert symbol_name in ui_pkg.__all__
    assert symbol_name in dir(ui_pkg)
    assert getattr(ui_pkg, symbol_name) is not None
