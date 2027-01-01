"""Unit tests for ToolContext and context resolution."""

from unittest.mock import MagicMock

import pytest

from litestar_mcp.core.context import ToolContext


def test_tool_context_defaults() -> None:
    """Verify default attribute values on a fresh ToolContext instance."""
    ctx = ToolContext()
    assert ctx.tenant_id is None
    assert ctx.user is None
    assert ctx.request is None
    assert ctx.session_id is None
    assert ctx.turn_id is None
    assert ctx.state == {}
    assert ctx.type_encoders is None
    assert ctx.owner_key() is None


def test_tool_context_owner_key() -> None:
    """Verify owner_key formatting with various combinations of tenant and user."""
    assert ToolContext().owner_key() is None
    assert ToolContext(user="alice").owner_key() == "default:alice"
    assert ToolContext(tenant_id="t1", user="bob").owner_key() == "t1:bob"

    mock_user = MagicMock()
    mock_user.id = "user-123"
    assert ToolContext(tenant_id="acme", user=mock_user).owner_key() == "acme:user-123"

    mock_user_pk = MagicMock(spec=[])
    mock_user_pk.pk = "pk-456"
    assert ToolContext(tenant_id="acme", user=mock_user_pk).owner_key() == "acme:pk-456"


def test_tool_context_from_connection_empty_scope() -> None:
    """Verify ToolContext extraction from an empty ASGI connection scope."""
    mock_conn = MagicMock()
    mock_conn.scope = {}
    mock_conn.state = MagicMock()
    mock_conn.headers = {}
    mock_conn.user = None
    mock_conn.auth = None
    mock_conn.session = {}
    mock_conn.route_handler = MagicMock(spec=[])

    ctx = ToolContext.from_connection(mock_conn)
    assert ctx.request is mock_conn
    assert ctx.user is None
    assert ctx.tenant_id is None
    assert ctx.session_id is None


def test_tool_context_from_connection_with_auth_and_session() -> None:
    """Verify ToolContext extracts user, tenant, session, and encoders from connection."""
    mock_conn = MagicMock()
    mock_conn.scope = {"tenant_id": "tenant-xyz"}
    mock_conn.state = MagicMock()
    mock_conn.headers = {"x-test": "val"}
    mock_conn.user = "user-abc"
    mock_conn.auth = "bearer-token"
    mock_conn.session = {"session_id": "sess-999"}

    mock_route = MagicMock()
    mock_route.resolve_type_encoders.return_value = {int: str}
    mock_conn.route_handler = mock_route

    ctx = ToolContext.from_connection(mock_conn)
    assert ctx.request is mock_conn
    assert ctx.user == "user-abc"
    assert ctx.tenant_id == "tenant-xyz"
    assert ctx.session_id == "sess-999"
    assert ctx.type_encoders == {int: str}
    assert ctx.owner_key() == "tenant-xyz:user-abc"


def test_tool_context_owner_key_isolation_and_items() -> None:
    """Empty IDs resolve to None, colons encode unambiguously, and roles/scopes coerce safely."""
    assert ToolContext(user="").owner_key() is None
    assert ToolContext(user="   ").owner_key() is None
    assert ToolContext(user={"id": ""}).owner_key() is None
    assert ToolContext(user={"id": True}).owner_key() is None
    assert ToolContext(user={"id": False, "user_id": "u-9"}).owner_key() == "default:u-9"
    assert ToolContext(user={"id": "   ", "sub": "alice"}).owner_key() == "default:alice"
    assert ToolContext(tenant_id="a:b", user="c").owner_key() != ToolContext(tenant_id="a", user="b:c").owner_key()

    mock_conn = MagicMock()
    mock_conn.scope = {"user": None, "auth": "raw-secret-bearer-token"}
    mock_conn.user = None
    mock_conn.auth = "raw-secret-bearer-token"
    mock_conn.state = MagicMock(spec=[])
    mock_conn.session = {}
    mock_conn.route_handler = MagicMock(spec=[])
    ctx = ToolContext.from_connection(mock_conn)
    assert ctx.user is None
    assert ctx.owner_key() is None

    user_with_none_roles = {"id": "u1", "roles": None, "scopes": "read write"}
    conn_roles = MagicMock()
    conn_roles.scope = {"user": user_with_none_roles}
    conn_roles.state = MagicMock(spec=[])
    conn_roles.session = {}
    conn_roles.route_handler = MagicMock(spec=[])
    ctx_roles = ToolContext.from_connection(conn_roles)
    assert ctx_roles.roles == ()
    assert ctx_roles.scopes == ("read", "write")


@pytest.mark.parametrize(
    "attr_name", ["dishka_container", "wireup_container", "svcs_registry", "di_container", "container"]
)
def test_tool_context_from_connection_container_attrs(attr_name: str) -> None:
    """Verify ToolContext.from_connection resolves each supported container state attribute."""
    sentinel = object()
    conn = MagicMock()
    conn.scope = {"state": {attr_name: sentinel}}
    conn.state = MagicMock(spec=[])
    conn.headers = {}
    conn.user = None
    conn.auth = None
    conn.session = {}
    conn.route_handler = MagicMock(spec=[])

    ctx = ToolContext.from_connection(conn)
    assert ctx.container is sentinel
    assert ctx.dishka_container is sentinel
