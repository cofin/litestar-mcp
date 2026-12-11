"""Tests for MCPConfig A2UI configuration and dual-namespace tool visibility."""

from typing import Any, get_type_hints

import pytest
from litestar import Litestar, get

from litestar_mcp import LitestarMCP
from litestar_mcp.agent.bridges.mcp import mcp_to_tools
from litestar_mcp.mcp import config as mcp_config_module
from litestar_mcp.mcp.config import (
    A2UI_EXTENSION,
    A2UI_MIME_TYPE,
    A2UIConfig,
    MCPConfig,
    normalize_a2ui_config,
)
from litestar_mcp.mcp.registry import is_model_visible_tool_meta


def test_mcp_config_reexports_a2ui_symbols() -> None:
    """Verify A2UI constants, config, and normalizer are exported from `litestar_mcp.mcp.config`."""
    assert A2UI_EXTENSION == "org.a2ui/ui"
    assert A2UI_MIME_TYPE == "application/a2ui+json"
    assert "A2UI_EXTENSION" in mcp_config_module.__all__
    assert "A2UI_MIME_TYPE" in mcp_config_module.__all__
    assert "A2UIConfig" in mcp_config_module.__all__
    assert "normalize_a2ui_config" in mcp_config_module.__all__
    hints = get_type_hints(MCPConfig)
    assert "A2UIConfig" in str(hints["a2ui"])


@pytest.mark.parametrize(
    ("raw_a2ui", "expected_config"),
    [
        (None, None),
        (True, A2UIConfig(enabled=True)),
        (False, A2UIConfig(enabled=False)),
    ],
    ids=["none_auto", "bool_true", "bool_false"],
)
def test_mcp_config_a2ui_normalization(
    raw_a2ui: "bool | A2UIConfig | None",
    expected_config: "A2UIConfig | None",
) -> None:
    """Validate `MCPConfig.a2ui` and `MCPConfig.a2ui_config` across `None`, `True`, and `False`."""
    cfg = MCPConfig(a2ui=raw_a2ui)
    assert cfg.a2ui is raw_a2ui
    assert cfg.a2ui_config == expected_config
    assert normalize_a2ui_config(raw_a2ui) == expected_config


def test_mcp_config_preserves_explicit_a2ui_config_instance() -> None:
    """Preserve explicit `A2UIConfig` instances verbatim on both `a2ui` and `a2ui_config`."""
    custom = A2UIConfig(
        enabled=True,
        supported_catalog_ids=("https://example.com/catalog.json",),
        accepts_inline_catalogs=True,
        supported_versions=("1.0",),
    )
    cfg = MCPConfig(a2ui=custom)
    assert cfg.a2ui is custom
    assert cfg.a2ui_config is custom


@pytest.mark.parametrize(
    "invalid_a2ui",
    ["yes", "invalid", 123, {"enabled": True}],
    ids=["str_yes", "str_invalid", "int", "dict"],
)
def test_mcp_config_rejects_invalid_a2ui_types(invalid_a2ui: Any) -> None:
    """Fail fast with `TypeError` during `MCPConfig.__post_init__` on invalid `a2ui` values."""
    with pytest.raises(TypeError, match="a2ui"):
        MCPConfig(a2ui=invalid_a2ui)


@pytest.mark.parametrize(
    ("meta", "include_app_only", "expected"),
    [
        (None, False, True),
        ({}, False, True),
        ({"ui": {"visibility": ["app"]}}, False, False),
        ({"ui": {"visibility": ["app"]}}, True, True),
        ({"ui": {"visibility": ["model", "app"]}}, False, True),
        ({"ui": {"visibility": "model"}}, False, True),
        ({"ui": {"visibility": "app"}}, False, False),
        ({A2UI_EXTENSION: {"visibility": ["app"]}}, False, False),
        ({A2UI_EXTENSION: {"visibility": ["app"]}}, True, True),
        ({A2UI_EXTENSION: {"visibility": ["model"]}}, False, True),
        ({A2UI_EXTENSION: {"visibility": ["model", "app"]}}, False, True),
        ({A2UI_EXTENSION: {"visibility": "app"}}, False, False),
        ({A2UI_EXTENSION: {"visibility": "model"}}, False, True),
        (
            {
                A2UI_EXTENSION: {"resourceUri": "a2ui://surface/main"},
                "ui": {"resourceUri": "ui://panel/main"},
            },
            False,
            True,
        ),
        (
            {
                A2UI_EXTENSION: {"visibility": ["model", "app"]},
                "ui": {"visibility": ["app"]},
            },
            False,
            False,
        ),
        (
            {
                A2UI_EXTENSION: {"visibility": ["model", "app"]},
                "ui": {"visibility": ["app"]},
            },
            True,
            True,
        ),
        (
            {
                A2UI_EXTENSION: {"visibility": ["app"]},
                "ui": {"visibility": ["model", "app"]},
            },
            False,
            False,
        ),
        (
            {
                A2UI_EXTENSION: {"visibility": ["app"]},
                "ui": {"visibility": ["model", "app"]},
            },
            True,
            True,
        ),
        ({A2UI_EXTENSION: {"visibility": 123}}, False, False),
        ({"ui": {"visibility": 123}}, False, False),
        ({A2UI_EXTENSION: {"visibility": b"model"}}, False, False),
        ({A2UI_EXTENSION: {"visibility": bytearray(b"model")}}, False, False),
        ({A2UI_EXTENSION: {"visibility": 123}}, True, True),
        ({A2UI_EXTENSION: {"visibility": None}}, False, True),
        ({A2UI_EXTENSION: "not-a-mapping"}, False, True),
    ],
    ids=[
        "none",
        "empty",
        "sep1865_app_only_hidden",
        "sep1865_app_only_included",
        "sep1865_model_and_app",
        "sep1865_str_model",
        "sep1865_str_app",
        "a2ui_app_only_hidden",
        "a2ui_app_only_included",
        "a2ui_model_list",
        "a2ui_model_and_app",
        "a2ui_str_app",
        "a2ui_str_model",
        "dual_without_visibility",
        "dual_sep1865_app_only_hidden",
        "dual_sep1865_app_only_included",
        "dual_a2ui_app_only_hidden",
        "dual_a2ui_app_only_included",
        "a2ui_malformed_int",
        "sep1865_malformed_int",
        "a2ui_malformed_bytes",
        "a2ui_malformed_bytearray",
        "a2ui_malformed_included",
        "a2ui_none_visibility",
        "a2ui_non_mapping_namespace",
    ],
)
def test_is_model_visible_tool_meta_dual_namespace(
    meta: "dict[str, Any] | None",
    include_app_only: bool,
    expected: bool,
) -> None:
    """Enforce fail-closed model visibility across both `ui` and `org.a2ui/ui` namespaces."""
    assert is_model_visible_tool_meta(meta, include_app_only=include_app_only) is expected


@pytest.mark.parametrize(
    ("include_app_only", "expected_names"),
    [
        (False, {"visible_tool"}),
        (True, {"visible_tool", "a2ui_app_tool"}),
    ],
    ids=["exclude_app_only", "include_app_only"],
)
def test_mcp_to_tools_filters_a2ui_app_only_tools(
    include_app_only: bool,
    expected_names: set[str],
) -> None:
    """Verify `mcp_to_tools` filters `_meta['org.a2ui/ui']['visibility'] == ['app']` tools via `is_model_visible_tool_meta`."""

    @get(
        "/visible",
        opt={
            "mcp_tool": "visible_tool",
            "mcp_tool_meta": {A2UI_EXTENSION: {"resourceUri": "a2ui://visible", "visibility": ["model", "app"]}},
        },
        sync_to_thread=False,
    )
    def visible_handler() -> dict[str, str]:
        return {"status": "ok"}

    @get(
        "/app-only",
        opt={
            "mcp_tool": "a2ui_app_tool",
            "mcp_tool_meta": {A2UI_EXTENSION: {"resourceUri": "a2ui://app", "visibility": ["app"]}},
        },
        sync_to_thread=False,
    )
    def app_only_handler() -> dict[str, str]:
        return {"status": "app"}

    plugin = LitestarMCP(MCPConfig())
    Litestar(route_handlers=[visible_handler, app_only_handler], plugins=[plugin])
    remote_client_tools = [
        {
            "name": "visible_tool",
            "description": "Visible",
            "inputSchema": {"type": "object", "properties": {}},
            "_meta": {A2UI_EXTENSION: {"resourceUri": "a2ui://visible", "visibility": ["model", "app"]}},
        },
        {
            "name": "a2ui_app_tool",
            "description": "App only",
            "inputSchema": {"type": "object", "properties": {}},
            "_meta": {A2UI_EXTENSION: {"resourceUri": "a2ui://app", "visibility": ["app"]}},
        },
    ]

    class _StubRemoteClient:
        async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
            return {"name": name, "arguments": arguments}

    local_names = {tool.name for tool in mcp_to_tools(plugin, include_app_only=include_app_only)}
    remote_names = {
        tool.name
        for tool in mcp_to_tools(_StubRemoteClient(), tools=remote_client_tools, include_app_only=include_app_only)
    }
    assert local_names == expected_names
    assert remote_names == expected_names
