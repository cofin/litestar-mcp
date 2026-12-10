"""Unit tests for native msgspec ACP wire models and ACPConfig."""

from typing import Any

import pytest
from litestar.exceptions import ImproperlyConfiguredException

from litestar_mcp.acp import ACP_PROTOCOL_VERSION, ACPConfig, ACPError, ACPMCPServerPolicy
from litestar_mcp.acp.models import (
    ACP_AUTH_REQUIRED,
    ACP_REQUEST_CANCELLED,
    ACP_RESOURCE_NOT_FOUND,
    ACP_UNSUPPORTED_PROTOCOL_VERSION,
    AgentCapabilities,
    AuthMethod,
    AvailableCommand,
    ClientCapabilities,
    ContentBlock,
    FileSystemCapabilities,
    ImplementationInfo,
    InitializeParams,
    InitializeResult,
    MCPCapabilities,
    MCPServerSpec,
    PermissionOption,
    PlanEntry,
    PromptCapabilities,
    RequestPermissionOutcome,
    RequestPermissionParams,
    RequestPermissionResult,
    SessionConfigOption,
    SessionInfo,
    SessionListResult,
    SessionMode,
    SessionModeState,
    SessionNewResult,
    SessionPromptParams,
    SessionPromptResult,
    SessionUpdateNotification,
)
from litestar_mcp.core._streaming import DEFAULT_STREAM_CLEANUP_TIMEOUT
from litestar_mcp.core.serialization import decode_json, encode_json


@pytest.mark.parametrize(
    ("instance", "target_type", "expected_keys"),
    [
        (
            InitializeParams(
                protocol_version=1,
                client_capabilities=ClientCapabilities(
                    fs=FileSystemCapabilities(read_text_file=True, write_text_file=False),
                    terminal=True,
                ),
                client_info=ImplementationInfo(name="zed", version="0.180.0", title="Zed"),
            ),
            InitializeParams,
            ("protocolVersion", "clientCapabilities", "clientInfo"),
        ),
        (
            InitializeResult(
                protocol_version=1,
                agent_capabilities=AgentCapabilities(
                    load_session=True,
                    mcp_capabilities=MCPCapabilities(http=True, sse=False),
                    prompt_capabilities=PromptCapabilities(image=True, embedded_context=True),
                ),
                agent_info=ImplementationInfo(name="litestar-acp", version="0.22.3"),
                auth_methods=[AuthMethod(id="bearer", name="Bearer Token", description="HTTP Bearer")],
            ),
            InitializeResult,
            ("protocolVersion", "agentCapabilities", "agentInfo", "authMethods"),
        ),
        (
            SessionNewResult(
                session_id="sess-1",
                modes=SessionModeState(
                    current_mode_id="coordinator",
                    available_modes=[SessionMode(id="coordinator", name="Coordinator")],
                ),
                config_options=[
                    SessionConfigOption(
                        id="model",
                        name="Model",
                        current_value="gemini-2.5-flash",
                        options=[{"value": "gemini-2.5-flash", "label": "Flash"}],
                    ),
                ],
            ),
            SessionNewResult,
            ("sessionId", "modes", "configOptions"),
        ),
        (
            SessionPromptParams(
                session_id="sess-1",
                prompt=[
                    ContentBlock(type="text", text="hello"),
                    ContentBlock(type="image", data="abc", mime_type="image/png"),
                ],
            ),
            SessionPromptParams,
            ("sessionId", "prompt"),
        ),
        (
            SessionPromptResult(stop_reason="end_turn"),
            SessionPromptResult,
            ("stopReason",),
        ),
        (
            RequestPermissionParams(
                session_id="sess-1",
                tool_call={"toolCallId": "call-1", "title": "Write file"},
                options=[PermissionOption(option_id="allow_once", name="Allow once", kind="allow_once")],
            ),
            RequestPermissionParams,
            ("sessionId", "toolCall", "options"),
        ),
        (
            RequestPermissionResult(
                outcome=RequestPermissionOutcome(outcome="selected", option_id="allow_once"),
            ),
            RequestPermissionResult,
            ("outcome",),
        ),
        (
            SessionListResult(
                sessions=[SessionInfo(session_id="sess-1", cwd="/workspace", updated_at="2026-12-09T00:00:00Z")],
                next_cursor="cursor-2",
            ),
            SessionListResult,
            ("sessions", "nextCursor"),
        ),
        (
            PlanEntry(content="Run tests", status="pending", priority="medium"),
            PlanEntry,
            ("content", "status", "priority"),
        ),
        (
            MCPServerSpec(name="docs", type="http", url="https://example.com/mcp"),
            MCPServerSpec,
            ("name", "type", "url"),
        ),
        (
            AvailableCommand(name="review", description="Run review"),
            AvailableCommand,
            ("name", "description"),
        ),
        (
            SessionUpdateNotification(session_id="sess-1", update={"sessionUpdate": "agent_message_chunk"}),
            SessionUpdateNotification,
            ("sessionId", "update"),
        ),
    ],
)
def test_acp_models_camel_case_round_trip(
    instance: Any,
    target_type: type[Any],
    expected_keys: tuple[str, ...],
) -> None:
    encoded = encode_json(instance)
    raw = decode_json(encoded)
    assert isinstance(raw, dict)
    for key in expected_keys:
        assert key in raw
    decoded = decode_json(encoded, target_type=target_type)
    assert decoded == instance


def test_required_wire_fields_preserved_under_omit_defaults() -> None:
    init_raw = decode_json(encode_json(InitializeResult(protocol_version=1)))
    assert init_raw["protocolVersion"] == 1
    assert "agentCapabilities" in init_raw

    prompt_result_raw = decode_json(encode_json(SessionPromptResult(stop_reason="end_turn")))
    assert prompt_result_raw == {"stopReason": "end_turn"}

    block_raw = decode_json(encode_json(ContentBlock(type="text", text="hi")))
    assert block_raw == {"type": "text", "text": "hi"}

    list_raw = decode_json(encode_json(SessionListResult(sessions=[])))
    assert list_raw == {"sessions": []}

    caps_raw = decode_json(encode_json(AgentCapabilities(load_session=True)))
    assert caps_raw["loadSession"] is True

    fs_raw = decode_json(encode_json(FileSystemCapabilities(read_text_file=True)))
    assert fs_raw == {"readTextFile": True}


def test_acp_error_constants_and_to_dict() -> None:
    assert ACP_PROTOCOL_VERSION == 1
    assert ACP_AUTH_REQUIRED == -32000
    assert ACP_RESOURCE_NOT_FOUND == -32002
    assert ACP_UNSUPPORTED_PROTOCOL_VERSION == -32022
    assert ACP_REQUEST_CANCELLED == -32800

    err_plain = ACPError(ACP_RESOURCE_NOT_FOUND, "Session not found")
    assert err_plain.to_dict() == {"code": -32002, "message": "Session not found"}
    assert str(err_plain) == "Session not found"

    err_with_data = ACPError(ACP_AUTH_REQUIRED, "Auth required", data={"method": "bearer"})
    assert err_with_data.to_dict() == {
        "code": -32000,
        "message": "Auth required",
        "data": {"method": "bearer"},
    }


def test_acp_config_and_policy_fail_closed_defaults() -> None:
    policy = ACPMCPServerPolicy()
    assert policy.allow_http is False
    assert policy.allow_stdio is False
    assert policy.allowed_hosts == ()

    config = ACPConfig()
    assert config.path == "/acp"
    assert config.allow_persistent_approvals is False
    assert config.enable_http_transport is False
    assert config.include_in_schema is False
    assert config.auth is None
    assert config.route_opt == {}
    assert config.guards == ()
    assert config.stream_cleanup_timeout == DEFAULT_STREAM_CLEANUP_TIMEOUT
    assert config.max_message_bytes == 4 * 1024 * 1024
    assert config.mcp_server_policy == ACPMCPServerPolicy()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"path": ""},
        {"path": "acp"},
        {"max_message_bytes": 0},
        {"max_message_bytes": -10},
        {"max_message_bytes": True},
        {"max_pending_requests": 0},
        {"max_pending_requests": False},
        {"client_rpc_timeout": -1.0},
        {"client_rpc_timeout": 0.0},
        {"client_rpc_timeout": float("nan")},
        {"client_rpc_timeout": float("inf")},
        {"session_ttl_seconds": 0},
        {"session_ttl_seconds": -5},
    ],
)
def test_acp_config_invalid_values_raise_improperly_configured(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ImproperlyConfiguredException):
        ACPConfig(**kwargs)


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("nan"), float("inf"), True])
def test_acp_config_invalid_stream_cleanup_timeout_raises_value_error(timeout: Any) -> None:
    with pytest.raises(ValueError, match="stream_cleanup_timeout"):
        ACPConfig(stream_cleanup_timeout=timeout)
