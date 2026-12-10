"""Unit tests for A2UI v1.0 A2A extension primitives, codecs, and A2AConfig integration."""

from types import MappingProxyType
from typing import Any, cast

import pytest

pytest.importorskip("a2a")

from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill, Message, Part
from google.protobuf.json_format import MessageToDict, ParseDict  # type: ignore[import-untyped]
from litestar.datastructures import Headers

from litestar_mcp.a2a.a2ui import (
    A2UI_A2A_EXTENSION,
    A2UI_A2A_MIME_TYPE,
    A2UI_RENDERER_CAPABILITIES_KEY,
    A2UI_RENDERER_DATA_MODEL_KEY,
    X_A2A_EXTENSION_HEADER,
    A2AA2UIConfig,
    attach_a2ui_extension,
    build_a2ui_agent_extension,
    decode_a2ui_data_part,
    encode_a2ui_data_part,
    extract_a2a_a2ui_capabilities,
    extract_a2a_a2ui_data_model,
    is_a2ui_data_part,
    normalize_a2a_a2ui_config,
    parse_a2a_extension_headers,
)
from litestar_mcp.a2a.config import A2AConfig
from litestar_mcp.mcp.ui.a2ui import (
    A2UI_BASIC_CATALOG_ID,
    A2UI_MCP_CATALOG_ID,
    A2UICreateSurface,
    A2UIDeleteSurface,
    A2UIMessage,
    A2UIUpdateComponents,
    A2UIUpdateDataModel,
)


def _make_card() -> AgentCard:
    return AgentCard(
        name="A2UI Test Agent",
        description="Agent card for A2UI extension tests.",
        version="1.0.0",
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[AgentSkill(id="ui", name="UI", description="Render UI", tags=["ui"])],
        capabilities=AgentCapabilities(streaming=True),
        supported_interfaces=[
            AgentInterface(
                url="https://example.com/a2a",
                protocol_binding="JSONRPC",
                protocol_version="1.0",
            )
        ],
    )


def test_a2a_a2ui_constants_and_config_normalization() -> None:
    assert A2UI_A2A_EXTENSION == "https://a2ui.org/a2a-extension/a2ui/v1.0"
    assert A2UI_A2A_MIME_TYPE == "application/a2ui+json"
    assert X_A2A_EXTENSION_HEADER == "X-A2A-Extensions"
    assert A2UI_RENDERER_CAPABILITIES_KEY == "a2uiRendererCapabilities"
    assert A2UI_RENDERER_DATA_MODEL_KEY == "a2uiRendererDataModel"

    default_cfg = A2AA2UIConfig()
    assert default_cfg.supported_catalog_ids == (A2UI_BASIC_CATALOG_ID,)
    assert default_cfg.accepts_inline_catalogs is False
    assert default_cfg.required is False

    list_cfg = A2AA2UIConfig(
        supported_catalog_ids=[A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
        accepts_inline_catalogs=True,
        required=True,
        description="Custom A2UI support",
    )
    assert isinstance(list_cfg.supported_catalog_ids, tuple)
    assert list_cfg.supported_catalog_ids == (A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID)
    assert list_cfg.accepts_inline_catalogs is True
    assert list_cfg.required is True
    assert list_cfg.description == "Custom A2UI support"


@pytest.mark.parametrize(
    "bad_catalogs",
    [
        "https://a2ui.org/cat.json",
        b"https://a2ui.org/cat.json",
        "",
        [""],
        ["   "],
        [A2UI_BASIC_CATALOG_ID, 42],
    ],
)
def test_a2a_a2ui_config_rejects_invalid_catalog_ids(bad_catalogs: Any) -> None:
    with pytest.raises(ValueError, match="supported_catalog_ids"):
        A2AA2UIConfig(supported_catalog_ids=bad_catalogs)


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        (None, None),
        (False, None),
        (True, A2AA2UIConfig()),
        (A2AA2UIConfig(required=True), A2AA2UIConfig(required=True)),
    ],
)
def test_normalize_a2a_a2ui_config_valid(
    raw_value: bool | A2AA2UIConfig | None, expected: A2AA2UIConfig | None
) -> None:
    assert normalize_a2a_a2ui_config(raw_value) == expected


@pytest.mark.parametrize("invalid_value", ["true", 1, {"required": True}, []])
def test_normalize_a2a_a2ui_config_rejects_invalid_types(invalid_value: Any) -> None:
    with pytest.raises(TypeError, match="Expected bool, A2AA2UIConfig, or None"):
        normalize_a2a_a2ui_config(invalid_value)


def test_build_a2ui_agent_extension_default_and_custom() -> None:
    default_ext = build_a2ui_agent_extension()
    default_dict = cast("dict[str, Any]", MessageToDict(default_ext))
    assert default_ext.uri == A2UI_A2A_EXTENSION
    assert default_ext.required is False
    assert default_dict["params"] == {
        "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID],
        "acceptsInlineCatalogs": False,
    }

    custom_cfg = A2AA2UIConfig(
        supported_catalog_ids=[A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
        accepts_inline_catalogs=True,
        required=True,
        description="Custom A2UI extension",
    )
    custom_ext = build_a2ui_agent_extension(custom_cfg)
    custom_dict = cast("dict[str, Any]", MessageToDict(custom_ext))
    assert custom_ext.uri == A2UI_A2A_EXTENSION
    assert custom_ext.required is True
    assert custom_ext.description == "Custom A2UI extension"
    assert custom_dict["params"] == {
        "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID, A2UI_MCP_CATALOG_ID],
        "acceptsInlineCatalogs": True,
    }


def test_attach_a2ui_extension_is_immutable_and_idempotent() -> None:
    original = _make_card()
    original_snapshot = MessageToDict(original)

    attached = attach_a2ui_extension(
        original,
        A2AA2UIConfig(supported_catalog_ids=[A2UI_MCP_CATALOG_ID], accepts_inline_catalogs=True, required=True),
    )

    assert MessageToDict(original) == original_snapshot
    assert len(original.capabilities.extensions) == 0
    assert len(attached.capabilities.extensions) == 1
    assert attached.capabilities.extensions[0].uri == A2UI_A2A_EXTENSION
    assert attached.capabilities.extensions[0].required is True

    reattached = attach_a2ui_extension(attached, A2AA2UIConfig(required=False))
    assert len(reattached.capabilities.extensions) == 1
    assert reattached.capabilities.extensions[0].required is True
    assert reattached is not attached


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, set()),
        ({"A2A-Extensions": A2UI_A2A_EXTENSION}, {A2UI_A2A_EXTENSION}),
        ({"X-A2A-Extensions": A2UI_A2A_EXTENSION}, {A2UI_A2A_EXTENSION}),
        ({"a2a-extensions": f" {A2UI_A2A_EXTENSION} , , urn:example:ext1 "}, {A2UI_A2A_EXTENSION, "urn:example:ext1"}),
        (
            {"A2A-Extensions": "urn:example:one", "x-a2a-extensions": f"urn:example:two, {A2UI_A2A_EXTENSION}"},
            {"urn:example:one", "urn:example:two", A2UI_A2A_EXTENSION},
        ),
        (
            Headers.from_scope(
                cast(
                    "Any",
                    {
                        "headers": [
                            (b"a2a-extensions", b"urn:example:first, https://a2ui.org/a2a-extension/a2ui/v1.0"),
                            (b"A2A-Extensions", b"urn:example:second"),
                            (b"X-A2A-Extensions", b"urn:example:legacy, "),
                        ]
                    },
                )
            ),
            {"urn:example:first", A2UI_A2A_EXTENSION, "urn:example:second", "urn:example:legacy"},
        ),
        (
            [f"  {A2UI_A2A_EXTENSION}  , urn:example:a", "urn:example:b, "],
            {A2UI_A2A_EXTENSION, "urn:example:a", "urn:example:b"},
        ),
        ([], set()),
    ],
)
def test_parse_a2a_extension_headers(headers: Any, expected: set[str]) -> None:
    assert parse_a2a_extension_headers(headers) == expected


@pytest.mark.parametrize("bad_headers", [A2UI_A2A_EXTENSION, b"A2A-Extensions", 123, ["urn:ok", 99]])
def test_parse_a2a_extension_headers_rejects_invalid_inputs(bad_headers: Any) -> None:
    with pytest.raises(TypeError):
        parse_a2a_extension_headers(bad_headers)


def test_extract_a2a_a2ui_capabilities_and_data_model_protobuf_and_mapping() -> None:
    caps_payload = {"supportedCatalogIds": [A2UI_BASIC_CATALOG_ID], "inlineCatalogs": []}
    model_payload = {"user": {"name": "Ada"}, "count": 3}

    proto_msg = ParseDict(
        {
            "messageId": "msg-1",
            "role": "ROLE_USER",
            "parts": [{"text": "render card"}],
            "metadata": {
                A2UI_RENDERER_CAPABILITIES_KEY: caps_payload,
                A2UI_RENDERER_DATA_MODEL_KEY: model_payload,
            },
        },
        Message(),
    )

    extracted_caps = extract_a2a_a2ui_capabilities(proto_msg)
    extracted_model = extract_a2a_a2ui_data_model(proto_msg)
    assert extracted_caps == caps_payload
    assert extracted_model == model_payload

    nested_flag: dict[str, Any] = {"flag": True}
    dict_msg = MappingProxyType(
        {
            "metadata": {
                A2UI_RENDERER_CAPABILITIES_KEY: {"supportedCatalogIds": [A2UI_MCP_CATALOG_ID]},
                A2UI_RENDERER_DATA_MODEL_KEY: {"nested": nested_flag},
            }
        }
    )
    dict_caps = extract_a2a_a2ui_capabilities(dict_msg)
    dict_model = extract_a2a_a2ui_data_model(dict_msg)
    assert dict_caps == {"supportedCatalogIds": [A2UI_MCP_CATALOG_ID]}
    assert dict_model == {"nested": {"flag": True}}
    assert dict_model is not None
    dict_model["nested"]["flag"] = False
    assert nested_flag["flag"] is True


@pytest.mark.parametrize(
    "empty_or_invalid_msg",
    [
        None,
        Message(),
        {},
        {"metadata": None},
        {"metadata": "not-a-mapping"},
        {"metadata": {A2UI_RENDERER_CAPABILITIES_KEY: "bad", A2UI_RENDERER_DATA_MODEL_KEY: ["bad"]}},
    ],
)
def test_extract_a2a_a2ui_metadata_returns_none_when_absent_or_invalid(empty_or_invalid_msg: Any) -> None:
    assert extract_a2a_a2ui_capabilities(empty_or_invalid_msg) is None
    assert extract_a2a_a2ui_data_model(empty_or_invalid_msg) is None


def test_encode_and_decode_a2ui_data_part_round_trip() -> None:
    messages = [
        A2UIMessage(create_surface=A2UICreateSurface(surface_id="dash", send_data_model=True)),
        A2UIMessage(
            update_components=A2UIUpdateComponents(
                surface_id="dash",
                components=[{"id": "root", "component": "Text", "text": "Ready"}],
            )
        ),
        A2UIMessage(update_data_model=A2UIUpdateDataModel(surface_id="dash", path="/selected", value=None)),
    ]

    part = encode_a2ui_data_part(messages)
    part_dict = cast("dict[str, Any]", MessageToDict(part))

    assert part.media_type == A2UI_A2A_MIME_TYPE
    assert part_dict["mediaType"] == A2UI_A2A_MIME_TYPE
    assert part_dict["metadata"] == {"mimeType": A2UI_A2A_MIME_TYPE}
    assert is_a2ui_data_part(part) is True
    assert is_a2ui_data_part(part_dict) is True

    decoded = decode_a2ui_data_part(part)
    assert len(decoded) == 3
    assert decoded[0].create_surface == A2UICreateSurface(surface_id="dash", send_data_model=True)
    assert decoded[1].update_components == A2UIUpdateComponents(
        surface_id="dash",
        components=[{"id": "root", "component": "Text", "text": "Ready"}],
    )
    assert decoded[2].update_data_model == A2UIUpdateDataModel(surface_id="dash", path="/selected", value=None)


@pytest.mark.parametrize(
    ("candidate_part", "expected"),
    [
        (Part(text="hello"), False),
        (Part(), False),
        (ParseDict({"data": {"ok": True}, "mediaType": "application/json"}, Part()), False),
        (
            ParseDict(
                {
                    "data": [{"version": "1.0", "deleteSurface": {"surfaceId": "s1"}}],
                    "mediaType": "application/a2ui+json; charset=utf-8",
                },
                Part(),
            ),
            True,
        ),
        (
            {
                "data": {"version": "1.0", "deleteSurface": {"surfaceId": "s1"}},
                "metadata": {"mimeType": "APPLICATION/A2UI+JSON"},
            },
            True,
        ),
        ({"data": [], "media_type": "application/a2ui+json"}, True),
        ("not-a-part", False),
    ],
)
def test_is_a2ui_data_part_variants(candidate_part: Any, expected: bool) -> None:
    assert is_a2ui_data_part(candidate_part) is expected


def test_decode_a2ui_data_part_accepts_single_message_mapping() -> None:
    single_part = ParseDict(
        {
            "data": {"version": "1.0", "deleteSurface": {"surfaceId": "s1"}},
            "metadata": {"mimeType": A2UI_A2A_MIME_TYPE},
        },
        Part(),
    )
    decoded = decode_a2ui_data_part(single_part)
    assert len(decoded) == 1
    assert decoded[0].delete_surface == A2UIDeleteSurface(surface_id="s1")


@pytest.mark.parametrize(
    "bad_messages",
    [
        [],
        (),
        "not-a-sequence",
        {"version": "1.0", "deleteSurface": {"surfaceId": "s1"}},
        [{"deleteSurface": {"surfaceId": "s1"}}],
        [{"version": "1.0"}],
    ],
)
def test_encode_a2ui_data_part_rejects_empty_or_invalid_messages(bad_messages: Any) -> None:
    with pytest.raises(ValueError):
        encode_a2ui_data_part(bad_messages)


@pytest.mark.parametrize(
    "bad_part",
    [
        Part(text="hello"),
        ParseDict({"data": {"k": "v"}, "mediaType": "application/json"}, Part()),
        {"data": [{"deleteSurface": {"surfaceId": "s1"}}], "mediaType": A2UI_A2A_MIME_TYPE},
        {"data": "invalid-string", "mediaType": A2UI_A2A_MIME_TYPE},
    ],
)
def test_decode_a2ui_data_part_rejects_non_a2ui_or_invalid_parts(bad_part: Any) -> None:
    with pytest.raises(ValueError):
        decode_a2ui_data_part(bad_part)


@pytest.mark.parametrize(
    ("a2ui_input", "expected_config"),
    [
        (None, None),
        (False, None),
        (True, A2AA2UIConfig()),
        (
            A2AA2UIConfig(supported_catalog_ids=[A2UI_MCP_CATALOG_ID], accepts_inline_catalogs=True, required=True),
            A2AA2UIConfig(supported_catalog_ids=[A2UI_MCP_CATALOG_ID], accepts_inline_catalogs=True, required=True),
        ),
    ],
)
def test_a2a_config_a2ui_normalization(
    a2ui_input: bool | A2AA2UIConfig | None, expected_config: A2AA2UIConfig | None
) -> None:
    config = A2AConfig(a2ui=a2ui_input)
    assert config.a2ui_config == expected_config


@pytest.mark.parametrize("invalid_a2ui", ["enabled", 123, {"required": True}])
def test_a2a_config_rejects_invalid_a2ui_type(invalid_a2ui: Any) -> None:
    with pytest.raises(TypeError, match="Expected bool, A2AA2UIConfig, or None"):
        A2AConfig(a2ui=invalid_a2ui)
