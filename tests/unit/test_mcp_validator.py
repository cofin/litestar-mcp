"""Unit tests for the remote MCP readiness validator."""

from types import SimpleNamespace
from typing import Any

import pytest
from litestar import Litestar, get, post
from litestar.params import FromQuery

from litestar_mcp import MCP, LitestarMCP, MCPConfig
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp.auth.models import OAuthAuthConfig, OAuthMetadataConfig, VerifiedToken
from litestar_mcp.mcp.auth.providers import github_oauth_provider
from litestar_mcp.mcp.auth.proxy import OAuthProxyConfig
from litestar_mcp.mcp.auth.verifiers import IntrospectionTokenVerifier, JWTVerifier, StaticTokenVerifier
from litestar_mcp.mcp.providers import LocalProvider, ToolDescriptor
from litestar_mcp.mcp.transforms import Namespace, ToolTransform, VersionFilter, Visibility
from litestar_mcp.mcp.ui.a2ui import A2UIConfig
from litestar_mcp.mcp.validator import (
    MAX_MCP_TOOL_NAME_LENGTH,
    ReadinessReport,
    ValidationIssue,
    validate_json_schema_2020_12,
    validate_mcp_readiness,
    validate_oauth_readiness,
    validate_tool_catalog,
)


class _StubVerifier:
    async def verify_token(self, token: str) -> VerifiedToken | None:
        if token == "test-token-placeholder":
            return VerifiedToken(subject="user-1", scopes=("mcp:read",))
        return None


def _valid_annotations() -> dict[str, bool]:
    return {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
    }


def _valid_tool(name: str = "lookup_item") -> dict[str, Any]:
    return {
        "name": name,
        "description": "Look up an item by identifier.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "item_id": {"type": "string", "description": "Unique identifier."},
            },
            "required": ["item_id"],
        },
        "outputSchema": {
            "type": "object",
            "properties": {
                "found": {"type": "boolean", "description": "Whether the item exists."},
            },
            "required": ["found"],
        },
        "annotations": _valid_annotations(),
    }


def test_validate_json_schema_2020_12_valid_and_recursive_refs() -> None:
    """Valid 2020-12 object schemas and recursive $defs validate with zero errors."""
    recursive_schema: dict[str, Any] = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "root": {"$ref": "#/$defs/TreeNode"},
            "tags": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 64},
                "minItems": 0,
                "maxItems": 10,
                "uniqueItems": True,
            },
            "pair": {
                "type": "array",
                "prefixItems": [{"type": "string"}, {"type": "integer", "minimum": 0, "maximum": 10}],
            },
            "choice": {
                "anyOf": [
                    {"type": ["string", "null"]},
                    {"type": "number", "multipleOf": 0.5},
                ]
            },
        },
        "required": ["root"],
        "additionalProperties": False,
        "$defs": {
            "TreeNode": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "children": {"type": "array", "items": {"$ref": "#/$defs/TreeNode"}},
                    "peer": {"$ref": "#/$defs/PeerNode"},
                },
                "required": ["name"],
            },
            "PeerNode": {
                "type": "object",
                "properties": {
                    "back": {"$ref": "#/$defs/TreeNode"},
                },
            },
        },
    }
    assert validate_json_schema_2020_12(recursive_schema, require_object_root=True) == []

    ref_root_schema: dict[str, Any] = {
        "$ref": "#/$defs/Payload",
        "$defs": {
            "Payload": {
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
            }
        },
    }
    assert validate_json_schema_2020_12(ref_root_schema, require_object_root=True) == []


@pytest.mark.parametrize(
    ("schema", "require_object_root", "expected_fragment"),
    [
        (["not", "an", "object"], False, "JSON object mapping"),
        ({"type": "string"}, True, '"type": "object"'),
        ({"type": "float"}, False, "Invalid JSON Schema type 'float'"),
        ({"type": []}, False, "must not be empty"),
        ({"type": ["string", "string"]}, False, "Duplicate JSON Schema type"),
        ({"type": "object", "properties": {"x": {"$ref": "#/$defs/Missing"}}}, False, "Dangling $ref"),
        ({"type": "object", "properties": {"x": {"$ref": "#/definitions/Missing"}}}, False, "Dangling $ref"),
        ({"type": "number", "minimum": 10, "maximum": 5}, False, "'minimum' (10) cannot exceed 'maximum' (5)"),
        ({"type": "string", "minLength": 5, "maxLength": 2}, False, "'minLength' (5) cannot exceed 'maxLength' (2)"),
        ({"type": "array", "minItems": 3, "maxItems": 1}, False, "'minItems' (3) cannot exceed 'maxItems' (1)"),
        ({"type": "number", "multipleOf": 0}, False, "multipleOf"),
        ({"type": "object", "required": "name"}, False, "'required'"),
        ({"type": "object", "required": ["a", "a"]}, False, "Duplicate entry 'a' in 'required'"),
        ({"anyOf": []}, False, "Combinator 'anyOf'"),
        ({"type": "array", "prefixItems": []}, False, "prefixItems"),
    ],
)
def test_validate_json_schema_2020_12_catches_invalid_constructs(
    schema: Any,
    require_object_root: bool,
    expected_fragment: str,
) -> None:
    """Malformed 2020-12 constructs, bad bounds, and dangling $refs return clear errors."""
    errors = validate_json_schema_2020_12(schema, require_object_root=require_object_root)
    assert errors
    assert any(expected_fragment in err for err in errors)


def test_validate_tool_catalog_checks_name_length_annotations_and_descriptions() -> None:
    """validate_tool_catalog enforces name bounds, annotations, schemas, and description lengths."""
    assert MAX_MCP_TOOL_NAME_LENGTH == 256

    too_long_name = "a" * 257
    issues = validate_tool_catalog([_valid_tool(too_long_name)])
    assert [issue.code for issue in issues] == ["tool.name_length"]
    assert issues[0].severity == "error"

    max_len_name = "a" * 256
    assert validate_tool_catalog([_valid_tool(max_len_name)]) == []

    missing_annotations_tool = _valid_tool("no_annotations")
    missing_annotations_tool.pop("annotations")
    warn_issues = validate_tool_catalog([missing_annotations_tool])
    assert [(i.code, i.severity) for i in warn_issues] == [("tool.annotations_incomplete", "warning")]

    err_issues = validate_tool_catalog([missing_annotations_tool], require_annotations=True)
    assert [(i.code, i.severity) for i in err_issues] == [("tool.annotations_incomplete", "error")]

    invalid_hint_tool = _valid_tool("bad_hint")
    invalid_hint_tool["annotations"] = {
        "readOnlyHint": "yes",
        "destructiveHint": False,
        "idempotentHint": True,
    }
    hint_issues = validate_tool_catalog([invalid_hint_tool])
    assert [(i.code, i.severity) for i in hint_issues] == [("tool.annotations_invalid", "error")]

    long_desc_tool = _valid_tool("verbose_tool")
    long_desc_tool["description"] = "x" * 1001
    long_desc_tool["inputSchema"]["properties"]["item_id"]["description"] = "p" * 751
    long_desc_tool["outputSchema"]["properties"]["found"]["description"] = "o" * 301
    desc_issues = validate_tool_catalog([long_desc_tool])
    assert len(desc_issues) == 3
    assert all(i.code == "tool.description_length" and i.severity == "error" for i in desc_issues)

    duplicate_issues = validate_tool_catalog([_valid_tool("dup"), _valid_tool("dup")])
    assert [i.code for i in duplicate_issues] == ["tool.name_duplicate"]

    whitespace_issues = validate_tool_catalog([_valid_tool("bad name")])
    assert [(i.code, i.severity) for i in whitespace_issues] == [("tool.name_format", "warning")]


def test_validate_oauth_readiness_and_full_app_report() -> None:
    """OAuth readiness checks URL schemes, proxy dev flags, bearer methods, and strict mode."""
    bare_config = MCPConfig()
    default_oauth_issues = validate_oauth_readiness(bare_config)
    assert {(i.code, i.severity) for i in default_oauth_issues} == {
        ("oauth.not_configured", "warning"),
        ("server.missing_allowed_hosts", "warning"),
    }

    required_oauth_issues = validate_oauth_readiness(bare_config, require_oauth=True)
    assert ("oauth.not_configured", "error") in {(i.code, i.severity) for i in required_oauth_issues}

    loopback_config = MCPConfig(
        allowed_hosts=["127.0.0.1:8000"],
        oauth=OAuthAuthConfig(
            verifier=_StubVerifier(),
            metadata=OAuthMetadataConfig(
                resource="http://127.0.0.1:8000/mcp",
                authorization_servers=["http://localhost:8080"],
            ),
            proxy=OAuthProxyConfig(
                upstream=github_oauth_provider(),
                upstream_client_id="client-id",
                upstream_client_secret="test-token-placeholder",
                base_url="http://127.0.0.1:8000",
                allow_insecure_http=True,
                allow_private_networks=True,
            ),
        ),
    )
    loopback_issues = validate_oauth_readiness(loopback_config)
    assert all(i.severity == "warning" for i in loopback_issues)
    assert {i.code for i in loopback_issues} == {
        "oauth.insecure_resource_url",
        "oauth.insecure_auth_server",
        "oauth.proxy_insecure_dev_flag",
        "oauth.proxy_insecure_base_url",
    }

    insecure_non_loopback_config = MCPConfig(
        allowed_hosts=["mcp.example.com"],
        oauth=OAuthAuthConfig(
            verifier=_StubVerifier(),
            metadata=OAuthMetadataConfig(
                resource="http://mcp.example.com/mcp",
                authorization_servers=["http://auth.example.com"],
                allow_insecure_http=True,
            ),
        ),
    )
    non_loopback_issues = validate_oauth_readiness(insecure_non_loopback_config)
    assert {(i.code, i.severity) for i in non_loopback_issues} == {
        ("oauth.insecure_resource_url", "error"),
        ("oauth.insecure_auth_server", "error"),
        ("oauth.metadata_insecure_dev_flag", "warning"),
    }

    bad_bearer_stub = SimpleNamespace(
        oauth=SimpleNamespace(
            metadata=SimpleNamespace(
                resource="https://mcp.example.com/mcp",
                authorization_servers=("https://auth.example.com",),
                bearer_methods_supported=("query",),
            ),
            proxy=None,
        ),
        allowed_hosts=["mcp.example.com"],
    )
    bearer_issues = validate_oauth_readiness(bad_bearer_stub)  # type: ignore[arg-type]
    assert [(i.code, i.severity) for i in bearer_issues] == [("oauth.insecure_bearer_method", "error")]

    @get(
        "/status",
        mcp_tool="get_status",
        mcp_output_schema={"type": "object", "properties": {"healthy": {"type": "boolean"}}},
    )
    async def get_status() -> dict[str, Any]:
        """Return server status."""
        return {"healthy": True}

    prod_config = MCPConfig(
        allowed_hosts=["mcp.example.com"],
        oauth=OAuthAuthConfig(
            verifier=_StubVerifier(),
            metadata=OAuthMetadataConfig(
                resource="https://mcp.example.com/mcp",
                authorization_servers=["https://auth.example.com"],
            ),
        ),
    )
    prod_app = Litestar(route_handlers=[get_status], plugins=[LitestarMCP(prod_config)])
    report = validate_mcp_readiness(
        prod_app,
        strict=True,
        require_oauth=True,
        require_annotations=True,
    )
    assert isinstance(report, ReadinessReport)
    assert report.ok is True
    assert report.tool_count == 1
    assert report.oauth_configured is True
    assert report.errors == ()
    assert report.warnings == ()

    payload = decode_json(encode_json(report.to_dict()))
    assert payload == {
        "ok": True,
        "tool_count": 1,
        "oauth_configured": True,
        "error_count": 0,
        "warning_count": 0,
        "issues": [],
    }


def test_validate_mcp_readiness_missing_plugin_and_invalid_output_schema() -> None:
    """Missing plugin raises RuntimeError and invalid output_schema yields a tool error without aborting."""
    plain_app = Litestar()
    with pytest.raises(RuntimeError, match="LitestarMCP"):
        validate_mcp_readiness(plain_app)

    @post(
        "/items",
        mcp_tool="create_item",
        mcp_output_schema={"type": "string"},
        mcp_annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    )
    async def create_item(name: FromQuery[str]) -> str:
        """Create a named item."""
        return name

    @get("/health", mcp_tool="check_health")
    async def check_health() -> dict[str, bool]:
        """Check health."""
        return {"ok": True}

    plugin = LitestarMCP(
        MCPConfig(
            allowed_hosts=["mcp.example.com"],
            max_tool_description_length=80,
        )
    )
    app = Litestar(route_handlers=[create_item, check_health], plugins=[plugin])

    report = validate_mcp_readiness(app, plugin=plugin)
    assert report.ok is False
    assert report.tool_count == 2
    assert report.oauth_configured is False
    assert [(i.code, i.severity) for i in report.errors] == [("tool.output_schema_invalid", "error")]
    assert any(i.code == "oauth.not_configured" and i.severity == "warning" for i in report.warnings)

    strict_report = validate_mcp_readiness(app, strict=True)
    assert strict_report.ok is False
    assert len(strict_report.warnings) >= 1

    sample_issue = ValidationIssue(
        code="tool.name_length",
        severity="error",
        target="x",
        message="too long",
    )
    assert sample_issue.to_dict() == {
        "code": "tool.name_length",
        "severity": "error",
        "target": "x",
        "message": "too long",
    }


@pytest.mark.parametrize(
    ("verifier_factory", "allow_metadata_insecure_http", "expected_codes"),
    [
        (
            lambda: StaticTokenVerifier({"test-token-placeholder": {"subject": "user-1"}}),
            False,
            {("oauth.static_token_verifier", "warning")},
        ),
        (
            _StubVerifier,
            True,
            {("oauth.metadata_insecure_dev_flag", "warning")},
        ),
        (
            lambda: IntrospectionTokenVerifier(
                introspection_url="https://auth.example.com/introspect",
                allow_insecure_http=True,
            ),
            False,
            {("oauth.verifier_insecure_dev_flag", "warning")},
        ),
        (
            lambda: IntrospectionTokenVerifier(
                introspection_url="https://auth.example.com/introspect",
                allow_private_networks=True,
            ),
            False,
            {("oauth.verifier_insecure_dev_flag", "warning")},
        ),
        (
            lambda: JWTVerifier(
                issuer="https://auth.example.com",
                audience="https://mcp.example.com/mcp",
                jwks_uri="https://auth.example.com/.well-known/jwks.json",
                allow_insecure_http=True,
            ),
            False,
            {("oauth.verifier_insecure_dev_flag", "warning")},
        ),
    ],
)
def test_validate_oauth_readiness_warns_on_static_verifier_and_dev_flags(
    verifier_factory: Any,
    allow_metadata_insecure_http: bool,
    expected_codes: set[tuple[str, str]],
) -> None:
    """validate_oauth_readiness emits warnings for StaticTokenVerifier, metadata.allow_insecure_http, and verifier dev flags."""
    config = MCPConfig(
        allowed_hosts=["mcp.example.com"],
        oauth=OAuthAuthConfig(
            verifier=verifier_factory(),
            metadata=OAuthMetadataConfig(
                resource="https://mcp.example.com/mcp",
                authorization_servers=["https://auth.example.com"],
                allow_insecure_http=allow_metadata_insecure_http,
            ),
        ),
    )
    issues = validate_oauth_readiness(config)
    assert {(i.code, i.severity) for i in issues} == expected_codes


def test_validate_mcp_readiness_accounts_for_versioned_tools_and_version_filter() -> None:
    """validate_mcp_readiness evaluates all versioned tools and honors VersionFilter deduplication."""

    @get(
        "/search-v1",
        mcp_tool="search",
        mcp_tool_version="1.0.0",
        mcp_output_schema={"type": "string"},
        sync_to_thread=False,
    )
    def search_v1(search_term: FromQuery[str]) -> str:
        """Legacy search."""
        return search_term

    @get(
        "/search-v2",
        mcp_tool="search",
        mcp_tool_version="2.0.0",
        sync_to_thread=False,
    )
    def search_v2(search_term: FromQuery[str]) -> dict[str, str]:
        """Current search."""
        return {"query": search_term}

    unfiltered_app = Litestar(
        route_handlers=[search_v1, search_v2],
        plugins=[LitestarMCP(MCPConfig(allowed_hosts=["mcp.example.com"]))],
    )
    unfiltered_report = validate_mcp_readiness(unfiltered_app)
    assert unfiltered_report.tool_count == 2
    assert {(i.code, i.severity) for i in unfiltered_report.errors} == {
        ("tool.output_schema_invalid", "error"),
        ("tool.name_duplicate", "error"),
    }

    filtered_app = Litestar(
        route_handlers=[search_v1, search_v2],
        plugins=[
            LitestarMCP(
                MCPConfig(
                    allowed_hosts=["mcp.example.com"],
                    transforms=[VersionFilter(deduplicate="highest")],
                )
            )
        ],
    )
    filtered_report = validate_mcp_readiness(filtered_app)
    assert filtered_report.ok is True
    assert filtered_report.tool_count == 1
    assert filtered_report.errors == ()


def test_validate_mcp_readiness_accounts_for_providers_transforms_and_reserved_a2ui() -> None:
    """validate_mcp_readiness validates composed providers, transforms, unreachable providers, and A2UI tools."""

    @get("/secret", mcp_tool="secret_op", tags=["secret"], sync_to_thread=False)
    def secret_op() -> dict[str, bool]:
        """Secret op."""
        return {"ok": True}

    @get("/ping", mcp_tool="ping", tags=["public"], sync_to_thread=False)
    def ping() -> dict[str, bool]:
        """Ping."""
        return {"ok": True}

    async def _list_ext_tools(_ctx: Any) -> list[ToolDescriptor]:
        return [
            ToolDescriptor(
                name="ext_tool",
                description="External tool.",
                input_schema={"type": "object", "properties": {"x": {"type": "string"}}},
                annotations=_valid_annotations(),
                tags=("public",),
                source_provider="ext",
            )
        ]

    async def _failing_list_tools(_ctx: Any) -> list[ToolDescriptor]:
        msg = "remote offline"
        raise RuntimeError(msg)

    def _a2ui_action(_args: dict[str, Any], _ctx: Any) -> dict[str, bool]:
        """Handle A2UI action."""
        return {"ok": True}

    config = MCPConfig(
        allowed_hosts=["mcp.example.com"],
        a2ui=A2UIConfig(action_handler=_a2ui_action),
        providers=[
            LocalProvider(name="ext", list_tools=_list_ext_tools),
            LocalProvider(name="broken", list_tools=_failing_list_tools),
        ],
        transforms=[
            Visibility.deny(tags=["secret"]),
            ToolTransform("ping", name="healthcheck"),
            Namespace("app"),
        ],
    )
    app = Litestar(route_handlers=[secret_op, ping], plugins=[LitestarMCP(config)])
    report = validate_mcp_readiness(app)

    assert report.ok is True
    assert report.tool_count == 3
    assert ("provider.list_failed", "warning") in {(i.code, i.severity) for i in report.warnings}


@pytest.mark.asyncio
async def test_validate_mcp_readiness_succeeds_inside_running_event_loop() -> None:
    """validate_mcp_readiness runs composed provider/transform validation cleanly inside an active loop."""
    server = MCP("async-validator", config=MCPConfig(allowed_hosts=["mcp.example.com"]), logging_config=None)

    @server.tool("echo")
    def echo(msg: str) -> str:
        """Echo message."""
        return msg

    server.add_transform(Namespace("svc"))
    report = validate_mcp_readiness(server.app, plugin=server.plugin)
    assert report.ok is True
    assert report.tool_count == 1
