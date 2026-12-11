"""Unit tests for schema-derived mock generation and Google AI Studio Build templates."""

import ipaddress
import json
import uuid
from typing import Any

import msgspec
import pytest

from litestar_mcp.mcp.ui._aistudio_templates import (
    build_tool_mocks,
    generate_mock_value_from_schema,
    render_aistudio_project_files,
)


class _DummySurfaceLink(msgspec.Struct, frozen=True, kw_only=True):
    surface_id: str
    tool_name: str | None = None
    a2ui_uri: str | None = None
    mcp_app_uri: str | None = None
    structured_content_surface_id: str | None = None


def _sample_project_inputs() -> dict[str, Any]:
    return {
        "app_name": "Orders & Analytics Studio <v1>",
        "description": "Interactive MCP workbench for order summaries.",
        "base_path": "/mcp",
        "tools": [
            {
                "name": "list_orders",
                "description": "List recent customer orders.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "customer_email": {"type": "string", "format": "email"},
                        "limit": {"type": "integer", "minimum": 5, "maximum": 50},
                    },
                },
                "outputSchema": {
                    "type": "object",
                    "properties": {
                        "orders": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string", "format": "uuid"},
                                    "total": {"type": "number", "minimum": 10.0},
                                },
                            },
                        },
                    },
                },
            },
        ],
        "resources": [
            {
                "uri": "a2ui://orders/dashboard",
                "name": "Orders Dashboard",
                "description": "Declarative A2UI orders dashboard",
                "mimeType": "application/a2ui+json",
            },
            {
                "uri": "ui://orders/fallback",
                "name": "Orders Fallback",
                "description": "HTML fallback surface",
                "mimeType": "text/html;profile=mcp-app",
            },
        ],
        "prompts": [
            {
                "name": "summarize_orders",
                "description": "Summarize customer orders",
                "arguments": [{"name": "customer_email", "required": True}],
            },
        ],
        "skills": [
            {
                "name": "order-triage",
                "description": "Guide order troubleshooting",
                "uri": "skill://order-triage/SKILL.md",
            },
        ],
        "surfaces": [
            _DummySurfaceLink(
                surface_id="orders-dashboard",
                tool_name="list_orders",
                a2ui_uri="a2ui://orders/dashboard",
                mcp_app_uri="ui://orders/fallback",
                structured_content_surface_id="orders-dashboard",
            ),
        ],
    }


@pytest.mark.parametrize(
    ("schema", "seed_key", "expected"),
    [
        ({"type": "string", "format": "date-time"}, "created_at", "2026-01-15T10:30:00Z"),
        ({"type": "string", "format": "date"}, "birth_date", "2026-01-15"),
        ({"type": "string", "format": "email"}, "contact", "contact@example.com"),
        ({"type": "string", "format": "uri"}, "homepage", "https://example.com/homepage"),
        ({"type": "string"}, "Title Key", "sample_title-key"),
        ({"type": "string", "enum": ["pending", "paid"]}, "status", "pending"),
        ({"type": "string", "const": "fixed-token"}, "mode", "fixed-token"),
        ({"type": "integer", "default": 42}, "count", 42),
        ({"type": "string", "examples": ["example-a", "example-b"]}, "tag", "example-a"),
        ({"type": "integer"}, "qty", 1),
        ({"type": "integer", "minimum": 10, "maximum": 20}, "qty", 10),
        ({"type": "integer", "minimum": -10, "maximum": -5}, "offset", -5),
        ({"type": "number"}, "price", 12.5),
        ({"type": "number", "minimum": 25.0, "maximum": 50.0}, "price", 25.0),
        ({"type": "number", "minimum": 1.0, "maximum": 5.0}, "rating", 5.0),
        ({"type": "boolean"}, "active", True),
        ({"type": "null"}, "empty", None),
        ({"anyOf": [{"type": "null"}, {"type": "string", "format": "date"}]}, "shipped_at", "2026-01-15"),
        ({"oneOf": [{"type": "integer", "minimum": 7}, {"type": "null"}]}, "days", 7),
        ({"type": "object"}, "empty_obj", {}),
        (
            {
                "type": "object",
                "properties": {
                    "b": {"type": "integer"},
                    "a": {"type": "boolean"},
                },
            },
            "pair",
            {"a": True, "b": 1},
        ),
        (
            {
                "type": "array",
                "items": {"type": "string"},
            },
            "tag",
            ["sample_tag-0", "sample_tag-1"],
        ),
        (
            {
                "type": "array",
                "minItems": 5,
                "items": {"type": "integer"},
            },
            "num",
            [1, 1, 1],
        ),
        (
            {
                "type": "array",
                "maxItems": 1,
                "items": {"type": "boolean"},
            },
            "flag",
            [True],
        ),
        (
            {
                "$defs": {
                    "Address": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                    },
                },
                "type": "object",
                "properties": {
                    "billing": {"$ref": "#/$defs/Address"},
                    "shipping": {"$ref": "#/$defs/Address"},
                },
            },
            "customer",
            {"billing": {"city": "sample_city"}, "shipping": {"city": "sample_city"}},
        ),
        (
            {
                "$defs": {
                    "Node": {
                        "type": "object",
                        "properties": {
                            "label": {"type": "string"},
                            "next": {"$ref": "#/$defs/Node"},
                        },
                    },
                },
                "$ref": "#/$defs/Node",
            },
            "node",
            {"label": "sample_label", "next": {}},
        ),
    ],
)
def test_generate_mock_value_from_schema_cases(schema: dict[str, Any], seed_key: str, expected: Any) -> None:
    result = generate_mock_value_from_schema(schema, seed_key=seed_key)
    assert result == expected


def test_generate_mock_value_uuid_is_rfc4122_and_repeatable() -> None:
    schema = {"type": "string", "format": "uuid"}
    first = generate_mock_value_from_schema(schema, seed_key="order_id")
    second = generate_mock_value_from_schema(schema, seed_key="order_id")
    assert first == second
    parsed = uuid.UUID(first)
    assert parsed.version == 5
    assert parsed.variant == uuid.RFC_4122


def test_generate_mock_value_respects_max_depth() -> None:
    schema = {
        "type": "object",
        "properties": {
            "nested": {
                "type": "object",
                "properties": {
                    "leaf": {"type": "string"},
                },
            },
        },
    }
    assert generate_mock_value_from_schema(schema, max_depth=0) == {"nested": {}}
    assert generate_mock_value_from_schema(schema, max_depth=1) == {"nested": {"leaf": None}}


def test_build_tool_mocks_and_render_are_repeatable() -> None:
    inputs = _sample_project_inputs()
    mocks_a = build_tool_mocks(inputs["tools"])
    mocks_b = build_tool_mocks(inputs["tools"])
    assert mocks_a == mocks_b
    assert mocks_a["list_orders"]["sampleArguments"] == {
        "customer_email": "customer-email@example.com",
        "limit": 5,
    }
    assert mocks_a["list_orders"]["mockResult"]["isError"] is False
    assert isinstance(mocks_a["list_orders"]["mockResult"]["structuredContent"]["orders"], list)

    no_output_mocks = build_tool_mocks([{"name": "ping", "inputSchema": {"type": "object"}}])
    assert no_output_mocks["ping"]["mockResult"]["structuredContent"] == {
        "tool": "ping",
        "status": "ok",
        "mode": "mock",
    }

    files_a = render_aistudio_project_files(**inputs)
    files_b = render_aistudio_project_files(**inputs)
    assert files_a == files_b


@pytest.mark.parametrize(
    ("app_name", "expected_pkg_name", "expected_escaped_title"),
    [
        ("Orders & Analytics Studio <v1>", "orders-analytics-studio-v1", "Orders &amp; Analytics Studio &lt;v1&gt;"),
        ("My Uppercase App!", "my-uppercase-app", "My Uppercase App!"),
        ("---***---", "litestar-mcp-studio-app", "---***---"),
    ],
)
def test_render_aistudio_app_name_sanitization_and_escaping(
    app_name: str,
    expected_pkg_name: str,
    expected_escaped_title: str,
) -> None:
    inputs = _sample_project_inputs()
    inputs["app_name"] = app_name
    files = render_aistudio_project_files(**inputs)

    pkg = json.loads(files["package.json"])
    assert pkg["name"] == expected_pkg_name

    metadata = json.loads(files["metadata.json"])
    assert metadata["name"] == app_name
    assert metadata["description"] == inputs["description"]
    assert metadata["requestFramePermissions"] == []

    assert f"<title>{expected_escaped_title}</title>" in files["index.html"]
    assert 'src="/src/main.tsx"' in files["index.html"]


def test_render_aistudio_runtime_and_proxy_compliance() -> None:
    files = render_aistudio_project_files(**_sample_project_inputs())

    expected_bind_host = str(ipaddress.IPv4Address(0))
    pkg = json.loads(files["package.json"])
    assert pkg["engines"]["node"] == ">=22.0.0"
    assert expected_bind_host in pkg["scripts"]["preview"]
    assert "3000" in pkg["scripts"]["preview"]
    assert {"express", "lucide-react", "react", "react-dom"}.issubset(pkg["dependencies"].keys())
    assert {
        "@tailwindcss/vite",
        "@types/express",
        "@types/node",
        "@types/react",
        "@types/react-dom",
        "@vitejs/plugin-react",
        "tailwindcss",
        "tsx",
        "typescript",
        "vite",
    }.issubset(pkg["devDependencies"].keys())

    assert files[".env.example"].splitlines() == [
        "MCP_SERVER_URL=",
        "MCP_BEARER_TOKEN=",
        "GEMINI_API_KEY=",
    ]
    assert '@import "tailwindcss";' in files["src/index.css"]
    assert expected_bind_host in files["vite.config.ts"]
    assert "3000" in files["vite.config.ts"]
    assert "@tailwindcss/vite" in files["vite.config.ts"]

    server_ts = files["server.ts"]
    assert f'"{expected_bind_host}"' in server_ts
    assert "3000" in server_ts
    assert "/api/health" in server_ts
    assert "/api/catalog" in server_ts
    assert "/api/mcp/tools/call" in server_ts
    assert "/api/mcp/resources/read" in server_ts
    assert "/api/mcp/prompts/get" in server_ts
    assert "/api/mcp/skills/list" in server_ts
    assert "2026-07-28" in server_ts
    assert "MCP-Protocol-Version" in server_ts
    assert "Mcp-Method" in server_ts
    assert "Mcp-Name" in server_ts
    assert "org.a2ui/ui" in server_ts
    assert "io.modelcontextprotocol/ui" in server_ts
    assert "MOCK_TOOL_DATA" in server_ts
    assert "MOCK_RESOURCE_DATA" in server_ts

    catalog_ts = files["src/catalog/generatedCatalog.ts"]
    assert "APP_METADATA" in catalog_ts
    assert "MCP_TOOLS" in catalog_ts
    assert "MCP_RESOURCES" in catalog_ts
    assert "MCP_PROMPTS" in catalog_ts
    assert "MCP_SKILLS" in catalog_ts
    assert "UI_SURFACES" in catalog_ts
    assert "a2ui://orders/dashboard" in files["src/mocks/mcpMocks.ts"]
    assert "ui://orders/fallback" in files["src/mocks/mcpMocks.ts"]


@pytest.mark.parametrize(
    "src_path",
    [
        "src/App.tsx",
        "src/main.tsx",
        "src/index.css",
        "src/types/mcp.ts",
        "src/catalog/generatedCatalog.ts",
        "src/mocks/mcpMocks.ts",
        "src/components/A2UISurfaceRenderer.tsx",
        "src/components/ToolWorkbench.tsx",
    ],
)
def test_rendered_src_files_have_no_forbidden_browser_or_secret_patterns(src_path: str) -> None:
    files = render_aistudio_project_files(**_sample_project_inputs())
    content = files[src_path]
    assert "window.alert" not in content
    assert "window.confirm" not in content
    assert "window.open" not in content
    assert "MCP_BEARER_TOKEN" not in content
    assert "GEMINI_API_KEY" not in content
    assert "style={{" not in content


@pytest.mark.parametrize(
    "expected_token",
    [
        "Card",
        "Column",
        "Row",
        "Text",
        "Button",
        "Form",
        "Input",
        "Table",
        "Chart",
        "@path",
        "callMcpTool",
        'sandbox="allow-scripts"',
    ],
)
def test_a2ui_surface_renderer_supports_all_components_and_iframe_sandbox(expected_token: str) -> None:
    files = render_aistudio_project_files(**_sample_project_inputs())
    assert expected_token in files["src/components/A2UISurfaceRenderer.tsx"]


@pytest.mark.parametrize(
    ("file_path", "expected_snippet"),
    [
        ("src/components/A2UISurfaceRenderer.tsx", '"__proto__"'),
        ("src/components/A2UISurfaceRenderer.tsx", '"constructor"'),
        ("src/components/A2UISurfaceRenderer.tsx", '"prototype"'),
        ("src/components/A2UISurfaceRenderer.tsx", "Object.prototype.hasOwnProperty.call"),
        ("src/components/A2UISurfaceRenderer.tsx", 'payload._meta?.["org.a2ui/ui"]'),
        ("src/components/A2UISurfaceRenderer.tsx", "applyA2UIMessages(next, metaMessages)"),
        ("src/components/ToolWorkbench.tsx", 'result._meta?.["org.a2ui/ui"]'),
        ("src/components/ToolWorkbench.tsx", "Array.isArray(metaMessages)"),
    ],
)
def test_aistudio_templates_include_prototype_guards_and_meta_a2ui_messages(
    file_path: str,
    expected_snippet: str,
) -> None:
    files = render_aistudio_project_files(**_sample_project_inputs())
    assert expected_snippet in files[file_path]
