"""Amazon Bedrock ConverseStream model adapter over REST with SigV4 signing."""

import base64
import binascii
import os
import secrets
from importlib import import_module
from inspect import isawaitable
from typing import TYPE_CHECKING, Any, TypeAlias
from urllib.parse import quote, urlsplit

import anyio.to_thread
import msgspec
from litestar.exceptions import SerializationException

from litestar_mcp.agent.models import ModelDelta
from litestar_mcp.agent.providers._history import WireHistoryMemo
from litestar_mcp.agent.providers._http import (
    DEFAULT_MAX_FRAME_BYTES,
    ProviderHTTPError,
    ProviderStreamError,
    ProviderStreamSummary,
    ProviderToolCall,
    ProviderTransport,
    ProviderUsage,
    decode_json_object,
    non_negative_int,
)
from litestar_mcp.agent.providers._sigv4 import SigV4Credentials
from litestar_mcp.core.serialization import decode_json

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

    import httpx2
    from typing_extensions import Self

    from litestar_mcp.agent.spec import AgentMessage
    from litestar_mcp.core.tools import Tool

__all__ = ("AwsCredentials", "BedrockProvider", "CredentialsProvider")

_STREAM_ERROR = "Bedrock returned a stream error"
_COMPLETE_STOP_REASONS: "frozenset[str]" = frozenset({"end_turn", "stop_sequence", "tool_use"})
_ERROR_STATUS_MAP: "dict[str, int]" = {
    "internalserverexception": 500,
    "modelstreamerrorexception": 502,
    "serviceunavailableexception": 503,
    "throttlingexception": 429,
    "validationexception": 400,
}


class AwsCredentials(msgspec.Struct, frozen=True, gc=False, kw_only=True):
    """Static AWS credentials used to sign Amazon Bedrock requests."""

    access_key_id: "str"
    """AWS access key ID."""
    secret_access_key: "str"
    """AWS secret access key."""
    session_token: "str | None" = None
    """Optional temporary AWS session token."""

    def __repr__(self) -> "str":
        """Return a redacted representation omitting secret key material."""
        token_repr = "'<redacted>'" if self.session_token is not None else "None"
        return (
            f"AwsCredentials(access_key_id={self.access_key_id!r}, "
            f"secret_access_key='<redacted>', session_token={token_repr})"
        )


CredentialsProvider: TypeAlias = "Callable[[], AwsCredentials | Awaitable[AwsCredentials]]"


class BedrockProvider:
    """Stream Amazon Bedrock ``ConverseStream`` with SigV4 signing or a Bedrock API key."""

    provider_name = "aws.bedrock"

    def __init__(
        self,
        model: "str",
        *,
        region: "str | None" = None,
        endpoint_url: "str | None" = None,
        max_tokens: "int | None" = None,
        access_key_id: "str | None" = None,
        secret_access_key: "str | None" = None,
        session_token: "str | None" = None,
        api_key: "str | None" = None,
        credentials_provider: "CredentialsProvider | None" = None,
        client: "httpx2.AsyncClient | None" = None,
        replay_scope: "str | None" = None,
        max_frame_bytes: "int" = DEFAULT_MAX_FRAME_BYTES,
    ) -> "None":
        """Initialize the Amazon Bedrock ``ConverseStream`` adapter."""
        explicit_keys = access_key_id is not None or secret_access_key is not None
        if sum((explicit_keys, api_key is not None, credentials_provider is not None)) > 1:
            msg = "Use one Bedrock credential source"
            raise ValueError(msg)
        if explicit_keys and (not access_key_id or not secret_access_key):
            msg = "Bedrock access keys require both an access key ID and a secret access key"
            raise ValueError(msg)
        if max_tokens is not None and (isinstance(max_tokens, bool) or max_tokens <= 0):
            msg = "Bedrock max_tokens must be positive"
            raise ValueError(msg)
        self.model = model
        self.region = region or os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")
        self.endpoint_url = endpoint_url
        self.max_tokens = max_tokens
        base = (endpoint_url or f"https://bedrock-runtime.{self.region}.amazonaws.com").rstrip("/")
        self.url = f"{base}/model/{quote(model, safe='')}/converse-stream"
        scope = replay_scope if replay_scope is not None else (secrets.token_hex(8) if client is not None else "")
        self.replay_key = f"{self.provider_name}:{self.region or ''}:{base}:{scope}"
        self._api_key = api_key
        self._credentials_provider = credentials_provider
        self._static = (
            AwsCredentials(
                access_key_id=access_key_id,
                secret_access_key=secret_access_key,
                session_token=session_token,
            )
            if access_key_id and secret_access_key
            else None
        )
        self._botocore_session: Any = None
        self._transport = ProviderTransport(client, max_frame_bytes=max_frame_bytes)
        self._history_memo = WireHistoryMemo()

    async def __aenter__(self) -> "Self":
        """Enter the asynchronous context manager."""
        return self

    async def __aexit__(self, *args: "object") -> "None":
        """Close the internally owned HTTP client on context exit."""
        await self.aclose()

    async def stream_turn(
        self,
        *,
        system_instruction: "str | None",
        messages: "Sequence[AgentMessage]",
        tools: "Sequence[Tool]",
    ) -> "AsyncIterator[ModelDelta]":
        """Stream ``ConverseStream`` deltas and retain signed assistant blocks for replay."""
        payload: dict[str, Any] = {"messages": self._transcript(messages)}
        system_parts = [system_instruction or "", *(item.content for item in messages if item.role == "system")]
        instructions = [{"text": text} for text in system_parts if text]
        if instructions:
            payload["system"] = instructions
        if tools:
            payload["toolConfig"] = {
                "tools": [
                    {
                        "toolSpec": {
                            "name": tool.name,
                            "description": tool.description,
                            "inputSchema": {"json": tool.input_schema},
                        }
                    }
                    for tool in tools
                ]
            }
        if self.max_tokens is not None:
            payload["inferenceConfig"] = {"maxTokens": self.max_tokens}

        headers, signer = await self._auth()
        state = _BedrockDialectState()
        async for delta in self._transport.stream_deltas(
            self.url,
            headers=headers,
            payload=payload,
            dialect="bedrock_eventstream",
            state=state,
            incomplete_message="Bedrock did not complete generation successfully",
            replay_key=self.replay_key,
            model=self.model,
            aws_sigv4=signer,
        ):
            yield delta

    async def aclose(self) -> "None":
        """Release the internally owned HTTP client."""
        await self._transport.aclose()

    async def _auth(self) -> "tuple[dict[str, str], SigV4Credentials | None]":
        if not self.region:
            msg = "Bedrock requires a region"
            raise ValueError(msg)
        bearer = self._api_key
        if bearer is not None:
            if not bearer:
                msg = "Bedrock API key cannot be empty"
                raise ValueError(msg)
            return {"Authorization": f"Bearer {bearer}"}, None
        if (
            self._credentials_provider is None
            and self._static is None
            and _is_trusted_aws_endpoint(self.endpoint_url, self.region)
        ):
            bearer = os.getenv("AWS_BEARER_TOKEN_BEDROCK")
        if bearer:
            return {"Authorization": f"Bearer {bearer}"}, None
        credentials = await self._credentials()
        if credentials is None:
            msg = "Bedrock requires AWS credentials"
            raise ValueError(msg)
        return {}, SigV4Credentials(
            service="bedrock",
            region=self.region,
            access_key_id=credentials.access_key_id,
            secret_access_key=credentials.secret_access_key,
            session_token=credentials.session_token,
        )

    async def _credentials(self) -> "AwsCredentials | None":
        if self._credentials_provider is not None:
            supplied = self._credentials_provider()
            return await supplied if isawaitable(supplied) else supplied
        if self._static is not None:
            return self._static
        if not _is_trusted_aws_endpoint(self.endpoint_url, self.region):
            return None
        access_key = os.getenv("AWS_ACCESS_KEY_ID")
        secret_key = os.getenv("AWS_SECRET_ACCESS_KEY")
        if access_key and secret_key:
            return AwsCredentials(
                access_key_id=access_key,
                secret_access_key=secret_key,
                session_token=os.getenv("AWS_SESSION_TOKEN"),
            )
        if self._botocore_session is None:
            try:
                botocore_session = import_module("botocore.session")
            except ImportError:
                return None
            self._botocore_session = botocore_session.get_session()
        return await _default_chain_credentials(self._botocore_session)

    def _transcript(self, messages: "Sequence[AgentMessage]") -> "list[dict[str, Any]]":
        transcript: list[dict[str, Any]] = []
        fragment, replay_blocks = self._history_memo.fragment, self._replay_blocks
        replay_key, model = self.replay_key, self.model
        merged_role: str | None = None
        merged: list[dict[str, Any]] = []
        for message in messages:
            role = message.role
            if role == "system":
                continue
            replay = message.provider_replay
            if (
                role == "assistant"
                and replay is not None
                and replay.provider_key == replay_key
                and replay.model == model
            ):
                cached = fragment(message, model, replay_blocks)
                if not cached:
                    continue
                if merged_role == "assistant":
                    merged.extend(cached)
                    continue
                content = list(cached)
            elif role == "tool":
                role = "user"
                content = [_bedrock_tool_result_block(res) for res in message.tool_results]
                if not content:
                    continue
            else:
                if role != "assistant":
                    role = "user"
                content = [{"text": message.content}] if message.content else []
                tool_blocks: list[dict[str, Any]] = [
                    {"toolUse": {"toolUseId": call.call_id, "name": call.name, "input": call.arguments}}
                    for call in message.tool_calls
                ]
                content = [*content, *tool_blocks]
                if not content:
                    continue
            if role == merged_role:
                merged.extend(content)
            else:
                merged_role, merged = role, content
                transcript.append({"role": role, "content": content})
        return transcript

    @staticmethod
    def _replay_blocks(message: "AgentMessage") -> "list[dict[str, Any]]":
        replay = message.provider_replay
        if replay is None:
            return []
        raw_content = replay.state.get("content")
        return list(raw_content) if isinstance(raw_content, list) else []


class _BedrockBlock:
    """Mutable accumulator for one streamed Bedrock Converse content block."""

    __slots__ = (
        "arguments",
        "finished",
        "has_reasoning",
        "has_redacted",
        "has_started",
        "reasoning",
        "redacted",
        "signature",
        "text",
        "tool",
    )

    def __init__(self) -> "None":
        self.text: list[str] = []
        self.arguments: list[str] = []
        self.reasoning: list[str] = []
        self.has_reasoning = False
        self.redacted = bytearray()
        self.has_redacted = False
        self.signature: str | None = None
        self.tool: dict[str, Any] | None = None
        self.has_started = False
        self.finished = False

    def build(self) -> "tuple[dict[str, Any], ProviderToolCall | None]":
        if self.tool is not None:
            raw_args = "".join(self.arguments)
            parsed = decode_json_object(raw_args, "Bedrock returned an invalid tool call") if raw_args else {}
            call_id = self.tool.get("toolUseId")
            name = self.tool.get("name")
            if not isinstance(call_id, str) or not call_id or not isinstance(name, str) or not name:
                msg = "Bedrock returned an invalid tool call"
                raise ProviderStreamError(msg)
            part = {**self.tool, "input": parsed}
            return {"toolUse": part}, ProviderToolCall(call_id=call_id, name=name, arguments=parsed)
        if self.has_redacted:
            encoded = base64.b64encode(bytes(self.redacted)).decode("ascii")
            return {"reasoningContent": {"redactedContent": encoded}}, None
        if self.has_reasoning or self.signature is not None:
            if not self.signature:
                msg = "Bedrock returned an unsigned reasoning block"
                raise ProviderStreamError(msg)
            return {
                "reasoningContent": {"reasoningText": {"text": "".join(self.reasoning), "signature": self.signature}}
            }, None
        return {"text": "".join(self.text)}, None


class _BedrockDialectState:
    """Incremental event-stream parser for Amazon Bedrock ``ConverseStream``."""

    __slots__ = ("_blocks", "_stop_reason", "_usage", "reads_error_body")

    def __init__(self) -> "None":
        self.reads_error_body = True
        self._blocks: dict[int, _BedrockBlock] = {}
        self._stop_reason: str | None = None
        self._usage: ProviderUsage | None = None

    def on_event(self, event: "str | None", data: "bytes", out: "list[ModelDelta]") -> "bool":
        name = event or ""
        if name.startswith(":exception:"):
            exc_name = name[len(":exception:") :]
            status = _ERROR_STATUS_MAP.get(exc_name.lower())
            if status is not None:
                raise ProviderHTTPError(status)
            raise ProviderStreamError(_STREAM_ERROR)
        if (direct_status := _ERROR_STATUS_MAP.get(name.lower())) is not None:
            raise ProviderHTTPError(direct_status)
        if self._stop_reason is not None and name != "metadata":
            msg = "Bedrock sent a generation event after the terminal stop"
            raise ProviderStreamError(msg)

        if name.startswith("contentBlock"):
            self._on_content_block(name, data, out)
            return False
        if name == "messageStop":
            parsed = decode_json_object(data, _STREAM_ERROR)
            stop_reason = parsed.get("stopReason")
            if not isinstance(stop_reason, str):
                raise ProviderStreamError(_STREAM_ERROR)
            self._stop_reason = stop_reason
            return False
        if name == "metadata":
            parsed = decode_json_object(data, _STREAM_ERROR)
            self._usage = _extract_usage(parsed.get("usage"))
            return True
        return False

    def finish(self) -> "ProviderStreamSummary":
        ordered = [self._blocks[key] for key in sorted(self._blocks)]
        complete = self._stop_reason in _COMPLETE_STOP_REASONS and all(block.finished for block in ordered)
        if not complete:
            return ProviderStreamSummary(
                finish_reason=self._stop_reason,
                usage=self._usage,
                complete=False,
            )
        content: list[dict[str, Any]] = []
        tool_calls: list[ProviderToolCall] = []
        seen_ids: set[str] = set()
        for block in ordered:
            part, call = block.build()
            content.append(part)
            if call is not None:
                if call.call_id in seen_ids:
                    msg = "Bedrock returned duplicate tool call IDs"
                    raise ProviderStreamError(msg)
                seen_ids.add(call.call_id)
                tool_calls.append(call)
        if (self._stop_reason == "tool_use") != bool(tool_calls):
            msg = "Bedrock tool calls did not match the terminal stop reason"
            raise ProviderStreamError(msg)
        return ProviderStreamSummary(
            finish_reason=self._stop_reason,
            usage=self._usage,
            complete=True,
            tool_calls=tuple(tool_calls),
            replay={"content": content},
        )

    def map_error_status(self, status_code: "int", headers: "httpx2.Headers", body: "bytes") -> "int | None":
        err_header = headers.get("x-amzn-errortype")
        if err_header:
            mapped = _ERROR_STATUS_MAP.get(err_header.split(":", 1)[0].lower())
            if mapped is not None:
                return mapped
        if body:
            try:
                parsed = decode_json(body)
            except (SerializationException, msgspec.DecodeError, ValueError, TypeError):
                return None
            if isinstance(parsed, dict) and isinstance(parsed.get("__type"), str):
                kind = parsed["__type"].rsplit("#", 1)[-1].lower()
                return _ERROR_STATUS_MAP.get(kind)
        return None

    def _on_content_block(self, name: "str", data: "bytes", out: "list[ModelDelta]") -> "None":
        parsed = decode_json_object(data, _STREAM_ERROR)
        index = parsed.get("contentBlockIndex")
        if type(index) is not int:
            raise ProviderStreamError(_STREAM_ERROR)
        block = self._blocks.get(index)
        if block is None:
            block = _BedrockBlock()
            self._blocks[index] = block
        if block.finished:
            msg = "Bedrock sent a content event after closing the block"
            raise ProviderStreamError(msg)

        if name == "contentBlockStart":
            if block.has_started:
                msg = "Bedrock sent a duplicate contentBlockStart for the same index"
                raise ProviderStreamError(msg)
            block.has_started = True
            start = parsed.get("start")
            tool_use = start.get("toolUse") if isinstance(start, dict) else None
            block.tool = dict(tool_use) if isinstance(tool_use, dict) else None
        elif name == "contentBlockDelta":
            delta = parsed.get("delta")
            if not isinstance(delta, dict):
                raise ProviderStreamError(_STREAM_ERROR)
            self._on_block_delta(block, delta, out)
        elif name == "contentBlockStop":
            block.finished = True

    @staticmethod
    def _on_block_delta(block: "_BedrockBlock", delta: "dict[str, Any]", out: "list[ModelDelta]") -> "None":
        text = delta.get("text")
        if isinstance(text, str):
            block.text.append(text)
            if text:
                out.append(ModelDelta(event_type="delta", text=text))
            return
        if "toolUse" in delta and delta["toolUse"] is not None:
            tool = delta["toolUse"]
            if not isinstance(tool, dict) or not isinstance(tool.get("input"), str):
                raise ProviderStreamError(_STREAM_ERROR)
            block.arguments.append(tool["input"])
        if "reasoningContent" in delta and delta["reasoningContent"] is not None:
            reasoning = delta["reasoningContent"]
            if not isinstance(reasoning, dict):
                raise ProviderStreamError(_STREAM_ERROR)
            r_text = reasoning.get("text")
            if isinstance(r_text, str):
                block.reasoning.append(r_text)
                block.has_reasoning = True
            sig = reasoning.get("signature")
            if isinstance(sig, str) and sig:
                block.signature = (block.signature or "") + sig
            redacted = reasoning.get("redactedContent")
            if isinstance(redacted, str):
                try:
                    decoded = base64.b64decode(redacted, validate=True)
                except binascii.Error as exc:
                    raise ProviderStreamError(_STREAM_ERROR) from exc
                block.redacted.extend(decoded)
                block.has_redacted = True


def _extract_usage(raw_usage: "Any") -> "ProviderUsage | None":
    if not isinstance(raw_usage, dict):
        return None
    input_tokens = non_negative_int(raw_usage.get("inputTokens"))
    output_tokens = non_negative_int(raw_usage.get("outputTokens"))
    if input_tokens is None or output_tokens is None:
        return None
    cached = non_negative_int(raw_usage.get("cacheReadInputTokens"))
    cache_write = non_negative_int(raw_usage.get("cacheWriteInputTokens"))
    return ProviderUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached or None,
        cache_write_input_tokens=cache_write,
    )


def _bedrock_tool_result_block(res: "Any") -> "dict[str, Any]":
    if not res.call_id:
        msg = "Bedrock tool output requires a call ID"
        raise ValueError(msg)
    if res.is_error:
        return {
            "toolResult": {
                "toolUseId": res.call_id,
                "status": "error",
                "content": [{"json": {"error": res.error}}],
            }
        }
    if isinstance(res.content, dict):
        body: dict[str, Any] = {"json": res.content}
    elif isinstance(res.content, str) and res.content:
        body = {"text": res.content}
    else:
        body = {"json": {"result": res.content}}
    return {"toolResult": {"toolUseId": res.call_id, "content": [body]}}


def _is_trusted_aws_endpoint(endpoint_url: "str | None", region: "str | None") -> "bool":
    if endpoint_url is None:
        return True
    if not region:
        return False
    parsed = urlsplit(endpoint_url)
    hostname = (parsed.hostname or "").lower()
    region_lower = region.lower()
    allowed = {
        f"bedrock-runtime.{region_lower}.amazonaws.com",
        f"bedrock-runtime-fips.{region_lower}.amazonaws.com",
    }
    return parsed.scheme == "https" and hostname in allowed


async def _default_chain_credentials(session: "Any") -> "AwsCredentials | None":
    def resolve() -> "AwsCredentials | None":
        credentials = session.get_credentials()
        if credentials is None:
            return None
        frozen = credentials.get_frozen_credentials()
        return AwsCredentials(
            access_key_id=frozen.access_key,
            secret_access_key=frozen.secret_key,
            session_token=frozen.token,
        )

    return await anyio.to_thread.run_sync(resolve)
