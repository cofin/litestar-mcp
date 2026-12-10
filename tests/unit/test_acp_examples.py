"""Smoke tests for runnable ACP examples in docs/examples/acp/."""

from pathlib import Path
from typing import Any

import pytest
from docs.examples.acp import main as acp_example
from litestar.testing import TestClient
from tools.ci.validate_doc_markers import iter_marker_blocks

from litestar_mcp.acp.http_transport import ACP_CONNECTION_ID_HEADER
from litestar_mcp.core.serialization import decode_json, encode_json

_EXAMPLES_DIR = Path("docs/examples/acp")


@pytest.mark.parametrize("section", ["server", "http_transport", "client"])
def test_acp_example_main_exposes_compilable_snippet_sections(section: str) -> None:
    """docs/examples/acp/main.py contains the server, http_transport, and client snippet blocks."""
    source = (_EXAMPLES_DIR / "main.py").read_text(encoding="utf-8")
    blocks = iter_marker_blocks(source)
    assert len(blocks) == 3
    assert f"# --8<-- [start:{section}]" in source
    assert f"# --8<-- [end:{section}]" in source


def test_acp_example_websocket_app_initializes_and_prompts() -> None:
    """The default module-level app responds to WebSocket /acp initialize, session/new, and session/prompt."""
    with TestClient(app=acp_example.app) as client, client.websocket_connect("/acp") as ws:
        init_payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": 1, "clientCapabilities": {}},
        }
        ws.send_text(encode_json(init_payload).decode("utf-8"))
        init_resp = decode_json(ws.receive_text())
        assert init_resp["id"] == 1
        assert init_resp["result"]["protocolVersion"] == 1

        new_payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/new",
            "params": {"cwd": "/workspace"},
        }
        ws.send_text(encode_json(new_payload).decode("utf-8"))
        new_resp = decode_json(ws.receive_text())
        assert new_resp["id"] == 2
        session_id = new_resp["result"]["sessionId"]
        assert isinstance(session_id, str)

        prompt_payload: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {
                "sessionId": session_id,
                "prompt": [{"type": "text", "text": "Hello"}],
            },
        }
        ws.send_text(encode_json(prompt_payload).decode("utf-8"))
        chunks: list[str] = []
        prompt_resp: dict[str, Any] | None = None
        while prompt_resp is None:
            frame = decode_json(ws.receive_text())
            if frame.get("method") == "session/update":
                update = frame["params"]["update"]
                if update.get("sessionUpdate") == "agent_message_chunk":
                    chunks.append(update["content"]["text"])
            elif frame.get("id") == 3:
                prompt_resp = frame

        assert prompt_resp["result"]["stopReason"] == "end_turn"
        assert "".join(chunks) == "Hello from Litestar ACP!"


def test_acp_example_http_app_initializes_with_connection_id() -> None:
    """The opt-in Streamable HTTP example responds to POST /acp initialize with Acp-Connection-Id."""
    http_app = acp_example.build_http_app()
    with TestClient(app=http_app) as client:
        response = client.post(
            "/acp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": 1, "clientCapabilities": {}},
            },
        )
        assert response.status_code == 200
        connection_id = response.headers.get(ACP_CONNECTION_ID_HEADER)
        assert connection_id is not None
        assert len(connection_id) > 0
        body = response.json()
        assert body["id"] == 1
        assert body["result"]["protocolVersion"] == 1
