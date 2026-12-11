"""Unit tests for OpenAPI 3.x importer, `$ref` resolution, SSRF checks, and HTTP dispatch."""

import ast
import copy
import json
import tokenize
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
import yaml

from litestar_mcp.core.jsonrpc import INVALID_PARAMS, JSONRPCErrorException
from litestar_mcp.mcp import openapi_import as openapi_import_module
from litestar_mcp.mcp._network import OutboundURLPolicy, URLPolicyError
from litestar_mcp.mcp.openapi_import import (
    OpenAPIImportConfig,
    OpenAPIProvider,
    import_openapi,
    resolve_openapi_refs,
)
from litestar_mcp.mcp.providers import Provider


def _petstore_v30_spec() -> dict[str, Any]:
    """Return a representative OpenAPI 3.0.3 specification mapping."""
    return {
        "openapi": "3.0.3",
        "info": {"title": "PetStore API", "version": "2026-beta"},
        "servers": [{"url": "https://api.example.test/v1"}],
        "components": {
            "parameters": {
                "TraceHeader": {
                    "name": "X-Trace-Id",
                    "in": "header",
                    "description": "Distributed trace identifier",
                    "required": False,
                    "schema": {"type": "string"},
                },
                "LimitQuery": {
                    "name": "limit",
                    "in": "query",
                    "description": "Maximum number of items",
                    "required": False,
                    "schema": {"type": "integer", "minimum": 1, "maximum": 100},
                },
            },
            "schemas": {
                "PetInput": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "tag": {"type": "string", "nullable": True},
                    },
                    "required": ["name"],
                },
            },
            "requestBodies": {
                "CreatePetBody": {
                    "description": "Pet creation payload",
                    "required": True,
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/PetInput"},
                        }
                    },
                }
            },
        },
        "paths": {
            "/pets": {
                "parameters": [
                    {"$ref": "#/components/parameters/TraceHeader"},
                    {
                        "name": "tenant",
                        "in": "query",
                        "description": "Path default tenant",
                        "required": False,
                        "schema": {"type": "string"},
                    },
                ],
                "get": {
                    "operationId": "listPets",
                    "summary": "List pets",
                    "description": "Return all registered pets.",
                    "tags": ["pets", "public"],
                    "parameters": [
                        {"$ref": "#/components/parameters/LimitQuery"},
                        {
                            "name": "tenant",
                            "in": "query",
                            "description": "Operation-overridden tenant",
                            "required": True,
                            "schema": {"type": "string"},
                        },
                    ],
                },
                "post": {
                    "operationId": "createPet",
                    "summary": "Create pet",
                    "tags": ["pets", "write"],
                    "requestBody": {"$ref": "#/components/requestBodies/CreatePetBody"},
                },
                "query": {
                    "operationId": "queryPets",
                    "summary": "Query pets",
                    "tags": ["pets", "search"],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/vnd.petstore+json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"filter": {"type": "string"}},
                                }
                            }
                        },
                    },
                },
            },
            "/pets/{pet_id}": {
                "head": {
                    "operationId": "headPet",
                    "tags": ["pets"],
                },
                "put": {
                    "operationId": "replacePet",
                    "tags": ["pets", "write"],
                    "parameters": [
                        {
                            "name": "pet_id",
                            "in": "path",
                            "required": True,
                            "description": "Pet identifier",
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "pet_id",
                            "in": "query",
                            "required": False,
                            "schema": {"type": "string"},
                        },
                        {
                            "name": "pet_id",
                            "in": "header",
                            "required": False,
                            "schema": {"type": "string"},
                        },
                    ],
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"$ref": "#/components/schemas/PetInput"},
                            }
                        },
                    },
                },
                "patch": {
                    "operationId": "patchPet",
                    "tags": ["pets", "write"],
                    "requestBody": {
                        "required": False,
                        "content": {
                            "application/merge-patch+json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {"name": {"type": "string"}},
                                }
                            }
                        },
                    },
                },
                "delete": {
                    "operationId": "deletePet",
                    "tags": ["pets", "admin"],
                },
            },
        },
    }


def _petstore_v31_yaml() -> str:
    """Return an OpenAPI 3.1.0 YAML document using pathItem `$ref` and sibling overrides."""
    doc: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {"title": "Catalog API", "version": "3.1-preview"},
        "servers": [
            {
                "url": "https://{env}.catalog.example.test/{stage}",
                "variables": {
                    "env": {"default": "prod"},
                    "stage": {"default": "v2"},
                },
            }
        ],
        "components": {
            "schemas": {
                "ItemBase": {
                    "type": "object",
                    "description": "Original base description",
                    "properties": {
                        "sku": {"type": ["string", "null"]},
                    },
                }
            },
            "pathItems": {
                "ItemsCollection": {
                    "get": {
                        "summary": "Fetch catalog items",
                        "tags": ["catalog"],
                    },
                    "post": {
                        "operationId": "upsertItem",
                        "tags": ["catalog"],
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "$ref": "#/components/schemas/ItemBase",
                                        "description": "Overridden sibling description",
                                    }
                                }
                            },
                        },
                    },
                }
            },
        },
        "paths": {
            "/items": {"$ref": "#/components/pathItems/ItemsCollection"},
        },
    }
    return str(yaml.safe_dump(doc, sort_keys=False))


class _ChunkedAsyncStream(httpx2.AsyncByteStream):
    """Streaming response body yielding fixed byte chunks for bounded-read tests."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source_kind",
    ["dict", "json_str", "json_bytes", "yaml_str", "yaml_bytes", "json_path", "yaml_path"],
)
async def test_import_openapi_parses_all_input_formats(source_kind: str, tmp_path: Path) -> None:
    """Verify `import_openapi` loads dicts, JSON/YAML strings and bytes, and local files."""
    spec_dict = _petstore_v30_spec()
    source: Any
    if source_kind == "dict":
        source = spec_dict
    elif source_kind == "json_str":
        source = json.dumps(spec_dict)
    elif source_kind == "json_bytes":
        source = json.dumps(spec_dict).encode("utf-8")
    elif source_kind == "yaml_str":
        source = yaml.safe_dump(spec_dict, sort_keys=False)
    elif source_kind == "yaml_bytes":
        source = yaml.safe_dump(spec_dict, sort_keys=False).encode("utf-8")
    elif source_kind == "json_path":
        path = tmp_path / "openapi.json"
        path.write_text(json.dumps(spec_dict), encoding="utf-8")
        source = path
    else:
        path = tmp_path / "openapi.yaml"
        path.write_text(yaml.safe_dump(spec_dict, sort_keys=False), encoding="utf-8")
        source = path

    provider = import_openapi(source, allowed_hosts=("api.example.test",))
    assert isinstance(provider, OpenAPIProvider)
    assert isinstance(provider, Provider)
    assert provider.name == "PetStore API"
    assert provider.base_url == "https://api.example.test/v1"

    tools = await provider.list_tools()
    tool_map = {tool.name: tool for tool in tools}
    assert set(tool_map) == {
        "listPets",
        "createPet",
        "queryPets",
        "headPet",
        "replacePet",
        "patchPet",
        "deletePet",
    }

    list_pets = tool_map["listPets"]
    assert list_pets.description == "Return all registered pets."
    assert list_pets.title == "List pets"
    assert list_pets.tags == ("pets", "public")
    assert list_pets.version is None
    assert list_pets.meta is not None
    assert list_pets.meta["openapi"]["version"] == "2026-beta"
    assert list_pets.meta["openapi"]["method"] == "GET"
    assert list_pets.meta["openapi"]["path"] == "/pets"
    assert list_pets.input_schema["properties"]["tenant"]["description"] == "Operation-overridden tenant"
    assert "X-Trace-Id" in list_pets.input_schema["properties"]
    assert "limit" in list_pets.input_schema["properties"]
    assert list_pets.input_schema["required"] == ["tenant"]

    replace_pet = tool_map["replacePet"]
    assert set(replace_pet.input_schema["properties"]) == {"pet_id", "query_pet_id", "header_pet_id", "body"}
    assert set(replace_pet.input_schema["required"]) == {"pet_id", "body"}
    assert replace_pet.input_schema["properties"]["body"]["properties"]["name"] == {"type": "string"}


@pytest.mark.asyncio
async def test_import_openapi_31_yaml_server_vars_path_item_ref_and_siblings() -> None:
    """Verify OpenAPI 3.1 YAML variable substitution, pathItem `$ref`, fallback names, and siblings."""
    provider = import_openapi(
        _petstore_v31_yaml(),
        name="catalog",
        allowed_hosts=("prod.catalog.example.test",),
    )
    assert provider.name == "catalog"
    assert provider.base_url == "https://prod.catalog.example.test/v2"

    tools = {tool.name: tool for tool in await provider.list_tools()}
    assert set(tools) == {"get_items", "upsertItem"}
    assert tools["get_items"].description == "Fetch catalog items"
    assert tools["get_items"].title == "Fetch catalog items"
    assert tools["get_items"].tags == ("catalog",)
    assert tools["get_items"].version is None

    upsert_body = tools["upsertItem"].input_schema["properties"]["body"]
    assert upsert_body["description"] == "Overridden sibling description"
    assert upsert_body["properties"]["sku"] == {"type": ["string", "null"]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "expected_annotations"),
    [
        ("listPets", {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}),
        ("headPet", {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}),
        ("queryPets", {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}),
        ("createPet", {"readOnlyHint": False}),
        ("patchPet", {"readOnlyHint": False}),
        ("replacePet", {"readOnlyHint": False, "idempotentHint": True}),
        ("deletePet", {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True}),
    ],
)
async def test_method_annotations_match_http_semantics(
    tool_name: str,
    expected_annotations: dict[str, bool],
) -> None:
    """Verify HTTP methods infer exact MCP `ToolAnnotations` hints."""
    provider = import_openapi(_petstore_v30_spec(), allowed_hosts=("api.example.test",))
    tools = {tool.name: tool for tool in await provider.list_tools()}
    assert tools[tool_name].annotations == expected_annotations


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filter_kwargs", "expected_names"),
    [
        ({"include_operations": ("listPets", "deletePet")}, {"listPets", "deletePet"}),
        (
            {"exclude_operations": ("deletePet", "headPet")},
            {"listPets", "createPet", "queryPets", "replacePet", "patchPet"},
        ),
        ({"include_tags": ("write",)}, {"createPet", "replacePet", "patchPet"}),
        ({"exclude_tags": ("write", "admin")}, {"listPets", "queryPets", "headPet"}),
        ({"include_tags": ("pets",), "exclude_tags": ("admin", "write")}, {"listPets", "queryPets", "headPet"}),
        ({"include_operations": ()}, set()),
    ],
)
async def test_operation_and_tag_filtering(
    filter_kwargs: dict[str, Any],
    expected_names: set[str],
) -> None:
    """Verify operation allowlists/denylists and tag allowlists/denylists filter tools."""
    provider = import_openapi(_petstore_v30_spec(), allowed_hosts=("api.example.test",), **filter_kwargs)
    names = {tool.name for tool in await provider.list_tools()}
    assert names == expected_names


@pytest.mark.asyncio
async def test_include_methods_and_duplicate_operation_names() -> None:
    """Verify `include_methods` filtering and duplicate name disambiguation."""
    spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "servers": [{"url": "https://api.example.test"}],
        "paths": {
            "/alpha": {
                "get": {"operationId": "dupOp"},
                "options": {"operationId": "alphaOptions"},
            },
            "/beta": {
                "get": {"operationId": "dupOp"},
                "post": {"operationId": "createBeta"},
            },
        },
    }
    config = OpenAPIImportConfig(
        url_policy=OutboundURLPolicy(allowed_hosts=("api.example.test",)),
        include_methods=("GET", "OPTIONS"),
    )
    provider = import_openapi(spec, config=config)
    tools = {tool.name: tool for tool in await provider.list_tools()}
    assert set(tools) == {"dupOp", "dupOp_2", "alphaOptions"}
    assert tools["alphaOptions"].annotations is None


@pytest.mark.parametrize(
    ("invalid_spec", "expected_exc"),
    [
        ({"swagger": "2.0", "paths": {}}, ValueError),
        ({"openapi": "2.0.0", "paths": {}}, ValueError),
        ({"openapi": "4.0.0", "paths": {}}, ValueError),
        ({"paths": {}}, ValueError),
        ({"openapi": "3.1.0"}, ValueError),
        ({"openapi": "3.1.0", "paths": "not-a-dict"}, ValueError),
        ("https://api.example.test/openapi.json", ValueError),
        ("http://api.example.test/openapi.yaml", ValueError),
        ("file:///etc/passwd", ValueError),
        ("- just\n- a\n- list\n", ValueError),
        ("not: [valid: yaml", ValueError),
        (12345, TypeError),
        (["not", "a", "spec"], TypeError),
    ],
)
def test_import_openapi_rejects_invalid_specs(invalid_spec: Any, expected_exc: type[Exception]) -> None:
    """Verify Swagger 2.0, malformed specs, remote URLs, and invalid types fail closed."""
    with pytest.raises(expected_exc):
        import_openapi(invalid_spec, base_url="https://api.example.test", allowed_hosts=("api.example.test",))


@pytest.mark.parametrize("kind", ["str", "bytes", "path"])
def test_import_openapi_enforces_max_spec_bytes_before_parsing(
    kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `max_spec_bytes` rejects oversized payloads before decoding or reading local files."""
    payload = "x" * 128
    source: Any
    if kind == "str":
        source = payload
    elif kind == "bytes":
        source = payload.encode("utf-8")
    else:
        spec_file = tmp_path / "huge.yaml"
        spec_file.write_text(payload, encoding="utf-8")
        source = spec_file

    def _forbid_yaml_load(*_args: Any, **_kwargs: Any) -> Any:
        msg = "yaml.safe_load must not be called for oversized specs"
        raise AssertionError(msg)

    monkeypatch.setattr(yaml, "safe_load", _forbid_yaml_load)
    config = OpenAPIImportConfig(
        base_url="https://api.example.test",
        url_policy=OutboundURLPolicy(allowed_hosts=("api.example.test",)),
        max_spec_bytes=64,
    )
    with pytest.raises(ValueError, match="max_spec_bytes"):
        import_openapi(source, config=config)


def test_resolve_openapi_refs_local_rfc6901_and_siblings() -> None:
    """Verify RFC 6901 `~1`/`~0` unescaping, array indexing, sibling overlays, and non-mutation."""
    document: dict[str, Any] = {
        "components": {
            "schemas": {
                "pet/cat~v1": {
                    "type": "object",
                    "description": "Base cat",
                    "properties": {
                        "name": {"type": "string"},
                        "$ref": {"type": "string"},
                    },
                },
                "tilde~1key": {"type": "integer"},
            },
            "examples": [{"type": "string", "enum": ["first"]}, {"type": "string", "enum": ["second"]}],
        }
    }
    snapshot = copy.deepcopy(document)
    node = {
        "cat": {
            "$ref": "#/components/schemas/pet~1cat~0v1",
            "description": "Sibling override",
            "deprecated": True,
        },
        "tilde": {"$ref": "#/components/schemas/tilde~01key"},
        "example": {"$ref": "#/components/examples/1"},
    }
    resolved = resolve_openapi_refs(node, document)
    assert document == snapshot
    assert resolved["cat"]["description"] == "Sibling override"
    assert resolved["cat"]["deprecated"] is True
    assert resolved["cat"]["properties"]["$ref"] == {"type": "string"}
    assert resolved["tilde"] == {"type": "integer"}
    assert resolved["example"] == {"type": "string", "enum": ["second"]}


def test_resolve_openapi_refs_breaks_cycles_and_max_depth() -> None:
    """Verify recursive cycles and chains beyond `max_depth` terminate with `{'type': 'object'}`."""
    cyclic_doc: dict[str, Any] = {
        "components": {
            "schemas": {
                "TreeNode": {
                    "type": "object",
                    "properties": {
                        "label": {"type": "string"},
                        "child": {"$ref": "#/components/schemas/TreeNode"},
                    },
                },
                "A": {"type": "object", "properties": {"b": {"$ref": "#/components/schemas/B"}}},
                "B": {"type": "object", "properties": {"c": {"$ref": "#/components/schemas/C"}}},
                "C": {"type": "object", "properties": {"leaf": {"type": "string"}}},
            }
        }
    }
    resolved_tree = resolve_openapi_refs({"$ref": "#/components/schemas/TreeNode"}, cyclic_doc)
    assert resolved_tree == {
        "type": "object",
        "properties": {
            "label": {"type": "string"},
            "child": {"type": "object"},
        },
    }

    resolved_depth = resolve_openapi_refs({"$ref": "#/components/schemas/A"}, cyclic_doc, max_depth=2)
    assert resolved_depth == {
        "type": "object",
        "properties": {
            "b": {
                "type": "object",
                "properties": {"c": {"type": "object"}},
            }
        },
    }

    mutual_doc: dict[str, Any] = {
        "components": {
            "schemas": {
                "Left": {"type": "object", "properties": {"right": {"$ref": "#/components/schemas/Right"}}},
                "Right": {"type": "object", "properties": {"left": {"$ref": "#/components/schemas/Left"}}},
            }
        }
    }
    resolved_mutual = resolve_openapi_refs({"$ref": "#/components/schemas/Left"}, mutual_doc)
    assert resolved_mutual == {
        "type": "object",
        "properties": {
            "right": {
                "type": "object",
                "properties": {"left": {"type": "object"}},
            }
        },
    }


@pytest.mark.parametrize(
    "bad_ref",
    [
        "https://evil.example/schema.json",
        "http://169.254.169.254/latest/meta-data",
        "file:///etc/passwd",
        "../other.yaml#/components/schemas/Secret",
        "./local.json#/Foo",
        "#",
        "",
        "#/components/schemas/DoesNotExist",
        "#/components/examples/99",
        123,
    ],
)
def test_resolve_openapi_refs_rejects_external_and_missing_refs(bad_ref: Any) -> None:
    """Verify external, relative, invalid, and missing `$ref` pointers raise `ValueError`."""
    document: dict[str, Any] = {"components": {"schemas": {}, "examples": [{"type": "string"}]}}
    with pytest.raises(ValueError):
        resolve_openapi_refs({"$ref": bad_ref}, document)


def test_resolve_openapi_refs_enforces_max_resolutions_limit() -> None:
    """Verify exceeding `max_resolutions` raises `ValueError` both standalone and during import."""
    doc: dict[str, Any] = {
        "openapi": "3.1.0",
        "servers": [{"url": "https://api.example.test"}],
        "components": {
            "schemas": {
                "S": {"type": "string"},
            }
        },
        "paths": {
            "/items": {
                "post": {
                    "operationId": "create",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "a": {"$ref": "#/components/schemas/S"},
                                        "b": {"$ref": "#/components/schemas/S"},
                                        "c": {"$ref": "#/components/schemas/S"},
                                    },
                                }
                            }
                        },
                    },
                }
            }
        },
    }
    schema_node = doc["paths"]["/items"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    with pytest.raises(ValueError, match="exceeded limit"):
        resolve_openapi_refs(schema_node, doc, max_resolutions=2)

    config = OpenAPIImportConfig(
        url_policy=OutboundURLPolicy(allowed_hosts=("api.example.test",)),
        max_ref_resolutions=2,
    )
    with pytest.raises(ValueError, match="exceeded limit"):
        import_openapi(doc, config=config)


@pytest.mark.parametrize(
    ("server_url", "kwargs"),
    [
        ("https://api.example.test/v1", {}),
        ("https://other.example.test/v1", {"allowed_hosts": ("api.example.test",)}),
        ("https://127.0.0.1/v1", {"allowed_hosts": ("127.0.0.1",)}),
        ("https://169.254.169.254/v1", {"allowed_hosts": ("169.254.169.254",)}),
        ("https://10.0.0.5/v1", {"allowed_hosts": ("10.0.0.5",)}),
        ("https://localhost/v1", {"allowed_hosts": ("localhost",)}),
        ("http://api.example.test/v1", {"allowed_hosts": ("api.example.test",)}),
        ("/relative/v1", {"allowed_hosts": ("api.example.test",)}),
        ("https://user:pass@api.example.test/v1", {"allowed_hosts": ("api.example.test",)}),
    ],
)
def test_ssrf_base_url_validation_fails_closed(server_url: str, kwargs: dict[str, Any]) -> None:
    """Verify SSRF policy rejects empty allowlists, private IPs, insecure HTTP, and relative URLs."""
    spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "servers": [{"url": server_url}],
        "paths": {},
    }
    with pytest.raises(URLPolicyError):
        import_openapi(spec, **kwargs)


def test_ssrf_opt_ins_and_unresolved_server_variables() -> None:
    """Verify explicit opt-ins work and unresolved server variables fail closed."""
    spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "servers": [{"url": "http://127.0.0.1:8080/api"}],
        "paths": {},
    }
    provider = import_openapi(
        spec,
        allowed_hosts=("127.0.0.1:8080",),
        allow_insecure_http=True,
        allow_private_networks=True,
    )
    assert provider.base_url == "http://127.0.0.1:8080/api"

    unresolved_spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "servers": [{"url": "https://{env}.example.test"}],
        "paths": {},
    }
    with pytest.raises(ValueError, match="env"):
        import_openapi(unresolved_spec, allowed_hosts=("prod.example.test",))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad_path_id", "expected_fragment"),
    [
        ("..", b"%2E%2E"),
        ("../admin", b"%2E%2E%2Fadmin"),
        ("a/b/../c", b"a%2Fb%2F%2E%2E%2Fc"),
        ("./secret", b"%2E%2Fsecret"),
    ],
)
async def test_path_parameter_traversal_is_percent_encoded(
    bad_path_id: str,
    expected_fragment: bytes,
) -> None:
    """Verify path parameters containing `/` or `..` are percent-encoded (`%2F` / `%2E`)."""
    captured_raw_paths: list[bytes] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured_raw_paths.append(request.url.raw_path)
        return httpx2.Response(200, json={"ok": True})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_handler)) as client:
        provider = import_openapi(
            _petstore_v30_spec(),
            allowed_hosts=("api.example.test",),
            client=client,
        )
        result = await provider.call_tool("deletePet", {"pet_id": bad_path_id})

    assert result["isError"] is False
    assert len(captured_raw_paths) == 1
    raw_path = captured_raw_paths[0]
    assert raw_path.startswith(b"/v1/pets/")
    assert expected_fragment in raw_path
    assert b"/../" not in raw_path
    assert not raw_path.endswith(b"/..")


@pytest.mark.asyncio
async def test_live_dispatch_path_query_header_body_and_forbidden_headers() -> None:
    """Verify full dispatch across path/query/header/body, prefix preservation, and header stripping."""
    captured: list[httpx2.Request] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        if request.method == "PUT":
            return httpx2.Response(200, json={"updated": True, "path": request.url.path})
        if request.method == "QUERY":
            return httpx2.Response(
                200,
                content=json.dumps({"matches": 2}).encode("utf-8"),
                headers={"content-type": "application/vnd.petstore+json; charset=utf-8"},
            )
        return httpx2.Response(200, json=["cat", "dog"])

    spec = _petstore_v30_spec()
    spec["paths"]["/pets/{pet_id}"]["put"]["parameters"].extend(
        [
            {"name": "Cookie", "in": "header", "required": False, "schema": {"type": "string"}},
            {"name": "Host", "in": "header", "required": False, "schema": {"type": "string"}},
        ]
    )

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_handler)) as client:
        provider = import_openapi(
            spec,
            allowed_hosts=("api.example.test",),
            headers={
                "Authorization": "Bearer test-token-placeholder",
                "Cookie": "session=forbidden",
                "Transfer-Encoding": "chunked",
            },
            client=client,
        )
        put_result = await provider.call_tool(
            "replacePet",
            {
                "pet_id": "42",
                "query_pet_id": "alias",
                "header_pet_id": "hdr-42",
                "Cookie": "injected=1",
                "Host": "evil.example",
                "body": {"name": "Milo"},
            },
        )
        query_result = await provider.call_tool("queryPets", {"body": {"filter": "cat"}})
        list_result = await provider.call_tool("listPets", {"tenant": "acme", "limit": 5})

    assert put_result["isError"] is False
    assert put_result["structuredContent"] == {"updated": True, "path": "/v1/pets/42"}
    assert json.loads(put_result["content"][0]["text"]) == {"updated": True, "path": "/v1/pets/42"}

    put_req = captured[0]
    assert str(put_req.url) == "https://api.example.test/v1/pets/42?pet_id=alias"
    assert put_req.headers["authorization"] == "Bearer test-token-placeholder"
    assert put_req.headers["pet_id"] == "hdr-42"
    assert put_req.headers["content-type"] == "application/json"
    assert put_req.headers["host"] == "api.example.test"
    assert "cookie" not in put_req.headers
    assert "transfer-encoding" not in put_req.headers
    assert json.loads(put_req.content.decode("utf-8")) == {"name": "Milo"}

    assert query_result["isError"] is False
    assert query_result["structuredContent"] == {"matches": 2}
    assert captured[1].method == "QUERY"
    assert captured[1].headers["content-type"] == "application/vnd.petstore+json"

    assert list_result["isError"] is False
    assert "structuredContent" not in list_result
    assert json.loads(list_result["content"][0]["text"]) == ["cat", "dog"]
    assert str(captured[2].url) == "https://api.example.test/v1/pets?tenant=acme&limit=5"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "response_kwargs", "expected_error", "expected_substring"),
    [
        (204, {}, False, ""),
        (200, {"text": "plain text ok"}, False, "plain text ok"),
        (302, {"headers": {"location": "http://169.254.169.254/"}}, True, "302"),
        (307, {"headers": {"location": "https://api.example.test/other"}}, True, "307"),
        (404, {"json": {"detail": "pet missing"}}, True, "404"),
        (500, {"text": "internal failure"}, True, "internal failure"),
    ],
)
async def test_http_status_mapping_and_redirect_blocking(
    status_code: int,
    response_kwargs: dict[str, Any],
    expected_error: bool,
    expected_substring: str,
) -> None:
    """Verify `2xx`, `3xx` redirect blocking, and `4xx`/`5xx` mapping to MCP `CallToolResult`."""
    call_count = 0

    def _handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal call_count
        call_count += 1
        return httpx2.Response(status_code, **response_kwargs)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_handler), follow_redirects=True) as client:
        provider = import_openapi(
            _petstore_v30_spec(),
            allowed_hosts=("api.example.test",),
            client=client,
        )
        result = await provider.call_tool("deletePet", {"pet_id": "7"})

    assert call_count == 1
    assert result["isError"] is expected_error
    assert expected_substring in result["content"][0]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["content_length", "streaming_chunks"])
async def test_max_response_bytes_truncation_returns_error(mode: str) -> None:
    """Verify responses exceeding `max_response_bytes` abort streaming and return `isError: True`."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if mode == "content_length":
            return httpx2.Response(200, content=b"a" * 128, headers={"content-type": "text/plain"})
        return httpx2.Response(
            200,
            stream=_ChunkedAsyncStream([b"a" * 40, b"b" * 40, b"c" * 40]),
            headers={"content-type": "text/plain"},
        )

    config = OpenAPIImportConfig(
        url_policy=OutboundURLPolicy(allowed_hosts=("api.example.test",)),
        max_response_bytes=64,
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_handler)) as client:
        provider = import_openapi(_petstore_v30_spec(), config=config, client=client)
        result = await provider.call_tool("deletePet", {"pet_id": "9"})

    assert result["isError"] is True
    assert "max_response_bytes" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_live_mode_runs_dns_ssrf_check_and_closes_owned_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `client is None` invokes `resolve_and_validate_url` and creates a non-redirecting client."""
    dns_calls: list[str] = []

    async def _fake_resolve(url: str, *, policy: OutboundURLPolicy | None = None) -> str:
        dns_calls.append(url)
        msg = f"DNS rebinding blocked for {url}"
        raise URLPolicyError(msg)

    monkeypatch.setattr(openapi_import_module, "resolve_and_validate_url", _fake_resolve)
    provider = import_openapi(_petstore_v30_spec(), allowed_hosts=("api.example.test",))

    with pytest.raises(URLPolicyError, match="DNS rebinding blocked"):
        await provider.call_tool("deletePet", {"pet_id": "1"})

    assert dns_calls == ["https://api.example.test/v1/pets/1"]
    owned = provider._get_client()
    assert owned.follow_redirects is False
    await provider.close()
    assert owned.is_closed is True
    await provider.close()


@pytest.mark.asyncio
async def test_provider_non_tool_methods_and_invalid_call_errors() -> None:
    """Verify empty resource/prompt lists, `INVALID_PARAMS` error paths, and custom client ownership."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        msg = "simulated transport failure"
        raise httpx2.ConnectError(msg, request=request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_handler)) as client:
        provider = import_openapi(_petstore_v30_spec(), allowed_hosts=("api.example.test",), client=client)
        assert await provider.list_resources() == ()
        assert await provider.list_resource_templates() == ()
        assert await provider.list_prompts() == ()

        with pytest.raises(JSONRPCErrorException) as res_exc:
            await provider.read_resource("openapi://missing")
        assert res_exc.value.error.code == INVALID_PARAMS

        with pytest.raises(JSONRPCErrorException) as prompt_exc:
            await provider.get_prompt("missing", {})
        assert prompt_exc.value.error.code == INVALID_PARAMS

        with pytest.raises(JSONRPCErrorException) as unknown_exc:
            await provider.call_tool("doesNotExist", {})
        assert unknown_exc.value.error.code == INVALID_PARAMS

        with pytest.raises(JSONRPCErrorException) as version_exc:
            await provider.call_tool("deletePet", {"pet_id": "1"}, version="1.0.0")
        assert version_exc.value.error.code == INVALID_PARAMS

        with pytest.raises(JSONRPCErrorException) as missing_path_exc:
            await provider.call_tool("deletePet", {})
        assert missing_path_exc.value.error.code == INVALID_PARAMS

        with pytest.raises(JSONRPCErrorException) as missing_query_exc:
            await provider.call_tool("listPets", {})
        assert missing_query_exc.value.error.code == INVALID_PARAMS

        with pytest.raises(JSONRPCErrorException) as missing_body_exc:
            await provider.call_tool("createPet", {})
        assert missing_body_exc.value.error.code == INVALID_PARAMS

        with pytest.raises(JSONRPCErrorException) as crlf_exc:
            await provider.call_tool("listPets", {"tenant": "acme", "X-Trace-Id": "bad\r\nX-Evil: 1"})
        assert crlf_exc.value.error.code == INVALID_PARAMS

        network_err = await provider.call_tool("deletePet", {"pet_id": "1"})
        assert network_err["isError"] is True
        assert "HTTP request failed" in network_err["content"][0]["text"]

        await provider.close()
        assert client.is_closed is False


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"timeout": 0},
        {"timeout": -5.0},
        {"timeout": float("nan")},
        {"timeout": float("inf")},
        {"timeout": True},
        {"max_ref_depth": -1},
        {"max_ref_resolutions": -1},
        {"max_spec_bytes": 0},
        {"max_response_bytes": 0},
    ],
)
def test_config_rejects_invalid_numeric_bounds(bad_kwargs: dict[str, Any]) -> None:
    """Verify `OpenAPIImportConfig` rejects non-positive or non-finite numeric bounds."""
    with pytest.raises(ValueError):
        OpenAPIImportConfig(**bad_kwargs)


def test_static_headers_reject_crlf_injection() -> None:
    """Verify CRLF characters in static `headers` fail closed at import time."""
    with pytest.raises(ValueError, match="control characters"):
        import_openapi(
            _petstore_v30_spec(),
            allowed_hosts=("api.example.test",),
            headers={"X-Custom": "good\r\nInjected: yes"},
        )


@pytest.mark.asyncio
async def test_config_override_and_query_list_bool_serialization() -> None:
    """Verify explicit `base_url` overrides relative servers, and list/bool query params format cleanly."""
    captured: list[httpx2.Request] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json={"ok": True})

    spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "servers": [{"url": "/relative-ignored"}],
        "paths": {
            "/search": {
                "get": {
                    "operationId": "searchItems",
                    "parameters": [
                        {"name": "tag", "in": "query", "schema": {"type": "array", "items": {"type": "string"}}},
                        {"name": "active", "in": "query", "schema": {"type": "boolean"}},
                    ],
                }
            }
        },
    }
    base_cfg = OpenAPIImportConfig(
        url_policy=OutboundURLPolicy(allowed_hosts=("search.example.test",)),
        headers={"X-Base": "one"},
        timeout=12.0,
    )
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_handler)) as client:
        provider = import_openapi(
            spec,
            config=base_cfg,
            base_url="https://search.example.test/api/v2",
            headers={"X-Extra": "two"},
            client=client,
        )
        assert provider.config.timeout == 12.0
        result = await provider.call_tool("searchItems", {"tag": ["a", "b"], "active": True})

    assert result["isError"] is False
    assert str(captured[0].url) == "https://search.example.test/api/v2/search?tag=a&tag=b&active=true"
    assert captured[0].headers["x-base"] == "one"
    assert captured[0].headers["x-extra"] == "two"


def test_openapi_import_module_source_hygiene() -> None:
    """Verify `litestar_mcp/mcp/openapi_import.py` has no future annotations and zero `#` comments."""
    source_path = Path(openapi_import_module.__file__)
    text = source_path.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=str(source_path))
    has_future_annotations = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "__future__"
        and any(alias.name == "annotations" for alias in node.names)
        for node in tree.body
    )
    assert not has_future_annotations
    with source_path.open("rb") as handle:
        comments = [tok for tok in tokenize.tokenize(handle.readline) if tok.type == tokenize.COMMENT]
    assert comments == []


@pytest.mark.asyncio
async def test_custom_network_client_still_runs_dns_ssrf_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Custom `httpx2.AsyncClient` using network `AsyncHTTPTransport` still runs `resolve_and_validate_url`."""
    dns_calls: list[str] = []

    async def _fake_resolve(url: str, *, policy: OutboundURLPolicy | None = None) -> str:
        dns_calls.append(url)
        msg = f"DNS check enforced for {url}"
        raise URLPolicyError(msg)

    monkeypatch.setattr(openapi_import_module, "resolve_and_validate_url", _fake_resolve)
    async with httpx2.AsyncClient() as network_client:
        provider = import_openapi(_petstore_v30_spec(), allowed_hosts=("api.example.test",), client=network_client)
        with pytest.raises(URLPolicyError, match="DNS check enforced"):
            await provider.call_tool("deletePet", {"pet_id": "1"})

    assert dns_calls == ["https://api.example.test/v1/pets/1"]


@pytest.mark.asyncio
async def test_owned_client_attaches_cookie_stripping_and_clearing_hooks() -> None:
    """Owned `httpx2.AsyncClient` strips outbound cookies and clears its cookie jar after responses."""
    provider = import_openapi(_petstore_v30_spec(), allowed_hosts=("api.example.test",))
    owned = provider._get_client()
    try:
        assert len(owned.event_hooks["request"]) == 1
        assert len(owned.event_hooks["response"]) == 1
        owned.cookies.set("session", "leak", domain="api.example.test")
        req = httpx2.Request("GET", "https://api.example.test/v1/pets", headers={"Cookie": "secret=1"})
        await owned.event_hooks["request"][0](req)
        assert "cookie" not in req.headers
        resp = httpx2.Response(200, request=req)
        await owned.event_hooks["response"][0](resp)
        assert len(owned.cookies) == 0
    finally:
        await provider.close()


@pytest.mark.parametrize(
    "bad_path",
    [
        "/v1/../admin",
        "/pets/%2e%2e/admin",
        "/pets/.",
        "/pets?admin=true",
        "/pets#fragment",
        "/pets\\admin",
    ],
)
def test_import_openapi_rejects_unsafe_path_templates(bad_path: str) -> None:
    r"""OpenAPI `path_template` rejects `..`/`.` segments, `?`, `#`, and `\\` at compile time."""
    spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "servers": [{"url": "https://api.example.test/v1"}],
        "paths": {bad_path: {"get": {"operationId": "badOp"}}},
    }
    with pytest.raises(ValueError):
        import_openapi(spec, allowed_hosts=("api.example.test",))


def test_join_base_url_enforces_base_path_prefix() -> None:
    """`_join_base_url` rejects paths escaping the configured `base_url` path prefix."""
    with pytest.raises(ValueError, match="escaped"):
        openapi_import_module._join_base_url("https://api.example.test/v1", "../admin")
    assert (
        openapi_import_module._join_base_url("https://api.example.test/v1", "/pets")
        == "https://api.example.test/v1/pets"
    )


@pytest.mark.parametrize(
    ("bad_name", "bad_value"),
    [
        ("X:Bad", "ok"),
        ("X Bad", "ok"),
        (" X-Space", "ok"),
        ("X-Bad\r\n", "ok"),
        ("", "ok"),
        ("X-Good", "val\r\nEvil: 1"),
    ],
)
def test_validate_header_pair_rejects_invalid_header_names_and_values(bad_name: str, bad_value: str) -> None:
    """`_validate_header_pair` rejects colons, whitespace, and CR/LF/NUL in header names and values."""
    with pytest.raises(ValueError):
        openapi_import_module._validate_header_pair(bad_name, bad_value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hop_header",
    ["Connection", "Keep-Alive", "Proxy-Authorization", "Proxy-Authenticate", "TE", "Trailers", "Upgrade"],
)
async def test_openapi_strips_all_hop_by_hop_headers(hop_header: str) -> None:
    """OpenAPI dispatch strips RFC 9110 hop-by-hop headers from static and parameter headers."""
    captured: list[httpx2.Request] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(200, json={"ok": True})

    spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "servers": [{"url": "https://api.example.test/v1"}],
        "paths": {
            "/ping": {
                "get": {
                    "operationId": "ping",
                    "parameters": [
                        {"name": hop_header, "in": "header", "required": False, "schema": {"type": "string"}}
                    ],
                }
            }
        },
    }
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(_handler)) as client:
        provider = import_openapi(
            spec,
            allowed_hosts=("api.example.test",),
            headers={hop_header: "spoofed"},
            client=client,
        )
        await provider.call_tool("ping", {hop_header: "injected"})

    assert len(captured) == 1
    assert captured[0].headers.get(hop_header.lower()) not in {"spoofed", "injected"}
    if hop_header.lower() != "connection":
        assert hop_header.lower() not in captured[0].headers


@pytest.mark.parametrize(
    "bad_kwargs",
    [
        {"allowed_hosts": "api.example.test"},
        {"allowed_hosts": b"api.example.test"},
        {"allowed_hosts": ("api.example.test",), "include_operations": "listPets"},
        {"allowed_hosts": ("api.example.test",), "exclude_operations": "deletePet"},
        {"allowed_hosts": ("api.example.test",), "include_tags": "pets"},
        {"allowed_hosts": ("api.example.test",), "exclude_tags": "admin"},
    ],
)
def test_import_openapi_rejects_bare_string_sequences(bad_kwargs: dict[str, Any]) -> None:
    """`import_openapi` rejects bare `str` or `bytes` for sequence parameters with `TypeError`."""
    with pytest.raises(TypeError):
        import_openapi(_petstore_v30_spec(), **bad_kwargs)


@pytest.mark.parametrize(
    "bad_cfg_kwargs",
    [
        {"include_operations": "listPets"},
        {"exclude_operations": b"deletePet"},
        {"include_tags": "pets"},
        {"exclude_tags": "admin"},
        {"include_methods": "GET"},
    ],
)
def test_openapi_config_rejects_bare_string_sequences(bad_cfg_kwargs: dict[str, Any]) -> None:
    """`OpenAPIImportConfig` rejects bare `str` or `bytes` for sequence parameters with `TypeError`."""
    with pytest.raises(TypeError):
        OpenAPIImportConfig(**bad_cfg_kwargs)
