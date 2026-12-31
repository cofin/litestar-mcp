"""Unit tests for declarative MCP form/URL elicitation, schema synthesis, and resolvers."""

import ast
import enum
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict

import msgspec
import pytest
from litestar.testing import RequestFactory

from litestar_mcp.core.context import MCP_REQUEST_CONTEXT_STATE_KEY
from litestar_mcp.core.jsonrpc import INVALID_PARAMS, JSONRPCErrorException
from litestar_mcp.mcp.content import MCPInputRequiredResult
from litestar_mcp.mcp.elicitation import (
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    Elicit,
    ElicitationDeclinedError,
    ElicitationResponse,
    Resolve,
    build_elicitation_schema,
    extract_elicitation_specs,
    make_elicitation_dependency,
    resolve_declarative_elicitations,
)
from litestar_mcp.mcp.request_state import MCPRequestStateConfig, RequestStateManager, RequestStateRecord
from litestar_mcp.mcp.service import MCPRequestContext


class _DeployEnv(str, enum.Enum):
    STAGING = "staging"
    PRODUCTION = "production"


class _ApprovalStruct(msgspec.Struct):
    approved: bool
    reason: str = ""
    env: _DeployEnv = _DeployEnv.STAGING
    targets: list[_DeployEnv] = []


class _NestedChild(msgspec.Struct):
    host: str


class _NestedParent(msgspec.Struct):
    child: _NestedChild


@dataclass
class _ApprovalDataclass:
    approved: bool
    retries: int = 1
    note: str | None = None


class _ApprovalTypedDict(TypedDict):
    approved: bool
    ratio: float


class _NestedDataclass:
    pass


@dataclass
class _ParentDataclass:
    nested: _ApprovalDataclass


class _ParentTypedDict(TypedDict):
    nested: _ApprovalTypedDict


class _NumbersStruct(msgspec.Struct):
    counts: list[int]


@pytest.mark.parametrize(
    ("kwargs", "expected_mode"),
    [
        ({"message": "Confirm deploy"}, "form"),
        ({"message": "Confirm deploy", "mode": "form", "requested_schema": {"type": "object"}}, "form"),
        ({"message": "Authorize", "mode": "url", "url": "https://auth.example.com/oauth"}, "url"),
        ({"message": "Authorize", "mode": "url", "url": "http://localhost:8080/cb"}, "url"),
        ({"message": "Authorize", "mode": "url", "url": lambda: "https://auth.example.com"}, "url"),
    ],
)
def test_elicit_valid_configurations(kwargs: dict[str, Any], expected_mode: str) -> None:
    marker = Elicit(**kwargs)
    assert marker.mode == expected_mode
    assert marker.__mcp_elicitation_marker__ is True


@pytest.mark.parametrize(
    "kwargs",
    [
        {"message": ""},
        {"message": "   "},
        {"message": "Confirm", "mode": "other"},
        {"message": "Confirm", "mode": "url"},
        {"message": "Confirm", "mode": "url", "url": ""},
        {"message": "Confirm", "mode": "url", "url": "javascript:alert(1)"},
        {"message": "Confirm", "mode": "url", "url": "data:text/html,hi"},
        {"message": "Confirm", "mode": "url", "url": "file:///etc/passwd"},
        {"message": "Confirm", "mode": "url", "url": "https://example.com/with space"},
        {"message": "Confirm", "mode": "url", "url": "https://example.com/\x00cb"},
        {"message": "Confirm", "mode": "url", "url": "https://example.com/\x1fcb"},
        {"message": "Confirm", "mode": "url", "url": "https://example.com/\x7fcb"},
        {"message": "Confirm", "mode": "url", "url": "https://"},
        {"message": "Confirm", "mode": "url", "url": "https://example.com", "requested_schema": {"type": "object"}},
        {"message": "Confirm", "mode": "form", "url": "https://example.com"},
        {"message": "Confirm", "mode": "form", "requested_schema": {"type": "string"}},
        {"message": "Confirm", "mode": "form", "request_key": "  "},
        {"message": "Confirm", "mode": "url", "url": "https://example.com", "elicitation_id": "  "},
    ],
)
def test_elicit_validation_rejects_invalid_configs(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        Elicit(**kwargs)


@pytest.mark.parametrize("bad_resolver", ["not-callable", 123, None])
def test_resolve_rejects_non_callable(bad_resolver: Any) -> None:
    with pytest.raises(TypeError, match="callable"):
        Resolve(bad_resolver)


@pytest.mark.parametrize("bad_kwargs", [{"mode": "invalid"}, {"request_key": "  "}])
def test_resolve_rejects_invalid_options(bad_kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        Resolve(lambda: "ok", **bad_kwargs)


def test_elicitation_module_imports_without_cycle_dependencies() -> None:
    import litestar_mcp.mcp.elicitation as elicitation_mod

    source = Path(elicitation_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source, filename=elicitation_mod.__file__)
    forbidden_prefixes = (
        "litestar_mcp.utils",
        "litestar_mcp.mcp.config",
        "litestar_mcp.mcp.service",
        "litestar_mcp.mcp.plugin",
        "litestar_mcp.core.typing",
    )
    imported: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.append(node.module)
    assert not [mod for mod in imported if mod.startswith(forbidden_prefixes)]


@pytest.mark.parametrize(
    ("annotation", "expected_prop_schema"),
    [
        (str, {"type": "string"}),
        (int, {"type": "integer"}),
        (float, {"type": "number"}),
        (bool, {"type": "boolean"}),
        (Literal["dev", "prod"], {"enum": ["dev", "prod"], "type": "string"}),
        (_DeployEnv, {"enum": ["staging", "production"], "type": "string"}),
    ],
)
def test_build_elicitation_schema_scalars(annotation: Any, expected_prop_schema: dict[str, Any]) -> None:
    schema, unwrap = build_elicitation_schema(annotation, param_name="choice")
    assert unwrap is True
    assert schema == {
        "type": "object",
        "properties": {"choice": expected_prop_schema},
        "required": ["choice"],
    }


def test_build_elicitation_schema_structured_models() -> None:
    struct_schema, struct_unwrap = build_elicitation_schema(_ApprovalStruct, param_name="approval")
    assert struct_unwrap is False
    assert struct_schema["type"] == "object"
    assert "$defs" not in struct_schema
    assert struct_schema["properties"]["approved"] == {"type": "boolean"}
    assert struct_schema["properties"]["env"]["type"] == "string"
    assert struct_schema["properties"]["env"]["enum"] == ["production", "staging"]
    assert struct_schema["properties"]["targets"]["type"] == "array"
    assert struct_schema["properties"]["targets"]["items"]["type"] == "string"

    dc_schema, dc_unwrap = build_elicitation_schema(_ApprovalDataclass, param_name="approval")
    assert dc_unwrap is False
    assert dc_schema["properties"]["approved"] == {"type": "boolean"}
    assert dc_schema["properties"]["retries"] == {"type": "integer"}
    assert dc_schema["required"] == ["approved"]

    td_schema, td_unwrap = build_elicitation_schema(_ApprovalTypedDict, param_name="approval")
    assert td_unwrap is False
    assert td_schema["properties"] == {"approved": {"type": "boolean"}, "ratio": {"type": "number"}}
    assert set(td_schema["required"]) == {"approved", "ratio"}


def test_build_elicitation_schema_explicit_override() -> None:
    explicit = {
        "type": "object",
        "properties": {"reason": {"type": "string", "minLength": 3}},
        "required": ["reason"],
    }
    schema, unwrap = build_elicitation_schema(str, param_name="reason", explicit_schema=explicit)
    assert unwrap is True
    assert schema == explicit

    struct_schema, struct_unwrap = build_elicitation_schema(
        _ApprovalStruct,
        param_name="approval",
        explicit_schema={"type": "object", "properties": {"approved": {"type": "boolean"}}},
    )
    assert struct_unwrap is False
    assert struct_schema["properties"] == {"approved": {"type": "boolean"}}


@pytest.mark.parametrize(
    "bad_annotation",
    [
        _NestedParent,
        _ParentDataclass,
        _ParentTypedDict,
        _NumbersStruct,
        list[int],
        _NestedDataclass,
    ],
)
def test_build_elicitation_schema_rejects_nested_or_unsupported_types(bad_annotation: Any) -> None:
    with pytest.raises(ValueError, match="flat"):
        build_elicitation_schema(bad_annotation, param_name="bad")


def test_extract_elicitation_specs_unwraps_nested_and_caches() -> None:
    async def deploy(
        target: str,
        approval: Annotated[_ApprovalStruct, Elicit("Approve?")],
        note: Annotated[str, Elicit("Optional note")] | None = None,
        auth: Annotated[ElicitationResponse | None, Elicit("Auth", mode="url", url="https://auth.example.com")] = None,
    ) -> None:
        return None

    specs_first = extract_elicitation_specs(deploy)
    specs_second = extract_elicitation_specs(deploy)
    assert specs_first is specs_second
    assert [s.python_name for s in specs_first] == ["approval", "note", "auth"]
    assert specs_first[0].nullable is False
    assert specs_first[0].inner_type is _ApprovalStruct
    assert specs_first[1].nullable is True
    assert specs_first[1].inner_type is str
    assert specs_first[2].nullable is True
    assert specs_first[2].expects_response_wrapper is True


@pytest.mark.asyncio
async def test_resolve_declarative_elicitations_form_round_trip() -> None:
    async def deploy(
        service: str,
        approval: Annotated[_ApprovalStruct, Elicit("Approve deployment?")],
        reason: Annotated[str, Elicit("Provide reason")],
    ) -> None:
        return None

    ctx_round1 = MCPRequestContext(
        client_id="c1",
        owner_id="alice",
        client_capabilities={"elicitation": {}},
    )
    challenge, values1 = await resolve_declarative_elicitations(deploy, {"service": "api"}, ctx_round1)
    assert values1 == {}
    assert isinstance(challenge, MCPInputRequiredResult)
    assert challenge.input_requests is not None
    assert set(challenge.input_requests) == {"approval", "reason"}
    assert challenge.input_requests["approval"]["method"] == "elicitation/create"
    assert challenge.input_requests["approval"]["params"]["mode"] == "form"
    assert challenge.input_requests["reason"]["params"]["requestedSchema"] == {
        "type": "object",
        "properties": {"reason": {"type": "string"}},
        "required": ["reason"],
    }

    ctx_round2 = MCPRequestContext(
        client_id="c1",
        owner_id="alice",
        client_capabilities={"elicitation": {"form": {}}},
        input_responses={
            "approval": {"action": "accept", "content": {"approved": True, "env": "production"}},
            "reason": {"action": "accept", "content": {"reason": "hotfix"}},
        },
    )
    challenge2, values2 = await resolve_declarative_elicitations(deploy, {"service": "api"}, ctx_round2)
    assert challenge2 is None
    assert isinstance(values2["approval"], _ApprovalStruct)
    assert values2["approval"].approved is True
    assert values2["approval"].env is _DeployEnv.PRODUCTION
    assert values2["reason"] == "hotfix"


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["decline", "cancel"])
async def test_resolve_declarative_elicitations_decline_and_cancel_semantics(decision: str) -> None:
    async def required_tool(approval: Annotated[_ApprovalStruct, Elicit("Approve?")]) -> None:
        return None

    async def nullable_tool(approval: Annotated[_ApprovalStruct | None, Elicit("Approve?")] = None) -> None:
        return None

    async def required_nullable_tool(
        approval: Annotated[_ApprovalStruct | None, Elicit("Approve?", required_on_decline=True)] = None,
    ) -> None:
        return None

    async def wrapper_tool(
        approval: Annotated[ElicitationResponse, Elicit("Approve?")],
    ) -> None:
        return None

    ctx = MCPRequestContext(
        client_id="c1",
        owner_id="alice",
        client_capabilities={"elicitation": {"form": {}}},
        input_responses={"approval": {"action": decision}},
    )

    with pytest.raises(ElicitationDeclinedError) as exc_info:
        await resolve_declarative_elicitations(required_tool, {}, ctx)
    assert exc_info.value.action == decision
    assert exc_info.value.parameter == "approval"

    with pytest.raises(ElicitationDeclinedError):
        await resolve_declarative_elicitations(required_nullable_tool, {}, ctx)

    challenge_null, values_null = await resolve_declarative_elicitations(nullable_tool, {}, ctx)
    assert challenge_null is None
    assert values_null == {"approval": None}

    challenge_wrap, values_wrap = await resolve_declarative_elicitations(wrapper_tool, {}, ctx)
    assert challenge_wrap is None
    response = values_wrap["approval"]
    assert isinstance(response, ElicitationResponse)
    assert response.action == decision
    assert response.accepted is False


@pytest.mark.asyncio
async def test_resolve_declarative_elicitations_url_mode_and_capabilities() -> None:
    async def build_auth_url(tenant: str, elicitation_id: str) -> str:
        return f"https://auth.example.com/start?tenant={tenant}&eid={elicitation_id}"

    async def connect(
        tenant: str,
        static_auth: Annotated[
            ElicitationResponse,
            Elicit("Authorize static", mode="url", url="https://auth.example.com/static", elicitation_id="eid-static"),
        ],
        dynamic_auth: Annotated[
            ElicitationResponse,
            Elicit("Authorize dynamic", mode="url", url=build_auth_url),
        ],
    ) -> None:
        return None

    empty_cap_ctx = MCPRequestContext(
        client_id="c1",
        owner_id="alice",
        client_capabilities={"elicitation": {}},
    )
    with pytest.raises(JSONRPCErrorException) as err_info:
        await resolve_declarative_elicitations(connect, {"tenant": "acme"}, empty_cap_ctx)
    assert err_info.value.error.code == MISSING_REQUIRED_CLIENT_CAPABILITY
    assert err_info.value.error.data == {"requiredCapabilities": {"elicitation": {"url": {}}}}

    url_cap_ctx = MCPRequestContext(
        client_id="c1",
        owner_id="alice",
        client_capabilities={"elicitation": {"url": {}}},
    )
    challenge, values = await resolve_declarative_elicitations(connect, {"tenant": "acme"}, url_cap_ctx)
    assert values == {}
    assert isinstance(challenge, MCPInputRequiredResult)
    assert challenge.input_requests is not None
    static_req = challenge.input_requests["static_auth"]
    assert static_req == {
        "method": "elicitation/create",
        "params": {
            "mode": "url",
            "elicitationId": "eid-static",
            "url": "https://auth.example.com/static",
            "message": "Authorize static",
        },
    }
    dynamic_params = challenge.input_requests["dynamic_auth"]["params"]
    assert dynamic_params["mode"] == "url"
    assert dynamic_params["url"].startswith("https://auth.example.com/start?tenant=acme&eid=")
    assert dynamic_params["elicitationId"]

    accepted_ctx = MCPRequestContext(
        client_id="c1",
        owner_id="alice",
        client_capabilities={"elicitation": {"url": {}}},
        input_responses={
            "static_auth": {"action": "accept"},
            "dynamic_auth": {"action": "accept", "content": None},
        },
    )
    done_challenge, done_values = await resolve_declarative_elicitations(connect, {"tenant": "acme"}, accepted_ctx)
    assert done_challenge is None
    assert isinstance(done_values["static_auth"], ElicitationResponse)
    assert done_values["static_auth"].accepted is True
    assert done_values["dynamic_auth"].accepted is True


@pytest.mark.asyncio
async def test_resolve_declarative_elicitations_rejects_unsafe_dynamic_url() -> None:
    async def bad_url() -> str:
        return "javascript:alert(1)"

    async def tool_fn(auth: Annotated[ElicitationResponse, Elicit("Auth", mode="url", url=bad_url)]) -> None:
        return None

    ctx = MCPRequestContext(client_id="c1", owner_id="alice", client_capabilities={"elicitation": {"url": {}}})
    with pytest.raises(ValueError, match="http or https"):
        await resolve_declarative_elicitations(tool_fn, {}, ctx)


@pytest.mark.asyncio
async def test_resolve_marker_and_combined_batching() -> None:
    async def resolve_ticket(
        project: str,
        context: MCPRequestContext,
        input_responses: dict[str, Any] | None = None,
    ) -> "MCPInputRequiredResult | dict[str, str]":
        if context.request_state != "ticket-round-1" or not input_responses or "ticket_form" not in input_responses:
            return MCPInputRequiredResult(
                input_requests={
                    "ticket_form": {
                        "method": "elicitation/create",
                        "params": {
                            "mode": "form",
                            "message": f"Ticket for {project}",
                            "requestedSchema": {
                                "type": "object",
                                "properties": {"id": {"type": "string"}},
                                "required": ["id"],
                            },
                        },
                    }
                },
                request_state="ticket-round-1",
            )
        return {"project": project, "ticket_id": input_responses["ticket_form"]["content"]["id"]}

    async def ship(
        project: str,
        confirm: Annotated[bool, Elicit("Ship release?")],
        ticket: Annotated[dict[str, str], Resolve(resolve_ticket)],
    ) -> None:
        return None

    ctx1 = MCPRequestContext(client_id="c1", owner_id="alice", client_capabilities={"elicitation": {"form": {}}})
    challenge, values1 = await resolve_declarative_elicitations(ship, {"project": "litestar"}, ctx1)
    assert values1 == {}
    assert isinstance(challenge, MCPInputRequiredResult)
    assert challenge.request_state == "ticket-round-1"
    assert challenge.input_requests is not None
    assert set(challenge.input_requests) == {"confirm", "ticket_form"}

    ctx2 = MCPRequestContext(
        client_id="c1",
        owner_id="alice",
        client_capabilities={"elicitation": {"form": {}}},
        request_state=challenge.request_state,
        input_responses={
            "confirm": {"action": "accept", "content": {"confirm": True}},
            "ticket_form": {"action": "accept", "content": {"id": "MCP-42"}},
        },
    )
    challenge2, values2 = await resolve_declarative_elicitations(ship, {"project": "litestar"}, ctx2)
    assert challenge2 is None
    assert values2 == {"confirm": True, "ticket": {"project": "litestar", "ticket_id": "MCP-42"}}


@pytest.mark.asyncio
async def test_resolve_multiple_resolvers_isolate_request_states() -> None:
    def make_resolver(label: str) -> Any:
        async def _resolver(context: MCPRequestContext) -> "MCPInputRequiredResult | str":
            if context.request_state != f"state-{label}":
                return MCPInputRequiredResult(
                    input_requests={label: {"method": "elicitation/create"}},
                    request_state=f"state-{label}",
                )
            return f"resolved-{label}"

        return _resolver

    async def dual(
        first: Annotated[str, Resolve(make_resolver("a"))],
        second: Annotated[str, Resolve(make_resolver("b"))],
    ) -> None:
        return None

    ctx1 = MCPRequestContext(client_id="c1", owner_id="alice")
    challenge, _ = await resolve_declarative_elicitations(dual, {}, ctx1)
    assert isinstance(challenge, MCPInputRequiredResult)
    assert challenge.request_state is not None

    ctx2 = MCPRequestContext(
        client_id="c1",
        owner_id="alice",
        request_state=challenge.request_state,
        input_responses={"a": {"action": "accept"}, "b": {"action": "accept"}},
    )
    done, values = await resolve_declarative_elicitations(dual, {}, ctx2)
    assert done is None
    assert values == {"first": "resolved-a", "second": "resolved-b"}


def test_make_elicitation_dependency_reads_context_and_default() -> None:
    dep_required = make_elicitation_dependency("approval")
    dep_default = make_elicitation_dependency("approval", default="fallback")
    request = RequestFactory().get("/")

    assert dep_default(request) == "fallback"
    with pytest.raises(RuntimeError, match="approval"):
        dep_required(request)

    ctx: Any = MCPRequestContext(client_id="c1", owner_id="alice")
    ctx._elicitation_values = {"approval": "granted"}
    request.scope.setdefault("state", {})[MCP_REQUEST_CONTEXT_STATE_KEY] = ctx
    assert dep_required(request) == "granted"
    assert dep_default(request) == "granted"


@pytest.mark.asyncio
async def test_request_state_redeem_allows_url_none_content_and_guards_confirm_tool_call() -> None:
    manager = RequestStateManager(MCPRequestStateConfig())
    ctx = MCPRequestContext(client_id="c1", owner_id="alice")
    binding = manager.bind(ctx, "auth_tool", {})

    url_issued = await manager.issue(
        RequestStateRecord(
            expires_at=time.time() + 60,
            state="url-round",
            requests={
                "accept_omit": {"method": "elicitation/create", "params": {"mode": "url"}},
                "decline_none": {"method": "elicitation/create", "params": {"mode": "url"}},
            },
        ),
        binding,
    )
    redeemed = await manager.redeem(
        url_issued["requestState"],
        binding,
        {
            "accept_omit": {"action": "accept"},
            "decline_none": {"action": "decline", "content": None},
        },
    )
    assert redeemed.responses == {
        "accept_omit": {"action": "accept"},
        "decline_none": {"action": "decline", "content": None},
    }

    confirm_issued = await manager.issue(
        RequestStateRecord(
            expires_at=time.time() + 60,
            state=None,
            requests={"confirmation": {"method": "elicitation/create", "params": {"mode": "form"}}},
            confirmation_id="delete-all",
        ),
        binding,
    )
    with pytest.raises(JSONRPCErrorException) as exc_info:
        await manager.redeem(
            confirm_issued["requestState"],
            binding,
            {"confirmation": {"action": "accept", "content": None}},
        )
    assert exc_info.value.error.code == INVALID_PARAMS


@pytest.mark.asyncio
async def test_resolve_accepted_form_elicit_allows_none_for_nullable_scalar() -> None:
    """Accepted form responses with explicit `None` resolve to `None` when the scalar parameter is nullable."""

    async def tool_fn(
        opt_inner: Annotated[str | None, Elicit("Optional inner")] = None,
        opt_outer: Annotated[str, Elicit("Optional outer")] | None = None,
        req_str: Annotated[str, Elicit("Required")] = "x",
    ) -> None:
        return None

    ctx_ok = MCPRequestContext(
        client_id="c1",
        owner_id="alice",
        client_capabilities={"elicitation": {"form": {}}},
        input_responses={
            "opt_inner": {"action": "accept", "content": {"opt_inner": None}},
            "opt_outer": {"action": "accept", "content": {"opt_outer": None}},
            "req_str": {"action": "accept", "content": {"req_str": "hello"}},
        },
    )
    challenge, values = await resolve_declarative_elicitations(tool_fn, {}, ctx_ok)
    assert challenge is None
    assert values == {"opt_inner": None, "opt_outer": None, "req_str": "hello"}

    ctx_bad = MCPRequestContext(
        client_id="c1",
        owner_id="alice",
        client_capabilities={"elicitation": {"form": {}}},
        input_responses={
            "opt_inner": {"action": "accept", "content": {"opt_inner": None}},
            "opt_outer": {"action": "accept", "content": {"opt_outer": None}},
            "req_str": {"action": "accept", "content": {"req_str": None}},
        },
    )
    with pytest.raises(JSONRPCErrorException) as exc_info:
        await resolve_declarative_elicitations(tool_fn, {}, ctx_bad)
    assert exc_info.value.error.code == INVALID_PARAMS


@pytest.mark.asyncio
async def test_resolve_single_stateful_resolver_isolates_sibling_request_state() -> None:
    """When multiple `Resolve` params exist, a single emitted `request_state` never leaks to a sibling."""
    observed_states: list[tuple[str, str | None]] = []

    async def stateful_first(
        context: MCPRequestContext,
        input_responses: dict[str, Any] | None = None,
    ) -> "MCPInputRequiredResult | str":
        observed_states.append(("first", context.request_state))
        if context.request_state != "first-round-1" or not input_responses or "first_key" not in input_responses:
            return MCPInputRequiredResult(
                input_requests={"first_key": {"method": "elicitation/create"}},
                request_state="first-round-1",
            )
        return "first-ok"

    async def stateless_second(
        context: MCPRequestContext,
        input_responses: dict[str, Any] | None = None,
    ) -> "MCPInputRequiredResult | str":
        observed_states.append(("second", context.request_state))
        if not input_responses or "second_key" not in input_responses:
            return MCPInputRequiredResult(
                input_requests={"second_key": {"method": "elicitation/create"}},
                request_state=None,
            )
        return "second-ok"

    async def dual(
        first: Annotated[str, Resolve(stateful_first)],
        second: Annotated[str, Resolve(stateless_second)],
    ) -> None:
        return None

    ctx1 = MCPRequestContext(client_id="c1", owner_id="alice")
    challenge, _ = await resolve_declarative_elicitations(dual, {}, ctx1)
    assert isinstance(challenge, MCPInputRequiredResult)
    assert challenge.request_state is not None

    ctx2 = MCPRequestContext(
        client_id="c1",
        owner_id="alice",
        request_state=challenge.request_state,
        input_responses={"first_key": {"action": "accept"}, "second_key": {"action": "accept"}},
    )
    done, values = await resolve_declarative_elicitations(dual, {}, ctx2)
    assert done is None
    assert values == {"first": "first-ok", "second": "second-ok"}
    assert observed_states == [
        ("first", None),
        ("second", None),
        ("first", "first-round-1"),
        ("second", None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("collision_mode", ["elicit_key", "sibling_resolve_emitted", "sibling_resolve_spec"])
async def test_resolve_batching_rejects_colliding_input_request_keys(collision_mode: str) -> None:
    """`Resolve` batching raises `ValueError` when emitted `input_requests` keys collide with sibling specs."""

    async def collide_elicit() -> MCPInputRequiredResult:
        return MCPInputRequiredResult(input_requests={"confirm": {"method": "elicitation/create"}})

    async def emit_shared() -> MCPInputRequiredResult:
        return MCPInputRequiredResult(input_requests={"shared": {"method": "elicitation/create"}})

    async def emit_sibling_name() -> MCPInputRequiredResult:
        return MCPInputRequiredResult(input_requests={"first_res": {"method": "elicitation/create"}})

    async def tool_elicit_collide(
        confirm: Annotated[bool, Elicit("Confirm?")],
        other: Annotated[str, Resolve(collide_elicit)],
    ) -> None:
        return None

    async def tool_sibling_emitted(
        first_res: Annotated[str, Resolve(emit_shared)],
        second_res: Annotated[str, Resolve(emit_shared)],
    ) -> None:
        return None

    async def tool_sibling_spec(
        first_res: Annotated[str, Resolve(emit_shared)],
        second_res: Annotated[str, Resolve(emit_sibling_name)],
    ) -> None:
        return None

    tools_by_mode: dict[str, Any] = {
        "elicit_key": tool_elicit_collide,
        "sibling_resolve_emitted": tool_sibling_emitted,
        "sibling_resolve_spec": tool_sibling_spec,
    }
    tool_fn = tools_by_mode[collision_mode]

    ctx = MCPRequestContext(client_id="c1", owner_id="alice", client_capabilities={"elicitation": {"form": {}}})
    with pytest.raises(ValueError, match="conflicting input_requests key"):
        await resolve_declarative_elicitations(tool_fn, {}, ctx)
