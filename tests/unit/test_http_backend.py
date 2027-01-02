"""Tests for dual ``httpx`` and ``httpx2`` runtime backend support."""

import subprocess
import sys
from collections.abc import AsyncGenerator
from io import StringIO
from typing import Any, cast

import anyio
import httpx
import httpx2
import pytest
from litestar import Litestar, get, post
from litestar.params import FromQuery

from litestar_mcp import LitestarMCP, _http
from litestar_mcp.agent.models import FallbackModelProvider, ModelCapabilities, ModelDelta
from litestar_mcp.agent.providers._http import ProviderTransport
from litestar_mcp.agent.providers.chat import OpenAICompatibleProvider
from litestar_mcp.agent.streaming import iter_agent_stream
from litestar_mcp.core.exceptions import BridgeConnectionError, MissingDependencyError
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.core.sse_client import SSEError
from litestar_mcp.mcp._network import OutboundURLPolicy
from litestar_mcp.mcp.auth.providers import UpstreamOAuthProviderConfig
from litestar_mcp.mcp.auth.proxy import OAuthProxyConfig, OAuthProxyError, OAuthProxyService
from litestar_mcp.mcp.auth.verifiers import JWTVerifier
from litestar_mcp.mcp.bridge import _StreamableHTTPBridgeClient, _TokenProviderAuth
from litestar_mcp.mcp.client import MCPStreamableHTTPClient
from litestar_mcp.mcp.stdio import ASGIStreamingTransport
from litestar_mcp.mcp.transports.legacy_sse import LegacySSEClientTransport
from litestar_mcp.mcp.transports.oauth import OAuthClientConfig, OAuthClientProvider, OAuthTokenSet
from litestar_mcp.mcp.transports.streamable_http import StreamableHTTPTransport

_HTTP_LIBS = [pytest.param(httpx, id="httpx"), pytest.param(httpx2, id="httpx2")]


def _build_demo_app() -> Litestar:
    @post("/notes", mcp_tool="create_note", sync_to_thread=False)
    def create_note(title: FromQuery[str]) -> dict[str, str]:
        return {"title": title}

    @get("/slow", sync_to_thread=False)
    def slow() -> dict[str, str]:
        return {"ok": "yes"}

    return Litestar(route_handlers=[create_note, slow], plugins=[LitestarMCP()])


def test_resolve_http_backend_env_and_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Backend resolution defaults to httpx, normalizes case/whitespace, and rejects invalid names."""
    monkeypatch.delenv("LITESTAR_MCP_HTTP_BACKEND", raising=False)
    assert _http.resolve_http_backend() == "httpx"

    monkeypatch.setenv("LITESTAR_MCP_HTTP_BACKEND", "  HTTPX2 \n")
    assert _http.resolve_http_backend() == "httpx2"
    assert _http.default_http_module() is httpx2

    monkeypatch.setenv("LITESTAR_MCP_HTTP_BACKEND", "urllib3")
    with pytest.raises(ValueError, match="LITESTAR_MCP_HTTP_BACKEND"):
        _http.resolve_http_backend()


def test_default_http_module_missing_httpx2_raises_install_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    """Requesting httpx2 when it is absent raises MissingDependencyError for the httpx2 extra."""
    monkeypatch.setenv("LITESTAR_MCP_HTTP_BACKEND", "httpx2")
    monkeypatch.setitem(sys.modules, "httpx2", None)
    with pytest.raises(MissingDependencyError, match=r"litestar-mcp\[httpx2\]"):
        _http.default_http_module()


@pytest.mark.parametrize("lib", _HTTP_LIBS)
def test_http_module_for_matches_objects_and_subclasses(lib: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """http_module_for detects clients, transports, auth objects, timeouts, and subclasses."""
    monkeypatch.delenv("LITESTAR_MCP_HTTP_BACKEND", raising=False)

    custom_auth_cls = cast("type[Any]", type("_CustomAuth", (lib.Auth,), {}))
    client = lib.AsyncClient()
    transport = lib.MockTransport(lambda _req: lib.Response(200))
    auth = custom_auth_cls()
    timeout = lib.Timeout(5.0)
    assert _http.http_module_for(client) is lib
    assert _http.http_module_for(transport) is lib
    assert _http.http_module_for(auth) is lib
    assert _http.http_module_for(timeout) is lib

    monkeypatch.setattr(httpx, "AsyncClient", lambda **_kw: None)
    assert _http.http_module_for(client) is lib


def test_http_module_for_skips_dual_none_and_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ambiguous dual objects, None, and unknown values fall back to default_http_module()."""
    monkeypatch.setenv("LITESTAR_MCP_HTTP_BACKEND", "httpx2")
    dual_auth = _TokenProviderAuth(lambda: "tok", header_name="Authorization", token_prefix="Bearer ")
    assert _http.http_module_for(None, object(), dual_auth) is httpx2
    assert _http.http_module_for(dual_auth, httpx.Timeout(2.0)) is httpx


def test_alias_httpx_deduplicates_modules_and_builds_dual_bases() -> None:
    """With httpx2.alias_httpx() active, HTTP_MODULES contains one module and dual bases still build."""
    script = """
import httpx2
httpx2.alias_httpx()
import httpx
from litestar_mcp import _http
from litestar_mcp.core.sse_client import SSEError
from litestar_mcp.mcp.stdio import ASGIStreamingTransport

assert httpx is httpx2
assert len(_http.HTTP_MODULES) == 1
assert issubclass(SSEError, httpx.TransportError)
assert issubclass(ASGIStreamingTransport, httpx.AsyncBaseTransport)
"""
    proc = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True, text=True)  # noqa: S603
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


def test_imports_succeed_without_httpx2() -> None:
    """Core, client, and stdio modules import cleanly when httpx2 is unavailable."""
    script = """
import sys
for mod in list(sys.modules):
    if mod == "httpx2" or mod.startswith("httpx2."):
        sys.modules.pop(mod, None)
sys.modules["httpx2"] = None

import litestar_mcp
import litestar_mcp.mcp.client
import litestar_mcp.mcp.stdio
from litestar_mcp import _http

assert len(_http.HTTP_MODULES) == 1
"""
    proc = subprocess.run([sys.executable, "-c", script], check=False, capture_output=True, text=True)  # noqa: S603
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


@pytest.mark.anyio
@pytest.mark.parametrize("lib", _HTTP_LIBS)
async def test_asgi_streaming_transport_round_trip_and_read_timeout(lib: Any) -> None:
    """ASGIStreamingTransport serves requests and raises the matching ReadTimeout for either library."""
    app = _build_demo_app()
    transport = ASGIStreamingTransport(app)
    async with lib.AsyncClient(transport=cast("Any", transport), base_url="http://testserver") as client:
        resp = await client.get("/slow")
        assert isinstance(resp, lib.Response)
        assert resp.status_code == 200
        assert resp.json() == {"ok": "yes"}

    async def hanging_app(_scope: Any, _receive: Any, _send: Any) -> None:
        await anyio.sleep(5)

    timeout_transport = ASGIStreamingTransport(hanging_app)
    async with lib.AsyncClient(
        transport=cast("Any", timeout_transport), base_url="http://testserver", timeout=lib.Timeout(1.0, read=0.05)
    ) as client:
        with pytest.raises(lib.ReadTimeout):
            await client.get("/hang")


@pytest.mark.anyio
@pytest.mark.parametrize("lib", _HTTP_LIBS)
async def test_streamable_http_client_injected_client_and_transport(lib: Any) -> None:
    """MCPStreamableHTTPClient works with both injected clients and injected transports for either library."""
    app = _build_demo_app()
    transport = ASGIStreamingTransport(app)

    async with (
        lib.AsyncClient(transport=cast("Any", transport), base_url="http://testserver") as http_client,
        MCPStreamableHTTPClient("http://testserver/mcp", client=cast("Any", http_client)) as client,
    ):
        tools = await client.list_tools()
        assert [tool["name"] for tool in tools] == ["create_note"]

    mock_transport = lib.MockTransport(
        lambda _req: lib.Response(
            200, json={"jsonrpc": "2.0", "id": "1", "result": {"tools": [{"name": "create_note", "inputSchema": {}}]}}
        )
    )
    async with MCPStreamableHTTPClient("http://testserver/mcp", transport=cast("Any", mock_transport)) as client:
        assert isinstance(client._get_client(), lib.AsyncClient)
        tools = await client.list_tools()
        assert [tool["name"] for tool in tools] == ["create_note"]


@pytest.mark.anyio
@pytest.mark.parametrize("lib", _HTTP_LIBS)
async def test_bridge_token_auth_retries_401(lib: Any) -> None:
    """_TokenProviderAuth refreshes and retries once on 401 for both HTTP libraries."""
    tokens = iter(["first", "second"])
    seen: list[str] = []

    def handler(request: Any) -> Any:
        seen.append(request.headers["Authorization"])
        status = 401 if len(seen) == 1 else 200
        return lib.Response(status, json={"ok": True})

    auth = _TokenProviderAuth(lambda: next(tokens), header_name="Authorization", token_prefix="Bearer ")
    async with lib.AsyncClient(transport=lib.MockTransport(handler), auth=cast("Any", auth)) as client:
        resp = await client.get("http://testserver/mcp")
    assert resp.status_code == 200
    assert seen == ["Bearer first", "Bearer second"]


@pytest.mark.anyio
@pytest.mark.parametrize("lib", _HTTP_LIBS)
async def test_oauth_client_provider_attaches_bearer_token(lib: Any) -> None:
    """OAuthClientProvider works as an Auth object on both HTTP libraries."""
    seen: list[str] = []

    def handler(request: Any) -> Any:
        seen.append(request.headers.get("Authorization", ""))
        return lib.Response(200, json={"ok": True})

    provider = OAuthClientProvider(OAuthClientConfig(url_policy=OutboundURLPolicy(allow_insecure_http=True)))
    await provider._storage.set_tokens("http://testserver/mcp", OAuthTokenSet(access_token="tok-123"), expires_in=3600)
    async with lib.AsyncClient(transport=lib.MockTransport(handler), auth=cast("Any", provider)) as client:
        resp = await client.get("http://testserver/mcp")
    assert resp.status_code == 200
    assert seen == ["Bearer tok-123"]


@pytest.mark.anyio
@pytest.mark.parametrize("lib", _HTTP_LIBS)
async def test_verifier_and_oauth_proxy_handle_connect_errors(lib: Any) -> None:
    """JWTVerifier and OAuthProxyService catch ConnectError from either library."""

    def fail_connect(request: Any) -> Any:
        msg = "connection refused"
        raise lib.ConnectError(msg, request=request)

    async with lib.AsyncClient(transport=lib.MockTransport(fail_connect)) as client:
        verifier = JWTVerifier(
            issuer="https://issuer.example",
            audience="mcp",
            jwks_uri="https://issuer.example/.well-known/jwks.json",
            allow_private_networks=True,
            http_client=cast("Any", client),
        )
        assert await verifier._fetch_jwks_response("https://issuer.example/.well-known/jwks.json") is None

        upstream = UpstreamOAuthProviderConfig(
            name="test",
            issuer="https://issuer.example",
            authorization_endpoint="https://issuer.example/auth",
            token_endpoint="https://issuer.example/token",
        )
        proxy = OAuthProxyService(
            OAuthProxyConfig(
                upstream=upstream,
                upstream_client_id="cid",
                upstream_client_secret="secret",
                base_url="https://mcp.example",
                allow_private_networks=True,
                http_client=cast("Any", client),
            )
        )
        with pytest.raises(OAuthProxyError):
            await proxy._stream_cimd_document("https://client.example/metadata.json")


@pytest.mark.anyio
@pytest.mark.parametrize("lib", _HTTP_LIBS)
async def test_streamable_http_transport_uses_selected_backend(lib: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """StreamableHTTPTransport creates an owned client using LITESTAR_MCP_HTTP_BACKEND for dual transports."""
    monkeypatch.setenv("LITESTAR_MCP_HTTP_BACKEND", lib.__name__)
    app = _build_demo_app()
    streamable_transport = ASGIStreamingTransport(app)
    async with StreamableHTTPTransport(
        "http://testserver/mcp", transport=cast("Any", streamable_transport)
    ) as transport_client:
        assert isinstance(transport_client._owned_http_client, lib.AsyncClient)
        tools = await transport_client.list_tools()
        assert [tool["name"] for tool in tools] == ["create_note"]


@pytest.mark.anyio
@pytest.mark.parametrize("lib", _HTTP_LIBS)
async def test_legacy_sse_transport_round_trip(lib: Any) -> None:
    """LegacySSEClientTransport initializes and closes cleanly with either HTTP library."""
    sender, receiver = anyio.create_memory_object_stream[bytes](8)

    class _SSEStream(_http.AsyncByteStreamBase):
        async def __aiter__(self) -> AsyncGenerator[bytes, None]:
            yield b"event: endpoint\ndata: /messages\n\n"
            async with receiver:
                async for chunk in receiver:
                    yield chunk

        async def aclose(self) -> None:
            await receiver.aclose()

    def sse_handler(request: Any) -> Any:
        if request.method == "GET":
            return lib.Response(200, headers={"content-type": "text/event-stream"}, stream=_SSEStream())
        payload = decode_json(request.content)
        if "id" in payload:
            decoded = encode_json({
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "serverInfo": {"name": "s", "version": "1"},
                },
            })
            sender.send_nowait(b"event: message\ndata: " + decoded + b"\n\n")
        return lib.Response(202)

    async with lib.AsyncClient(transport=lib.MockTransport(sse_handler)) as http_client:
        sse = LegacySSEClientTransport("http://testserver/sse", client=cast("Any", http_client))
        await sse.initialize()
        await sse.close()
    await sender.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("lib", _HTTP_LIBS)
async def test_bridge_raises_connection_error_on_connect_error(lib: Any) -> None:
    """_StreamableHTTPBridgeClient selects the transport's library and maps ConnectError."""
    stdout_send, _stdout_recv = anyio.create_memory_object_stream[bytes](4)

    def fail_connect(request: Any) -> Any:
        msg = "connection refused"
        raise lib.ConnectError(msg, request=request)

    bridge = _StreamableHTTPBridgeClient(
        "http://testserver/mcp",
        headers=None,
        auth=None,
        transport=lib.MockTransport(fail_connect),
        timeout=5.0,
        sse_read_timeout=10.0,
        stdout=cast("Any", stdout_send),
        stderr=StringIO(),
        max_event_size=1024,
    )
    assert isinstance(bridge._client, lib.AsyncClient)
    async with bridge:
        with pytest.raises(BridgeConnectionError):
            await bridge.post_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    await stdout_send.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("lib", _HTTP_LIBS)
async def test_provider_stream_and_iter_agent_stream(lib: Any) -> None:
    """ProviderTransport and iter_agent_stream decode SSE responses from both HTTP libraries."""
    sse_payload = b'data: {"choices":[{"delta":{"content":"hi"},"index":0,"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

    class _ChunkStream(_http.AsyncByteStreamBase):
        async def __aiter__(self) -> AsyncGenerator[bytes, None]:
            yield sse_payload

    def llm_handler(_request: Any) -> Any:
        return lib.Response(200, headers={"content-type": "text/event-stream"}, stream=_ChunkStream())

    async with lib.AsyncClient(transport=lib.MockTransport(llm_handler)) as http_client:
        provider = OpenAICompatibleProvider(
            model="demo", base_url="http://testserver/v1", api_key="test-key", client=cast("Any", http_client)
        )
        deltas = [delta async for delta in provider.stream_turn(system_instruction=None, messages=(), tools=())]
    assert any(delta.event_type == "delta" and delta.text == "hi" for delta in deltas)

    frame_data = encode_json({"event_type": "delta", "seq": 1, "turn_id": "t1", "text": "hi"}).decode("utf-8")

    class _AgentStream(_http.AsyncByteStreamBase):
        async def __aiter__(self) -> AsyncGenerator[bytes, None]:
            yield f"data: {frame_data}\n\n".encode()

    agent_resp = lib.Response(200, headers={"content-type": "text/event-stream"}, stream=_AgentStream())
    frames = [frame async for frame in iter_agent_stream(cast("Any", agent_resp))]
    assert len(frames) == 1
    assert frames[0].seq == 1


@pytest.mark.anyio
@pytest.mark.parametrize("lib", _HTTP_LIBS)
async def test_fallback_model_provider_fails_over_on_transport_error(lib: Any) -> None:
    """FallbackModelProvider catches TransportError from either library and retries the next model."""

    class _FailingModel:
        provider_name = "failing"
        capabilities = ModelCapabilities()

        async def stream_turn(self, **_kwargs: Any) -> AsyncGenerator[ModelDelta, None]:
            deltas: tuple[ModelDelta, ...] = ()
            for delta in deltas:
                yield delta
            msg = "down"
            raise lib.ConnectError(msg)

    class _HealthyModel:
        provider_name = "healthy"
        capabilities = ModelCapabilities()

        async def stream_turn(self, **_kwargs: Any) -> AsyncGenerator[ModelDelta, None]:
            yield ModelDelta(event_type="delta", text="recovered")

    provider = FallbackModelProvider([cast("Any", _FailingModel()), cast("Any", _HealthyModel())])
    deltas = [delta async for delta in provider.stream_turn(system_instruction=None, messages=(), tools=())]
    assert [delta.text for delta in deltas] == ["recovered"]


def test_owned_client_uses_httpx2_when_env_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """Owned clients created without injected transport/auth follow LITESTAR_MCP_HTTP_BACKEND=httpx2."""
    monkeypatch.setenv("LITESTAR_MCP_HTTP_BACKEND", "httpx2")
    client = MCPStreamableHTTPClient("http://testserver/mcp")
    assert isinstance(client._get_client(), httpx2.AsyncClient)

    transport = ProviderTransport()
    assert isinstance(transport._ensure_client(), httpx2.AsyncClient)

    assert issubclass(SSEError, httpx.TransportError)
    assert issubclass(SSEError, httpx2.TransportError)
