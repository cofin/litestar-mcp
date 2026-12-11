"""Unit tests for native msgspec A2UI v1.0 wire models, config, and helpers."""

from types import MappingProxyType
from typing import Any, cast

import pytest

from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp.ui import (
    A2UI_BASIC_CATALOG_ID,
    A2UI_EXTENSION,
    A2UI_MCP_CATALOG_ID,
    A2UI_MIME_TYPE,
    A2UI_PROTOCOL_VERSION,
    A2UI_RENDERER_DATA_MODEL_META_KEY,
    A2UI_RESERVED_TOOLS,
    A2UI_URI_SCHEME,
    A2UIAgentFunctionResponse,
    A2UICallRendererFunction,
    A2UIConfig,
    A2UICreateSurface,
    A2UIDeleteSurface,
    A2UIMessage,
    A2UIUpdateComponents,
    A2UIUpdateDataModel,
    a2ui_reserved_tool_meta,
    a2ui_reserved_tool_schemas,
    a2ui_tool_meta,
    a2ui_tool_result,
    decode_a2ui_messages,
    encode_a2ui_messages,
    extract_a2ui_renderer_capabilities,
    extract_a2ui_renderer_data_model,
    normalize_a2ui_config,
    validate_a2ui_message,
)


@pytest.mark.parametrize(
    ("message", "expected_wire"),
    [
        (
            A2UIMessage(create_surface=A2UICreateSurface(surface_id="s1")),
            {
                "version": "1.0",
                "createSurface": {
                    "surfaceId": "s1",
                    "catalogId": A2UI_BASIC_CATALOG_ID,
                    "sendDataModel": False,
                },
            },
        ),
        (
            A2UIMessage(
                create_surface=A2UICreateSurface(
                    surface_id="s2",
                    catalog_id=A2UI_MCP_CATALOG_ID,
                    components=[{"id": "root", "component": "Text", "text": "Hi"}],
                    data_model={"count": 1},
                    send_data_model=True,
                )
            ),
            {
                "version": "1.0",
                "createSurface": {
                    "surfaceId": "s2",
                    "catalogId": A2UI_MCP_CATALOG_ID,
                    "components": [{"id": "root", "component": "Text", "text": "Hi"}],
                    "dataModel": {"count": 1},
                    "sendDataModel": True,
                },
            },
        ),
        (
            A2UIMessage(
                update_components=A2UIUpdateComponents(
                    surface_id="s1",
                    components=[{"id": "card1", "component": "Card"}],
                )
            ),
            {
                "version": "1.0",
                "updateComponents": {
                    "surfaceId": "s1",
                    "components": [{"id": "card1", "component": "Card"}],
                },
            },
        ),
        (
            A2UIMessage(update_data_model=A2UIUpdateDataModel(surface_id="s1", value=None)),
            {
                "version": "1.0",
                "updateDataModel": {
                    "surfaceId": "s1",
                    "path": "/",
                    "value": None,
                },
            },
        ),
        (
            A2UIMessage(update_data_model=A2UIUpdateDataModel(surface_id="s1", path="/x")),
            {
                "version": "1.0",
                "updateDataModel": {
                    "surfaceId": "s1",
                    "path": "/x",
                },
            },
        ),
        (
            A2UIMessage(delete_surface=A2UIDeleteSurface(surface_id="s1")),
            {
                "version": "1.0",
                "deleteSurface": {"surfaceId": "s1"},
            },
        ),
        (
            A2UIMessage(
                call_renderer_function=A2UICallRendererFunction(
                    surface_id="s1",
                    function_call_id="c1",
                    name="fn",
                )
            ),
            {
                "version": "1.0",
                "callRendererFunction": {
                    "surfaceId": "s1",
                    "functionCallId": "c1",
                    "name": "fn",
                    "arguments": {},
                },
            },
        ),
        (
            A2UIMessage(
                agent_function_response=A2UIAgentFunctionResponse(
                    function_call_id="c1",
                    value=None,
                )
            ),
            {
                "version": "1.0",
                "agentFunctionResponse": {
                    "functionCallId": "c1",
                    "value": None,
                },
            },
        ),
        (
            A2UIMessage(
                agent_function_response=A2UIAgentFunctionResponse(
                    function_call_id="c2",
                    surface_id="s1",
                    error={"code": "E_FAIL", "message": "boom"},
                )
            ),
            {
                "version": "1.0",
                "agentFunctionResponse": {
                    "functionCallId": "c2",
                    "surfaceId": "s1",
                    "error": {"code": "E_FAIL", "message": "boom"},
                },
            },
        ),
    ],
)
def test_a2ui_message_roundtrip_and_wire_defaults(
    message: A2UIMessage,
    expected_wire: dict[str, Any],
) -> None:
    """Round-tripping A2UIMessage preserves required wire defaults, camelCase keys, and explicit null vs UNSET."""
    encoded = encode_a2ui_messages([message])
    raw_items = decode_json(encoded)
    assert raw_items == [expected_wire]

    decoded_from_bytes = decode_a2ui_messages(encoded)
    assert decoded_from_bytes == [message]

    decoded_from_str = decode_a2ui_messages(encoded.decode("utf-8"))
    assert decoded_from_str == [message]

    decoded_from_mappings = decode_a2ui_messages((MappingProxyType(expected_wire),))
    assert decoded_from_mappings == [message]


def test_update_data_model_and_agent_response_null_vs_unset_distinction() -> None:
    """Explicit None serializes as JSON null while UNSET omits the wire key completely."""
    with_null = A2UIMessage(update_data_model=A2UIUpdateDataModel(surface_id="s1", path="/x", value=None))
    without_value = A2UIMessage(update_data_model=A2UIUpdateDataModel(surface_id="s1", path="/x"))
    fn_null = A2UIMessage(agent_function_response=A2UIAgentFunctionResponse(function_call_id="c1", value=None))

    raw_with_null = decode_json(encode_a2ui_messages([with_null]))[0]["updateDataModel"]
    raw_without_value = decode_json(encode_a2ui_messages([without_value]))[0]["updateDataModel"]
    raw_fn_null = decode_json(encode_a2ui_messages([fn_null]))[0]["agentFunctionResponse"]

    assert "value" in raw_with_null
    assert raw_with_null["value"] is None
    assert "value" not in raw_without_value
    assert "value" in raw_fn_null
    assert raw_fn_null["value"] is None
    assert "error" not in raw_fn_null


def test_encode_raw_mapping_messages() -> None:
    """encode_a2ui_messages converts raw camelCase mappings when explicit version is present."""
    encoded = encode_a2ui_messages([{"version": A2UI_PROTOCOL_VERSION, "deleteSurface": {"surfaceId": "s1"}}])
    decoded = decode_a2ui_messages(encoded)
    assert decoded == [A2UIMessage(delete_surface=A2UIDeleteSurface(surface_id="s1"))]


@pytest.mark.parametrize(
    "factory",
    [
        A2UIMessage,
        lambda: A2UIMessage(
            create_surface=A2UICreateSurface(surface_id="s1"),
            delete_surface=A2UIDeleteSurface(surface_id="s1"),
        ),
        lambda: A2UIMessage(version="0.9", delete_surface=A2UIDeleteSurface(surface_id="s1")),
        lambda: A2UIAgentFunctionResponse(function_call_id="c1", value=1, error={"code": "E"}),
        lambda: A2UIAgentFunctionResponse(function_call_id="c1", value=None, error={"code": "E"}),
        lambda: A2UIMessage(create_surface=A2UICreateSurface(surface_id="")),
        lambda: A2UIMessage(create_surface=A2UICreateSurface(surface_id="   ")),
        lambda: A2UIMessage(create_surface=A2UICreateSurface(surface_id="s1", catalog_id="")),
        lambda: A2UIMessage(create_surface=A2UICreateSurface(surface_id="s1", catalog_id="   ")),
        lambda: A2UIMessage(update_data_model=A2UIUpdateDataModel(surface_id="s1", path="items")),
        lambda: A2UIMessage(update_data_model=A2UIUpdateDataModel(surface_id="s1", path="")),
        lambda: A2UIMessage(
            call_renderer_function=A2UICallRendererFunction(surface_id="s1", function_call_id=" ", name="fn")
        ),
        lambda: A2UIMessage(
            call_renderer_function=A2UICallRendererFunction(surface_id="s1", function_call_id="c1", name=" ")
        ),
        lambda: A2UIMessage(
            agent_function_response=A2UIAgentFunctionResponse(function_call_id="c1", surface_id="  ", value=1)
        ),
        lambda: A2UIMessage(agent_function_response=A2UIAgentFunctionResponse(function_call_id="", value=1)),
        lambda: validate_a2ui_message(cast("Any", A2UIMessage)(create_surface=None)),
    ],
)
def test_a2ui_model_validation_failures(factory: Any) -> None:
    """Invalid A2UIMessage envelopes and operation payloads raise ValueError."""
    with pytest.raises(ValueError):
        factory()


@pytest.mark.parametrize(
    "raw_payload",
    [
        '[{"createSurface": {"surfaceId": "s1"}}]',
        b'[{"version": "0.9", "deleteSurface": {"surfaceId": "s1"}}]',
        b'[{"version": "1.0"}]',
        b'[{"version": "1.0", "createSurface": {"surfaceId": "s1", "catalogId": ""}}]',
        b'[{"version": "1.0", "createSurface": {"surfaceId": "s1"}, "deleteSurface": {"surfaceId": "s1"}}]',
        b'[{"version": "1.0", "agentFunctionResponse": {"functionCallId": "c1", "value": 1, "error": {"code": "E"}}}]',
        b'[{"version": "1.0", "updateDataModel": {"surfaceId": "s1", "path": "items"}}]',
        b'{"version": "1.0", "deleteSurface": {"surfaceId": "s1"}}',
        b'"not-an-array"',
        b"{not-valid-json",
        b"[123]",
        [{"createSurface": {"surfaceId": "s1"}}],
    ],
)
def test_decode_a2ui_messages_rejects_invalid_wire_payloads(raw_payload: Any) -> None:
    """decode_a2ui_messages rejects missing version, wrong version, non-arrays, and invalid operations."""
    with pytest.raises(ValueError):
        decode_a2ui_messages(raw_payload)


@pytest.mark.parametrize(
    "bad_messages",
    [
        "[]",
        b"[]",
        {"version": "1.0"},
        [{"createSurface": {"surfaceId": "s1"}}],
        [123],
    ],
)
def test_encode_a2ui_messages_rejects_invalid_inputs(bad_messages: Any) -> None:
    """encode_a2ui_messages rejects non-sequence containers and raw mappings missing version."""
    with pytest.raises(ValueError):
        encode_a2ui_messages(bad_messages)


def test_validate_a2ui_message_rejects_non_message_type() -> None:
    """validate_a2ui_message raises TypeError when given a non-A2UIMessage value."""
    with pytest.raises(TypeError):
        validate_a2ui_message(cast("Any", {"version": "1.0"}))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        (True, A2UIConfig(enabled=True)),
        (False, A2UIConfig(enabled=False)),
        (
            A2UIConfig(enabled=True, supported_catalog_ids=["https://example.com/cat.json"]),
            A2UIConfig(enabled=True, supported_catalog_ids=("https://example.com/cat.json",)),
        ),
    ],
)
def test_normalize_a2ui_config_valid(raw: bool | A2UIConfig | None, expected: A2UIConfig | None) -> None:
    """normalize_a2ui_config normalizes None, bool, and A2UIConfig consistently."""
    assert normalize_a2ui_config(raw) == expected


@pytest.mark.parametrize("bad_value", ["yes", 1, 0, {"enabled": True}, []])
def test_normalize_a2ui_config_rejects_invalid_types(bad_value: Any) -> None:
    """normalize_a2ui_config raises TypeError for non-bool, non-A2UIConfig inputs."""
    with pytest.raises(TypeError):
        normalize_a2ui_config(bad_value)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"supported_catalog_ids": "cat"},
        {"supported_catalog_ids": b"cat"},
        {"supported_catalog_ids": [""]},
        {"supported_catalog_ids": ["   "]},
        {"supported_catalog_ids": [123]},
        {"supported_catalog_ids": 123},
        {"supported_versions": "1.0"},
        {"supported_versions": b"1.0"},
        {"supported_versions": [""]},
        {"supported_versions": [None]},
    ],
)
def test_a2ui_config_rejects_invalid_catalog_or_version_sequences(kwargs: dict[str, Any]) -> None:
    """A2UIConfig rejects bare str/bytes and non-string or empty entries."""
    with pytest.raises(ValueError):
        A2UIConfig(**kwargs)


def test_a2ui_tool_meta_dual_ui_and_pure_a2ui() -> None:
    """a2ui_tool_meta supports dual A2UI + SEP-1865 metadata and omits ui for pure A2UI."""
    pure = a2ui_tool_meta(
        resource_uri="a2ui://weather/card",
        visibility=["model"],
        structured_content_surface_id="weather_card",
    )
    assert pure == {
        A2UI_EXTENSION: {
            "resourceUri": "a2ui://weather/card",
            "mimeType": A2UI_MIME_TYPE,
            "visibility": ["model"],
            "structuredContentSurfaceId": "weather_card",
        }
    }
    assert "ui" not in pure

    dual = a2ui_tool_meta(
        resource_uri="a2ui://weather/card",
        visibility=["model", "app"],
        structured_content_surface_id="weather_card",
        mcp_app_resource_uri="ui://weather/card.html",
        mcp_app_visibility=["model"],
    )
    assert dual == {
        A2UI_EXTENSION: {
            "resourceUri": "a2ui://weather/card",
            "mimeType": A2UI_MIME_TYPE,
            "visibility": ["model", "app"],
            "structuredContentSurfaceId": "weather_card",
        },
        "ui": {
            "resourceUri": "ui://weather/card.html",
            "visibility": ["model"],
        },
    }


@pytest.mark.parametrize(
    "kwargs",
    [
        {"resource_uri": "http://example.com/surface"},
        {"resource_uri": "ui://surface.html"},
        {"mcp_app_resource_uri": "http://example.com/app.html"},
        {"mcp_app_resource_uri": "a2ui://surface"},
        {"visibility": "model"},
        {"visibility": []},
        {"visibility": ["unknown"]},
        {"mcp_app_visibility": "app"},
        {"mcp_app_visibility": []},
        {"mcp_app_visibility": ["invalid"]},
        {"resource_uri": "a2ui://s1", "mime_type": ""},
        {"structured_content_surface_id": "  "},
    ],
)
def test_a2ui_tool_meta_validation_errors(kwargs: dict[str, Any]) -> None:
    """a2ui_tool_meta rejects invalid URI schemes, empty mime_type, and invalid visibility."""
    with pytest.raises(ValueError):
        a2ui_tool_meta(**kwargs)


def test_a2ui_reserved_tool_meta_and_schemas() -> None:
    """Reserved tool helpers emit dual app-only visibility and JSON Schema 2020-12 objects."""
    meta = a2ui_reserved_tool_meta()
    assert meta == {
        A2UI_EXTENSION: {"visibility": ["app"]},
        "ui": {"visibility": ["app"]},
    }
    meta["ui"]["visibility"].append("model")
    assert a2ui_reserved_tool_meta()["ui"]["visibility"] == ["app"]

    schemas = a2ui_reserved_tool_schemas()
    assert tuple(schemas.keys()) == A2UI_RESERVED_TOOLS
    assert all(schema["$schema"] == "https://json-schema.org/draft/2020-12/schema" for schema in schemas.values())
    assert all(schema["type"] == "object" for schema in schemas.values())
    schemas["a2ui_action"]["required"].append("mutated")
    assert "mutated" not in a2ui_reserved_tool_schemas()["a2ui_action"]["required"]


def test_a2ui_tool_result_channels_and_structured_content_omission() -> None:
    """a2ui_tool_result emits all A2UI delivery channels and omits structuredContent when None."""
    msg = A2UIMessage(update_data_model=A2UIUpdateDataModel(surface_id="s1", path="/temp", value=72))
    caller_extra: dict[str, Any] = {
        A2UI_EXTENSION: {"customFlag": True},
        "trace": {"id": "abc"},
    }
    caller_structured = {"temp": 72}

    result = a2ui_tool_result(
        [msg],
        text_fallback="Temperature is 72F",
        structured_content=caller_structured,
        structured_content_surface_id="s1",
        embed_resource_uri="a2ui://weather/card",
        extra_meta=caller_extra,
    )
    wire = result.to_result()

    assert wire["isError"] is False
    assert wire["structuredContent"] == {"temp": 72}
    assert wire["content"][0] == {"type": "text", "text": "Temperature is 72F"}
    embedded = wire["content"][1]
    assert embedded["type"] == "resource"
    assert embedded["annotations"] == {"audience": ["user"]}
    assert embedded["resource"]["uri"] == "a2ui://weather/card"
    assert embedded["resource"]["mimeType"] == A2UI_MIME_TYPE
    assert decode_a2ui_messages(embedded["resource"]["text"]) == [msg]

    assert wire["_meta"]["trace"] == {"id": "abc"}
    assert wire["_meta"][A2UI_EXTENSION]["customFlag"] is True
    assert wire["_meta"][A2UI_EXTENSION]["structuredContentSurfaceId"] == "s1"
    assert wire["_meta"][A2UI_EXTENSION]["messages"] == [
        {
            "version": "1.0",
            "updateDataModel": {"surfaceId": "s1", "path": "/temp", "value": 72},
        }
    ]

    wire["_meta"]["trace"]["id"] = "mutated"
    wire["structuredContent"]["temp"] = 99
    assert caller_extra["trace"]["id"] == "abc"
    assert caller_structured["temp"] == 72

    without_structured = a2ui_tool_result([msg], text_fallback="Plain text")
    plain_wire = without_structured.to_result()
    assert "structuredContent" not in plain_wire
    assert plain_wire["content"] == [{"type": "text", "text": "Plain text"}]


def test_a2ui_tool_result_rejects_invalid_embed_uri() -> None:
    """a2ui_tool_result rejects embed_resource_uri values without the a2ui:// scheme."""
    with pytest.raises(ValueError):
        a2ui_tool_result(text_fallback="ok", embed_resource_uri="ui://not-a2ui")


@pytest.mark.parametrize(
    ("meta", "client_capabilities", "session_capabilities", "expected"),
    [
        (
            {
                "io.modelcontextprotocol/clientCapabilities": {
                    "extensions": {A2UI_EXTENSION: {"supportedCatalogIds": ["from-2026-meta"]}}
                },
                "a2ui": {"supportedCatalogIds": ["from-meta-a2ui"]},
            },
            {"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": ["from-client-caps"]}}},
            {"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": ["from-session"]}}},
            {"supportedCatalogIds": ["from-2026-meta"]},
        ),
        (
            {"a2ui": {"supportedCatalogIds": ["from-meta-a2ui"]}},
            {"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": ["from-client-caps"]}}},
            {"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": ["from-session"]}}},
            {"supportedCatalogIds": ["from-client-caps"]},
        ),
        (
            {"a2ui": {"rendererCapabilities": {"supportedCatalogIds": ["from-meta-nested"]}}},
            None,
            {"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": ["from-session"]}}},
            {"supportedCatalogIds": ["from-meta-nested"]},
        ),
        (
            {"a2ui": {"supportedCatalogIds": ["from-meta-direct"], "rendererDataModel": {"s1": {"x": 1}}}},
            None,
            {"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": ["from-session"]}}},
            {"supportedCatalogIds": ["from-meta-direct"]},
        ),
        (
            {"a2ui": {"rendererDataModel": {"s1": {"x": 1}}}},
            None,
            {"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": ["from-session"]}}},
            {"supportedCatalogIds": ["from-session"]},
        ),
        (
            {"a2ui": {"rendererDataModel": {"s1": {"x": 1}}}},
            None,
            None,
            None,
        ),
        (
            {
                "io.modelcontextprotocol/clientCapabilities": "invalid",
                "a2ui": "invalid",
            },
            cast("Any", "invalid"),
            {"extensions": {A2UI_EXTENSION: {"supportedCatalogIds": ["from-session"]}}},
            {"supportedCatalogIds": ["from-session"]},
        ),
        (
            {"a2ui": {"rendererCapabilities": "invalid"}},
            None,
            None,
            None,
        ),
    ],
)
def test_extract_a2ui_renderer_capabilities_precedence(
    meta: dict[str, Any] | None,
    client_capabilities: dict[str, Any] | None,
    session_capabilities: dict[str, Any] | None,
    expected: dict[str, Any] | None,
) -> None:
    """extract_a2ui_renderer_capabilities enforces 2026-07-28 > _meta.a2ui > 2025-* precedence without mutation."""
    snapshot_meta = str(meta)
    extracted = extract_a2ui_renderer_capabilities(
        meta=meta,
        client_capabilities=client_capabilities,
        session_capabilities=session_capabilities,
    )
    assert extracted == expected
    assert str(meta) == snapshot_meta
    if extracted is not None and "supportedCatalogIds" in extracted:
        extracted["supportedCatalogIds"].append("mutated")
        re_extracted = extract_a2ui_renderer_capabilities(
            meta=meta,
            client_capabilities=client_capabilities,
            session_capabilities=session_capabilities,
        )
        assert re_extracted == expected


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        (
            {
                A2UI_RENDERER_DATA_MODEL_META_KEY: {"s1": {"count": 2}},
                "a2ui": {"rendererDataModel": {"s1": {"count": 1}}},
            },
            {"s1": {"count": 2}},
        ),
        (
            {"a2ui": {"rendererDataModel": {"s1": {"count": 1}}}},
            {"s1": {"count": 1}},
        ),
        (
            {
                A2UI_RENDERER_DATA_MODEL_META_KEY: "not-a-mapping",
                "a2ui": {"rendererDataModel": {"s1": {"count": 3}}},
            },
            {"s1": {"count": 3}},
        ),
        (
            {A2UI_RENDERER_DATA_MODEL_META_KEY: ["not-a-mapping"], "a2ui": "not-a-mapping"},
            None,
        ),
        (None, None),
    ],
)
def test_extract_a2ui_renderer_data_model(
    meta: dict[str, Any] | None,
    expected: dict[str, Any] | None,
) -> None:
    """extract_a2ui_renderer_data_model prefers org.a2ui/rendererDataModel, falls back to meta.a2ui, and deep-copies."""
    extracted = extract_a2ui_renderer_data_model(meta)
    assert extracted == expected
    if extracted is not None and "s1" in extracted:
        extracted["s1"]["count"] = 999
        assert extract_a2ui_renderer_data_model(meta) == expected


def test_a2ui_constants_match_v1_spec() -> None:
    """A2UI v1.0 protocol constants match specification URIs and identifiers."""
    assert A2UI_PROTOCOL_VERSION == "1.0"
    assert A2UI_EXTENSION == "org.a2ui/ui"
    assert A2UI_MIME_TYPE == "application/a2ui+json"
    assert A2UI_URI_SCHEME == "a2ui://"
    assert A2UI_RENDERER_DATA_MODEL_META_KEY == "org.a2ui/rendererDataModel"
    assert A2UI_BASIC_CATALOG_ID == "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"
    assert A2UI_MCP_CATALOG_ID == "https://a2ui.org/specification/v1_0/catalogs/mcp/catalog.json"
    assert A2UI_RESERVED_TOOLS == (
        "a2ui_action",
        "a2ui_error",
        "a2ui_call_function",
        "a2ui_function_response",
    )
