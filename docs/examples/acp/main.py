"""Runnable Agent Client Protocol (ACP) server, HTTP transport, and client examples.

Run the default WebSocket server with an ASGI server, for example::

    uv run uvicorn docs.examples.acp.main:app

Run over stdio for editor or CLI ACP clients::

    uv run litestar --app docs.examples.acp.main:app acp stdio
"""

# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "litestar[standard]>=2.0",
#   "litestar-mcp",
# ]
# ///

from pathlib import Path
from typing import Any

from litestar import Litestar

from litestar_mcp.acp import ACPClient, ACPConfig, LitestarACP, WorkspaceFilesystemHandler
from litestar_mcp.agent.models import MockModelClient, ModelDelta
from litestar_mcp.agent.spec import Agent


def build_app() -> Litestar:
    """Construct the Litestar app exposing an Agent over ACP WebSocket and stdio."""
    # --8<-- [start:server]
    agent = Agent(
        name="assistant",
        description="Helpful coding assistant exposed over ACP.",
        instructions="Answer user prompts concisely.",
    )
    model = MockModelClient(
        responses=[[ModelDelta(event_type="delta", text="Hello from Litestar ACP!")]],
    )
    acp_config = ACPConfig(
        path="/acp",
        allowed_hosts=("testserver.local", "testserver", "localhost", "localhost:*"),
    )
    app = Litestar(
        plugins=[LitestarACP(agent, config=acp_config, default_model=model)],
    )
    # --8<-- [end:server]
    return app


def build_http_app() -> Litestar:
    """Construct a Litestar app with the opt-in ACP Streamable HTTP transport enabled."""
    # --8<-- [start:http_transport]
    agent = Agent(
        name="assistant",
        description="Helpful coding assistant exposed over ACP Streamable HTTP.",
        instructions="Answer user prompts concisely.",
    )
    model = MockModelClient(
        responses=[[ModelDelta(event_type="delta", text="Hello from Litestar ACP HTTP!")]],
    )
    http_config = ACPConfig(
        path="/acp",
        enable_http_transport=True,
        allowed_hosts=("testserver.local", "testserver", "localhost", "localhost:*"),
    )
    http_app = Litestar(
        plugins=[LitestarACP(agent, config=http_config, default_model=model)],
    )
    # --8<-- [end:http_transport]
    return http_app


# --8<-- [start:client]
async def run_stdio_client(workspace: Path, prompt_text: str) -> dict[str, Any]:
    """Connect an ACPClient over stdio with workspace-scoped filesystem access.

    ACPClient defaults ``fs_handler=None``, ``terminal_handler=None``, and
    ``permission_handler=None`` so inbound agent callbacks fail closed unless
    explicitly opted in.
    """
    fs_handler = WorkspaceFilesystemHandler(root=workspace)
    command = ["litestar", "--app", "docs.examples.acp.main:app", "acp", "stdio"]
    async with ACPClient.from_subprocess(
        command,
        fs_handler=fs_handler,
        terminal_handler=None,
    ) as client:
        await client.initialize()
        session = await client.new_session(cwd=str(workspace))
        return await client.prompt(session["sessionId"], prompt_text)


# --8<-- [end:client]


app = build_app()
http_app = build_http_app()
