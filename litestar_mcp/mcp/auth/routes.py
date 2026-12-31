"""Litestar HTTP routes and ASGI middleware for OAuth 2.1 discovery, proxy, and resource protection."""

import logging
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import parse_qs, urlsplit

from litestar import MediaType, Request, Response, Router, get, post
from litestar.enums import ScopeType
from litestar.exceptions import SerializationException
from litestar.middleware import ASGIMiddleware
from litestar.response import Redirect
from litestar.status_codes import (
    HTTP_200_OK,
    HTTP_201_CREATED,
    HTTP_302_FOUND,
    HTTP_400_BAD_REQUEST,
    HTTP_401_UNAUTHORIZED,
    HTTP_403_FORBIDDEN,
)

from litestar_mcp._compat import response_to_asgi_response
from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp.auth.models import TokenVerificationError, build_www_authenticate_header
from litestar_mcp.mcp.auth.proxy import OAuthProxyError

if TYPE_CHECKING:
    from collections.abc import Callable

    from litestar.types import ASGIApp, Receive, Scope, Send

    from litestar_mcp.mcp.auth.models import OAuthAuthConfig
    from litestar_mcp.mcp.auth.proxy import OAuthProxyService

__all__ = (
    "MCPOAuthMiddleware",
    "authenticate_mcp_http_request",
    "build_oauth_proxy_router",
    "build_protected_resource_metadata_router",
)

_MCP_OWNER_ID_SCOPE_KEY = "litestar_mcp.owner_id"
_BEARER_PARTS_COUNT = 2
_REQUIRED_AUTHORIZE_PARAMS = (
    "client_id",
    "redirect_uri",
    "response_type",
    "code_challenge",
    "code_challenge_method",
)
_METADATA_CACHE_HEADERS = {"Cache-Control": "public, max-age=300"}
_NO_STORE_HEADERS = {"Cache-Control": "no-store"}
_TOKEN_NO_STORE_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_logger = logging.getLogger(__name__)


def _extract_bearer_token(request: "Request[Any, Any, Any]") -> "str | None":
    auth_header = request.headers.get("authorization")
    if not auth_header:
        return None
    parts = auth_header.strip().split(None, 1)
    if len(parts) != _BEARER_PARTS_COUNT or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    if not token or any(ch.isspace() for ch in token):
        return None
    return token


def _oauth_error_response(
    error: "str",
    description: "str",
    *,
    status_code: "int" = HTTP_400_BAD_REQUEST,
    headers: "dict[str, str] | None" = None,
) -> "Response[dict[str, str]]":
    return Response(
        content={"error": error, "error_description": description},
        status_code=status_code,
        media_type=MediaType.JSON,
        headers=headers,
    )


def _oauth_challenge_response(
    *,
    status_code: "int",
    error: "str",
    error_description: "str",
    resource_metadata: "str",
    realm: "str | None" = None,
    challenge_error: "str | None" = None,
    challenge_description: "str | None" = None,
    scope: "tuple[str, ...] | None" = None,
) -> "Response[dict[str, str]]":
    www_auth = build_www_authenticate_header(
        resource_metadata=resource_metadata,
        realm=realm,
        error=challenge_error,
        error_description=challenge_description,
        scope=scope,
    )
    return _oauth_error_response(
        error,
        error_description,
        status_code=status_code,
        headers={
            "WWW-Authenticate": www_auth,
            "Cache-Control": "no-store",
        },
    )


def _token_bad_request(description: "str") -> "Response[dict[str, str]]":
    return _oauth_error_response(
        "invalid_request",
        description,
        status_code=HTTP_400_BAD_REQUEST,
        headers=_TOKEN_NO_STORE_HEADERS,
    )


def _parse_json_token_params(raw_body: "bytes") -> "tuple[dict[str, str] | None, Response[dict[str, str]] | None]":
    try:
        decoded = decode_json(raw_body)
    except (SerializationException, ValueError, TypeError):
        return None, _token_bad_request("Malformed JSON token request body")
    if not isinstance(decoded, dict):
        return None, _token_bad_request("Token request body must be a JSON object")
    params: dict[str, str] = {}
    for key, value in decoded.items():
        if not isinstance(key, str) or not isinstance(value, str):
            return None, _token_bad_request("Token request parameters must be strings")
        params[key] = value
    return params, None


def _parse_token_request_params(
    raw_body: "bytes",
    content_type_header: "str",
) -> "tuple[dict[str, str] | None, Response[dict[str, str]] | None]":
    media_type = content_type_header.split(";", 1)[0].strip().lower()
    if media_type == "application/json":
        return _parse_json_token_params(raw_body)

    if media_type in {"application/x-www-form-urlencoded", ""}:
        try:
            body_text = raw_body.decode("utf-8")
        except UnicodeDecodeError:
            return None, _token_bad_request("Token request body must be valid UTF-8")
        parsed = parse_qs(body_text, keep_blank_values=True)
        return {key: values[-1] for key, values in parsed.items() if values}, None

    return None, _token_bad_request(f"Unsupported Content-Type for token endpoint: {media_type}")


def build_protected_resource_metadata_router(
    oauth_config: "OAuthAuthConfig",
    *,
    base_path: "str" = "/mcp",
    include_in_schema: "bool" = False,
) -> "Router":
    """Build a Litestar `Router` serving RFC 9728 Protected Resource Metadata endpoints.

    Args:
        oauth_config: OAuth 2.1 resource server configuration.
        base_path: Mounted MCP endpoint base path used for path-scoped metadata discovery.
        include_in_schema: Whether to include discovery routes in the OpenAPI schema.

    Returns:
        Litestar `Router` serving root and/or path-scoped RFC 9728 JSON documents.
    """
    payload = oauth_config.metadata.to_metadata().to_dict()
    route_handlers: list[Any] = []

    if oauth_config.advertise_root_metadata:

        @get(
            "/.well-known/oauth-protected-resource",
            opt={"exclude_from_auth": True},
            include_in_schema=include_in_schema,
            sync_to_thread=False,
        )
        def protected_resource_metadata_root() -> "Response[dict[str, Any]]":
            return Response(
                content=payload,
                status_code=HTTP_200_OK,
                media_type=MediaType.JSON,
                headers=_METADATA_CACHE_HEADERS,
            )

        route_handlers.append(protected_resource_metadata_root)

    clean_base = base_path.strip("/")
    if oauth_config.advertise_scoped_metadata and clean_base:

        @get(
            f"/.well-known/oauth-protected-resource/{clean_base}",
            opt={"exclude_from_auth": True},
            include_in_schema=include_in_schema,
            sync_to_thread=False,
        )
        def protected_resource_metadata_scoped() -> "Response[dict[str, Any]]":
            return Response(
                content=payload,
                status_code=HTTP_200_OK,
                media_type=MediaType.JSON,
                headers=_METADATA_CACHE_HEADERS,
            )

        route_handlers.append(protected_resource_metadata_scoped)

    return Router(
        path="/",
        route_handlers=route_handlers,
        opt={"exclude_from_auth": True},
        include_in_schema=include_in_schema,
    )


def _build_authorization_server_metadata_handler(
    proxy_service: "OAuthProxyService",
    *,
    path: "str",
    include_in_schema: "bool",
) -> "Any":
    @get(
        path,
        opt={"exclude_from_auth": True},
        include_in_schema=include_in_schema,
        sync_to_thread=False,
    )
    def authorization_server_metadata() -> "Response[dict[str, Any]]":
        return Response(
            content=proxy_service.authorization_server_metadata(),
            status_code=HTTP_200_OK,
            media_type=MediaType.JSON,
            headers=_METADATA_CACHE_HEADERS,
        )

    return authorization_server_metadata


def build_oauth_proxy_router(
    proxy_service: "OAuthProxyService",
    *,
    include_in_schema: "bool" = False,
) -> "Router":
    """Build a Litestar `Router` exposing RFC 8414 metadata and OAuth 2.1 proxy endpoints.

    Args:
        proxy_service: Configured `OAuthProxyService` handling DCR, CIMD, and PKCE S256 flows.
        include_in_schema: Whether to include OAuth proxy routes in the OpenAPI schema.

    Returns:
        Litestar `Router` mounting discovery, authorization, callback, token, and optional DCR routes.
    """
    prefix = proxy_service.config.path_prefix
    authorization_server_metadata = _build_authorization_server_metadata_handler(
        proxy_service,
        path="/.well-known/oauth-authorization-server",
        include_in_schema=include_in_schema,
    )

    @get(
        f"{prefix}/authorize",
        opt={"exclude_from_auth": True},
        include_in_schema=include_in_schema,
    )
    async def authorize(request: "Request[Any, Any, Any]") -> "Response[Any]":
        missing = [name for name in _REQUIRED_AUTHORIZE_PARAMS if not request.query_params.get(name)]
        if missing:
            return _oauth_error_response(
                "invalid_request",
                f"Missing required query parameter: {missing[0]}",
                status_code=HTTP_400_BAD_REQUEST,
                headers=_NO_STORE_HEADERS,
            )
        try:
            upstream_url = await proxy_service.start_authorization(
                client_id=request.query_params["client_id"],
                redirect_uri=request.query_params["redirect_uri"],
                response_type=request.query_params["response_type"],
                code_challenge=request.query_params["code_challenge"],
                code_challenge_method=request.query_params["code_challenge_method"],
                state=request.query_params.get("state"),
                scope=request.query_params.get("scope"),
                resource=request.query_params.get("resource"),
            )
        except OAuthProxyError as exc:
            return _oauth_error_response(
                exc.error,
                exc.description,
                status_code=exc.status_code,
                headers=_NO_STORE_HEADERS,
            )
        return Redirect(path=upstream_url, status_code=HTTP_302_FOUND)

    @get(
        f"{prefix}/callback",
        opt={"exclude_from_auth": True},
        include_in_schema=include_in_schema,
    )
    async def callback(request: "Request[Any, Any, Any]") -> "Response[Any]":
        state = request.query_params.get("state")
        if not state:
            return _oauth_error_response(
                "invalid_request",
                "Missing required query parameter: state",
                status_code=HTTP_400_BAD_REQUEST,
                headers=_NO_STORE_HEADERS,
            )
        try:
            client_redirect_url = await proxy_service.handle_callback(
                state=state,
                code=request.query_params.get("code"),
                error=request.query_params.get("error"),
                error_description=request.query_params.get("error_description"),
            )
        except OAuthProxyError as exc:
            return _oauth_error_response(
                exc.error,
                exc.description,
                status_code=exc.status_code,
                headers=_NO_STORE_HEADERS,
            )
        return Redirect(path=client_redirect_url, status_code=HTTP_302_FOUND)

    @post(
        f"{prefix}/token",
        opt={"exclude_from_auth": True},
        include_in_schema=include_in_schema,
    )
    async def token(request: "Request[Any, Any, Any]") -> "Response[dict[str, Any]] | Response[dict[str, str]]":
        raw_body = await request.body()
        params, parse_error = _parse_token_request_params(raw_body, request.headers.get("content-type", ""))
        if parse_error is not None:
            return parse_error
        if params is None:
            return _oauth_error_response(
                "invalid_request",
                "Invalid token request body",
                status_code=HTTP_400_BAD_REQUEST,
                headers=_TOKEN_NO_STORE_HEADERS,
            )
        try:
            token_payload = await proxy_service.exchange_token(params)
        except OAuthProxyError as exc:
            return _oauth_error_response(
                exc.error,
                exc.description,
                status_code=exc.status_code,
                headers=_TOKEN_NO_STORE_HEADERS,
            )
        return Response(
            content=token_payload,
            status_code=HTTP_200_OK,
            media_type=MediaType.JSON,
            headers=_TOKEN_NO_STORE_HEADERS,
        )

    route_handlers: list[Any] = [
        authorization_server_metadata,
        authorize,
        callback,
        token,
    ]

    base_path_segment = urlsplit(proxy_service.config.base_url).path.strip("/")
    if base_path_segment:
        route_handlers.append(
            _build_authorization_server_metadata_handler(
                proxy_service,
                path=f"/.well-known/oauth-authorization-server/{base_path_segment}",
                include_in_schema=include_in_schema,
            )
        )

    if proxy_service.config.enable_dcr:

        @post(
            f"{prefix}/register",
            opt={"exclude_from_auth": True},
            include_in_schema=include_in_schema,
        )
        async def register(request: "Request[Any, Any, Any]") -> "Response[dict[str, Any]] | Response[dict[str, str]]":
            raw_body = await request.body()
            try:
                payload = decode_json(raw_body)
            except (SerializationException, ValueError, TypeError):
                return _oauth_error_response(
                    "invalid_client_metadata",
                    "Malformed JSON client registration body",
                    status_code=HTTP_400_BAD_REQUEST,
                    headers=_NO_STORE_HEADERS,
                )
            try:
                registered = await proxy_service.register_client(payload)
            except OAuthProxyError as exc:
                return _oauth_error_response(
                    exc.error,
                    exc.description,
                    status_code=exc.status_code,
                    headers=_NO_STORE_HEADERS,
                )
            return Response(
                content=registered,
                status_code=HTTP_201_CREATED,
                media_type=MediaType.JSON,
                headers=_NO_STORE_HEADERS,
            )

        route_handlers.append(register)

    return Router(
        path="/",
        route_handlers=route_handlers,
        opt={"exclude_from_auth": True},
        include_in_schema=include_in_schema,
    )


async def authenticate_mcp_http_request(
    request: "Request[Any, Any, Any]",
    oauth_config: "OAuthAuthConfig",
    *,
    base_path: "str" = "/mcp",
) -> "Response[Any] | None":
    """Verify an inbound HTTP Bearer token against `oauth_config` and populate ASGI scope identity.

    Args:
        request: Incoming Litestar HTTP request.
        oauth_config: OAuth 2.1 resource server configuration and verifier.
        base_path: Mounted MCP endpoint path used to build RFC 9728 challenge URLs.

    Returns:
        `None` when authentication and scope checks succeed; otherwise an HTTP `401` or `403`
        JSON `Response` carrying `WWW-Authenticate: Bearer ...` and `Cache-Control: no-store`.
    """
    effective_path = (
        "/" if (not oauth_config.advertise_scoped_metadata and oauth_config.advertise_root_metadata) else base_path
    )
    resource_metadata = oauth_config.metadata.metadata_url_for(effective_path)

    token = _extract_bearer_token(request)
    if token is None:
        return _oauth_challenge_response(
            status_code=HTTP_401_UNAUTHORIZED,
            error="unauthorized",
            error_description="Missing or invalid Bearer authorization header",
            resource_metadata=resource_metadata,
            realm=oauth_config.realm,
        )

    try:
        verified = await oauth_config.verifier.verify_token(token)
    except TokenVerificationError as exc:
        return _oauth_challenge_response(
            status_code=exc.status_code,
            error=exc.error,
            error_description=exc.description,
            resource_metadata=resource_metadata,
            realm=oauth_config.realm,
            challenge_error=exc.error,
            challenge_description=exc.description,
            scope=exc.required_scopes or None,
        )
    except ValueError as exc:
        _logger.warning("OAuth token verification failed closed (%s)", type(exc).__name__)
        description = "Access token is invalid or cannot be verified"
        return _oauth_challenge_response(
            status_code=HTTP_401_UNAUTHORIZED,
            error="invalid_token",
            error_description=description,
            resource_metadata=resource_metadata,
            realm=oauth_config.realm,
            challenge_error="invalid_token",
            challenge_description=description,
        )

    if verified is None:
        description = "Access token is invalid or expired"
        return _oauth_challenge_response(
            status_code=HTTP_401_UNAUTHORIZED,
            error="invalid_token",
            error_description=description,
            resource_metadata=resource_metadata,
            realm=oauth_config.realm,
            challenge_error="invalid_token",
            challenge_description=description,
        )

    required_scopes = tuple(oauth_config.metadata.required_scopes)
    if required_scopes and not verified.has_scopes(required_scopes):
        return _oauth_challenge_response(
            status_code=HTTP_403_FORBIDDEN,
            error="insufficient_scope",
            error_description="Access token does not grant required scopes",
            resource_metadata=resource_metadata,
            realm=oauth_config.realm,
            challenge_error="insufficient_scope",
            scope=required_scopes,
        )

    scope_dict = cast("dict[str, Any]", request.scope)
    scope_dict["auth"] = verified
    if scope_dict.get("user") is None:
        scope_dict["user"] = {**verified.claims, "sub": verified.subject}
    scope_dict.setdefault("state", {})[_MCP_OWNER_ID_SCOPE_KEY] = f"user:{verified.subject}"
    return None


class MCPOAuthMiddleware(ASGIMiddleware):
    """Router-scoped ASGI middleware enforcing Host/Origin checks and OAuth 2.1 verification before route guards."""

    scopes: tuple[ScopeType, ...] = (ScopeType.HTTP,)

    def __init__(
        self,
        oauth_config: "OAuthAuthConfig",
        *,
        base_path: "str" = "/mcp",
        header_validator: "Callable[[Request[Any, Any, Any]], Response[Any] | None] | None" = None,
    ) -> "None":
        self._oauth_config = oauth_config
        self._base_path = base_path
        self._header_validator = header_validator

    async def handle(
        self,
        scope: "Scope",
        receive: "Receive",
        send: "Send",
        next_app: "ASGIApp",
    ) -> "None":
        """Validate Host/Origin headers and OAuth bearer credentials before downstream guards execute."""
        if scope.get("method") == "OPTIONS":
            await next_app(scope, receive, send)
            return

        request: Request[Any, Any, Any] = Request(scope=scope, receive=receive, send=send)
        if self._header_validator is not None:
            header_error = self._header_validator(request)
            if header_error is not None:
                await response_to_asgi_response(header_error, request)(scope, receive, send)
                return

        auth_error = await authenticate_mcp_http_request(
            request,
            self._oauth_config,
            base_path=self._base_path,
        )
        if auth_error is not None:
            await response_to_asgi_response(auth_error, request)(scope, receive, send)
            return

        await next_app(scope, receive, send)
