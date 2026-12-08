"""Snippet: authenticate MCP with the app's own Litestar middleware."""

# --8<-- [start:example]
from typing import Any

from litestar import Litestar, Request, get
from litestar.datastructures import Headers
from litestar.enums import ScopeType
from litestar.exceptions import NotAuthorizedException
from litestar.middleware import ASGIMiddleware
from litestar.types import ASGIApp, Receive, Scope, Send

from litestar_mcp import LitestarMCP

API_KEYS = {"let-me-in": {"sub": "demo-user", "roles": ["reader"]}}


class ApiKeyAuthenticationMiddleware(ASGIMiddleware):
    """Populate ``request.user`` / ``request.auth`` from an ``X-API-Key`` header."""

    scopes = (ScopeType.HTTP,)
    exclude_opt_key = "exclude_from_auth"

    async def handle(self, scope: Scope, receive: Receive, send: Send, next_app: ASGIApp) -> None:
        if scope["type"] == ScopeType.HTTP and scope["method"] != "OPTIONS":
            claims = API_KEYS.get(Headers.from_scope(scope).get("X-API-Key", ""))
            if claims is None:
                msg = "Invalid API key"
                raise NotAuthorizedException(msg)
            scope["user"] = claims["sub"]
            scope["auth"] = claims
        await next_app(scope, receive, send)


@get("/whoami", mcp_tool=True, sync_to_thread=False)
def whoami(request: Request[Any, Any, Any]) -> dict[str, Any]:
    return {"user": request.user, "roles": request.auth["roles"]}


app = Litestar(
    route_handlers=[whoami],
    middleware=[ApiKeyAuthenticationMiddleware()],
    plugins=[LitestarMCP()],
)
# --8<-- [end:example]
