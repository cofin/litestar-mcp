"""Single-use state for interactive MCP tool calls."""

import asyncio
import hashlib
import hmac
import math
import re
import secrets
import time
from collections.abc import Callable  # noqa: TC003
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

import msgspec

from litestar_mcp.core.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS, JSONRPCError, JSONRPCErrorException
from litestar_mcp.core.serialization import decode_json, encode_json
from litestar_mcp.mcp.content import is_content_block

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from litestar_mcp.mcp.service import MCPRequestContext

__all__ = (
    "MCPRequestStateConfig",
    "MCPRequestStateStore",
    "RedisRequestStateStore",
    "RequestStateManager",
    "RequestStateRecord",
)

_TOKEN_PATTERN = re.compile(r"1\.([0-9a-f]{32})\.([0-9a-f]{64})")
_TOKEN_LENGTH = 99
_MIN_SECRET_BYTES = 32
_CANONICAL_ENCODER = msgspec.json.Encoder(order="deterministic")


def _normalize_canonical_json(value: Any) -> Any:
    """Normalize JSON numbers for canonical hashing and reject non-finite floats."""
    if isinstance(value, bool) or value is None or isinstance(value, (str, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            msg = "Non-finite float in request arguments"
            raise ValueError(msg)
        return int(value) if value.is_integer() else value
    if isinstance(value, dict):
        return {key: _normalize_canonical_json(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_canonical_json(item) for item in value]
    if isinstance(value, tuple):
        return [_normalize_canonical_json(item) for item in value]
    return value


class RequestStateRecord(msgspec.Struct, frozen=True, kw_only=True):
    """Server-owned data for an issued continuation."""

    expires_at: float
    """Absolute expiry in Unix seconds."""
    state: str | None
    """Application-owned payload restored to the tool on redemption."""
    requests: dict[str, dict[str, Any]]
    """Input requests that are still awaiting a response."""
    responses: dict[str, Any] = msgspec.field(default_factory=dict)
    """Responses already validated for this round."""
    confirmation_id: str | None = None
    """Action identifier for a confirmation challenge."""


class MCPRequestStateStore(Protocol):
    """Store state until expiry and allow at most one successful consumer."""

    async def issue(self, key: str, record: RequestStateRecord, ttl_seconds: int) -> None:
        """Create an expiring record, raising when the key is already present."""
        ...

    async def consume(self, key: str) -> RequestStateRecord | None:
        """Atomically remove and return an unexpired record."""
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class MCPRequestStateConfig:
    """Opt-in protection for interactive `tools/call` over HTTP and stdio."""

    ttl_seconds: int = 300
    """Lifetime of a newly issued round."""
    store: MCPRequestStateStore | None = None
    """Shared atomic store, or an application-local memory store by default."""
    secret: bytes | None = field(default=None, repr=False)
    """Stable signing key for a shared store."""
    namespace: str = ""
    """Application identifier isolating shared storage and handles."""
    if TYPE_CHECKING:
        owner_key: "Callable[[MCPRequestContext], str | None] | None" = None
        """Derive a trusted caller key from the request context when configured."""
    else:
        owner_key: "Callable[..., str | None] | None" = None
        """Derive a trusted caller key from the request context when configured."""
    max_pending: int = 1024
    """Maximum number of pending handles in the default memory store."""

    def __post_init__(self) -> None:
        if type(self.ttl_seconds) is not int or self.ttl_seconds <= 0:
            msg = "ttl_seconds must be a positive integer"
            raise ValueError(msg)
        if type(self.max_pending) is not int or self.max_pending <= 0:
            msg = "max_pending must be a positive integer"
            raise ValueError(msg)
        if self.secret is not None and (not isinstance(self.secret, bytes) or len(self.secret) < _MIN_SECRET_BYTES):
            msg = "Request-state secret must contain at least 32 bytes"
            raise ValueError(msg)
        if self.store is not None and (self.secret is None or not self.namespace.strip()):
            msg = "A shared request-state store requires a stable secret and a namespace"
            raise ValueError(msg)


class _MemoryRequestStateStore:
    def __init__(self, capacity: int) -> None:
        self._capacity = capacity
        self._records: dict[str, RequestStateRecord] = {}
        self._lock = asyncio.Lock()

    async def issue(self, key: str, record: RequestStateRecord, ttl_seconds: int) -> None:
        async with self._lock:
            if len(self._records) >= self._capacity:
                now = time.time()
                self._records = {
                    existing_key: value for existing_key, value in self._records.items() if value.expires_at > now
                }
            if key in self._records or len(self._records) >= self._capacity:
                msg = "Cannot allocate request state"
                raise RuntimeError(msg)
            self._records[key] = record

    async def consume(self, key: str) -> RequestStateRecord | None:
        async with self._lock:
            record = self._records.pop(key, None)
            if record is not None and record.expires_at > time.time():
                return record
        return None


class _RedisStateClient(Protocol):
    def set(self, name: str, value: bytes, *, ex: int, nx: bool) -> "Awaitable[bool | bytes | str | None]": ...
    def getdel(self, name: str) -> "Awaitable[bytes | str | None]": ...


class RedisRequestStateStore:
    """Share request state through an app-owned async Redis 6.2+ client."""

    def __init__(self, client: _RedisStateClient) -> None:
        self._client = client

    async def issue(self, key: str, record: RequestStateRecord, ttl_seconds: int) -> None:
        """Store a record once with Redis-managed expiration."""
        if not await self._client.set(key, encode_json(record), ex=ttl_seconds, nx=True):
            msg = "Cannot allocate request state"
            raise RuntimeError(msg)

    async def consume(self, key: str) -> RequestStateRecord | None:
        """Take the current record with one atomic Redis command."""
        encoded = await self._client.getdel(key)
        if encoded is None:
            return None
        record = decode_json(encoded, target_type=RequestStateRecord)
        return record if record.expires_at > time.time() else None


def _invalid_continuation() -> JSONRPCErrorException:
    return JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Invalid tool continuation"))


class RequestStateManager:
    """Authenticate handles and coordinate their atomic redemption."""

    def __init__(self, config: MCPRequestStateConfig) -> None:
        self.config = config
        self._key = config.secret if config.secret is not None else secrets.token_bytes(_MIN_SECRET_BYTES)
        self._store: MCPRequestStateStore = (
            config.store if config.store is not None else _MemoryRequestStateStore(config.max_pending)
        )
        namespace_hash = hashlib.sha256(config.namespace.encode()).hexdigest()
        self._prefix = f"litestar-mcp:request-state:{namespace_hash}:"

    def bind(self, context: "MCPRequestContext", tool_name: str, arguments: dict[str, Any]) -> bytes | None:
        """Capture the trusted identity and canonical arguments for a call."""
        owner = self.config.owner_key(context) if self.config.owner_key is not None else context.owner_id
        if not isinstance(owner, str) or not owner.strip():
            return None
        try:
            normalized = _normalize_canonical_json(arguments)
            encoded_args = _CANONICAL_ENCODER.encode(normalized)
        except (TypeError, ValueError, msgspec.EncodeError):
            return None
        args_hash = hashlib.sha256(encoded_args).hexdigest()
        return encode_json((self.config.namespace, owner, "tools/call", tool_name, args_hash))

    def _tag(self, nonce: str, binding: bytes) -> str:
        return hmac.digest(self._key, b"1." + nonce.encode("ascii") + b"." + binding, "sha256").hex()

    async def issue(self, record: RequestStateRecord, binding: bytes | None) -> dict[str, Any]:
        """Issue an opaque handle for a new or partially answered round."""
        nonce = secrets.token_hex(16)
        remaining = math.ceil(record.expires_at - time.time())
        if binding is None or remaining <= 0:
            raise _invalid_continuation()
        try:
            await self._store.issue(self._prefix + nonce, record, remaining)
        except Exception as exc:
            raise JSONRPCErrorException(
                JSONRPCError(code=INTERNAL_ERROR, message="Request-state storage unavailable")
            ) from exc
        result: dict[str, Any] = {
            "resultType": "input_required",
            "requestState": f"1.{nonce}.{self._tag(nonce, binding)}",
        }
        if record.requests:
            result["inputRequests"] = record.requests
        return result

    async def redeem(self, token: Any, binding: bytes | None, responses: Any) -> RequestStateRecord:
        """Authenticate and consume a challenge before processing its responses."""
        match = _TOKEN_PATTERN.fullmatch(token) if isinstance(token, str) and len(token) == _TOKEN_LENGTH else None
        if binding is None or match is None or (responses is not None and not isinstance(responses, dict)):
            raise _invalid_continuation()
        nonce, tag = match.groups()
        if not hmac.compare_digest(tag, self._tag(nonce, binding)):
            raise _invalid_continuation()
        try:
            record = await self._store.consume(self._prefix + nonce)
        except Exception as exc:
            raise JSONRPCErrorException(
                JSONRPCError(code=INTERNAL_ERROR, message="Request-state storage unavailable")
            ) from exc
        if record is None or record.expires_at <= time.time():
            raise _invalid_continuation()

        accepted = dict(record.responses)
        outstanding = {}
        for key, request in record.requests.items():
            if responses is not None and key in responses:
                self._validate_input_response(request.get("method"), responses[key])
                accepted[key] = responses[key]
            else:
                outstanding[key] = request
        if record.confirmation_id is not None:
            confirmation = accepted.get("confirmation")
            if (
                not isinstance(confirmation, dict)
                or confirmation.get("action") != "accept"
                or not isinstance(confirmation.get("content"), dict)
                or confirmation["content"].get("confirm") is not True
            ):
                raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="Tool confirmation required"))
        return msgspec.structs.replace(record, requests=outstanding, responses=accepted)

    @staticmethod
    def _valid_sampling_block(block: Any) -> bool:
        if not isinstance(block, dict):
            return False
        match block.get("type"):
            case "text":
                return isinstance(block.get("text"), str)
            case "image" | "audio":
                return isinstance(block.get("data"), str) and isinstance(block.get("mimeType"), str)
            case "tool_use":
                return (
                    isinstance(block.get("id"), str)
                    and isinstance(block.get("name"), str)
                    and isinstance(block.get("input"), dict)
                )
            case "tool_result":
                children = block.get("content")
                return (
                    isinstance(block.get("toolUseId"), str)
                    and isinstance(children, list)
                    and all(is_content_block(child) for child in children)
                    and isinstance(block.get("isError", False), bool)
                )
            case _:
                return False

    @classmethod
    def _validate_input_response(cls, method: Any, response: Any) -> None:
        if not isinstance(response, dict) or not isinstance(response.get("_meta", {}), dict):
            raise _invalid_continuation()
        match method:
            case "elicitation/create":
                content = response.get("content")
                valid = response.get("action") in ("accept", "decline", "cancel") and (
                    content is None or isinstance(content, dict)
                )
            case "roots/list":
                roots = response.get("roots")
                valid = isinstance(roots, list) and all(
                    isinstance(root, dict)
                    and isinstance(root.get("uri"), str)
                    and root["uri"].startswith("file://")
                    and isinstance(root.get("name", ""), str)
                    for root in roots
                )
            case "sampling/createMessage":
                content = response.get("content")
                blocks = content if isinstance(content, list) else [content]
                valid = (
                    bool(blocks)
                    and response.get("role") in ("user", "assistant")
                    and isinstance(response.get("model"), str)
                    and isinstance(response.get("stopReason", ""), str)
                    and all(cls._valid_sampling_block(block) for block in blocks)
                )
            case _:
                valid = False
        if not valid:
            raise _invalid_continuation()
