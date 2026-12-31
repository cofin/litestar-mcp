"""Snippet: pluggable MCP completions and declarative form elicitation."""

# --8<-- [start:example]
from typing import Annotated

import msgspec
from litestar import Litestar, get, post
from litestar.params import FromQuery

from litestar_mcp import (
    Elicit,
    LitestarMCP,
    MCPConfig,
    MCPRequestStateConfig,
    mcp_completion,
)


class ApprovalForm(msgspec.Struct):
    """Structured approval payload collected via MCP form elicitation."""

    approved: bool
    """Whether the release is approved."""
    note: str = ""
    """Optional approval rationale."""


@get("/prompts/release", mcp_prompt="release_notes")
async def release_notes(environment: FromQuery[str]) -> str:
    """Build a release checklist prompt for the requested environment."""
    return f"Prepare release checklist for {environment}."


@mcp_completion(prompt="release_notes", argument="environment")
async def complete_environment(value: str) -> list[str]:
    """Return matching deployment environment names."""
    environments = ("production", "preview", "staging", "sandbox")
    return [env for env in environments if env.startswith(value)]


@post("/releases/deploy", mcp_tool="deploy_release")
async def deploy_release(
    version: FromQuery[str],
    approval: Annotated[ApprovalForm, Elicit("Approve release?")],
) -> dict[str, object]:
    """Deploy a release after declarative operator approval."""
    return {
        "version": version,
        "approved": approval.approved,
        "note": approval.note,
    }


config = MCPConfig(
    completions=[complete_environment],
    tool_request_state=MCPRequestStateConfig(owner_key=lambda ctx: ctx.owner_id or ctx.client_id),
)
app = Litestar(route_handlers=[release_notes, deploy_release], plugins=[LitestarMCP(config)])
# --8<-- [end:example]


def build() -> Litestar:
    """Return the configured Litestar application for snippet smoke testing."""
    return app
