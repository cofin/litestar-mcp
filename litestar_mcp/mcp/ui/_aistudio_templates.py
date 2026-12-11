"""Repeatable JSON Schema 2020-12 mock generator and Google AI Studio Build project templates."""

import copy
import hashlib
import html
import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

from litestar_mcp.core.serialization import format_json, schema_dump

__all__ = (
    "build_tool_mocks",
    "generate_mock_value_from_schema",
    "render_aistudio_project_files",
)

_DEFAULT_PACKAGE_NAME = "litestar-mcp-studio-app"
_MAX_ARRAY_MOCK_ITEMS = 3
_DEFAULT_ARRAY_MOCK_ITEMS = 2
_MAX_NPM_NAME_LENGTH = 214


def _slugify_seed(seed_key: "str") -> "str":
    """Return a deterministic lowercase slug from a property or tool seed key."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", seed_key.lower()).strip("-")
    return cleaned or "value"


def _sanitize_package_name(app_name: "str") -> "str":
    """Convert an arbitrary display name into a valid lowercase npm package name."""
    slug = re.sub(r"[^a-z0-9]+", "-", app_name.lower()).strip("-")
    if not slug:
        return _DEFAULT_PACKAGE_NAME
    if len(slug) > _MAX_NPM_NAME_LENGTH:
        slug = slug[:_MAX_NPM_NAME_LENGTH].rstrip("-")
    return slug or _DEFAULT_PACKAGE_NAME


def _normalize_base_path(base_path: "str") -> "str":
    """Normalize an MCP endpoint base path to start with a leading slash."""
    stripped = base_path.strip()
    if not stripped or stripped == "/":
        return "/mcp" if not stripped else "/"
    return "/" + stripped.strip("/")


def _unescape_pointer_segment(segment: "str") -> "str":
    """Decode RFC 6901 JSON Pointer escape sequences."""
    return segment.replace("~1", "/").replace("~0", "~")


def _walk_pointer(container: "Any", segments: "Sequence[str]") -> "Mapping[str, Any] | None":
    """Traverse a nested mapping along decoded JSON Pointer segments."""
    current: Any = container
    for raw_segment in segments:
        if not isinstance(current, Mapping):
            return None
        segment = _unescape_pointer_segment(raw_segment)
        if segment not in current:
            return None
        current = current[segment]
    return current if isinstance(current, Mapping) else None


def _resolve_json_ref(
    ref: "str",
    root_defs: "Mapping[str, Any]",
    root_schema: "Mapping[str, Any]",
) -> "Mapping[str, Any] | None":
    """Resolve a local JSON Schema `$ref` pointer against `$defs` or root schema."""
    if ref == "#":
        return root_schema
    if not ref.startswith("#/"):
        return None
    parts = ref[2:].split("/")
    if len(parts) > 1 and parts[0] in {"$defs", "definitions"}:
        from_defs = _walk_pointer(root_defs, parts[1:])
        if from_defs is not None:
            return from_defs
    return _walk_pointer(root_schema, parts)


def _is_object_like(
    node: "Mapping[str, Any] | None",
    root_defs: "Mapping[str, Any]",
    root_schema: "Mapping[str, Any]",
    visited: "frozenset[str]" = frozenset(),
) -> "bool":
    """Return True when a schema node describes a JSON object."""
    if not isinstance(node, Mapping):
        return False
    schema_type = node.get("type")
    if schema_type == "object" or "properties" in node:
        return True
    if isinstance(schema_type, Sequence) and not isinstance(schema_type, (str, bytes)):
        return "object" in schema_type
    ref = node.get("$ref")
    if isinstance(ref, str) and ref not in visited:
        target = _resolve_json_ref(ref, root_defs, root_schema)
        return _is_object_like(target, root_defs, root_schema, visited | {ref})
    return False


def _pick_union_branch(variants: "Sequence[Any]") -> "Mapping[str, Any] | None":
    """Select the first non-null schema branch from `anyOf` or `oneOf`."""
    mapping_branches = [branch for branch in variants if isinstance(branch, Mapping)]
    if not mapping_branches:
        return None
    for branch in mapping_branches:
        if branch.get("type") != "null":
            return branch
    return mapping_branches[0]


def _merge_all_of(variants: "Sequence[Any]") -> "dict[str, Any]":
    """Merge `allOf` subschemas into a single combined schema mapping."""
    merged: dict[str, Any] = {}
    merged_props: dict[str, Any] = {}
    for branch in variants:
        if not isinstance(branch, Mapping):
            continue
        for key, value in branch.items():
            if key == "properties" and isinstance(value, Mapping):
                merged_props.update(value)
            elif key != "allOf":
                merged.setdefault(key, value)
    if merged_props:
        merged["properties"] = merged_props
        merged.setdefault("type", "object")
    return merged


def _mock_string_for_format(fmt: "str | None", seed_key: "str") -> "str":
    """Generate a deterministic string matching common JSON Schema string formats."""
    slug = _slugify_seed(seed_key)
    if fmt == "date-time":
        return "2026-01-15T10:30:00Z"
    if fmt == "date":
        return "2026-01-15"
    if fmt == "email":
        return f"{slug}@example.com"
    if fmt == "uri":
        return f"https://example.com/{slug}"
    if fmt == "uuid":
        digest = hashlib.sha256(seed_key.encode("utf-8")).hexdigest()
        return f"{digest[:8]}-{digest[8:12]}-5{digest[13:16]}-8{digest[17:20]}-{digest[20:32]}"
    return f"sample_{slug}"


def _mock_integer(node: "Mapping[str, Any]") -> "int":
    """Generate a deterministic integer bounded by schema min/max constraints."""
    value = 1
    minimum = node.get("minimum")
    exclusive_min = node.get("exclusiveMinimum")
    maximum = node.get("maximum")
    exclusive_max = node.get("exclusiveMaximum")
    if isinstance(minimum, (int, float)) and not isinstance(minimum, bool):
        value = max(value, math.ceil(minimum))
    if isinstance(exclusive_min, (int, float)) and not isinstance(exclusive_min, bool):
        value = max(value, math.floor(exclusive_min) + 1)
    if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
        value = min(value, math.floor(maximum))
    if isinstance(exclusive_max, (int, float)) and not isinstance(exclusive_max, bool):
        value = min(value, math.ceil(exclusive_max) - 1)
    return int(value)


def _mock_number(node: "Mapping[str, Any]") -> "float":
    """Generate a deterministic float bounded by schema min/max constraints."""
    value = 12.5
    minimum = node.get("minimum")
    exclusive_min = node.get("exclusiveMinimum")
    maximum = node.get("maximum")
    exclusive_max = node.get("exclusiveMaximum")
    if isinstance(minimum, (int, float)) and not isinstance(minimum, bool) and value < minimum:
        value = float(minimum)
    if isinstance(exclusive_min, (int, float)) and not isinstance(exclusive_min, bool) and value <= exclusive_min:
        value = float(exclusive_min) + 0.5
    if isinstance(maximum, (int, float)) and not isinstance(maximum, bool) and value > maximum:
        value = float(maximum)
    if isinstance(exclusive_max, (int, float)) and not isinstance(exclusive_max, bool) and value >= exclusive_max:
        value = float(exclusive_max) - 0.5
    return float(value)


def _resolve_array_count(node: "Mapping[str, Any]") -> "int":
    """Determine bounded deterministic item count for an array schema."""
    count = _DEFAULT_ARRAY_MOCK_ITEMS
    min_items = node.get("minItems")
    max_items = node.get("maxItems")
    if isinstance(min_items, int) and not isinstance(min_items, bool) and min_items >= 0:
        count = max(count, min_items)
    count = min(count, _MAX_ARRAY_MOCK_ITEMS)
    if isinstance(max_items, int) and not isinstance(max_items, bool) and max_items >= 0:
        count = min(count, max_items)
    return count


def _resolve_schema_type(node: "Mapping[str, Any]") -> "str | None":
    """Normalize a JSON Schema `type` keyword (string or list of strings)."""
    schema_type = node.get("type")
    if isinstance(schema_type, str):
        return schema_type
    if isinstance(schema_type, Sequence) and not isinstance(schema_type, (str, bytes)):
        candidates = [item for item in schema_type if isinstance(item, str)]
        for item in candidates:
            if item != "null":
                return item
        if candidates:
            return candidates[0]
    if isinstance(node.get("properties"), Mapping):
        return "object"
    if isinstance(node.get("items"), Mapping):
        return "array"
    return None


_UNSET_SENTINEL = object()


def _extract_explicit_mock(node: "Mapping[str, Any]") -> "Any":
    """Return explicit `const`, `default`, `examples[0]`, or `enum[0]`, or `_UNSET_SENTINEL`."""
    if "const" in node:
        return copy.deepcopy(node["const"])
    if "default" in node:
        return copy.deepcopy(node["default"])
    examples = node.get("examples")
    if isinstance(examples, Sequence) and not isinstance(examples, (str, bytes)) and examples:
        return copy.deepcopy(examples[0])
    enum_values = node.get("enum")
    if isinstance(enum_values, Sequence) and not isinstance(enum_values, (str, bytes)) and enum_values:
        return copy.deepcopy(enum_values[0])
    return _UNSET_SENTINEL


def _generate_mock_node(
    node: "Mapping[str, Any] | None",
    *,
    root_defs: "Mapping[str, Any]",
    root_schema: "Mapping[str, Any]",
    seed_key: "str",
    max_depth: "int",
    depth: "int",
    active_refs: "frozenset[str]",
) -> "Any":
    """Recursively produce a repeatable JSON value with cycle and depth protection."""
    if not isinstance(node, Mapping):
        return None
    if depth > max_depth:
        return {} if _is_object_like(node, root_defs, root_schema) else None

    explicit = _extract_explicit_mock(node)
    if explicit is not _UNSET_SENTINEL:
        return explicit

    ref = node.get("$ref")
    if isinstance(ref, str):
        target = _resolve_json_ref(ref, root_defs, root_schema)
        if ref in active_refs or target is None:
            return {} if _is_object_like(target, root_defs, root_schema) else None
        return _generate_mock_node(
            target,
            root_defs=root_defs,
            root_schema=root_schema,
            seed_key=seed_key,
            max_depth=max_depth,
            depth=depth + 1,
            active_refs=active_refs | {ref},
        )

    next_node = _pick_composite_subschema(node)
    if next_node is not None:
        result = _generate_mock_node(
            next_node,
            root_defs=root_defs,
            root_schema=root_schema,
            seed_key=seed_key,
            max_depth=max_depth,
            depth=depth + 1,
            active_refs=active_refs,
        )
    else:
        result = _generate_typed_mock(
            node,
            root_defs=root_defs,
            root_schema=root_schema,
            seed_key=seed_key,
            max_depth=max_depth,
            depth=depth,
            active_refs=active_refs,
        )
    return result


def _pick_composite_subschema(node: "Mapping[str, Any]") -> "Mapping[str, Any] | None":
    """Resolve `anyOf`, `oneOf`, or `allOf` subschemas into a single target node."""
    union_variants = node.get("anyOf") or node.get("oneOf")
    if isinstance(union_variants, Sequence) and not isinstance(union_variants, (str, bytes)):
        chosen = _pick_union_branch(union_variants)
        if chosen is not None:
            return chosen
    all_of_variants = node.get("allOf")
    if isinstance(all_of_variants, Sequence) and not isinstance(all_of_variants, (str, bytes)) and all_of_variants:
        return _merge_all_of(all_of_variants)
    return None


def _generate_typed_mock(
    node: "Mapping[str, Any]",
    *,
    root_defs: "Mapping[str, Any]",
    root_schema: "Mapping[str, Any]",
    seed_key: "str",
    max_depth: "int",
    depth: "int",
    active_refs: "frozenset[str]",
) -> "Any":
    """Dispatch mock generation by normalized JSON Schema `type`."""
    schema_type = _resolve_schema_type(node)
    result: Any = {}
    if schema_type == "object":
        props = node.get("properties")
        if isinstance(props, Mapping) and props:
            result = {
                str(prop_name): _generate_mock_node(
                    prop_schema if isinstance(prop_schema, Mapping) else None,
                    root_defs=root_defs,
                    root_schema=root_schema,
                    seed_key=str(prop_name),
                    max_depth=max_depth,
                    depth=depth + 1,
                    active_refs=active_refs,
                )
                for prop_name, prop_schema in sorted(props.items(), key=lambda item: str(item[0]))
            }
    elif schema_type == "array":
        item_schema = node.get("items")
        count = _resolve_array_count(node)
        if not isinstance(item_schema, Mapping):
            result = [f"item_{idx}" for idx in range(count)]
        else:
            result = [
                _generate_mock_node(
                    item_schema,
                    root_defs=root_defs,
                    root_schema=root_schema,
                    seed_key=f"{seed_key}_{idx}",
                    max_depth=max_depth,
                    depth=depth + 1,
                    active_refs=active_refs,
                )
                for idx in range(count)
            ]
    elif schema_type == "string":
        fmt = node.get("format")
        result = _mock_string_for_format(fmt if isinstance(fmt, str) else None, seed_key)
    elif schema_type == "integer":
        result = _mock_integer(node)
    elif schema_type == "number":
        result = _mock_number(node)
    elif schema_type == "boolean":
        result = True
    elif schema_type == "null":
        result = None
    return result


def generate_mock_value_from_schema(
    schema: "Mapping[str, Any] | None",
    *,
    root_defs: "Mapping[str, Any] | None" = None,
    seed_key: "str" = "value",
    max_depth: "int" = 6,
) -> "Any":
    """Generate a repeatable mock JSON value conforming to a JSON Schema 2020-12 node.

    Args:
        schema: JSON Schema 2020-12 mapping node, or `None`.
        root_defs: Optional root `$defs`/`definitions` map for `$ref` resolution.
        seed_key: Deterministic seed name used for string/UUID/array synthesis.
        max_depth: Maximum recursion depth before terminating nested structures.

    Returns:
        Deterministic JSON-compatible Python value matching `schema`.
    """
    if schema is None:
        return None
    if not schema:
        return {}
    defs_source = root_defs if root_defs is not None else schema.get("$defs") or schema.get("definitions")
    resolved_defs = defs_source if isinstance(defs_source, Mapping) else {}
    return _generate_mock_node(
        schema,
        root_defs=resolved_defs,
        root_schema=schema,
        seed_key=seed_key,
        max_depth=max_depth,
        depth=0,
        active_refs=frozenset(),
    )


def build_tool_mocks(tools: "Sequence[Mapping[str, Any]]") -> "dict[str, dict[str, Any]]":
    """Build repeatable sample inputs and mock responses for each discovered MCP tool.

    Args:
        tools: Sequence of MCP tool descriptor mappings.

    Returns:
        Mapping of tool name to `sampleArguments` and `mockResult` payloads.
    """
    mocks: dict[str, dict[str, Any]] = {}
    for tool in tools:
        tool_name = str(tool.get("name") or "tool")
        raw_input_schema = tool.get("inputSchema")
        input_schema = raw_input_schema if isinstance(raw_input_schema, Mapping) else None
        sample_args = generate_mock_value_from_schema(input_schema, seed_key=tool_name) if input_schema else {}
        if not isinstance(sample_args, dict):
            sample_args = {}

        raw_output_schema = tool.get("outputSchema")
        output_schema = raw_output_schema if isinstance(raw_output_schema, Mapping) and raw_output_schema else None
        if output_schema is not None:
            mock_output = generate_mock_value_from_schema(output_schema, seed_key=tool_name)
        else:
            mock_output = {"tool": tool_name, "status": "ok", "mode": "mock"}

        mocks[tool_name] = {
            "sampleArguments": sample_args,
            "mockResult": {
                "content": [{"type": "text", "text": format_json(mock_output)}],
                "structuredContent": mock_output,
                "isError": False,
            },
        }
    return mocks


def _normalize_surface_link(surface: "Any") -> "dict[str, Any]":
    """Normalize a surface descriptor mapping or struct into camelCase wire keys."""
    raw = schema_dump(surface)
    if not isinstance(raw, Mapping):
        return {
            "surfaceId": str(surface),
            "toolName": None,
            "a2uiUri": None,
            "mcpAppUri": None,
            "structuredContentSurfaceId": None,
        }
    return {
        "surfaceId": raw.get("surfaceId") if "surfaceId" in raw else raw.get("surface_id"),
        "toolName": raw.get("toolName") if "toolName" in raw else raw.get("tool_name"),
        "a2uiUri": raw.get("a2uiUri") if "a2uiUri" in raw else raw.get("a2ui_uri"),
        "mcpAppUri": raw.get("mcpAppUri") if "mcpAppUri" in raw else raw.get("mcp_app_uri"),
        "structuredContentSurfaceId": (
            raw.get("structuredContentSurfaceId")
            if "structuredContentSurfaceId" in raw
            else raw.get("structured_content_surface_id")
        ),
    }


def _build_resource_mocks(resources: "Sequence[Mapping[str, Any]]") -> "dict[str, dict[str, Any]]":
    """Generate deterministic mock `resources/read` envelopes for static resources."""
    resource_mocks: dict[str, dict[str, Any]] = {}
    for resource in resources:
        uri = resource.get("uri")
        if not isinstance(uri, str) or not uri:
            continue
        name = str(resource.get("name") or uri)
        description = str(resource.get("description") or f"Mock resource for {name}.")
        mime_type = str(resource.get("mimeType") or "text/plain")
        if mime_type == "application/a2ui+json" or uri.startswith("a2ui://"):
            surface_id = _sanitize_package_name(name)
            mock_messages = [
                {
                    "version": "1.0",
                    "createSurface": {
                        "surfaceId": surface_id,
                        "catalogId": "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json",
                        "sendDataModel": False,
                    },
                },
                {
                    "version": "1.0",
                    "updateComponents": {
                        "surfaceId": surface_id,
                        "components": [
                            {
                                "id": f"{surface_id}-card",
                                "component": "Card",
                                "title": name,
                                "subtitle": uri,
                                "children": [f"{surface_id}-desc"],
                            },
                            {
                                "id": f"{surface_id}-desc",
                                "component": "Text",
                                "text": description,
                                "variant": "body",
                            },
                        ],
                    },
                },
            ]
            text = format_json(mock_messages)
        elif "html" in mime_type or uri.startswith("ui://"):
            escaped_title = html.escape(name, quote=True)
            escaped_desc = html.escape(description, quote=True)
            escaped_uri = html.escape(uri, quote=True)
            text = (
                "<!doctype html>\n"
                '<html lang="en">\n'
                "  <head>\n"
                '    <meta charset="UTF-8" />\n'
                f"    <title>{escaped_title}</title>\n"
                "  </head>\n"
                "  <body>\n"
                "    <main>\n"
                f"      <h1>{escaped_title}</h1>\n"
                f"      <p>{escaped_desc}</p>\n"
                f"      <p><code>{escaped_uri}</code></p>\n"
                "    </main>\n"
                "  </body>\n"
                "</html>\n"
            )
        elif "json" in mime_type:
            text = format_json({"uri": uri, "name": name, "description": description, "mode": "mock"})
        else:
            text = f"{name}: {description}"
        resource_mocks[uri] = {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": mime_type,
                    "text": text,
                }
            ]
        }
    return resource_mocks


def _render_package_json(package_name: "str") -> "str":
    """Render `package.json` targeting Node 22 and port 3000."""
    payload = {
        "name": package_name,
        "private": True,
        "version": "0.1.0",
        "type": "module",
        "engines": {"node": ">=22.0.0"},
        "scripts": {
            "dev": "tsx server.ts",
            "build": "vite build",
            "preview": "vite preview --host 0.0.0.0 --port 3000",
            "start": "NODE_ENV=production tsx server.ts",
            "typecheck": "tsc --noEmit",
        },
        "dependencies": {
            "express": "^4.21.2",
            "lucide-react": "^0.475.0",
            "react": "^19.0.0",
            "react-dom": "^19.0.0",
        },
        "devDependencies": {
            "@tailwindcss/vite": "^4.0.0",
            "@types/express": "^5.0.0",
            "@types/node": "^22.10.0",
            "@types/react": "^19.0.0",
            "@types/react-dom": "^19.0.0",
            "@vitejs/plugin-react": "^4.3.4",
            "tailwindcss": "^4.0.0",
            "tsx": "^4.19.2",
            "typescript": "^5.7.2",
            "vite": "^6.0.0",
        },
    }
    return format_json(payload) + "\n"


def _render_metadata_json(app_name: "str", description: "str") -> "str":
    """Render `metadata.json` for Google AI Studio Build."""
    payload = {
        "name": app_name,
        "description": description,
        "requestFramePermissions": [],
    }
    return format_json(payload) + "\n"


def _render_env_example() -> "str":
    """Render `.env.example` with strictly empty secret placeholders."""
    return "MCP_SERVER_URL=\nMCP_BEARER_TOKEN=\nGEMINI_API_KEY=\n"


def _render_index_html(app_name: "str", description: "str") -> "str":
    """Render root `index.html` with escaped title and description."""
    escaped_title = html.escape(app_name, quote=True)
    escaped_description = html.escape(description, quote=True)
    return (
        "<!doctype html>\n"
        '<html lang="en">\n'
        "  <head>\n"
        '    <meta charset="UTF-8" />\n'
        '    <meta name="viewport" content="width=device-width, initial-scale=1.0" />\n'
        f'    <meta name="description" content="{escaped_description}" />\n'
        f"    <title>{escaped_title}</title>\n"
        "  </head>\n"
        '  <body class="bg-slate-950 text-slate-100 antialiased">\n'
        '    <div id="root"></div>\n'
        '    <script type="module" src="/src/main.tsx"></script>\n'
        "  </body>\n"
        "</html>\n"
    )


def _render_tsconfig_json() -> "str":
    """Render strict `tsconfig.json` targeting ES2022 and React JSX."""
    payload = {
        "compilerOptions": {
            "target": "ES2022",
            "useDefineForClassFields": True,
            "lib": ["ES2022", "DOM", "DOM.Iterable"],
            "module": "ESNext",
            "skipLibCheck": True,
            "moduleResolution": "bundler",
            "allowImportingTsExtensions": True,
            "isolatedModules": True,
            "moduleDetection": "force",
            "noEmit": True,
            "jsx": "react-jsx",
            "strict": True,
            "noUnusedLocals": True,
            "noUnusedParameters": True,
            "noFallthroughCasesInSwitch": True,
        },
        "include": ["src", "server.ts", "vite.config.ts"],
    }
    return format_json(payload) + "\n"


def _render_vite_config_ts() -> "str":
    """Render `vite.config.ts` with React and Tailwind v4 plugins."""
    return (
        'import tailwindcss from "@tailwindcss/vite";\n'
        'import react from "@vitejs/plugin-react";\n'
        'import { defineConfig } from "vite";\n\n'
        "export default defineConfig({\n"
        "  plugins: [react(), tailwindcss()],\n"
        "  server: {\n"
        '    host: "0.0.0.0",\n'
        "    port: 3000,\n"
        "  },\n"
        "});\n"
    )


def _render_index_css() -> "str":
    """Render Tailwind CSS v4 global stylesheet."""
    return '@import "tailwindcss";\n'


def _render_server_ts(base_path: "str") -> "str":
    """Render Express + Vite middleware proxy and zero-backend mock server."""
    template = """import path from "node:path";
import { fileURLToPath } from "node:url";
import express from "express";
import type { Request, Response } from "express";
import { createServer as createViteServer } from "vite";
import {
  APP_METADATA,
  MCP_PROMPTS,
  MCP_RESOURCES,
  MCP_SKILLS,
  MCP_TOOLS,
  UI_SURFACES,
} from "./src/catalog/generatedCatalog";
import { MOCK_RESOURCE_DATA, MOCK_TOOL_DATA } from "./src/mocks/mcpMocks";

const BASE_PATH = __BASE_PATH_LITERAL__;
const MCP_PROTOCOL_VERSION = "2026-07-28";
const METHODS_WITH_MCP_NAME = new Set(["tools/call", "resources/read", "prompts/get"]);

const CLIENT_CAPABILITIES_META = {
  extensions: {
    "org.a2ui/ui": {
      supportedCatalogIds: [
        "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json",
        "https://a2ui.org/specification/v1_0/catalogs/mcp/catalog.json",
      ],
    },
    "io.modelcontextprotocol/ui": {
      mimeTypes: ["text/html;profile=mcp-app", "application/a2ui+json"],
    },
  },
};

function getMcpServerUrl(): string {
  return (process.env.MCP_SERVER_URL ?? "").trim();
}

function resolveMcpEndpointUrl(rawUrl: string): string {
  const parsed = new URL(rawUrl);
  if (parsed.pathname === "/") {
    parsed.pathname = BASE_PATH;
  }
  return parsed.toString();
}

function parseSseJsonRpc(rawText: string): Record<string, unknown> {
  const frames = rawText.split(/\\r?\\n\\r?\\n/);
  let lastPayload: Record<string, unknown> | null = null;
  for (const frame of frames) {
    const dataLines = frame
      .split(/\\r?\\n/)
      .filter((line) => line.startsWith("data:"))
      .map((line) => line.slice(5).trimStart());
    if (dataLines.length === 0) {
      continue;
    }
    const joined = dataLines.join("\\n");
    if (!joined || joined === "[DONE]") {
      continue;
    }
    lastPayload = JSON.parse(joined) as Record<string, unknown>;
  }
  if (lastPayload === null) {
    throw new Error("Upstream SSE response contained no JSON-RPC payload");
  }
  return lastPayload;
}

async function forwardMcpRequest(
  method: string,
  params: Record<string, unknown>,
  mcpName?: string,
  dataModel?: unknown,
): Promise<unknown> {
  const serverUrl = getMcpServerUrl();
  const endpointUrl = resolveMcpEndpointUrl(serverUrl);
  const meta: Record<string, unknown> = {
    "io.modelcontextprotocol/protocolVersion": MCP_PROTOCOL_VERSION,
    "io.modelcontextprotocol/clientCapabilities": CLIENT_CAPABILITIES_META,
  };
  if (dataModel !== undefined) {
    meta["org.a2ui/rendererDataModel"] = dataModel;
  }

  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "application/json, text/event-stream",
    "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
    "Mcp-Method": method,
  };
  if (mcpName && METHODS_WITH_MCP_NAME.has(method)) {
    headers["Mcp-Name"] = mcpName;
  }
  const bearerToken = (process.env.MCP_BEARER_TOKEN ?? "").trim();
  if (bearerToken) {
    headers.Authorization = `Bearer ${bearerToken}`;
  }

  const rpcPayload = {
    jsonrpc: "2.0",
    id: `${method}-${Date.now()}`,
    method,
    params: {
      ...params,
      _meta: meta,
    },
  };

  const upstream = await fetch(endpointUrl, {
    method: "POST",
    headers,
    body: JSON.stringify(rpcPayload),
  });
  const contentType = upstream.headers.get("content-type") ?? "";
  const bodyText = await upstream.text();
  if (!upstream.ok) {
    throw new Error(`Upstream MCP error (${upstream.status}): ${bodyText}`);
  }
  const rpcResponse = contentType.includes("text/event-stream")
    ? parseSseJsonRpc(bodyText)
    : (JSON.parse(bodyText) as Record<string, unknown>);
  if ("error" in rpcResponse && rpcResponse.error) {
    const err = rpcResponse.error as { message?: string };
    throw new Error(err.message ?? "Upstream MCP JSON-RPC error");
  }
  return "result" in rpcResponse ? rpcResponse.result : rpcResponse;
}

async function startServer(): Promise<void> {
  const app = express();
  app.use(express.json({ limit: "2mb" }));

  app.get("/api/health", (_req: Request, res: Response) => {
    const mcpServerUrl = getMcpServerUrl();
    res.json({
      status: "ok",
      mode: mcpServerUrl ? "live" : "mock",
      basePath: BASE_PATH,
    });
  });

  app.get("/api/catalog", (_req: Request, res: Response) => {
    res.json({
      app: APP_METADATA,
      tools: MCP_TOOLS,
      resources: MCP_RESOURCES,
      prompts: MCP_PROMPTS,
      skills: MCP_SKILLS,
      surfaces: UI_SURFACES,
    });
  });

  app.post("/api/mcp/tools/call", async (req: Request, res: Response) => {
    try {
      const body = (req.body ?? {}) as {
        name?: string;
        arguments?: Record<string, unknown>;
        dataModel?: unknown;
      };
      const name = String(body.name ?? "");
      if (!name) {
        res.status(400).json({ error: "Tool name is required" });
        return;
      }
      const args = body.arguments ?? {};
      if (getMcpServerUrl()) {
        const result = await forwardMcpRequest("tools/call", { name, arguments: args }, name, body.dataModel);
        res.json(result);
        return;
      }
      const mockEntry = MOCK_TOOL_DATA[name];
      if (mockEntry) {
        res.json(mockEntry.mockResult);
        return;
      }
      const fallback = { tool: name, arguments: args, status: "ok", mode: "mock" };
      res.json({
        content: [{ type: "text", text: JSON.stringify(fallback, null, 2) }],
        structuredContent: fallback,
        isError: false,
      });
    } catch (error) {
      res.status(502).json({ error: error instanceof Error ? error.message : String(error) });
    }
  });

  app.post("/api/mcp/resources/read", async (req: Request, res: Response) => {
    try {
      const body = (req.body ?? {}) as { uri?: string; dataModel?: unknown };
      const uri = String(body.uri ?? "");
      if (!uri) {
        res.status(400).json({ error: "Resource uri is required" });
        return;
      }
      if (getMcpServerUrl()) {
        const result = await forwardMcpRequest("resources/read", { uri }, uri, body.dataModel);
        res.json(result);
        return;
      }
      const mockResource = MOCK_RESOURCE_DATA[uri];
      res.json(mockResource ?? { contents: [{ uri, mimeType: "text/plain", text: "" }] });
    } catch (error) {
      res.status(502).json({ error: error instanceof Error ? error.message : String(error) });
    }
  });

  app.post("/api/mcp/prompts/get", async (req: Request, res: Response) => {
    try {
      const body = (req.body ?? {}) as {
        name?: string;
        arguments?: Record<string, unknown>;
        dataModel?: unknown;
      };
      const name = String(body.name ?? "");
      if (!name) {
        res.status(400).json({ error: "Prompt name is required" });
        return;
      }
      const args = body.arguments ?? {};
      if (getMcpServerUrl()) {
        const result = await forwardMcpRequest("prompts/get", { name, arguments: args }, name, body.dataModel);
        res.json(result);
        return;
      }
      const prompt = MCP_PROMPTS.find((entry) => entry.name === name);
      res.json({
        description: prompt?.description ?? `Mock prompt ${name}`,
        messages: [
          {
            role: "user",
            content: {
              type: "text",
              text: JSON.stringify({ prompt: name, arguments: args, mode: "mock" }, null, 2),
            },
          },
        ],
      });
    } catch (error) {
      res.status(502).json({ error: error instanceof Error ? error.message : String(error) });
    }
  });

  app.get("/api/mcp/skills/list", async (_req: Request, res: Response) => {
    try {
      if (getMcpServerUrl()) {
        const result = await forwardMcpRequest("skills/list", {});
        res.json(result);
        return;
      }
      res.json({ skills: MCP_SKILLS });
    } catch (error) {
      res.status(502).json({ error: error instanceof Error ? error.message : String(error) });
    }
  });

  const currentFilename = fileURLToPath(import.meta.url);
  const currentDirname = path.dirname(currentFilename);

  if (process.env.NODE_ENV === "production") {
    const distDir = path.resolve(currentDirname, "dist");
    app.use(express.static(distDir));
    app.get("*", (_req: Request, res: Response) => {
      res.sendFile(path.join(distDir, "index.html"));
    });
  } else {
    const vite = await createViteServer({
      server: { middlewareMode: true },
      appType: "spa",
    });
    app.use(vite.middlewares);
  }

  const host = "0.0.0.0";
  const port = Number(process.env.PORT || 3000);
  app.listen(port, host, () => {
    console.log(`Server listening on http://${host}:${port} (MCP basePath: ${BASE_PATH})`);
  });
}

void startServer();
"""
    return template.replace("__BASE_PATH_LITERAL__", format_json(base_path))


def _render_types_mcp_ts() -> "str":
    """Render `src/types/mcp.ts` top-level named TypeScript types."""
    return """export interface AppMetadata {
  name: string;
  description: string;
  basePath: string;
}

export interface McpToolDescriptor {
  name: string;
  title?: string;
  description?: string;
  inputSchema?: Record<string, unknown>;
  outputSchema?: Record<string, unknown>;
  _meta?: Record<string, unknown>;
}

export interface McpResourceDescriptor {
  uri?: string;
  uriTemplate?: string;
  name: string;
  title?: string;
  description?: string;
  mimeType?: string;
  _meta?: Record<string, unknown>;
}

export interface McpPromptArgument {
  name: string;
  description?: string;
  required?: boolean;
}

export interface McpPromptDescriptor {
  name: string;
  title?: string;
  description?: string;
  arguments?: McpPromptArgument[];
  _meta?: Record<string, unknown>;
}

export interface McpSkillDescriptor {
  name: string;
  description?: string;
  uri?: string;
  tags?: string[];
  _meta?: Record<string, unknown>;
}

export interface SurfaceLink {
  surfaceId: string;
  toolName: string | null;
  a2uiUri: string | null;
  mcpAppUri: string | null;
  structuredContentSurfaceId: string | null;
}

export interface A2UIBinding {
  "@path": string;
}

export interface A2UICallMcpToolAction {
  "@call": "callMcpTool";
  catalogId?: string;
  args: {
    name: string;
    arguments?: Record<string, unknown>;
    targetDataPath?: string;
  };
}

export interface A2UIEventAction {
  event: {
    name: string;
    context?: Record<string, unknown>;
  };
}

export type A2UIAction = A2UICallMcpToolAction | A2UIEventAction;

export interface A2UIComponentDescriptor {
  id: string;
  component: string;
  [key: string]: unknown;
}

export interface A2UICreateSurface {
  surfaceId: string;
  catalogId?: string;
  components?: A2UIComponentDescriptor[];
  dataModel?: Record<string, unknown>;
  sendDataModel?: boolean;
}

export interface A2UIUpdateComponents {
  surfaceId: string;
  components: A2UIComponentDescriptor[];
}

export interface A2UIUpdateDataModel {
  surfaceId: string;
  path?: string;
  value?: unknown;
}

export interface A2UIDeleteSurface {
  surfaceId: string;
}

export interface A2UIMessage {
  version: string;
  createSurface?: A2UICreateSurface;
  updateComponents?: A2UIUpdateComponents;
  updateDataModel?: A2UIUpdateDataModel;
  deleteSurface?: A2UIDeleteSurface;
}

export interface McpContentItem {
  type: string;
  text?: string;
  mimeType?: string;
  uri?: string;
  data?: string;
  resource?: {
    uri?: string;
    mimeType?: string;
    text?: string;
  };
}

export interface McpToolCallResponse {
  content?: McpContentItem[];
  structuredContent?: unknown;
  isError?: boolean;
  _meta?: Record<string, unknown>;
}

export interface McpResourceContent {
  uri: string;
  mimeType?: string;
  text?: string;
  blob?: string;
  _meta?: Record<string, unknown>;
}

export interface McpResourceReadResponse {
  contents: McpResourceContent[];
}

export interface ToolMockEntry {
  sampleArguments: Record<string, unknown>;
  mockResult: McpToolCallResponse;
}
"""


def _render_generated_catalog_ts(
    *,
    app_name: "str",
    description: "str",
    base_path: "str",
    tools: "Sequence[Mapping[str, Any]]",
    resources: "Sequence[Mapping[str, Any]]",
    prompts: "Sequence[Mapping[str, Any]]",
    skills: "Sequence[Mapping[str, Any]]",
    surfaces: "Sequence[Any]",
) -> "str":
    """Render `src/catalog/generatedCatalog.ts` with serialized MCP descriptors."""
    metadata_payload = {"name": app_name, "description": description, "basePath": base_path}
    tools_payload = [schema_dump(item) for item in tools]
    resources_payload = [schema_dump(item) for item in resources]
    prompts_payload = [schema_dump(item) for item in prompts]
    skills_payload = [schema_dump(item) for item in skills]
    surfaces_payload = [_normalize_surface_link(item) for item in surfaces]

    return (
        "import type {\n"
        "  AppMetadata,\n"
        "  McpPromptDescriptor,\n"
        "  McpResourceDescriptor,\n"
        "  McpSkillDescriptor,\n"
        "  McpToolDescriptor,\n"
        "  SurfaceLink,\n"
        '} from "../types/mcp";\n\n'
        f"export const APP_METADATA: AppMetadata = {format_json(metadata_payload)};\n\n"
        f"export const MCP_TOOLS: McpToolDescriptor[] = {format_json(tools_payload)};\n\n"
        f"export const MCP_RESOURCES: McpResourceDescriptor[] = {format_json(resources_payload)};\n\n"
        f"export const MCP_PROMPTS: McpPromptDescriptor[] = {format_json(prompts_payload)};\n\n"
        f"export const MCP_SKILLS: McpSkillDescriptor[] = {format_json(skills_payload)};\n\n"
        f"export const UI_SURFACES: SurfaceLink[] = {format_json(surfaces_payload)};\n"
    )


def _render_mcp_mocks_ts(
    tools: "Sequence[Mapping[str, Any]]",
    resources: "Sequence[Mapping[str, Any]]",
) -> "str":
    """Render `src/mocks/mcpMocks.ts` with schema-derived tool and resource fixtures."""
    tool_mocks = build_tool_mocks(tools)
    resource_mocks = _build_resource_mocks(resources)
    return (
        'import type { McpResourceReadResponse, ToolMockEntry } from "../types/mcp";\n\n'
        f"export const MOCK_TOOL_DATA: Record<string, ToolMockEntry> = {format_json(tool_mocks)};\n\n"
        f"export const MOCK_RESOURCE_DATA: Record<string, McpResourceReadResponse> = {format_json(resource_mocks)};\n"
    )


def _render_a2ui_surface_renderer_tsx() -> "str":
    """Render `src/components/A2UISurfaceRenderer.tsx` with Tailwind-only styling."""
    return """import { useEffect, useState } from "react";
import type { FormEvent, ReactNode } from "react";
import type {
  A2UIBinding,
  A2UICallMcpToolAction,
  A2UIComponentDescriptor,
  A2UIEventAction,
  A2UIMessage,
  McpToolCallResponse,
} from "../types/mcp";

interface SurfaceState {
  surfaceId: string;
  catalogId: string;
  components: Record<string, A2UIComponentDescriptor>;
  componentOrder: string[];
  dataModel: Record<string, unknown>;
  sendDataModel: boolean;
}

export interface A2UISurfaceRendererProps {
  messages: A2UIMessage[];
  initialDataModel?: Record<string, unknown>;
  htmlFallback?: string | null;
  htmlTitle?: string;
  onToolCallResult?: (toolName: string, result: McpToolCallResponse) => void;
  onEventAction?: (eventName: string, context: Record<string, unknown>) => void;
}

const GAP_CLASSES: Record<number, string> = {
  4: "gap-1",
  8: "gap-2",
  12: "gap-3",
  16: "gap-4",
  24: "gap-6",
};

const ALIGN_CLASSES: Record<string, string> = {
  start: "items-start",
  center: "items-center",
  end: "items-end",
  stretch: "items-stretch",
};

const TEXT_CLASSES: Record<string, string> = {
  h1: "text-2xl font-semibold tracking-tight text-slate-50",
  h2: "text-xl font-semibold text-slate-100",
  h3: "text-base font-semibold text-slate-200",
  body: "text-sm leading-relaxed text-slate-300",
  caption: "text-xs text-slate-400",
  code: "rounded bg-slate-950 px-2 py-1 font-mono text-xs text-emerald-300",
};

const BUTTON_CLASSES: Record<string, string> = {
  primary:
    "inline-flex items-center justify-center rounded-lg bg-indigo-500 px-3.5 py-2 text-sm font-medium text-white transition hover:bg-indigo-400 disabled:cursor-not-allowed disabled:opacity-50",
  secondary:
    "inline-flex items-center justify-center rounded-lg border border-slate-700 bg-slate-800 px-3.5 py-2 text-sm font-medium text-slate-200 transition hover:bg-slate-700 disabled:cursor-not-allowed disabled:opacity-50",
  danger:
    "inline-flex items-center justify-center rounded-lg bg-rose-600 px-3.5 py-2 text-sm font-medium text-white transition hover:bg-rose-500 disabled:cursor-not-allowed disabled:opacity-50",
};

const CHART_COLORS = ["fill-indigo-400", "fill-emerald-400", "fill-amber-400", "fill-sky-400"];
const LINE_STROKES = ["stroke-indigo-400", "stroke-emerald-400", "stroke-amber-400", "stroke-sky-400"];

function isBinding(value: unknown): value is A2UIBinding {
  return (
    typeof value === "object" &&
    value !== null &&
    "@path" in value &&
    typeof (value as Record<string, unknown>)["@path"] === "string"
  );
}

function unescapePointer(segment: string): string {
  return segment.replace(/~1/g, "/").replace(/~0/g, "~");
}

function getAtPointer(model: Record<string, unknown>, pointer: string): unknown {
  if (!pointer || pointer === "/") {
    return model;
  }
  const parts = pointer.replace(/^\\//, "").split("/");
  let current: unknown = model;
  for (const part of parts) {
    const key = unescapePointer(part);
    if (Array.isArray(current)) {
      const idx = Number(key);
      if (Number.isNaN(idx) || idx < 0 || idx >= current.length) {
        return undefined;
      }
      current = current[idx];
    } else if (typeof current === "object" && current !== null) {
      current = (current as Record<string, unknown>)[key];
    } else {
      return undefined;
    }
  }
  return current;
}

const FORBIDDEN_POINTER_KEYS = new Set(["__proto__", "constructor", "prototype"]);

function setAtPointer(model: Record<string, unknown>, pointer: string, value: unknown): Record<string, unknown> {
  if (!pointer || pointer === "/") {
    return typeof value === "object" && value !== null && !Array.isArray(value)
      ? { ...(value as Record<string, unknown>) }
      : model;
  }
  const parts = pointer.replace(/^\\//, "").split("/").map(unescapePointer);
  if (parts.some((part) => FORBIDDEN_POINTER_KEYS.has(part))) {
    return model;
  }
  const root: Record<string, unknown> = { ...model };
  let cursor: Record<string, unknown> = root;
  for (let idx = 0; idx < parts.length - 1; idx += 1) {
    const part = parts[idx];
    const existing = Object.prototype.hasOwnProperty.call(cursor, part) ? cursor[part] : undefined;
    const next =
      typeof existing === "object" && existing !== null && !Array.isArray(existing)
        ? { ...(existing as Record<string, unknown>) }
        : {};
    cursor[part] = next;
    cursor = next;
  }
  cursor[parts[parts.length - 1]] = value;
  return root;
}

function resolveValue(value: unknown, dataModel: Record<string, unknown>): unknown {
  if (isBinding(value)) {
    return getAtPointer(dataModel, value["@path"]);
  }
  if (Array.isArray(value)) {
    return value.map((item) => resolveValue(item, dataModel));
  }
  if (typeof value === "object" && value !== null) {
    const resolved: Record<string, unknown> = {};
    for (const [key, item] of Object.entries(value)) {
      resolved[key] = resolveValue(item, dataModel);
    }
    return resolved;
  }
  return value;
}

function applyA2UIMessages(
  previous: Record<string, SurfaceState>,
  messages: A2UIMessage[],
  fallbackDataModel?: Record<string, unknown>,
): Record<string, SurfaceState> {
  const next: Record<string, SurfaceState> = { ...previous };
  for (const message of messages) {
    if (message.createSurface) {
      const payload = message.createSurface;
      const components: Record<string, A2UIComponentDescriptor> = {};
      const componentOrder: string[] = [];
      for (const comp of payload.components ?? []) {
        components[comp.id] = comp;
        componentOrder.push(comp.id);
      }
      next[payload.surfaceId] = {
        surfaceId: payload.surfaceId,
        catalogId: payload.catalogId ?? "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json",
        components,
        componentOrder,
        dataModel: { ...(fallbackDataModel ?? {}), ...(payload.dataModel ?? {}) },
        sendDataModel: Boolean(payload.sendDataModel),
      };
    }
    if (message.updateComponents) {
      const payload = message.updateComponents;
      const existing = next[payload.surfaceId] ?? {
        surfaceId: payload.surfaceId,
        catalogId: "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json",
        components: {},
        componentOrder: [],
        dataModel: { ...(fallbackDataModel ?? {}) },
        sendDataModel: false,
      };
      const components = { ...existing.components };
      const componentOrder = [...existing.componentOrder];
      for (const comp of payload.components) {
        if (!components[comp.id]) {
          componentOrder.push(comp.id);
        }
        components[comp.id] = comp;
      }
      next[payload.surfaceId] = { ...existing, components, componentOrder };
    }
    if (message.updateDataModel) {
      const payload = message.updateDataModel;
      const existing = next[payload.surfaceId];
      if (existing) {
        next[payload.surfaceId] = {
          ...existing,
          dataModel: setAtPointer(existing.dataModel, payload.path ?? "/", payload.value),
        };
      }
    }
    if (message.deleteSurface) {
      delete next[message.deleteSurface.surfaceId];
    }
  }
  return next;
}

function findRootIds(surface: SurfaceState): string[] {
  if (surface.components.root) {
    return ["root"];
  }
  const referenced = new Set<string>();
  for (const comp of Object.values(surface.components)) {
    const children = Array.isArray(comp.children) ? comp.children : [];
    const fields = Array.isArray(comp.fields) ? comp.fields : [];
    for (const childId of [...children, ...fields]) {
      if (typeof childId === "string") {
        referenced.add(childId);
      }
    }
  }
  const roots = surface.componentOrder.filter((id) => !referenced.has(id));
  return roots.length > 0 ? roots : surface.componentOrder.slice(0, 1);
}

function isCallMcpToolAction(action: unknown): action is A2UICallMcpToolAction {
  return (
    typeof action === "object" &&
    action !== null &&
    (action as Record<string, unknown>)["@call"] === "callMcpTool"
  );
}

function isEventAction(action: unknown): action is A2UIEventAction {
  return typeof action === "object" && action !== null && "event" in action;
}

export function A2UISurfaceRenderer({
  messages,
  initialDataModel,
  htmlFallback,
  htmlTitle,
  onToolCallResult,
  onEventAction,
}: A2UISurfaceRendererProps) {
  const [surfaces, setSurfaces] = useState<Record<string, SurfaceState>>(() =>
    applyA2UIMessages({}, messages, initialDataModel),
  );
  const [formValues, setFormValues] = useState<Record<string, unknown>>({});
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [statusMessage, setStatusMessage] = useState<string | null>(null);

  useEffect(() => {
    setSurfaces(applyA2UIMessages({}, messages, initialDataModel));
  }, [messages, initialDataModel]);

  async function dispatchAction(
    surface: SurfaceState,
    action: unknown,
    extraArguments?: Record<string, unknown>,
  ): Promise<void> {
    if (isCallMcpToolAction(action)) {
      const toolName = action.args.name;
      const resolvedBaseArgs = resolveValue(action.args.arguments ?? {}, surface.dataModel) as Record<
        string,
        unknown
      >;
      const mergedArgs = { ...resolvedBaseArgs, ...(extraArguments ?? {}) };
      setBusyAction(toolName);
      setStatusMessage(null);
      try {
        const response = await fetch("/api/mcp/tools/call", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            name: toolName,
            arguments: mergedArgs,
            dataModel: surface.sendDataModel ? surface.dataModel : undefined,
          }),
        });
        const payload = (await response.json()) as McpToolCallResponse & { error?: string };
        if (!response.ok) {
          setStatusMessage(payload.error ?? `Tool call ${toolName} failed`);
          return;
        }
        const a2uiMeta = payload._meta?.["org.a2ui/ui"];
        const metaMessages =
          a2uiMeta && typeof a2uiMeta === "object" && Array.isArray((a2uiMeta as Record<string, unknown>).messages)
            ? ((a2uiMeta as Record<string, unknown>).messages as A2UIMessage[])
            : [];
        if (action.args.targetDataPath || metaMessages.length > 0) {
          setSurfaces((prev) => {
            let next = prev;
            if (action.args.targetDataPath) {
              const current = next[surface.surfaceId];
              if (current) {
                const targetValue = payload.structuredContent ?? payload;
                next = {
                  ...next,
                  [surface.surfaceId]: {
                    ...current,
                    dataModel: setAtPointer(current.dataModel, action.args.targetDataPath, targetValue),
                  },
                };
              }
            }
            if (metaMessages.length > 0) {
              next = applyA2UIMessages(next, metaMessages);
            }
            return next;
          });
        }
        setStatusMessage(`Executed ${toolName}`);
        onToolCallResult?.(toolName, payload);
      } catch (error) {
        setStatusMessage(error instanceof Error ? error.message : String(error));
      } finally {
        setBusyAction(null);
      }
      return;
    }

    if (isEventAction(action)) {
      const resolvedContext = resolveValue(action.event.context ?? {}, surface.dataModel) as Record<
        string,
        unknown
      >;
      setStatusMessage(`Event triggered: ${action.event.name}`);
      onEventAction?.(action.event.name, resolvedContext);
    }
  }

  function updateBoundInput(surfaceId: string, comp: A2UIComponentDescriptor, nextVal: unknown): void {
    const fieldName = String(comp.name ?? comp.id);
    setFormValues((prev) => ({ ...prev, [fieldName]: nextVal }));
    if (isBinding(comp.value)) {
      const pointer = comp.value["@path"];
      setSurfaces((prev) => {
        const current = prev[surfaceId];
        if (!current) {
          return prev;
        }
        return {
          ...prev,
          [surfaceId]: {
            ...current,
            dataModel: setAtPointer(current.dataModel, pointer, nextVal),
          },
        };
      });
    }
  }

  function renderChart(comp: A2UIComponentDescriptor, dataModel: Record<string, unknown>) {
    const chartType = String(comp.chartType ?? "bar");
    const labelKey = String(comp.labelKey ?? "label");
    const title = comp.title ? String(resolveValue(comp.title, dataModel) ?? "") : "";
    const series = Array.isArray(comp.series)
      ? (comp.series as Array<{ label: string; valueKey: string }>)
      : [];
    const rawData = resolveValue(comp.data, dataModel);
    const rows = Array.isArray(rawData) ? (rawData as Array<Record<string, unknown>>) : [];
    const primaryKey = series[0]?.valueKey ?? "value";
    const numericValues = rows.map((row) => Number(row[primaryKey] ?? 0));
    const maxVal = Math.max(1, ...numericValues);

    return (
      <div key={comp.id} className="rounded-lg border border-slate-800 bg-slate-950/60 p-4">
        {title ? <div className="mb-3 text-sm font-semibold text-slate-200">{title}</div> : null}
        {rows.length === 0 ? (
          <div className="text-xs text-slate-400">No chart data available.</div>
        ) : chartType === "pie" ? (
          <div className="flex flex-wrap items-center gap-4">
            <svg viewBox="0 0 120 120" className="h-28 w-28 shrink-0">
              <circle cx="60" cy="60" r="46" className="fill-slate-800 stroke-slate-700" strokeWidth="2" />
              {rows.map((row, idx) => {
                const value = Math.max(0, Number(row[primaryKey] ?? 0));
                const radius = 14 + Math.min(28, (value / maxVal) * 28);
                return (
                  <circle
                    key={`${comp.id}-pie-${idx}`}
                    cx="60"
                    cy="60"
                    r={radius}
                    className={`${CHART_COLORS[idx % CHART_COLORS.length]} opacity-50`}
                  />
                );
              })}
            </svg>
            <ul className="space-y-1 text-xs text-slate-300">
              {rows.map((row, idx) => (
                <li key={`${comp.id}-legend-${idx}`} className="flex items-center gap-2">
                  <span className="font-medium text-slate-100">{String(row[labelKey] ?? idx)}</span>
                  <span className="text-slate-400">{String(row[primaryKey] ?? 0)}</span>
                </li>
              ))}
            </ul>
          </div>
        ) : (
          <svg viewBox="0 0 360 140" className="h-36 w-full">
            {rows.map((row, idx) => {
              const barWidth = Math.max(16, Math.floor(300 / Math.max(1, rows.length)) - 8);
              const x = 20 + idx * (barWidth + 8);
              const val = Math.max(0, Number(row[primaryKey] ?? 0));
              const height = Math.max(4, Math.round((val / maxVal) * 90));
              const y = 110 - height;
              return (
                <g key={`${comp.id}-bar-${idx}`}>
                  {chartType === "bar" ? (
                    <rect x={x} y={y} width={barWidth} height={height} rx="4" className={CHART_COLORS[0]} />
                  ) : null}
                  <text x={x + barWidth / 2} y="128" textAnchor="middle" className="fill-slate-400 text-[10px]">
                    {String(row[labelKey] ?? idx)}
                  </text>
                </g>
              );
            })}
            {chartType === "line" && rows.length > 1 ? (
              <polyline
                fill="none"
                strokeWidth="3"
                className={LINE_STROKES[0]}
                points={rows
                  .map((row, idx) => {
                    const step = 300 / Math.max(1, rows.length - 1);
                    const x = 24 + idx * step;
                    const val = Math.max(0, Number(row[primaryKey] ?? 0));
                    const y = 110 - Math.round((val / maxVal) * 90);
                    return `${x},${y}`;
                  })
                  .join(" ")}
              />
            ) : null}
          </svg>
        )}
      </div>
    );
  }

  function renderComponent(surface: SurfaceState, compId: string): ReactNode {
    const comp = surface.components[compId];
    if (!comp) {
      return null;
    }
    const { dataModel } = surface;
    const childIds = Array.isArray(comp.children) ? (comp.children as string[]) : [];

    switch (comp.component) {
      case "Card": {
        const title = comp.title ? String(resolveValue(comp.title, dataModel) ?? "") : "";
        const subtitle = comp.subtitle ? String(resolveValue(comp.subtitle, dataModel) ?? "") : "";
        return (
          <section key={comp.id} className="rounded-xl border border-slate-800 bg-slate-900/80 p-5 shadow-sm">
            {title ? <h3 className="text-base font-semibold text-slate-100">{title}</h3> : null}
            {subtitle ? <p className="mt-1 text-xs text-slate-400">{subtitle}</p> : null}
            <div className="mt-4 flex flex-col gap-3">
              {childIds.map((id) => renderComponent(surface, id))}
            </div>
          </section>
        );
      }
      case "Column": {
        const gapClass = GAP_CLASSES[Number(comp.gap ?? 12)] ?? "gap-3";
        const alignClass = ALIGN_CLASSES[String(comp.align ?? "stretch")] ?? "items-stretch";
        return (
          <div key={comp.id} className={`flex flex-col ${gapClass} ${alignClass}`}>
            {childIds.map((id) => renderComponent(surface, id))}
          </div>
        );
      }
      case "Row": {
        const gapClass = GAP_CLASSES[Number(comp.gap ?? 12)] ?? "gap-3";
        const alignClass = ALIGN_CLASSES[String(comp.align ?? "stretch")] ?? "items-stretch";
        return (
          <div key={comp.id} className={`flex flex-row flex-wrap ${gapClass} ${alignClass}`}>
            {childIds.map((id) => renderComponent(surface, id))}
          </div>
        );
      }
      case "Text": {
        const variant = String(comp.variant ?? "body");
        const content = String(resolveValue(comp.text, dataModel) ?? "");
        return (
          <p key={comp.id} className={TEXT_CLASSES[variant] ?? TEXT_CLASSES.body}>
            {content}
          </p>
        );
      }
      case "Button": {
        const label = String(resolveValue(comp.label, dataModel) ?? "Action");
        const variant = String(comp.variant ?? "primary");
        const disabled = Boolean(resolveValue(comp.disabled ?? false, dataModel)) || busyAction !== null;
        return (
          <button
            key={comp.id}
            type="button"
            disabled={disabled}
            onClick={() => void dispatchAction(surface, comp.action)}
            className={BUTTON_CLASSES[variant] ?? BUTTON_CLASSES.primary}
          >
            {label}
          </button>
        );
      }
      case "Input": {
        const fieldName = String(comp.name ?? comp.id);
        const label = String(resolveValue(comp.label, dataModel) ?? fieldName);
        const inputType = String(comp.inputType ?? "text");
        const resolved = resolveValue(comp.value, dataModel);
        const currentValue = fieldName in formValues ? formValues[fieldName] : resolved;
        const placeholder = comp.placeholder ? String(comp.placeholder) : undefined;
        const required = Boolean(comp.required);
        const options = Array.isArray(comp.options) ? (comp.options as string[]) : [];

        if (inputType === "checkbox") {
          return (
            <label key={comp.id} className="flex items-center gap-2 text-sm text-slate-200">
              <input
                type="checkbox"
                checked={Boolean(currentValue)}
                onChange={(event) => updateBoundInput(surface.surfaceId, comp, event.target.checked)}
                className="h-4 w-4 rounded border-slate-700 bg-slate-950 text-indigo-500"
              />
              <span>{label}</span>
            </label>
          );
        }
        if (inputType === "textarea") {
          return (
            <label key={comp.id} className="flex flex-col gap-1 text-xs font-medium text-slate-300">
              <span>{label}</span>
              <textarea
                value={String(currentValue ?? "")}
                placeholder={placeholder}
                required={required}
                onChange={(event) => updateBoundInput(surface.surfaceId, comp, event.target.value)}
                rows={3}
                className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100 focus:border-indigo-500 focus:outline-none"
              />
            </label>
          );
        }
        if (inputType === "select") {
          return (
            <label key={comp.id} className="flex flex-col gap-1 text-xs font-medium text-slate-300">
              <span>{label}</span>
              <select
                value={String(currentValue ?? options[0] ?? "")}
                required={required}
                onChange={(event) => updateBoundInput(surface.surfaceId, comp, event.target.value)}
                className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100 focus:border-indigo-500 focus:outline-none"
              >
                {options.map((opt) => (
                  <option key={opt} value={opt}>
                    {opt}
                  </option>
                ))}
              </select>
            </label>
          );
        }
        return (
          <label key={comp.id} className="flex flex-col gap-1 text-xs font-medium text-slate-300">
            <span>{label}</span>
            <input
              type={inputType === "number" || inputType === "email" ? inputType : "text"}
              value={String(currentValue ?? "")}
              placeholder={placeholder}
              required={required}
              onChange={(event) =>
                updateBoundInput(
                  surface.surfaceId,
                  comp,
                  inputType === "number" ? Number(event.target.value) : event.target.value,
                )
              }
              className="rounded-lg border border-slate-700 bg-slate-950 px-3 py-2 text-sm text-slate-100 focus:border-indigo-500 focus:outline-none"
            />
          </label>
        );
      }
      case "Form": {
        const fieldIds = Array.isArray(comp.fields) ? (comp.fields as string[]) : [];
        const title = comp.title ? String(resolveValue(comp.title, dataModel) ?? "") : "";
        const submitLabel = String(comp.submitLabel ?? "Submit");
        const handleSubmit = (event: FormEvent) => {
          event.preventDefault();
          const collected: Record<string, unknown> = {};
          for (const fieldId of fieldIds) {
            const fieldComp = surface.components[fieldId];
            if (!fieldComp) {
              continue;
            }
            const fieldName = String(fieldComp.name ?? fieldId);
            collected[fieldName] =
              fieldName in formValues ? formValues[fieldName] : resolveValue(fieldComp.value, dataModel);
          }
          if (comp.action) {
            void dispatchAction(surface, comp.action, collected);
          }
        };
        return (
          <form
            key={comp.id}
            onSubmit={handleSubmit}
            className="flex flex-col gap-3 rounded-lg border border-slate-800 bg-slate-950/60 p-4"
          >
            {title ? <h4 className="text-sm font-semibold text-slate-200">{title}</h4> : null}
            {fieldIds.map((fieldId) => renderComponent(surface, fieldId))}
            <button type="submit" disabled={busyAction !== null} className={BUTTON_CLASSES.primary}>
              {submitLabel}
            </button>
          </form>
        );
      }
      case "Table": {
        const columns = Array.isArray(comp.columns)
          ? (comp.columns as Array<{ key: string; label: string }>)
          : [];
        const resolvedRows = resolveValue(comp.rows, dataModel);
        const rows = Array.isArray(resolvedRows) ? (resolvedRows as Array<Record<string, unknown>>) : [];
        const caption = comp.caption ? String(resolveValue(comp.caption, dataModel) ?? "") : "";
        return (
          <div key={comp.id} className="overflow-x-auto rounded-lg border border-slate-800">
            <table className="min-w-full divide-y divide-slate-800 text-left text-xs">
              {caption ? <caption className="px-3 py-2 text-left text-slate-400">{caption}</caption> : null}
              <thead className="bg-slate-900/90 text-slate-300">
                <tr>
                  {columns.map((col) => (
                    <th key={col.key} className="px-3 py-2 font-semibold">
                      {col.label}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800 bg-slate-950/50 text-slate-200">
                {rows.map((row, idx) => (
                  <tr key={`${comp.id}-row-${idx}`}>
                    {columns.map((col) => (
                      <td key={col.key} className="px-3 py-2">
                        {String(row[col.key] ?? "")}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        );
      }
      case "Chart":
        return renderChart(comp, dataModel);
      default:
        return (
          <pre key={comp.id} className="rounded bg-slate-950 p-2 font-mono text-xs text-slate-400">
            {JSON.stringify(comp, null, 2)}
          </pre>
        );
    }
  }

  const surfaceList = Object.values(surfaces);

  return (
    <div className="space-y-4">
      {statusMessage ? (
        <div className="rounded-lg border border-indigo-500/30 bg-indigo-500/10 px-3 py-2 text-xs text-indigo-200">
          {statusMessage}
        </div>
      ) : null}
      {surfaceList.map((surface) => {
        const roots = findRootIds(surface);
        return (
          <div key={surface.surfaceId} className="space-y-3">
            {roots.map((rootId) => renderComponent(surface, rootId))}
          </div>
        );
      })}
      {htmlFallback ? (
        <div className="space-y-2 rounded-xl border border-slate-800 bg-slate-900/70 p-4">
          <div className="text-xs font-medium uppercase tracking-wider text-slate-400">
            SEP-1865 MCP App HTML Frame
          </div>
          <iframe
            title={htmlTitle ?? "MCP App Surface"}
            sandbox="allow-scripts"
            srcDoc={htmlFallback}
            className="h-96 w-full rounded-lg border border-slate-800 bg-white"
          />
        </div>
      ) : null}
    </div>
  );
}
"""


def _render_tool_workbench_tsx() -> "str":
    """Render `src/components/ToolWorkbench.tsx` with Tailwind CSS UI."""
    return """import { useEffect, useState } from "react";
import { Play, Sparkles, Terminal, Layers, BookOpen, Wrench } from "lucide-react";
import {
  APP_METADATA,
  MCP_PROMPTS,
  MCP_RESOURCES,
  MCP_SKILLS,
  MCP_TOOLS,
  UI_SURFACES,
} from "../catalog/generatedCatalog";
import { MOCK_TOOL_DATA } from "../mocks/mcpMocks";
import type { A2UIMessage, McpResourceReadResponse, McpToolCallResponse } from "../types/mcp";
import { A2UISurfaceRenderer } from "./A2UISurfaceRenderer";

type CatalogTab = "tools" | "resources" | "prompts" | "skills";

interface HealthStatus {
  status: string;
  mode: "live" | "mock";
  basePath: string;
}

function extractA2UIMessages(result: McpToolCallResponse | null): A2UIMessage[] {
  if (!result) {
    return [];
  }
  const collected: A2UIMessage[] = [];
  for (const item of result.content ?? []) {
    if (item.mimeType === "application/a2ui+json" && typeof item.text === "string") {
      try {
        const parsed = JSON.parse(item.text) as unknown;
        if (Array.isArray(parsed)) {
          collected.push(...(parsed as A2UIMessage[]));
        }
      } catch {
        continue;
      }
    }
    if (item.resource?.mimeType === "application/a2ui+json" && typeof item.resource.text === "string") {
      try {
        const parsed = JSON.parse(item.resource.text) as unknown;
        if (Array.isArray(parsed)) {
          collected.push(...(parsed as A2UIMessage[]));
        }
      } catch {
        continue;
      }
    }
  }
  if (collected.length === 0) {
    const a2uiMeta = result._meta?.["org.a2ui/ui"];
    if (a2uiMeta && typeof a2uiMeta === "object") {
      const metaMessages = (a2uiMeta as Record<string, unknown>).messages;
      if (Array.isArray(metaMessages)) {
        collected.push(...(metaMessages as A2UIMessage[]));
      }
    }
  }
  return collected;
}

function extractHtmlFallback(result: McpToolCallResponse | null): string | null {
  if (!result) {
    return null;
  }
  for (const item of result.content ?? []) {
    if (item.mimeType?.includes("text/html") && typeof item.text === "string") {
      return item.text;
    }
    if (item.resource?.mimeType?.includes("text/html") && typeof item.resource.text === "string") {
      return item.resource.text;
    }
  }
  return null;
}

export function ToolWorkbench() {
  const [activeTab, setActiveTab] = useState<CatalogTab>("tools");
  const [selectedToolName, setSelectedToolName] = useState<string>(MCP_TOOLS[0]?.name ?? "");
  const [selectedResourceUri, setSelectedResourceUri] = useState<string>(
    MCP_RESOURCES[0]?.uri ?? MCP_RESOURCES[0]?.uriTemplate ?? "",
  );
  const [selectedPromptName, setSelectedPromptName] = useState<string>(MCP_PROMPTS[0]?.name ?? "");
  const [argumentsJson, setArgumentsJson] = useState<string>(() => {
    const first = MCP_TOOLS[0]?.name;
    const sample = first && MOCK_TOOL_DATA[first] ? MOCK_TOOL_DATA[first].sampleArguments : {};
    return JSON.stringify(sample, null, 2);
  });
  const [health, setHealth] = useState<HealthStatus>({
    status: "ok",
    mode: "mock",
    basePath: APP_METADATA.basePath,
  });
  const [toolResult, setToolResult] = useState<McpToolCallResponse | null>(null);
  const [resourceResponse, setResourceResponse] = useState<McpResourceReadResponse | null>(null);
  const [surfaceMessages, setSurfaceMessages] = useState<A2UIMessage[]>([]);
  const [htmlFallback, setHtmlFallback] = useState<string | null>(null);
  const [promptResponse, setPromptResponse] = useState<unknown>(null);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [isLoading, setIsLoading] = useState<boolean>(false);

  useEffect(() => {
    let active = true;
    void fetch("/api/health")
      .then((res) => res.json() as Promise<HealthStatus>)
      .then((data) => {
        if (active) {
          setHealth(data);
        }
      })
      .catch(() => undefined);
    return () => {
      active = false;
    };
  }, []);

  function handleSelectTool(toolName: string): void {
    setSelectedToolName(toolName);
    setErrorText(null);
    const sample = MOCK_TOOL_DATA[toolName]?.sampleArguments ?? {};
    setArgumentsJson(JSON.stringify(sample, null, 2));
  }

  async function handleRunTool(): Promise<void> {
    if (!selectedToolName) {
      return;
    }
    setErrorText(null);
    let parsedArgs: Record<string, unknown>;
    try {
      parsedArgs = JSON.parse(argumentsJson || "{}") as Record<string, unknown>;
    } catch (error) {
      setErrorText(error instanceof Error ? error.message : "Invalid JSON arguments");
      return;
    }

    setIsLoading(true);
    try {
      const response = await fetch("/api/mcp/tools/call", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: selectedToolName, arguments: parsedArgs }),
      });
      const payload = (await response.json()) as McpToolCallResponse & { error?: string };
      if (!response.ok) {
        setErrorText(payload.error ?? "Tool execution failed");
        return;
      }
      setToolResult(payload);
      let nextMessages = extractA2UIMessages(payload);
      let nextHtml = extractHtmlFallback(payload);

      const linkedSurface = UI_SURFACES.find((surface) => surface.toolName === selectedToolName);
      if (linkedSurface?.a2uiUri && nextMessages.length === 0) {
        const res = await fetch("/api/mcp/resources/read", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ uri: linkedSurface.a2uiUri }),
        });
        const surfaceRes = (await res.json()) as McpResourceReadResponse;
        const firstText = surfaceRes.contents?.[0]?.text;
        if (firstText) {
          try {
            const parsed = JSON.parse(firstText) as unknown;
            if (Array.isArray(parsed)) {
              nextMessages = parsed as A2UIMessage[];
            }
          } catch {
            nextMessages = [];
          }
        }
      }
      if (linkedSurface?.mcpAppUri && !nextHtml) {
        const res = await fetch("/api/mcp/resources/read", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ uri: linkedSurface.mcpAppUri }),
        });
        const htmlRes = (await res.json()) as McpResourceReadResponse;
        nextHtml = htmlRes.contents?.[0]?.text ?? null;
      }

      setSurfaceMessages(nextMessages);
      setHtmlFallback(nextHtml);
    } catch (error) {
      setErrorText(error instanceof Error ? error.message : String(error));
    } finally {
      setIsLoading(false);
    }
  }

  async function handleReadResource(uri: string): Promise<void> {
    setSelectedResourceUri(uri);
    setErrorText(null);
    setIsLoading(true);
    try {
      const response = await fetch("/api/mcp/resources/read", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ uri }),
      });
      const payload = (await response.json()) as McpResourceReadResponse & { error?: string };
      if (!response.ok) {
        setErrorText(payload.error ?? "Failed to read resource");
        return;
      }
      setResourceResponse(payload);
      const first = payload.contents?.[0];
      if (first?.mimeType === "application/a2ui+json" && first.text) {
        try {
          const parsed = JSON.parse(first.text) as unknown;
          setSurfaceMessages(Array.isArray(parsed) ? (parsed as A2UIMessage[]) : []);
        } catch {
          setSurfaceMessages([]);
        }
        setHtmlFallback(null);
      } else if (first?.mimeType?.includes("text/html") && first.text) {
        setSurfaceMessages([]);
        setHtmlFallback(first.text);
      }
    } catch (error) {
      setErrorText(error instanceof Error ? error.message : String(error));
    } finally {
      setIsLoading(false);
    }
  }

  async function handleGetPrompt(name: string): Promise<void> {
    setSelectedPromptName(name);
    setErrorText(null);
    setIsLoading(true);
    try {
      const response = await fetch("/api/mcp/prompts/get", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name, arguments: {} }),
      });
      const payload = await response.json();
      setPromptResponse(payload);
    } catch (error) {
      setErrorText(error instanceof Error ? error.message : String(error));
    } finally {
      setIsLoading(false);
    }
  }

  const selectedTool = MCP_TOOLS.find((item) => item.name === selectedToolName);

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <header className="border-b border-slate-800 bg-slate-900/70">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-4 px-6 py-4">
          <div>
            <h1 className="text-lg font-semibold text-white">{APP_METADATA.name}</h1>
            <p className="text-xs text-slate-400">{APP_METADATA.description}</p>
          </div>
          <div className="flex items-center gap-3">
            <span className="rounded-full border border-slate-700 bg-slate-800 px-3 py-1 font-mono text-xs text-slate-300">
              {health.basePath}
            </span>
            <span
              className={
                health.mode === "live"
                  ? "rounded-full border border-emerald-500/40 bg-emerald-500/15 px-3 py-1 text-xs font-medium text-emerald-300"
                  : "rounded-full border border-amber-500/40 bg-amber-500/15 px-3 py-1 text-xs font-medium text-amber-300"
              }
            >
              {health.mode === "live" ? "Live MCP Proxy" : "Schema Mock Mode"}
            </span>
          </div>
        </div>
      </header>

      <main className="mx-auto grid max-w-7xl grid-cols-1 gap-6 px-6 py-6 lg:grid-cols-12">
        <aside className="space-y-4 lg:col-span-4">
          <nav className="grid grid-cols-4 gap-1 rounded-xl border border-slate-800 bg-slate-900 p-1 text-xs">
            <button
              type="button"
              onClick={() => setActiveTab("tools")}
              className={`flex items-center justify-center gap-1 rounded-lg px-2 py-2 font-medium transition ${
                activeTab === "tools" ? "bg-indigo-500 text-white" : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <Wrench className="h-3.5 w-3.5" />
              <span>Tools</span>
            </button>
            <button
              type="button"
              onClick={() => setActiveTab("resources")}
              className={`flex items-center justify-center gap-1 rounded-lg px-2 py-2 font-medium transition ${
                activeTab === "resources" ? "bg-indigo-500 text-white" : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <Layers className="h-3.5 w-3.5" />
              <span>Resources</span>
            </button>
            <button
              type="button"
              onClick={() => setActiveTab("prompts")}
              className={`flex items-center justify-center gap-1 rounded-lg px-2 py-2 font-medium transition ${
                activeTab === "prompts" ? "bg-indigo-500 text-white" : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <Sparkles className="h-3.5 w-3.5" />
              <span>Prompts</span>
            </button>
            <button
              type="button"
              onClick={() => setActiveTab("skills")}
              className={`flex items-center justify-center gap-1 rounded-lg px-2 py-2 font-medium transition ${
                activeTab === "skills" ? "bg-indigo-500 text-white" : "text-slate-400 hover:text-slate-200"
              }`}
            >
              <BookOpen className="h-3.5 w-3.5" />
              <span>Skills</span>
            </button>
          </nav>

          <div className="space-y-2 rounded-xl border border-slate-800 bg-slate-900/60 p-3">
            {activeTab === "tools" &&
              (MCP_TOOLS.length === 0 ? (
                <p className="p-2 text-xs text-slate-400">No MCP tools discovered.</p>
              ) : (
                MCP_TOOLS.map((tool) => (
                  <button
                    key={tool.name}
                    type="button"
                    onClick={() => handleSelectTool(tool.name)}
                    className={`w-full rounded-lg border px-3 py-2 text-left transition ${
                      selectedToolName === tool.name
                        ? "border-indigo-500 bg-indigo-500/15 text-white"
                        : "border-transparent bg-slate-950/60 text-slate-300 hover:border-slate-700"
                    }`}
                  >
                    <div className="font-mono text-xs font-semibold">{tool.name}</div>
                    {tool.description ? (
                      <div className="mt-1 line-clamp-2 text-xs text-slate-400">{tool.description}</div>
                    ) : null}
                  </button>
                ))
              ))}

            {activeTab === "resources" &&
              (MCP_RESOURCES.length === 0 ? (
                <p className="p-2 text-xs text-slate-400">No MCP resources discovered.</p>
              ) : (
                MCP_RESOURCES.map((resource) => {
                  const targetUri = resource.uri ?? resource.uriTemplate ?? resource.name;
                  return (
                    <button
                      key={targetUri}
                      type="button"
                      onClick={() => void handleReadResource(targetUri)}
                      className={`w-full rounded-lg border px-3 py-2 text-left transition ${
                        selectedResourceUri === targetUri
                          ? "border-indigo-500 bg-indigo-500/15 text-white"
                          : "border-transparent bg-slate-950/60 text-slate-300 hover:border-slate-700"
                      }`}
                    >
                      <div className="font-mono text-xs font-semibold">{targetUri}</div>
                      <div className="mt-1 text-xs text-slate-400">{resource.mimeType ?? "text/plain"}</div>
                    </button>
                  );
                })
              ))}

            {activeTab === "prompts" &&
              (MCP_PROMPTS.length === 0 ? (
                <p className="p-2 text-xs text-slate-400">No MCP prompts discovered.</p>
              ) : (
                MCP_PROMPTS.map((prompt) => (
                  <button
                    key={prompt.name}
                    type="button"
                    onClick={() => void handleGetPrompt(prompt.name)}
                    className={`w-full rounded-lg border px-3 py-2 text-left transition ${
                      selectedPromptName === prompt.name
                        ? "border-indigo-500 bg-indigo-500/15 text-white"
                        : "border-transparent bg-slate-950/60 text-slate-300 hover:border-slate-700"
                    }`}
                  >
                    <div className="font-mono text-xs font-semibold">{prompt.name}</div>
                    {prompt.description ? (
                      <div className="mt-1 text-xs text-slate-400">{prompt.description}</div>
                    ) : null}
                  </button>
                ))
              ))}

            {activeTab === "skills" &&
              (MCP_SKILLS.length === 0 ? (
                <p className="p-2 text-xs text-slate-400">No MCP skills discovered.</p>
              ) : (
                MCP_SKILLS.map((skill) => (
                  <div key={skill.name} className="rounded-lg border border-slate-800 bg-slate-950/60 px-3 py-2">
                    <div className="font-mono text-xs font-semibold text-slate-100">{skill.name}</div>
                    {skill.description ? (
                      <div className="mt-1 text-xs text-slate-400">{skill.description}</div>
                    ) : null}
                  </div>
                ))
              ))}
          </div>
        </aside>

        <section className="space-y-6 lg:col-span-8">
          {errorText ? (
            <div className="rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-3 text-sm text-rose-200">
              {errorText}
            </div>
          ) : null}

          {activeTab === "tools" && selectedTool ? (
            <div className="space-y-4 rounded-xl border border-slate-800 bg-slate-900/70 p-5">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <h2 className="font-mono text-base font-semibold text-white">{selectedTool.name}</h2>
                  {selectedTool.description ? (
                    <p className="mt-1 text-xs text-slate-400">{selectedTool.description}</p>
                  ) : null}
                </div>
                <button
                  type="button"
                  disabled={isLoading}
                  onClick={() => void handleRunTool()}
                  className="inline-flex items-center gap-2 rounded-lg bg-indigo-500 px-4 py-2 text-sm font-medium text-white transition hover:bg-indigo-400 disabled:opacity-50"
                >
                  <Play className="h-4 w-4" />
                  <span>{isLoading ? "Running..." : "Invoke Tool"}</span>
                </button>
              </div>

              <div>
                <label className="mb-2 block text-xs font-medium text-slate-300">
                  Tool Arguments (JSON)
                </label>
                <textarea
                  value={argumentsJson}
                  onChange={(event) => setArgumentsJson(event.target.value)}
                  rows={8}
                  className="w-full rounded-lg border border-slate-700 bg-slate-950 p-3 font-mono text-xs text-slate-100 focus:border-indigo-500 focus:outline-none"
                />
              </div>
            </div>
          ) : null}

          {surfaceMessages.length > 0 || htmlFallback ? (
            <A2UISurfaceRenderer
              messages={surfaceMessages}
              initialDataModel={
                toolResult && typeof toolResult.structuredContent === "object" && toolResult.structuredContent !== null
                  ? (toolResult.structuredContent as Record<string, unknown>)
                  : undefined
              }
              htmlFallback={htmlFallback}
              htmlTitle={selectedToolName || selectedResourceUri}
              onToolCallResult={(_toolName, result) => setToolResult(result)}
            />
          ) : null}

          {toolResult || resourceResponse || promptResponse ? (
            <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4">
              <div className="mb-2 flex items-center gap-2 text-xs font-medium text-slate-300">
                <Terminal className="h-4 w-4 text-indigo-400" />
                <span>Response Payload</span>
              </div>
              <pre className="max-h-96 overflow-auto rounded-lg bg-slate-950 p-3 font-mono text-xs text-emerald-300">
                {JSON.stringify(
                  activeTab === "resources"
                    ? resourceResponse
                    : activeTab === "prompts"
                      ? promptResponse
                      : toolResult,
                  null,
                  2,
                )}
              </pre>
            </div>
          ) : null}
        </section>
      </main>
    </div>
  );
}
"""


def _render_app_tsx() -> "str":
    """Render `src/App.tsx` mounting `ToolWorkbench`."""
    return (
        'import { ToolWorkbench } from "./components/ToolWorkbench";\n\n'
        "export function App() {\n"
        "  return <ToolWorkbench />;\n"
        "}\n"
    )


def _render_main_tsx() -> "str":
    """Render `src/main.tsx` entrypoint."""
    return (
        'import { StrictMode } from "react";\n'
        'import { createRoot } from "react-dom/client";\n'
        'import { App } from "./App";\n'
        'import "./index.css";\n\n'
        'const rootElement = document.getElementById("root");\n'
        "if (rootElement) {\n"
        "  createRoot(rootElement).render(\n"
        "    <StrictMode>\n"
        "      <App />\n"
        "    </StrictMode>,\n"
        "  );\n"
        "}\n"
    )


def _render_readme_md(app_name: "str", description: "str", base_path: "str") -> "str":
    """Render `README.md` with AI Studio Build setup and secret instructions."""
    return (
        f"# {app_name}\n\n"
        f"{description}\n\n"
        "## Quick Start\n\n"
        "```bash\n"
        "npm install\n"
        "npm run dev\n"
        "```\n\n"
        "The Express + Vite server listens on `http://0.0.0.0:3000`.\n\n"
        "## Environment Variables\n\n"
        "Configure container secrets in Google AI Studio Build or a local `.env` file (never commit secrets):\n\n"
        f"- `MCP_SERVER_URL`: Live `litestar-mcp` Streamable HTTP base or endpoint URL (default path `{base_path}`). "
        "When unset, `/api/mcp/*` automatically returns schema-derived mock fixtures for zero-backend prototyping.\n"
        "- `MCP_BEARER_TOKEN`: Optional bearer token forwarded as `Authorization: Bearer ...` by `server.ts`.\n"
        "- `GEMINI_API_KEY`: Optional Gemini API key configured in AI Studio Build runtime secrets.\n"
    )


def render_aistudio_project_files(
    *,
    app_name: "str",
    description: "str",
    base_path: "str",
    tools: "Sequence[Mapping[str, Any]]",
    resources: "Sequence[Mapping[str, Any]]",
    prompts: "Sequence[Mapping[str, Any]]",
    skills: "Sequence[Mapping[str, Any]]",
    surfaces: "Sequence[Any]",
) -> "dict[str, str]":
    """Render all relative POSIX file paths and UTF-8 contents for a Google AI Studio Build project.

    Args:
        app_name: Human-readable application title.
        description: Application summary for `metadata.json` and `README.md`.
        base_path: MCP Streamable HTTP endpoint path (for example `"/mcp"`).
        tools: Discovered MCP tool descriptor mappings.
        resources: Discovered MCP resource and resource-template mappings.
        prompts: Discovered MCP prompt descriptor mappings.
        skills: Discovered MCP skill descriptor mappings.
        surfaces: Discovered A2UI / SEP-1865 surface links.

    Returns:
        Sorted mapping of relative POSIX file paths to UTF-8 file contents.
    """
    package_name = _sanitize_package_name(app_name)
    normalized_base_path = _normalize_base_path(base_path)
    files: dict[str, str] = {
        ".env.example": _render_env_example(),
        "README.md": _render_readme_md(app_name, description, normalized_base_path),
        "index.html": _render_index_html(app_name, description),
        "metadata.json": _render_metadata_json(app_name, description),
        "package.json": _render_package_json(package_name),
        "server.ts": _render_server_ts(normalized_base_path),
        "src/App.tsx": _render_app_tsx(),
        "src/catalog/generatedCatalog.ts": _render_generated_catalog_ts(
            app_name=app_name,
            description=description,
            base_path=normalized_base_path,
            tools=tools,
            resources=resources,
            prompts=prompts,
            skills=skills,
            surfaces=surfaces,
        ),
        "src/components/A2UISurfaceRenderer.tsx": _render_a2ui_surface_renderer_tsx(),
        "src/components/ToolWorkbench.tsx": _render_tool_workbench_tsx(),
        "src/index.css": _render_index_css(),
        "src/main.tsx": _render_main_tsx(),
        "src/mocks/mcpMocks.ts": _render_mcp_mocks_ts(tools, resources),
        "src/types/mcp.ts": _render_types_mcp_ts(),
        "tsconfig.json": _render_tsconfig_json(),
        "vite.config.ts": _render_vite_config_ts(),
    }
    return dict(sorted(files.items()))
