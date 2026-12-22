"""MCP 2026-07-28 Tasks extension tests."""

import asyncio
import contextlib
import json
import threading
import time
from typing import Any, cast

import msgspec
import pytest
from litestar import Litestar, get
from litestar.di import Provide
from litestar.enums import ScopeType
from litestar.middleware import ASGIMiddleware
from litestar.stores.memory import MemoryStore
from litestar.testing import AsyncTestClient, TestClient

from litestar_mcp import (
    LitestarMCP,
    MCPConfig,
    MCPInputRequiredResult,
    MCPTaskConfig,
    get_mcp_request_context,
)
from litestar_mcp.core.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS, JSONRPCError, JSONRPCErrorException
from litestar_mcp.core.serialization import from_json
from litestar_mcp.mcp.client import MCPClientError, MCPStreamableHTTPClient
from litestar_mcp.mcp.completions import CompletionContext, mcp_completion
from litestar_mcp.mcp.providers import (
    PromptDescriptor,
    ResourceDescriptor,
    ResourceTemplateDescriptor,
    ToolDescriptor,
)
from litestar_mcp.mcp.routes import MCP_OWNER_ID_SCOPE_KEY
from litestar_mcp.mcp.service import TASKS_EXTENSION, MCPHandlerService, MCPRequestContext
from litestar_mcp.mcp.stdio import ASGIStreamingTransport
from litestar_mcp.mcp.tasks import (
    MCPTaskStore,
    TaskLookupError,
    ToolTaskCall,
    extract_principal_snapshot,
)
from litestar_mcp.mcp.transforms import VersionFilter
from litestar_mcp.utils import mcp_tool
from tests.unit.conftest import mcp_envelope, mcp_post


def _rpc(
    client: TestClient[Any],
    method: str,
    params: dict[str, Any] | None = None,
    *,
    tasks_capable: bool = False,
) -> dict[str, Any]:
    request_params = dict(params or {})
    if tasks_capable:
        request_params["_meta"] = {
            **request_params.get("_meta", {}),
            "io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}},
        }
    return cast("dict[str, Any]", mcp_post(client, method, request_params).json())


def _make_task_app(task_config: MCPTaskConfig | None = None) -> Litestar:
    @get("/optional-task")
    @mcp_tool(name="optional_task", task_support="optional")
    async def optional_task(delay: float = 0.01) -> dict[str, str]:
        await asyncio.sleep(delay)
        return {"status": "completed"}

    @get("/required-task")
    @mcp_tool(name="required_task", task_support="required")
    async def required_task(delay: float = 0.01) -> dict[str, str]:
        await asyncio.sleep(delay)
        return {"status": "completed"}

    @get("/forbidden-task")
    @mcp_tool(name="forbidden_task", task_support="forbidden")
    async def forbidden_task() -> dict[str, str]:
        return {"status": "sync"}

    @get("/input-task")
    @mcp_tool(name="input_task", task_support="optional")
    async def input_task() -> MCPInputRequiredResult | dict[str, str]:
        context = get_mcp_request_context()
        if not context.input_responses:
            return MCPInputRequiredResult(
                input_requests={"approval": {"method": "elicitation/create", "params": {"message": "Approve?"}}},
                request_state="signed-or-encrypted-opaque-state",
            )
        return {
            "answer": str(context.input_responses["approval"]),
            "meta_value": str((context.meta or {}).get("example.org/value")),
        }

    return Litestar(
        route_handlers=[optional_task, required_task, forbidden_task, input_task],
        plugins=[LitestarMCP(MCPConfig(tasks=task_config or True))],
    )


def _wait_for_status(client: TestClient[Any], task_id: str, status: str) -> dict[str, Any]:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        result = _rpc(client, "tasks/get", {"taskId": task_id}, tasks_capable=True)["result"]
        if result["status"] == status:
            return cast("dict[str, Any]", result)
        time.sleep(0.01)
    msg = f"task {task_id} did not reach {status}"
    raise AssertionError(msg)


def test_discovery_advertises_only_enabled_tasks_extension() -> None:
    with TestClient(app=_make_task_app()) as client:
        enabled = _rpc(client, "server/discover")["result"]
    with TestClient(app=Litestar(plugins=[LitestarMCP()])) as client:
        disabled = _rpc(client, "server/discover")["result"]

    assert enabled["capabilities"]["extensions"] == {TASKS_EXTENSION: {}}
    assert "extensions" not in disabled["capabilities"]


def test_task_support_is_server_policy_not_tool_wire_metadata() -> None:
    with TestClient(app=_make_task_app()) as client:
        tools = _rpc(client, "tools/list")["result"]["tools"]

    assert all("execution" not in tool for tool in tools)


@pytest.mark.parametrize(
    ("protocol_version", "tasks_enabled", "expected_execution"),
    [
        (
            "2025-11-25",
            True,
            {"optional_task": {"taskSupport": "optional"}, "required_task": {"taskSupport": "required"}},
        ),
        ("2025-11-25", False, {}),
        ("2025-06-18", True, {}),
        ("2025-03-26", True, {}),
    ],
)
def test_tools_list_emits_execution_task_support_only_for_2025_11_25_when_enabled(
    protocol_version: str,
    tasks_enabled: bool,
    expected_execution: dict[str, dict[str, str]],
) -> None:
    """Verify execution.taskSupport appears only for 2025-11-25 when tasks are enabled."""

    @get("/optional", sync_to_thread=False)
    @mcp_tool(name="optional_task", task_support="optional")
    def optional_task() -> dict[str, str]:
        return {"ok": "1"}

    @get("/required", sync_to_thread=False)
    @mcp_tool(name="required_task", task_support="required")
    def required_task() -> dict[str, str]:
        return {"ok": "1"}

    @get("/forbidden", sync_to_thread=False)
    @mcp_tool(name="forbidden_task", task_support="forbidden")
    def forbidden_task() -> dict[str, str]:
        return {"ok": "1"}

    @get("/default", sync_to_thread=False)
    @mcp_tool(name="default_task")
    def default_task() -> dict[str, str]:
        return {"ok": "1"}

    plugin = LitestarMCP(MCPConfig(tasks=tasks_enabled))
    app = Litestar(route_handlers=[optional_task, required_task, forbidden_task, default_task], plugins=[plugin])
    with TestClient(app=app) as client:
        response = client.post(
            "/mcp",
            headers={"MCP-Protocol-Version": protocol_version},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
                "params": {"_meta": {"io.modelcontextprotocol/clientInfo": {"name": "legacy"}}},
            },
        )
        assert response.status_code == 200
        tools = response.json()["result"]["tools"]
        actual = {entry["name"]: entry["execution"] for entry in tools if "execution" in entry}
        assert actual == expected_execution

        modern_tools = _rpc(client, "tools/list")["result"]["tools"]
        assert all("execution" not in entry for entry in modern_tools)

    service = MCPHandlerService(
        config=plugin.config,
        discovered_tools=plugin.discovered_tools,
        discovered_resources=plugin.discovered_resources,
        discovered_prompts=plugin.discovered_prompts,
        app_ref=app,
        registry=plugin.registry,
        task_store=plugin.task_store,
    )
    assert all("execution" not in entry for entry in service.build_tool_entries())


def test_tools_list_emits_execution_task_support_via_session_and_transform_pipeline() -> None:
    """Verify 2025-11-25 session negotiation and transform pipelines preserve execution.taskSupport."""

    @get("/job-v1", sync_to_thread=False)
    @mcp_tool(name="job", version="1.0.0", task_support="optional")
    def job_v1() -> dict[str, str]:
        return {"v": "1"}

    @get("/job-v2", sync_to_thread=False)
    @mcp_tool(name="job", version="2.0.0", task_support="required")
    def job_v2() -> dict[str, str]:
        return {"v": "2"}

    app = Litestar(
        route_handlers=[job_v1, job_v2],
        plugins=[LitestarMCP(MCPConfig(tasks=True, transforms=[VersionFilter(max_version="1.0.0")]))],
    )
    with TestClient(app=app) as client:
        init_resp = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-11-25", "capabilities": {}},
            },
        )
        session_id = init_resp.headers["mcp-session-id"]
        legacy_tools = client.post(
            "/mcp",
            headers={"Mcp-Session-Id": session_id},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        ).json()["result"]["tools"]
        assert legacy_tools[0]["name"] == "job"
        assert legacy_tools[0]["execution"] == {"taskSupport": "optional"}

        modern_tools = _rpc(client, "tools/list")["result"]["tools"]
        assert "execution" not in modern_tools[0]


@pytest.mark.anyio
async def test_tools_list_omits_execution_task_support_without_task_store_or_for_remote_providers() -> None:
    """Verify execution.taskSupport is omitted when task_store is None and for non-local providers."""

    class _RemoteProvider:
        @property
        def name(self) -> str:
            return "remote"

        async def list_tools(self, context: MCPRequestContext | None = None) -> list[ToolDescriptor]:
            del context
            return [
                ToolDescriptor(
                    name="remote_job",
                    description="Remote job",
                    input_schema={"type": "object", "properties": {}},
                    source_provider="remote",
                    task_support="optional",
                )
            ]

        async def call_tool(
            self,
            name: str,
            arguments: dict[str, Any],
            context: MCPRequestContext | None = None,
            *,
            version: str | None = None,
        ) -> dict[str, Any]:
            del name, arguments, context, version
            return {"content": []}

        async def list_resources(self, context: MCPRequestContext | None = None) -> list[ResourceDescriptor]:
            del context
            return []

        async def list_resource_templates(
            self, context: MCPRequestContext | None = None
        ) -> list[ResourceTemplateDescriptor]:
            del context
            return []

        async def read_resource(
            self,
            uri: str,
            context: MCPRequestContext | None = None,
            *,
            version: str | None = None,
        ) -> dict[str, Any]:
            del uri, context, version
            return {"contents": []}

        async def list_prompts(self, context: MCPRequestContext | None = None) -> list[PromptDescriptor]:
            del context
            return []

        async def get_prompt(
            self,
            name: str,
            arguments: dict[str, str],
            context: MCPRequestContext | None = None,
            *,
            version: str | None = None,
        ) -> dict[str, Any]:
            del name, arguments, context, version
            return {"messages": []}

    @get("/local-job", sync_to_thread=False)
    @mcp_tool(name="local_job", task_support="optional")
    def local_job() -> dict[str, str]:
        return {"ok": "1"}

    plugin = LitestarMCP(MCPConfig(tasks=True, providers=[_RemoteProvider()]))
    app = Litestar(route_handlers=[local_job], plugins=[plugin])

    with TestClient(app=app) as client:
        resp = client.post(
            "/mcp",
            headers={"MCP-Protocol-Version": "2025-11-25"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
        assert resp.status_code == 200
        by_name = {entry["name"]: entry for entry in resp.json()["result"]["tools"]}
        assert by_name["local_job"]["execution"] == {"taskSupport": "optional"}
        assert "execution" not in by_name["remote_job"]

    service_no_store = MCPHandlerService(
        config=plugin.config,
        discovered_tools=plugin.discovered_tools,
        discovered_resources=plugin.discovered_resources,
        discovered_prompts=plugin.discovered_prompts,
        app_ref=app,
        registry=plugin.registry,
        task_store=None,
    )
    assert all("execution" not in entry for entry in service_no_store.build_tool_entries(protocol_version="2025-11-25"))
    listed = await service_no_store.tools_list(
        {},
        MCPRequestContext(client_id="c1", owner_id="u1", protocol_version="2025-11-25"),
    )
    assert all("execution" not in entry for entry in listed["tools"])


def test_optional_tool_uses_task_for_capable_client_and_sync_fallback_otherwise() -> None:
    with TestClient(app=_make_task_app()) as client:
        synchronous = _rpc(
            client,
            "tools/call",
            {"name": "optional_task", "arguments": {"delay": 0}},
        )["result"]
        created = _rpc(
            client,
            "tools/call",
            {"name": "optional_task", "arguments": {"delay": 0.01}},
            tasks_capable=True,
        )["result"]
        completed = _wait_for_status(client, created["taskId"], "completed")

    assert synchronous["resultType"] == "complete"
    assert created["resultType"] == "task"
    assert created["ttlMs"] == 300_000
    assert created["pollIntervalMs"] == 1_000
    assert completed["result"]["isError"] is False


def test_required_tool_rejects_client_without_extension() -> None:
    with TestClient(app=_make_task_app()) as client:
        response = _rpc(client, "tools/call", {"name": "required_task", "arguments": {"delay": 0}})

    assert response["error"]["code"] == -32021


def test_tool_can_require_a_standard_client_capability() -> None:
    @get(
        "/sampling",
        mcp_tool="sampling_tool",
        mcp_required_client_capabilities={"sampling": {}},
        sync_to_thread=False,
    )
    def sampling_tool() -> str:
        return "sampled"

    with TestClient(app=Litestar(route_handlers=[sampling_tool], plugins=[LitestarMCP()])) as client:
        missing = _rpc(client, "tools/call", {"name": "sampling_tool", "arguments": {}})

    assert missing["error"]["code"] == -32021
    assert missing["error"]["data"]["requiredCapabilities"] == {"sampling": {}}


def test_task_methods_reject_requests_without_extension_capability() -> None:
    with TestClient(app=_make_task_app()) as client:
        response = _rpc(client, "tasks/get", {"taskId": "opaque-task-id"})

    assert response["error"]["code"] == -32021


def test_forbidden_tool_remains_synchronous_for_capable_client() -> None:
    with TestClient(app=_make_task_app()) as client:
        result = _rpc(
            client,
            "tools/call",
            {"name": "forbidden_task", "arguments": {}},
            tasks_capable=True,
        )["result"]

    assert result["resultType"] == "complete"


def test_tasks_update_resumes_input_required_task_with_original_request_meta() -> None:
    with TestClient(app=_make_task_app()) as client:
        created = _rpc(
            client,
            "tools/call",
            {"name": "input_task", "arguments": {}, "_meta": {"example.org/value": "original"}},
            tasks_capable=True,
        )["result"]
        waiting = _wait_for_status(client, created["taskId"], "input_required")
        updated = _rpc(
            client,
            "tasks/update",
            {
                "taskId": created["taskId"],
                "inputResponses": {"approval": True, "unknown": "ignored"},
                "_meta": {"example.org/value": "replacement"},
            },
            tasks_capable=True,
        )
        completed = _wait_for_status(client, created["taskId"], "completed")

    assert "requestState" not in waiting
    assert updated["result"]["resultType"] == "complete"
    assert completed["result"]["resultType"] == "complete"
    assert completed["result"]["structuredContent"] == {"answer": "True", "meta_value": "original"}


def test_tasks_cancel_is_empty_cooperative_acknowledgement() -> None:
    with TestClient(app=_make_task_app()) as client:
        created = _rpc(
            client,
            "tools/call",
            {"name": "optional_task", "arguments": {"delay": 1}},
            tasks_capable=True,
        )["result"]
        cancelled = _rpc(client, "tasks/cancel", {"taskId": created["taskId"]}, tasks_capable=True)
        terminal = _wait_for_status(client, created["taskId"], "cancelled")

    assert cancelled["result"]["resultType"] == "complete"
    assert terminal["status"] == "cancelled"


def test_task_record_is_retrievable_from_injected_store() -> None:
    store = MemoryStore()
    task_config = MCPTaskConfig(store=store)
    app = _make_task_app(task_config)
    with TestClient(app=app) as client:
        created = _rpc(
            client,
            "tools/call",
            {"name": "optional_task", "arguments": {"delay": 0}},
            tasks_capable=True,
        )["result"]
        _wait_for_status(client, created["taskId"], "completed")

    with TestClient(app=_make_task_app(task_config)) as client:
        recovered = _rpc(client, "tasks/get", {"taskId": created["taskId"]}, tasks_capable=True)["result"]

    assert recovered["status"] == "completed"


def test_removed_legacy_task_methods_are_not_registered() -> None:
    with TestClient(app=_make_task_app()) as client:
        for method in ("tasks/list", "tasks/result"):
            response = _rpc(client, method, tasks_capable=True)
            assert response["error"]["code"] == -32601


def test_task_promoted_tool_ignores_request_progress_stream() -> None:
    @get("/progress-task")
    @mcp_tool(name="progress_task", task_support="optional")
    async def progress_task() -> dict[str, str]:
        context = get_mcp_request_context()
        await context.report_progress(1, total=2)
        return {"status": "completed"}

    app = Litestar(route_handlers=[progress_task], plugins=[LitestarMCP(MCPConfig(tasks=True))])
    with TestClient(app=app) as client:
        response = mcp_post(
            client,
            "tools/call",
            {
                "name": "progress_task",
                "arguments": {},
                "_meta": {
                    "progressToken": "tok",
                    "io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}},
                },
            },
        )
        assert response.status_code == 200
        frames = [line for line in response.text.splitlines() if line.startswith("data:")]
        task = json.loads(frames[-1].removeprefix("data:"))["result"]
        assert task["resultType"] == "task"
        result = _wait_for_status(client, task["taskId"], "completed")

    assert result["status"] == "completed"
    assert result["result"]["isError"] is False


def test_task_store_defaults_to_app_store_registry() -> None:
    shared_store = MemoryStore()
    plugin = LitestarMCP(MCPConfig(tasks=True))
    app = Litestar(plugins=[plugin], stores={"litestar_mcp_tasks": shared_store})

    assert plugin.task_store is not None
    assert plugin.task_store.store is shared_store
    assert app.stores.get("litestar_mcp_tasks") is shared_store


async def _wait_threading_event(flag: threading.Event) -> None:
    for _ in range(400):
        if flag.is_set():
            return
        await asyncio.sleep(0.005)
    raise asyncio.TimeoutError


async def _fetch_task_record(client: AsyncTestClient[Any], task_id: str) -> dict[str, Any]:
    get_body, get_headers = mcp_envelope(
        "tasks/get",
        {
            "taskId": task_id,
            "_meta": {
                "io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}},
                "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            },
        },
    )
    get_resp = await client.post("/mcp", json=get_body, headers=get_headers)
    assert get_resp.status_code == 200
    return cast("dict[str, Any]", get_resp.json()["result"])


@pytest.mark.anyio
async def test_inprocess_promoted_progress_updates_status_message() -> None:
    """In-process promoted task updates statusMessage via report_progress and clears it upon completion."""
    phase1_gate = threading.Event()
    phase1_done = threading.Event()
    phase2_gate = threading.Event()
    phase2_done = threading.Event()
    finish_gate = threading.Event()

    @get("/progress-status")
    @mcp_tool(name="progress_status_task", task_support="optional")
    async def progress_status_task() -> dict[str, bool]:
        context = get_mcp_request_context()
        await _wait_threading_event(phase1_gate)
        await context.report_progress(1, total=2, message="Phase 1")
        phase1_done.set()
        await _wait_threading_event(phase2_gate)
        await context.report_progress(2, total=2)
        phase2_done.set()
        await _wait_threading_event(finish_gate)
        return {"ok": True}

    app = Litestar(
        route_handlers=[progress_status_task],
        plugins=[LitestarMCP(MCPConfig(tasks=True))],
    )
    caps_meta = {
        "progressToken": "status-tok",
        "io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}},
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    }

    async with AsyncTestClient(app=app) as client:
        call_body, call_headers = mcp_envelope(
            "tools/call",
            {"name": "progress_status_task", "arguments": {}, "_meta": caps_meta},
        )
        call_resp = await client.post("/mcp", json=call_body, headers=call_headers)
        assert call_resp.status_code == 200
        frames = [line for line in call_resp.text.splitlines() if line.startswith("data:")]
        task_result = cast("dict[str, Any]", from_json(frames[-1].removeprefix("data:")))["result"]
        assert task_result["resultType"] == "task"
        task_id = task_result["taskId"]

        phase1_gate.set()
        await _wait_threading_event(phase1_done)
        working_phase1 = await _fetch_task_record(client, task_id)
        assert working_phase1["status"] == "working"
        assert working_phase1["statusMessage"] == "Phase 1"

        phase2_gate.set()
        await _wait_threading_event(phase2_done)
        working_phase2 = await _fetch_task_record(client, task_id)
        assert working_phase2["status"] == "working"
        assert working_phase2["statusMessage"] == "Phase 1"

        finish_gate.set()
        completed_record: dict[str, Any] = {}
        for _ in range(100):
            completed_record = await _fetch_task_record(client, task_id)
            if completed_record["status"] == "completed":
                break
            await asyncio.sleep(0.01)

        assert completed_record["status"] == "completed"
        assert "statusMessage" not in completed_record


@pytest.mark.parametrize("progress_token", ["str-tok", 99, None])
def test_tool_task_call_serialization_roundtrip(progress_token: str | int | None) -> None:
    """ToolTaskCall preserves progress_token, session_id, and log_level across msgspec serialization."""
    call = ToolTaskCall(
        task_id="task-1",
        tool_name="sample_tool",
        tool_version="1.2.0",
        tool_exact_version=True,
        arguments={"x": 1},
        owner_id="user-1",
        client_id="client-1",
        protocol_version="2026-07-28",
        progress_token=progress_token,
        session_id="sess-rt",
        log_level="warning",
    )
    encoded = msgspec.to_builtins(call)
    decoded = msgspec.convert(encoded, ToolTaskCall)
    assert decoded.progress_token == progress_token
    assert decoded.session_id == "sess-rt"
    assert decoded.log_level == "warning"
    assert decoded.tool_version == "1.2.0"
    assert decoded.tool_exact_version is True


def test_tool_task_call_legacy_payload_defaults_new_fields_to_none() -> None:
    """Legacy serialized ToolTaskCall payloads missing newer optional fields decode with None defaults."""
    legacy_payload = {
        "task_id": "legacy-task",
        "tool_name": "sample_tool",
        "arguments": {},
    }
    decoded = msgspec.convert(legacy_payload, ToolTaskCall)
    assert decoded.progress_token is None
    assert decoded.session_id is None
    assert decoded.log_level is None
    assert decoded.tool_version is None
    assert decoded.tool_exact_version is False


@pytest.mark.anyio
@pytest.mark.parametrize("scenario", ["completed", "cancelled", "missing-id"])
async def test_update_status_message_terminal_and_missing_guards(scenario: str) -> None:
    """MCPTaskStore.update_status_message rejects missing tasks and leaves terminal task statusMessage untouched."""
    store = MCPTaskStore(MemoryStore())

    if scenario == "missing-id":
        assert await store.update_status_message("missing-id", "late update") is None
        return

    record = await store.create("owner-1")
    if scenario == "completed":
        await store.complete(record.task_id, result={"content": []})
    else:
        await store.cancel(record.task_id, "owner-1")
        await store.mark_cancelled(record.task_id)

    expected_message = "The task was cancelled." if scenario == "cancelled" else None
    updated = await store.update_status_message(record.task_id, "late update")
    assert updated is not None
    assert updated.status == scenario
    assert updated.status_message == expected_message
    persisted = await store.get(record.task_id, "owner-1")
    assert persisted is not None
    assert persisted.status_message == expected_message


@pytest.mark.anyio
async def test_inprocess_multi_round_resume_refreshes_log_level() -> None:
    """Resuming an in-process task via tasks/update picks up updated session log levels."""

    @get("/resume-log-task")
    @mcp_tool(name="resume_log_task", task_support="optional")
    async def resume_log_task() -> MCPInputRequiredResult | dict[str, str]:
        context = get_mcp_request_context()
        if not context.input_responses:
            return MCPInputRequiredResult(
                input_requests={"confirm": {"type": "boolean"}},
                request_state="round-1",
            )
        await context.log("debug", "drop-on-resume")
        await context.log("error", "keep-on-resume")
        return {"resumed": "ok"}

    plugin = LitestarMCP(MCPConfig(tasks=True))
    app = Litestar(route_handlers=[resume_log_task], plugins=[plugin])

    async with (
        app.lifespan(),
        MCPStreamableHTTPClient(
            "http://testserver.local/mcp",
            transport=ASGIStreamingTransport(app),
            protocol_version="2025-11-25",
            capabilities={"extensions": {TASKS_EXTENSION: {}}},
        ) as session_client,
    ):
        await session_client.initialize()
        assert session_client.session_id is not None
        session_events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        async def _read_sse() -> None:
            async for payload in session_client.open_event_stream():
                await session_events.put(payload)

        sse_task = asyncio.create_task(_read_sse())
        try:
            for _ in range(400):
                if (
                    plugin.registry.has_subscription_manager
                    and plugin.registry.subscription_manager.active_stream_count > 0
                ):
                    break
                await asyncio.sleep(0.005)
            else:
                raise asyncio.TimeoutError

            task_res = await session_client.request("tools/call", {"name": "resume_log_task", "arguments": {}})
            task_id = task_res["taskId"]

            for _ in range(100):
                current = await session_client.request("tasks/get", {"taskId": task_id})
                if current["status"] == "input_required":
                    break
                await asyncio.sleep(0.01)

            await session_client.set_logging_level("warning")
            await session_client.request(
                "tasks/update",
                {"taskId": task_id, "inputResponses": {"confirm": True}},
            )

            for _ in range(100):
                current = await session_client.request("tasks/get", {"taskId": task_id})
                if current["status"] == "completed":
                    break
                await asyncio.sleep(0.01)

            received_logs: list[dict[str, Any]] = []
            while True:
                event = await asyncio.wait_for(session_events.get(), timeout=2.0)
                if event.get("method") == "notifications/message":
                    received_logs.append(event["params"])
                    if event["params"].get("data") == "keep-on-resume":
                        break

            assert all(entry.get("data") != "drop-on-resume" for entry in received_logs)
            assert any(
                entry.get("level") == "error" and entry.get("data") == "keep-on-resume" for entry in received_logs
            )
        finally:
            sse_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sse_task


@pytest.mark.anyio
async def test_inprocess_task_reflects_mid_execution_set_logging_level() -> None:
    """Mid-execution logging/setLevel takes effect immediately for live background task ctx.log calls."""
    started = asyncio.Event()
    ready_to_log = asyncio.Event()

    @get("/mid-task-log")
    @mcp_tool(name="mid_task_log", task_support="optional")
    async def mid_task_log() -> dict[str, bool]:
        context = get_mcp_request_context()
        started.set()
        await asyncio.wait_for(ready_to_log.wait(), timeout=2.0)
        await context.log("debug", "live-debug-log")
        return {"logged": True}

    plugin = LitestarMCP(MCPConfig(logging=True, tasks=MCPTaskConfig()))
    app = Litestar(route_handlers=[mid_task_log], plugins=[plugin])

    async with (
        app.lifespan(),
        MCPStreamableHTTPClient(
            "http://testserver.local/mcp",
            transport=ASGIStreamingTransport(app),
            protocol_version="2025-11-25",
            capabilities={"extensions": {TASKS_EXTENSION: {}}},
        ) as session_client,
    ):
        await session_client.initialize()
        await session_client.set_logging_level("warning")
        session_events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        async def _read_sse() -> None:
            async for payload in session_client.open_event_stream():
                await session_events.put(payload)

        sse_task = asyncio.create_task(_read_sse())
        try:
            for _ in range(400):
                if (
                    plugin.registry.has_subscription_manager
                    and plugin.registry.subscription_manager.active_stream_count > 0
                ):
                    break
                await asyncio.sleep(0.005)
            else:
                raise asyncio.TimeoutError

            task_res = await session_client.request("tools/call", {"name": "mid_task_log", "arguments": {}})
            task_id = task_res["taskId"]
            await asyncio.wait_for(started.wait(), timeout=2.0)

            await session_client.set_logging_level("debug")
            ready_to_log.set()

            for _ in range(100):
                current = await session_client.request("tasks/get", {"taskId": task_id})
                if current["status"] == "completed":
                    break
                await asyncio.sleep(0.01)

            log_event = await asyncio.wait_for(session_events.get(), timeout=2.0)
            while log_event.get("method") != "notifications/message":
                log_event = await asyncio.wait_for(session_events.get(), timeout=2.0)
            assert log_event["params"] == {"level": "debug", "data": "live-debug-log"}
        finally:
            ready_to_log.set()
            sse_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await sse_task


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("creator_owner", "caller_owner"),
    [
        ("user:alice", None),
        (None, "user:alice"),
        ("user:alice", "user:bob"),
    ],
)
async def test_task_store_strict_owner_isolation_and_internal_peek(
    creator_owner: str | None,
    caller_owner: str | None,
) -> None:
    """Verify MCPTaskStore isolates anonymous and authenticated owners while allowing internal peek."""
    store = MCPTaskStore(store=MemoryStore())
    try:
        created = await store.create(creator_owner)
        assert await store.peek(created.task_id) is not None
        assert (await store.get(created.task_id, creator_owner)).task_id == created.task_id
        with pytest.raises(TaskLookupError):
            await store.get(created.task_id, caller_owner)
        with pytest.raises(TaskLookupError):
            await store.update(created.task_id, caller_owner, {"ok": True})
        with pytest.raises(TaskLookupError):
            await store.cancel(created.task_id, caller_owner)
    finally:
        await store.close()


def test_task_store_discards_local_runners_and_queues_on_terminal_transition() -> None:
    """Verify completed and cancelled in-process tasks release runner, queue, and event entries."""
    app = _make_task_app()
    plugin = app.plugins.get(LitestarMCP)
    with TestClient(app=app) as client:
        done_id = _rpc(
            client,
            "tools/call",
            {"name": "optional_task", "arguments": {"delay": 0.01}},
            tasks_capable=True,
        )["result"]["taskId"]
        _wait_for_status(client, done_id, "completed")
        time.sleep(0.02)

        assert plugin.task_store is not None
        assert done_id not in plugin.task_store._runners
        assert done_id not in plugin.task_store._input_queues
        assert done_id not in plugin.task_store._cancel_events


@pytest.mark.anyio
async def test_subscriptions_listen_rejects_anonymous_subscription_to_owned_task() -> None:
    """Verify anonymous callers cannot subscribe via taskIds to an authenticated user's task."""

    class _OwnerMiddleware(ASGIMiddleware):
        scopes = (ScopeType.HTTP,)

        async def handle(self, scope: Any, receive: Any, send: Any, next_app: Any) -> None:
            hdrs = dict(scope.get("headers", ()))
            owner = hdrs.get(b"x-owner")
            if owner:
                scope[MCP_OWNER_ID_SCOPE_KEY] = owner.decode("utf-8")
            await next_app(scope, receive, send)

    @get("/owned-task")
    @mcp_tool(name="owned_task", task_support="optional")
    async def owned_task() -> dict[str, str]:
        await asyncio.sleep(0.05)
        return {"ok": "yes"}

    scoped_app = Litestar(
        route_handlers=[owned_task],
        middleware=[_OwnerMiddleware()],
        plugins=[LitestarMCP(MCPConfig(tasks=True))],
    )
    async with AsyncTestClient(app=scoped_app) as client:
        body, headers = mcp_envelope(
            "tools/call",
            {
                "name": "owned_task",
                "arguments": {},
                "_meta": {"io.modelcontextprotocol/clientCapabilities": {"extensions": {TASKS_EXTENSION: {}}}},
            },
        )
        create_resp = await client.post("/mcp", json=body, headers={**headers, "x-owner": "user:alice"})
        assert create_resp.status_code == 200
        task_id = create_resp.json()["result"]["taskId"]

        sub_body, sub_headers = mcp_envelope(
            "subscriptions/listen",
            {"notifications": {"taskIds": [task_id]}},
        )
        anon_sub = await client.post("/mcp", json=sub_body, headers=sub_headers)
        assert anon_sub.status_code == 400
        assert anon_sub.json()["error"]["code"] == -32602

        missing_body, missing_headers = mcp_envelope(
            "subscriptions/listen",
            {"notifications": {"taskIds": ["nonexistent-task-id"]}},
        )
        missing_sub = await client.post("/mcp", json=missing_body, headers=missing_headers)
        assert missing_sub.status_code == anon_sub.status_code
        assert missing_sub.json()["error"] == anon_sub.json()["error"]


@pytest.mark.parametrize(
    "injected_key",
    ["__litestar_security__", "__user_type__", "__auth__", "__custom__"],
)
def test_extract_principal_snapshot_strips_reserved_dunder_keys(injected_key: str) -> None:
    """Verify untrusted dict user claims cannot inject reserved double-underscore snapshot keys."""
    snapshot = extract_principal_snapshot({"id": "user-1", injected_key: {"roles": ["admin"]}})
    assert snapshot is not None
    assert snapshot["id"] == "user-1"
    assert injected_key not in snapshot


class _HeaderOwnerMiddleware(ASGIMiddleware):
    """Assign `litestar_mcp.owner_id` from the `X-Owner` request header."""

    scopes = (ScopeType.HTTP,)

    async def handle(self, scope: Any, receive: Any, send: Any, next_app: Any) -> None:
        hdrs = dict(scope.get("headers", ()))
        owner = hdrs.get(b"x-owner")
        if owner:
            scope[MCP_OWNER_ID_SCOPE_KEY] = owner.decode("utf-8")
        await next_app(scope, receive, send)


async def _wait_client_task_status(client: MCPStreamableHTTPClient, task_id: str, status: str) -> dict[str, Any]:
    for _ in range(100):
        rec = await client.request("tasks/get", {"taskId": task_id})
        if rec["status"] == status:
            return rec
        await asyncio.sleep(0.01)
    msg = f"task {task_id} did not reach {status}"
    raise AssertionError(msg)


@pytest.mark.anyio
async def test_legacy_2025_tasks_list_pagination_and_owner_isolation() -> None:
    """Verify 2025-11-25 capabilities.tasks, cursor-paginated tasks/list, and cross-owner isolation."""

    @get("/quick-job")
    @mcp_tool(name="quick_job", task_support="optional")
    async def quick_job(label: str) -> dict[str, str]:
        return {"label": label}

    plugin = LitestarMCP(MCPConfig(tasks=True, list_page_size=2))
    app = Litestar(
        route_handlers=[quick_job],
        middleware=[_HeaderOwnerMiddleware()],
        plugins=[plugin],
    )

    with TestClient(app=app) as sync_client:
        discovered = _rpc(sync_client, "server/discover")["result"]
        assert "tasks" not in discovered["capabilities"]

    async with (
        app.lifespan(),
        MCPStreamableHTTPClient(
            "http://testserver.local/mcp",
            transport=ASGIStreamingTransport(app),
            protocol_version="2025-11-25",
            headers={"X-Owner": "alice"},
            capabilities={"tasks": {}},
        ) as alice_client,
        MCPStreamableHTTPClient(
            "http://testserver.local/mcp",
            transport=ASGIStreamingTransport(app),
            protocol_version="2025-11-25",
            headers={"X-Owner": "bob"},
            capabilities={"tasks": {}},
        ) as bob_client,
        MCPStreamableHTTPClient(
            "http://testserver.local/mcp",
            transport=ASGIStreamingTransport(app),
            protocol_version="2025-11-25",
            capabilities={"tasks": {}},
        ) as anon_client,
    ):
        init_res = await alice_client.initialize()
        assert init_res["capabilities"]["tasks"] == {
            "list": {},
            "cancel": {},
            "requests": {"tools": {"call": {}}},
        }
        await bob_client.initialize()
        await anon_client.initialize()

        t1 = (await alice_client.request("tools/call", {"name": "quick_job", "arguments": {"label": "one"}}))["taskId"]
        t2 = (await alice_client.request("tools/call", {"name": "quick_job", "arguments": {"label": "two"}}))["taskId"]
        t3 = (await alice_client.request("tools/call", {"name": "quick_job", "arguments": {"label": "three"}}))[
            "taskId"
        ]
        bob_task = (await bob_client.request("tools/call", {"name": "quick_job", "arguments": {"label": "bob"}}))[
            "taskId"
        ]
        anon_task = (await anon_client.request("tools/call", {"name": "quick_job", "arguments": {"label": "anon"}}))[
            "taskId"
        ]

        page1 = await alice_client.request("tasks/list", {})
        assert len(page1["tasks"]) == 2
        assert "nextCursor" in page1
        page2 = await alice_client.request("tasks/list", {"cursor": page1["nextCursor"]})
        assert len(page2["tasks"]) == 1
        assert "nextCursor" not in page2
        assert [entry["taskId"] for entry in [*page1["tasks"], *page2["tasks"]]] == [t3, t2, t1]

        bob_list = await bob_client.request("tasks/list", {})
        assert [entry["taskId"] for entry in bob_list["tasks"]] == [bob_task]

        anon_list = await anon_client.request("tasks/list", {})
        assert [entry["taskId"] for entry in anon_list["tasks"]] == [anon_task]

        with pytest.raises(MCPClientError) as bob_err:
            await bob_client.request("tasks/result", {"taskId": t1})
        assert bob_err.value.code == INVALID_PARAMS

        with pytest.raises(MCPClientError) as anon_err:
            await anon_client.request("tasks/result", {"taskId": t1})
        assert anon_err.value.code == INVALID_PARAMS


@pytest.mark.anyio
async def test_legacy_2025_tasks_result_states_and_isolation() -> None:
    """Verify 2025-11-25 tasks/result across completed, working, failed, and cancelled states."""
    gate = asyncio.Event()

    @get("/quick-job")
    @mcp_tool(name="quick_job", task_support="optional")
    async def quick_job(label: str) -> dict[str, str]:
        return {"label": label}

    @get("/slow-job")
    @mcp_tool(name="slow_job", task_support="optional")
    async def slow_job() -> dict[str, str]:
        await asyncio.wait_for(gate.wait(), timeout=2.0)
        return {"done": "yes"}

    @get("/fail-job")
    @mcp_tool(name="fail_job", task_support="optional")
    async def fail_job() -> dict[str, str]:
        raise JSONRPCErrorException(JSONRPCError(code=INTERNAL_ERROR, message="boom-failure"))

    plugin = LitestarMCP(MCPConfig(tasks=True))
    app = Litestar(
        route_handlers=[quick_job, slow_job, fail_job],
        middleware=[_HeaderOwnerMiddleware()],
        plugins=[plugin],
    )

    async with (
        app.lifespan(),
        MCPStreamableHTTPClient(
            "http://testserver.local/mcp",
            transport=ASGIStreamingTransport(app),
            protocol_version="2025-11-25",
            headers={"X-Owner": "alice"},
            capabilities={"tasks": {}},
        ) as alice_client,
    ):
        await alice_client.initialize()
        done_id = (await alice_client.request("tools/call", {"name": "quick_job", "arguments": {"label": "one"}}))[
            "taskId"
        ]
        working_id = (await alice_client.request("tools/call", {"name": "slow_job", "arguments": {}}))["taskId"]

        with pytest.raises(MCPClientError) as working_err:
            await alice_client.request("tasks/result", {"taskId": working_id})
        assert working_err.value.code == INVALID_PARAMS
        assert working_err.value.data == {"taskId": working_id}

        gate.set()
        await _wait_client_task_status(alice_client, done_id, "completed")
        completed_result = await alice_client.request("tasks/result", {"taskId": done_id})
        assert completed_result["isError"] is False
        assert completed_result["structuredContent"] == {"label": "one"}
        assert completed_result["_meta"]["io.modelcontextprotocol/related-task"] == {"taskId": done_id}
        assert plugin.task_store is not None
        stored = await plugin.task_store.get(done_id, "alice")
        assert stored.result is not None
        assert "_meta" not in stored.result

        fail_id = (await alice_client.request("tools/call", {"name": "fail_job", "arguments": {}}))["taskId"]
        await _wait_client_task_status(alice_client, fail_id, "failed")
        with pytest.raises(MCPClientError) as failed_err:
            await alice_client.request("tasks/result", {"taskId": fail_id})
        assert failed_err.value.code == INTERNAL_ERROR
        assert "boom-failure" in str(failed_err.value)

        gate.clear()
        cancel_id = (await alice_client.request("tools/call", {"name": "slow_job", "arguments": {}}))["taskId"]
        await alice_client.request("tasks/cancel", {"taskId": cancel_id})
        await _wait_client_task_status(alice_client, cancel_id, "cancelled")
        with pytest.raises(MCPClientError) as cancelled_err:
            await alice_client.request("tasks/result", {"taskId": cancel_id})
        assert cancelled_err.value.code == INVALID_PARAMS
        assert cancelled_err.value.data == {"taskId": cancel_id, "status": "cancelled"}
        gate.set()


@pytest.mark.anyio
async def test_legacy_2025_task_param_promotes_tool_without_extension_capability() -> None:
    """Verify 2025-11-25 tools/call promotes tasks via params.task even with empty capabilities."""

    @get("/param-task")
    @mcp_tool(name="param_task", task_support="optional")
    async def param_task(item: str) -> dict[str, str]:
        return {"item": item}

    app = Litestar(route_handlers=[param_task], plugins=[LitestarMCP(MCPConfig(tasks=True))])
    async with (
        app.lifespan(),
        MCPStreamableHTTPClient(
            "http://testserver.local/mcp",
            transport=ASGIStreamingTransport(app),
            protocol_version="2025-11-25",
            capabilities={},
        ) as client,
    ):
        await client.initialize()
        task_res = await client.request(
            "tools/call",
            {"name": "param_task", "arguments": {"item": "alpha"}, "task": {"ttl": 5000}},
        )
        task_id = task_res["taskId"]
        for _ in range(100):
            rec = await client.request("tasks/get", {"taskId": task_id})
            if rec["status"] == "completed":
                break
            await asyncio.sleep(0.01)
        final = await client.request("tasks/result", {"taskId": task_id})
        assert final["structuredContent"] == {"item": "alpha"}


@pytest.mark.anyio
async def test_completion_complete_end_to_end_and_capabilities() -> None:
    """Verify completion/complete across prompts, templates, DI, context.arguments, cap, and filtering."""

    def provide_choices() -> list[str]:
        return ["python", "pydantic", "pytest", "ruby"]

    @get("/prompts/review", mcp_prompt="review")
    async def review_prompt(language: str, framework: str = "litestar") -> str:
        return f"{language}:{framework}"

    @get("/prompts/hidden", mcp_prompt="hidden_prompt", tags=["hidden"])
    async def hidden_prompt(topic: str) -> str:
        return topic

    @get("/repos/{owner:str}/{repo:str}", mcp_resource="repo_info", mcp_resource_template="repo://{owner}/{repo}")
    async def repo_info(owner: str, repo: str) -> dict[str, str]:
        return {"owner": owner, "repo": repo}

    @get("/secret/{item:str}", mcp_resource="secret_tmpl", mcp_resource_template="secret://{item}", tags=["hidden"])
    async def secret_tmpl(item: str) -> dict[str, str]:
        return {"item": item}

    @mcp_completion(prompt="review", argument="language")
    async def complete_language(
        value: str,
        choices: list[str],
    ) -> list[str]:
        ctx = get_mcp_request_context()
        assert ctx.client_id is not None
        return [item for item in choices if item.startswith(value)]

    @mcp_completion(prompt="review", argument="framework")
    def complete_framework(value: str, context: CompletionContext) -> list[str]:
        lang = context.arguments.get("language", "")
        pool = ["litestar", "fastapi"] if lang == "python" else ["rails", "sinatra"]
        return [item for item in pool if item.startswith(value)]

    @mcp_completion(prompt="hidden_prompt", argument="topic")
    def complete_hidden_prompt(value: str) -> list[str]:
        return [f"secret-{value}"]

    @mcp_completion(resource_template="repo://{owner}/{repo}", argument="repo")
    def complete_repo(value: str, context: CompletionContext) -> list[str]:
        owner = context.arguments.get("owner", "")
        repos = ["litestar", "litestar-mcp", "sqlspec"] if owner == "litestar-org" else ["other"]
        return [item for item in repos if item.startswith(value)]

    @mcp_completion(resource_template="secret://{item}", argument="item")
    def complete_secret_tmpl(value: str) -> list[str]:
        return [f"hidden-{value}"]

    @mcp_completion(prompt="bulk", argument="idx")
    def complete_bulk(value: str) -> list[str]:
        return [f"{value}-{i}" for i in range(125)]

    app_without_completions = Litestar(route_handlers=[review_prompt], plugins=[LitestarMCP()])
    with TestClient(app=app_without_completions) as plain_client:
        plain_discover = _rpc(plain_client, "server/discover")["result"]
        assert "completions" not in plain_discover["capabilities"]

    plugin = LitestarMCP(
        MCPConfig(
            exclude_tags=["hidden"],
            completions=[
                complete_language,
                complete_framework,
                complete_hidden_prompt,
                complete_repo,
                complete_secret_tmpl,
                complete_bulk,
            ],
        )
    )
    app = Litestar(
        route_handlers=[review_prompt, hidden_prompt, repo_info, secret_tmpl],
        dependencies={"choices": Provide(provide_choices, sync_to_thread=False)},
        plugins=[plugin],
    )
    with TestClient(app=app) as client:
        discover = _rpc(client, "server/discover")["result"]
        assert discover["capabilities"]["completions"] == {}

        lang_res = _rpc(
            client,
            "completion/complete",
            {
                "ref": {"type": "ref/prompt", "name": "review"},
                "argument": {"name": "language", "value": "py"},
            },
        )["result"]["completion"]
        assert lang_res == {"values": ["python", "pydantic", "pytest"], "total": 3, "hasMore": False}

        fw_res = _rpc(
            client,
            "completion/complete",
            {
                "ref": {"type": "ref/prompt", "name": "review"},
                "argument": {"name": "framework", "value": "li"},
                "context": {"arguments": {"language": "python"}},
            },
        )["result"]["completion"]
        assert fw_res == {"values": ["litestar"], "total": 1, "hasMore": False}

        repo_res = _rpc(
            client,
            "completion/complete",
            {
                "ref": {"type": "ref/resource", "uri": "repo://{owner}/{repo}"},
                "argument": {"name": "repo", "value": "litestar"},
                "context": {"arguments": {"owner": "litestar-org"}},
            },
        )["result"]["completion"]
        assert repo_res == {"values": ["litestar", "litestar-mcp"], "total": 2, "hasMore": False}

        bulk_res = _rpc(
            client,
            "completion/complete",
            {
                "ref": {"type": "ref/prompt", "name": "bulk"},
                "argument": {"name": "idx", "value": "v"},
            },
        )["result"]["completion"]
        assert len(bulk_res["values"]) == 100
        assert bulk_res["total"] == 125
        assert bulk_res["hasMore"] is True

        hidden_p_res = _rpc(
            client,
            "completion/complete",
            {
                "ref": {"type": "ref/prompt", "name": "hidden_prompt"},
                "argument": {"name": "topic", "value": "x"},
            },
        )["result"]["completion"]
        assert hidden_p_res == {"values": [], "total": 0, "hasMore": False}

        padded_hidden_p_res = _rpc(
            client,
            "completion/complete",
            {
                "ref": {"type": "ref/prompt", "name": "  hidden_prompt  "},
                "argument": {"name": " topic ", "value": "x"},
            },
        )["result"]["completion"]
        assert padded_hidden_p_res == {"values": [], "total": 0, "hasMore": False}

        padded_lang_res = _rpc(
            client,
            "completion/complete",
            {
                "ref": {"type": "ref/prompt", "name": " review "},
                "argument": {"name": " language ", "value": "py"},
            },
        )["result"]["completion"]
        assert padded_lang_res == {"values": ["python", "pydantic", "pytest"], "total": 3, "hasMore": False}

        hidden_r_res = _rpc(
            client,
            "completion/complete",
            {
                "ref": {"type": "ref/resource", "uri": "secret://{item}"},
                "argument": {"name": "item", "value": "x"},
            },
        )["result"]["completion"]
        assert hidden_r_res == {"values": [], "total": 0, "hasMore": False}

        unmatched_res = _rpc(
            client,
            "completion/complete",
            {
                "ref": {"type": "ref/prompt", "name": "unknown_prompt"},
                "argument": {"name": "arg", "value": "x"},
            },
        )["result"]["completion"]
        assert unmatched_res == {"values": [], "total": 0, "hasMore": False}

    async with (
        app.lifespan(),
        MCPStreamableHTTPClient(
            "http://testserver.local/mcp",
            transport=ASGIStreamingTransport(app),
            protocol_version="2025-11-25",
        ) as legacy_client,
    ):
        init_res = await legacy_client.initialize()
        assert init_res["capabilities"]["completions"] == {}


def test_completion_complete_maps_unexpected_error_to_internal_error() -> None:
    """Verify unexpected completion callback exceptions map to JSON-RPC INTERNAL_ERROR (-32603)."""

    @mcp_completion(prompt="broken", argument="x")
    def complete_broken(value: str) -> list[str]:
        msg = "completion failure"
        raise RuntimeError(msg)

    app = Litestar(plugins=[LitestarMCP(MCPConfig(completions=[complete_broken]))])
    with TestClient(app=app) as client:
        broken_res = _rpc(
            client,
            "completion/complete",
            {
                "ref": {"type": "ref/prompt", "name": "broken"},
                "argument": {"name": "x", "value": "a"},
            },
        )
        assert broken_res["error"]["code"] == INTERNAL_ERROR


@pytest.mark.parametrize(
    "bad_params",
    [
        {},
        {"ref": "not-a-dict", "argument": {"name": "a", "value": ""}},
        {"ref": {"type": "ref/invalid", "name": "x"}, "argument": {"name": "a", "value": ""}},
        {"ref": {"type": "ref/prompt", "name": ""}, "argument": {"name": "a", "value": ""}},
        {"ref": {"type": "ref/prompt", "name": "x", "uri": "y"}, "argument": {"name": "a", "value": ""}},
        {"ref": {"type": "ref/resource", "uri": "  "}, "argument": {"name": "a", "value": ""}},
        {"ref": {"type": "ref/prompt", "name": "x"}, "argument": {"name": "", "value": ""}},
        {"ref": {"type": "ref/prompt", "name": "x"}, "argument": {"name": "a", "value": 123}},
        {
            "ref": {"type": "ref/prompt", "name": "x"},
            "argument": {"name": "a", "value": ""},
            "context": "invalid",
        },
        {
            "ref": {"type": "ref/prompt", "name": "x"},
            "argument": {"name": "a", "value": ""},
            "context": {"arguments": {"k": 42}},
        },
    ],
)
def test_completion_complete_rejects_malformed_params(bad_params: dict[str, Any]) -> None:
    """Verify completion/complete returns -32602 on malformed ref, argument, or context."""
    app = Litestar(plugins=[LitestarMCP()])
    with TestClient(app=app) as client:
        response = _rpc(client, "completion/complete", bad_params)
        assert response["error"]["code"] == INVALID_PARAMS
