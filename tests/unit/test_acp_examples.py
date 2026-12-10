"""Smoke tests and marker validation for runnable ACP examples in docs/examples/acp/."""

from pathlib import Path
from typing import Any

import pytest
from docs.examples.acp import main as acp_example
from litestar.testing import TestClient
from tools.ci.validate_doc_markers import iter_marker_blocks, validate_file

from litestar_mcp.acp.http_transport import ACP_CONNECTION_ID_HEADER
from litestar_mcp.core.serialization import decode_json, encode_json

_EXAMPLES_DIR = Path("docs/examples/acp")


@pytest.mark.parametrize(
    "relative_path",
    [
        "__init__.py",
        "main.py",
    ],
)
def test_acp_example_files_pass_doc_marker_validator(relative_path: str) -> None:
    """Every Python file under docs/examples/acp/ passes validate_doc_markers with zero errors."""
    target = _EXAMPLES_DIR / relative_path
    assert target.is_file()
    assert validate_file(target) == []


def test_acp_example_main_exposes_three_compilable_snippet_sections() -> None:
    """docs/examples/acp/main.py contains the server, http_transport, and client snippet blocks."""
    source = (_EXAMPLES_DIR / "main.py").read_text(encoding="utf-8")
    blocks = iter_marker_blocks(source)
    assert len(blocks) == 3
    for section in ("server", "http_transport", "client"):
        assert f"# --8<-- [start:{section}]" in source
        assert f"# --8<-- [end:{section}]" in source


def test_acp_example_websocket_app_initializes_and_prompts() -> None:
    """The default module-level app responds to WebSocket /acp initialize and session/new."""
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
        assert isinstance(new_resp["result"]["sessionId"], str)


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
