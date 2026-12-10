"""Integration unit tests for LitestarA2A A2UI v1.0 extension wiring and exports."""

from collections.abc import AsyncGenerator
from typing import Any

import pytest

pytest.importorskip("a2a")

from a2a.server.agent_execution import AgentExecutor
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers import DefaultRequestHandler, RequestHandler
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Message,
    Part,
    Role,
)
from litestar import Litestar, Request
from litestar.testing import AsyncTestClient

import litestar_mcp.a2a as a2a_pkg
from litestar_mcp.a2a import (
    A2UI_A2A_EXTENSION,
    A2UI_A2A_MIME_TYPE,
    X_A2A_EXTENSION_HEADER,
    A2AA2UIConfig,
    A2AConfig,
    LitestarA2A,
    decode_a2ui_data_part,
    encode_a2ui_data_part,
    is_a2ui_data_part,
)
from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp.ui.a2ui import (
    A2UI_BASIC_CATALOG_ID,
    A2UICreateSurface,
    A2UIMessage,
    A2UIUpdateComponents,
)


def _make_card(path: str = "/a2a") -> AgentCard:
    return AgentCard(
        name="A2UI Agent",
        description="Test agent with A2UI support",
        version="1.0.0",
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[AgentSkill(id="ui", name="UI", description="Render A2UI", tags=["ui"])],
        capabilities=AgentCapabilities(streaming=True, extended_agent_card=True),
        supported_interfaces=[
            AgentInterface(
                url=f"https://example.com{path}",
                protocol_binding="JSONRPC",
                protocol_version="1.0",
            )
        ],
    )


def _sample_a2ui_messages() -> list[A2UIMessage]:
    return [
        A2UIMessage(create_surface=A2UICreateSurface(surface_id="dash", send_data_model=True)),
        A2UIMessage(
            update_components=A2UIUpdateComponents(
                surface_id="dash",
                components=[{"id": "root", "component": "Text", "text": "Hello A2UI"}],
            )
        ),
    ]


class _StubA2UIHandler(RequestHandler):
    def __init__(self) -> None:
        self.contexts: list[ServerCallContext] = []

    async def on_get_task(self, params: Any, context: ServerCallContext | None = None) -> Any:
        return None

    async def on_cancel_task(self, params: Any, context: ServerCallContext | None = None) -> Any:
        return None

    async def on_message_send(self, params: Any, context: ServerCallContext | None = None) -> Any:
        if context is not None:
            self.contexts.append(context)
        return Message(
            message_id="a2ui-reply-1",
            role=Role.ROLE_AGENT,
            parts=[encode_a2ui_data_part(_sample_a2ui_messages())],
        )

    async def on_message_send_stream(
        self, params: Any, context: ServerCallContext | None = None
    ) -> AsyncGenerator[Any, None]:
        if context is not None:
            self.contexts.append(context)
        yield Message(
            message_id="a2ui-stream-1",
            role=Role.ROLE_AGENT,
            parts=[encode_a2ui_data_part(_sample_a2ui_messages())],
        )

    async def on_create_task_push_notification_config(
        self, params: Any, context: ServerCallContext | None = None
    ) -> Any:
        raise NotImplementedError

    async def on_get_task_push_notification_config(self, params: Any, context: ServerCallContext | None = None) -> Any:
        raise NotImplementedError

    async def on_list_task_push_notification_configs(
        self, params: Any, context: ServerCallContext | None = None
    ) -> Any:
        raise NotImplementedError

    async def on_delete_task_push_notification_config(
        self, params: Any, context: ServerCallContext | None = None
    ) -> Any:
        raise NotImplementedError

    async def on_subscribe_to_task(
        self, params: Any, context: ServerCallContext | None = None
    ) -> AsyncGenerator[Any, None]:
        if context is not None:
            self.contexts.append(context)
        yield Message(
            message_id="a2ui-sub-1",
            role=Role.ROLE_AGENT,
            parts=[Part(text="subscribed")],
        )

    async def on_get_extended_agent_card(self, params: Any, context: ServerCallContext | None = None) -> Any:
        return _make_card()

    async def on_list_tasks(self, params: Any, context: ServerCallContext | None = None) -> Any:
        raise NotImplementedError


def _build_send_message_params(
    capabilities: dict[str, Any],
    data_model: dict[str, Any],
) -> dict[str, Any]:
    return {
        "message": {
            "messageId": "req-1",
            "role": "ROLE_USER",
            "parts": [{"text": "render dashboard"}],
            "metadata": {
                "a2uiRendererCapabilities": capabilities,
                "a2uiRendererDataModel": data_model,
            },
        }
    }


@pytest.mark.anyio
async def test_agent_card_advertises_a2ui_extension_without_mutating_caller_card() -> None:
    original_card = _make_card()
    a2ui_cfg = A2AA2UIConfig(
        supported_catalog_ids=(A2UI_BASIC_CATALOG_ID,),
        accepts_inline_catalogs=True,
    )
    app = Litestar(plugins=[LitestarA2A(original_card, _StubA2UIHandler(), A2AConfig(a2ui=a2ui_cfg))])

    assert len(original_card.capabilities.extensions) == 0

    async with AsyncTestClient(app=app) as client:
        response = await client.get("/.well-known/agent-card.json")

    assert response.status_code == 200
    card_json = response.json()
    extensions = card_json["capabilities"]["extensions"]
    assert len(extensions) == 1
    assert extensions[0]["uri"] == A2UI_A2A_EXTENSION
    assert extensions[0]["params"] == {
        "supportedCatalogIds": [A2UI_BASIC_CATALOG_ID],
        "acceptsInlineCatalogs": True,
    }


def test_agent_executor_receives_a2ui_attached_card() -> None:
    class _StubExecutor(AgentExecutor):
        async def execute(self, context: Any, event_queue: Any) -> None: ...

        async def cancel(self, context: Any, event_queue: Any) -> None: ...

    original_card = _make_card()
    plugin = LitestarA2A(original_card, _StubExecutor(), A2AConfig(a2ui=True))

    assert len(original_card.capabilities.extensions) == 0
    assert isinstance(plugin.request_handler, DefaultRequestHandler)
    assert any(ext.uri == A2UI_A2A_EXTENSION for ext in plugin.agent_card.capabilities.extensions)
    assert any(ext.uri == A2UI_A2A_EXTENSION for ext in plugin.request_handler.agent_card.capabilities.extensions)


@pytest.mark.anyio
@pytest.mark.parametrize("header_name", ["A2A-Extensions", X_A2A_EXTENSION_HEADER])
@pytest.mark.parametrize("transport", ["jsonrpc", "http_json"])
async def test_a2ui_extension_negotiation_and_metadata_round_trip(
    header_name: str,
    transport: str,
) -> None:
    capabilities_payload = {"supportedCatalogIds": [A2UI_BASIC_CATALOG_ID], "inlineCatalogs": False}
    data_model_payload = {"dash": {"count": 7}}
    observed_in_builder: dict[str, Any] = {}

    def inspect_context(request: Request[Any, Any, Any], prepared: ServerCallContext) -> ServerCallContext:
        observed_in_builder["activated"] = set(prepared.state.get("a2a_activated_extensions", set()))
        observed_in_builder["caps"] = prepared.state.get("a2ui_renderer_capabilities")
        observed_in_builder["dm"] = prepared.state.get("a2ui_renderer_data_model")
        return prepared

    handler = _StubA2UIHandler()
    app = Litestar(
        plugins=[
            LitestarA2A(
                _make_card(),
                handler,
                A2AConfig(a2ui=True, context_builder=inspect_context),
            )
        ]
    )
    params = _build_send_message_params(capabilities_payload, data_model_payload)
    headers = {"A2A-Version": "1.0", header_name: A2UI_A2A_EXTENSION}

    async with AsyncTestClient(app=app) as client:
        if transport == "jsonrpc":
            response = await client.post(
                "/a2a",
                headers=headers,
                json={"jsonrpc": "2.0", "id": "a2ui-1", "method": "SendMessage", "params": params},
            )
        else:
            response = await client.post("/a2a/message:send", headers=headers, json=params)

    assert response.status_code == 200
    assert response.headers["A2A-Extensions"] == A2UI_A2A_EXTENSION
    assert len(handler.contexts) == 1
    ctx = handler.contexts[0]
    assert A2UI_A2A_EXTENSION in ctx.requested_extensions
    assert ctx.state["a2ui_renderer_capabilities"] == capabilities_payload
    assert ctx.state["a2ui_renderer_data_model"] == data_model_payload
    assert observed_in_builder["activated"] == {A2UI_A2A_EXTENSION}
    assert observed_in_builder["caps"] == capabilities_payload
    assert observed_in_builder["dm"] == data_model_payload

    body = response.json()
    message_payload = body["result"]["message"] if transport == "jsonrpc" else body["message"]
    part_dict = message_payload["parts"][0]
    assert part_dict["mediaType"] == A2UI_A2A_MIME_TYPE
    assert is_a2ui_data_part(part_dict) is True
    decoded = decode_a2ui_data_part(part_dict)
    assert decoded == _sample_a2ui_messages()


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["jsonrpc", "http_json"])
async def test_required_a2ui_extension_rejects_missing_header_and_accepts_x_header(
    transport: str,
) -> None:
    handler = _StubA2UIHandler()
    app = Litestar(
        plugins=[
            LitestarA2A(
                _make_card(),
                handler,
                A2AConfig(a2ui=A2AA2UIConfig(required=True)),
            )
        ]
    )
    params = _build_send_message_params({"supportedCatalogIds": [A2UI_BASIC_CATALOG_ID]}, {})

    async with AsyncTestClient(app=app) as client:
        if transport == "jsonrpc":
            rejected = await client.post(
                "/a2a",
                headers={"A2A-Version": "1.0"},
                json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": params},
            )
            accepted = await client.post(
                "/a2a",
                headers={"A2A-Version": "1.0", X_A2A_EXTENSION_HEADER: A2UI_A2A_EXTENSION},
                json={"jsonrpc": "2.0", "id": 2, "method": "SendMessage", "params": params},
            )
        else:
            rejected = await client.post(
                "/a2a/message:send",
                headers={"A2A-Version": "1.0"},
                json=params,
            )
            accepted = await client.post(
                "/a2a/message:send",
                headers={"A2A-Version": "1.0", X_A2A_EXTENSION_HEADER: A2UI_A2A_EXTENSION},
                json=params,
            )

    if transport == "jsonrpc":
        assert rejected.status_code == 200
        assert rejected.json()["error"]["code"] == -32008
    else:
        assert rejected.status_code == 400
        assert rejected.json()["error"]["details"][0]["reason"] == "EXTENSION_SUPPORT_REQUIRED"

    assert accepted.status_code == 200
    assert accepted.headers["A2A-Extensions"] == A2UI_A2A_EXTENSION
    assert len(handler.contexts) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("transport", ["jsonrpc", "http_json"])
async def test_streaming_a2ui_response_sets_header_and_streams_data_part(transport: str) -> None:
    handler = _StubA2UIHandler()
    app = Litestar(plugins=[LitestarA2A(_make_card(), handler, A2AConfig(a2ui=True))])
    params = _build_send_message_params({"supportedCatalogIds": [A2UI_BASIC_CATALOG_ID]}, {"dash": {"ok": True}})
    headers = {"A2A-Version": "1.0", X_A2A_EXTENSION_HEADER: A2UI_A2A_EXTENSION}

    async with AsyncTestClient(app=app) as client:
        if transport == "jsonrpc":
            response = await client.post(
                "/a2a",
                headers=headers,
                json={"jsonrpc": "2.0", "id": "stream-1", "method": "SendStreamingMessage", "params": params},
            )
        else:
            response = await client.post("/a2a/message:stream", headers=headers, json=params)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["A2A-Extensions"] == A2UI_A2A_EXTENSION
    assert len(handler.contexts) == 1

    data_lines = [line.removeprefix("data: ") for line in response.text.splitlines() if line.startswith("data: ")]
    assert len(data_lines) == 1
    event_payload = decode_json(data_lines[0])
    message_payload = event_payload["result"]["message"] if transport == "jsonrpc" else event_payload["message"]
    part_dict = message_payload["parts"][0]
    assert is_a2ui_data_part(part_dict) is True
    assert decode_a2ui_data_part(part_dict) == _sample_a2ui_messages()


def test_a2a_package_exports_all_a2ui_symbols() -> None:
    expected_exports = {
        "A2AConfig",
        "LitestarA2A",
        "A2AA2UIConfig",
        "A2UI_A2A_EXTENSION",
        "A2UI_A2A_MIME_TYPE",
        "X_A2A_EXTENSION_HEADER",
        "attach_a2ui_extension",
        "build_a2ui_agent_extension",
        "decode_a2ui_data_part",
        "encode_a2ui_data_part",
        "extract_a2a_a2ui_capabilities",
        "extract_a2a_a2ui_data_model",
        "is_a2ui_data_part",
        "parse_a2a_extension_headers",
    }
    assert expected_exports <= set(a2a_pkg.__all__)
    assert all(hasattr(a2a_pkg, symbol) for symbol in expected_exports)
