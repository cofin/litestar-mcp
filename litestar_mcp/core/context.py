"""Runtime identity and request context passed to tools."""

from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote

from litestar import Litestar

if TYPE_CHECKING:
    from collections.abc import Callable

    from litestar.types import TypeEncodersMap

__all__ = ("MCP_REQUEST_CONTEXT_STATE_KEY", "ToolContext")

MCP_REQUEST_CONTEXT_STATE_KEY = "litestar_mcp.request_context"
_USER_ID_FIELDS = ("id", "sub", "username", "pk", "user_id")
_CONTAINER_STATE_ATTRS = (
    "dishka_container",
    "wireup_container",
    "svcs_registry",
    "di_container",
    "container",
)


@dataclass(slots=True)
class ToolContext:
    """Identity, tenant, request metadata, and DI container context injected into tools."""

    user: "Any | None" = None
    """Authenticated principal from `connection.user`, or `None`."""
    auth: "Any | None" = None
    """Authentication value from `connection.auth`, or `None`."""
    tenant_id: "str | None" = None
    """Tenant identifier resolved from the principal or `request.state`."""
    roles: "tuple[str, ...]" = ()
    """Principal roles."""
    scopes: "tuple[str, ...]" = ()
    """Principal scopes."""
    session_id: "str | None" = None
    """Conversation session identifier."""
    turn_id: "str | None" = None
    """Agent turn identifier."""
    request: "Any | None" = None
    """Originating Litestar connection, or `None` outside HTTP."""
    mcp_context: "Any | None" = None
    """Active `MCPRequestContext` extracted from request scope state, or `None`."""
    state: "dict[str, Any]" = field(default_factory=dict)
    """Mutable per-invocation values shared between tools."""
    type_encoders: "TypeEncodersMap | None" = None
    """Encoders resolved from the route's ownership layers, used to serialize tool results."""
    container: "Any | None" = None
    """Active DI container (Dishka, Wireup, svcs, dependency-injector, or custom) for resolving tool dependencies."""
    dishka_container: "Any | None" = None
    """Alias for `container` when using Dishka."""
    dependency_resolver: "Callable[[str, Any, ToolContext], Any] | None" = None
    """Optional callback `(param_name, type_hint, ctx) -> Any | Awaitable[Any]` for custom DI frameworks."""

    def __post_init__(self) -> "None":
        """Synchronize container and dishka_container aliases."""
        if self.container is None and self.dishka_container is not None:
            self.container = self.dishka_container
        elif self.dishka_container is None and self.container is not None:
            self.dishka_container = self.container

    @classmethod
    def from_connection(
        cls,
        connection: "Any | None",
        *,
        session_id: "str | None" = None,
        turn_id: "str | None" = None,
    ) -> "ToolContext":
        """Build a context from a Litestar connection's ``user``, ``auth``, ``state``, and route encoders."""
        if connection is None:
            return cls(session_id=session_id, turn_id=turn_id)

        scope = getattr(connection, "scope", None)
        scope_map = scope if isinstance(scope, dict) else {}

        user, auth = cls._extract_user_and_auth(connection, scope_map)
        roles, scopes, tenant_id = cls._extract_identity_attributes(connection, scope_map, user, auth)
        resolved_session_id = cls._extract_session_id(connection, scope_map, session_id)
        type_encoders = cls._extract_type_encoders(connection, scope_map)
        container, dishka_container = cls._extract_containers(connection, scope_map)
        scope_state = scope_map.get("state")
        mcp_context = scope_state.get(MCP_REQUEST_CONTEXT_STATE_KEY) if isinstance(scope_state, Mapping) else None

        return cls(
            user=user,
            auth=auth,
            tenant_id=tenant_id,
            roles=roles,
            scopes=scopes,
            session_id=resolved_session_id,
            turn_id=turn_id,
            request=connection,
            mcp_context=mcp_context,
            type_encoders=type_encoders,
            container=container,
            dishka_container=dishka_container,
        )

    def owner_key(self) -> str | None:
        """Return ``"<tenant or default>:<user id>"`` for authenticated callers and ``None`` for anonymous ones."""
        user = self.user
        if user is None and isinstance(self.state, dict):
            user = self.state.get("user")

        if user is None:
            return None

        user_id = self._resolve_user_id(user)
        if user_id is None:
            return None

        tenant = self.tenant_id
        if tenant is None and isinstance(self.state, dict):
            tenant = self.state.get("tenant_id") or self.state.get("tenant")
        tenant_str = str(tenant).strip() if tenant is not None else ""
        safe_tenant = quote(tenant_str or "default", safe="")
        safe_user = quote(user_id, safe="")
        return f"{safe_tenant}:{safe_user}"

    @staticmethod
    def _resolve_user_id(user: Any) -> str | None:
        """Extract a non-empty string user id from a string, mapping, or object."""
        if isinstance(user, str):
            stripped = user.strip()
            return stripped or None
        if isinstance(user, Mapping):
            for key in _USER_ID_FIELDS:
                val = user.get(key)
                if val is not None and not isinstance(val, bool):
                    text = str(val).strip()
                    if text:
                        return text
            return None
        for field_name in _USER_ID_FIELDS:
            val = getattr(user, field_name, None)
            if val is not None and not isinstance(val, bool):
                text = str(val).strip()
                if text:
                    return text
        return None

    @staticmethod
    def _extract_user_and_auth(connection: Any, scope_map: dict[str, Any]) -> tuple[Any, Any]:
        """Resolve user and auth instances from connection scope or attributes."""
        user = scope_map.get("user")
        if user is None:
            with suppress(Exception):
                user = getattr(connection, "user", None)

        auth = scope_map.get("auth")
        if auth is None:
            with suppress(Exception):
                auth = getattr(connection, "auth", None)

        if auth is not None and user is None and not isinstance(auth, (str, bytes)):
            user = auth

        return user, auth

    @classmethod
    def _extract_identity_attributes(
        cls,
        connection: Any,
        scope_map: dict[str, Any],
        user: Any,
        auth: Any,
    ) -> tuple[tuple[str, ...], tuple[str, ...], str | None]:
        """Extract roles, scopes, and tenant id from user, auth, and connection state."""
        roles: list[str] = []
        scopes: list[str] = []
        tenant_id: str | None = None

        scope_tenant = scope_map.get("tenant_id") or scope_map.get("tenant")
        if scope_tenant is not None:
            tenant_id = str(scope_tenant)

        if user is not None:
            roles = cls._extract_items(user, "roles")
            scopes = cls._extract_items(user, "scopes")
            if tenant_id is None:
                tenant_id = cls._extract_tenant(user)

        if auth is not None:
            if not roles:
                roles = cls._extract_items(auth, "roles")
            if not scopes:
                scopes = cls._extract_items(auth, "scopes")
            if tenant_id is None:
                tenant_id = cls._extract_tenant(auth)

        if tenant_id is None:
            state = getattr(connection, "state", None)
            if state is not None:
                tenant_id = cls._extract_tenant(state)

        return tuple(roles), tuple(scopes), tenant_id

    @staticmethod
    def _extract_session_id(
        connection: Any,
        scope_map: dict[str, Any],
        session_id: str | None,
    ) -> str | None:
        """Resolve session identifier from explicit argument, connection session, or scope."""
        if session_id is not None:
            return session_id

        conn_session = None
        if "session" in scope_map:
            conn_session = scope_map["session"]
        else:
            with suppress(Exception):
                conn_session = getattr(connection, "session", None)

        if isinstance(conn_session, dict):
            resolved = conn_session.get("session_id") or conn_session.get("id")
            return str(resolved) if resolved is not None else None

        session_val = scope_map.get("session_id")
        if isinstance(session_val, str):
            return session_val

        return None

    @staticmethod
    def _extract_type_encoders(connection: Any, scope_map: dict[str, Any]) -> "TypeEncodersMap | None":
        """Resolve route handler type encoders if configured on the route."""
        from litestar_mcp._compat import resolve_handler_type_encoders

        route_handler = scope_map.get("route_handler")
        if route_handler is None:
            route_handler = getattr(connection, "route_handler", None)
        if route_handler is not None:
            with suppress(Exception):
                resolved = resolve_handler_type_encoders(route_handler)
                return resolved or None
        return None

    @staticmethod
    def _extract_containers(connection: Any, scope_map: dict[str, Any]) -> tuple[Any | None, Any | None]:
        """Resolve active DI container and Dishka container from connection or app state."""
        state_sources: list[Any] = []
        conn_state = getattr(connection, "state", None)
        if conn_state is not None:
            state_sources.append(conn_state)
        scope_state = scope_map.get("state")
        if isinstance(scope_state, dict):
            state_sources.append(scope_state)
        app = getattr(connection, "app", None)
        if app is None:
            with suppress(Exception):
                app = Litestar.from_scope(cast("Any", scope_map))
        if app is None:
            app = scope_map.get("litestar_app") or scope_map.get("app")
        app_state = getattr(app, "state", None)
        if app_state is not None:
            state_sources.append(app_state)

        dishka_container: Any | None = None
        container: Any | None = None
        for source in state_sources:
            for attr in _CONTAINER_STATE_ATTRS:
                val = source.get(attr) if isinstance(source, dict) else getattr(source, attr, None)
                if val is not None and not hasattr(val, "_mock_return_value"):
                    if attr == "dishka_container" and dishka_container is None:
                        dishka_container = val
                    if container is None:
                        container = val
        return container, dishka_container

    @staticmethod
    def _extract_items(obj: Any, key: str) -> list[str]:
        """Extract list of string values from attribute or mapping key."""
        raw: Any = None
        if isinstance(obj, Mapping):
            raw = obj.get(key)
        elif hasattr(obj, key):
            candidate = getattr(obj, key)
            if hasattr(candidate, "_mock_return_value"):
                return []
            raw = candidate
        if raw is None or isinstance(raw, (bytes, bytearray)):
            return []
        if isinstance(raw, str):
            return raw.split()
        if isinstance(raw, Iterable):
            return [str(item) for item in raw]
        return []

    @staticmethod
    def _extract_tenant(obj: Any) -> str | None:
        """Extract tenant identifier from an object or dictionary."""
        if obj is None:
            return None
        if isinstance(obj, dict):
            val = obj.get("tenant_id") or obj.get("tenant")
            return str(val) if val is not None else None
        state_dict = getattr(obj, "_state", None)
        if isinstance(state_dict, dict):
            return ToolContext._extract_tenant(state_dict)
        for attr in ("tenant_id", "tenant"):
            val = getattr(obj, attr, None)
            if val is not None and not hasattr(val, "_mock_return_value"):
                return str(val)
        return None
