"""Tests for MCP Prompts support (prompts/list and prompts/get)."""

import warnings
from collections.abc import Callable  # noqa: TC003
from typing import Any

import pytest
from litestar import Litestar, Request, Response, Router, get
from litestar.datastructures import Headers  # noqa: TC002
from litestar.di import NamedDependency  # noqa: TC002
from litestar.exceptions import ImproperlyConfiguredException, LitestarDeprecationWarning
from litestar.params import FromPath, FromQuery
from litestar.status_codes import HTTP_400_BAD_REQUEST, HTTP_500_INTERNAL_SERVER_ERROR
from litestar.testing import TestClient

from litestar_mcp import LitestarMCP, MCPConfig, PromptController, SkillController, _compat, mcp_prompt, prompt
from litestar_mcp.mcp.executor import MCPToolErrorResult, execute_handler
from litestar_mcp.mcp.registry import (
    PromptRegistration,
    Registry,
    ResourceTemplate,
    _normalize_prompt_result,
    render_prompt_entry,
)
from litestar_mcp.utils import get_mcp_metadata
from litestar_mcp.utils.handler_signature import _parse_docstring_args, extract_advertised_handler_arguments
from tests.unit.conftest import mcp_post


def _rpc(client: "TestClient[Any]", method: "str", params: "dict[str, Any] | None" = None) -> "dict[str, Any]":
    data: dict[str, Any] = mcp_post(client, method, params).json()
    return data


def _make_app_with_prompts(*prompt_fns: "Callable[..., Any]") -> "Litestar":
    """Create a Litestar app with MCP prompts registered."""
    plugin = LitestarMCP(config=MCPConfig(), prompts=list(prompt_fns))
    return Litestar(route_handlers=[], plugins=[plugin])


class TestMcpPromptDecorator:
    def test_stores_metadata(self) -> "None":
        @mcp_prompt(name="greet", description="Greet a user")
        def greet(name: "str") -> "str":
            return f"Hello {name}"

        metadata = get_mcp_metadata(greet)
        assert metadata is not None
        assert metadata["type"] == "prompt"
        assert metadata["name"] == "greet"
        assert metadata["description"] == "Greet a user"

    def test_stores_title(self) -> "None":
        @mcp_prompt(name="t", title="My Title")
        def fn() -> "str":
            return ""

        metadata = get_mcp_metadata(fn)
        assert metadata is not None
        assert metadata["title"] == "My Title"

    def test_stores_explicit_arguments(self) -> "None":
        args = [{"name": "code", "description": "The code", "required": True}]

        @mcp_prompt(name="review", arguments=args)
        def review(code: "str") -> "str":
            return code

        metadata = get_mcp_metadata(review)
        assert metadata is not None
        assert metadata["arguments"] == args

    def test_stores_icons(self) -> "None":
        icons = [{"src": "https://example.com/icon.svg", "mimeType": "image/svg+xml"}]

        @mcp_prompt(name="with_icons", icons=icons)
        def fn() -> "str":
            return ""

        metadata = get_mcp_metadata(fn)
        assert metadata is not None
        assert metadata["icons"] == icons

    def test_optional_fields_omitted_when_none(self) -> "None":
        @mcp_prompt(name="bare")
        def bare() -> "str":
            return ""

        metadata = get_mcp_metadata(bare)
        assert metadata is not None
        assert "title" not in metadata
        assert "description" not in metadata
        assert "arguments" not in metadata
        assert "icons" not in metadata


class TestPromptRegistration:
    def test_get_arguments_from_signature(self) -> "None":
        def fn(code: "str", style: "str" = "brief") -> "str":
            return ""

        reg = PromptRegistration(name="test", fn=fn)
        args = reg.get_arguments()
        assert len(args) == 2
        assert args[0] == {"name": "code", "required": True}
        assert args[1] == {"name": "style", "required": False}

    def test_get_arguments_with_docstring_descriptions(self) -> "None":
        def fn(code: "str", style: "str" = "brief") -> "str":
            """Review code.

            Args:
                code: The source code to review.
                style: Output style (brief or detailed).
            """
            return ""

        reg = PromptRegistration(name="test", fn=fn)
        args = reg.get_arguments()
        assert args[0]["description"] == "The source code to review."
        assert args[1]["description"] == "Output style (brief or detailed)."

    def test_get_arguments_explicit_overrides(self) -> "None":
        explicit = [{"name": "x", "description": "The X", "required": True}]
        reg = PromptRegistration(name="test", fn=lambda x: x, arguments=explicit)
        assert reg.get_arguments() == explicit

    def test_get_arguments_explicit_empty(self) -> "None":
        reg = PromptRegistration(name="test", fn=lambda: "", arguments=[])
        assert reg.get_arguments() == []

    def test_icons_stored(self) -> "None":
        icons = [{"src": "https://example.com/icon.png", "mimeType": "image/png"}]
        reg = PromptRegistration(name="test", fn=lambda: "", icons=icons)
        assert reg.icons == icons

    def test_post_init_raises_when_both_fn_and_handler(self) -> "None":
        with pytest.raises(ValueError, match="cannot have both"):
            PromptRegistration(name="x", fn=lambda: "", handler=lambda: "")  # type: ignore[arg-type]

    def test_post_init_raises_when_neither_fn_nor_handler(self) -> "None":
        with pytest.raises(ValueError, match="must have either"):
            PromptRegistration(name="x")

    def test_handler_with_no_params_returns_empty_arguments(self) -> "None":
        @get("/", sync_to_thread=False)
        def handler() -> "str":
            return ""

        reg = PromptRegistration(name="x", handler=handler)
        assert reg.get_arguments() == []

    def test_handler_arguments_introspected_from_signature_model(self) -> "None":
        """Handler-based prompts derive arguments from the handler's
        ``signature_model`` so ``prompts/list`` advertises the real shape
        instead of an empty list.
        """

        @get("/x", mcp_prompt="x_prompt", sync_to_thread=False)
        def x_handler(code: "FromQuery[str]", style: "FromQuery[str]" = "brief") -> "str":
            """Review handler.

            Args:
                code: The source code.
                style: Output style.
            """
            return ""

        plugin = LitestarMCP(config=MCPConfig())
        Litestar(route_handlers=[x_handler], plugins=[plugin])
        args = plugin.discovered_prompts["x_prompt"].get_arguments()
        names_required = [(a["name"], a.get("required")) for a in args]
        assert ("code", True) in names_required
        assert ("style", False) in names_required
        descriptions = {a["name"]: a.get("description") for a in args}
        assert descriptions["code"] == "The source code."
        assert descriptions["style"] == "Output style."

    def test_get_arguments_skips_var_positional_and_var_keyword(self) -> "None":
        def fn(a: "str", *args: "str", **kwargs: "str") -> "str":
            return ""

        reg = PromptRegistration(name="test", fn=fn)
        args = reg.get_arguments()
        names = [arg["name"] for arg in args]
        assert "a" in names
        assert "args" not in names
        assert "kwargs" not in names

    def test_handler_request_param_filtered_from_arguments(self) -> "None":
        """Litestar's magic-injected ``request`` must not leak into prompts/list."""

        @get("/with-request", mcp_prompt="needs_req")
        async def needs_req(text: "FromQuery[str]", request: "Request[Any, Any, Any]") -> "str":
            return text

        plugin = LitestarMCP(config=MCPConfig())
        Litestar(route_handlers=[needs_req], plugins=[plugin])
        args = plugin.discovered_prompts["needs_req"].get_arguments()
        names = [a["name"] for a in args]
        assert "text" in names
        assert "request" not in names, "magic-injected param leaked into MCP arg list"

    def test_handler_headers_param_filtered_from_arguments(self) -> "None":
        """``headers`` is a framework-injected name and must be filtered."""

        @get("/with-headers", mcp_prompt="needs_hdr")
        async def needs_hdr(text: "FromQuery[str]", headers: "Headers") -> "str":
            return text

        plugin = LitestarMCP(config=MCPConfig())
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message=r".*Parameter 'headers' declares 'Headers'.*",
                category=LitestarDeprecationWarning,
            )
            Litestar(route_handlers=[needs_hdr], plugins=[plugin])
        names = [a["name"] for a in plugin.discovered_prompts["needs_hdr"].get_arguments()]
        assert "headers" not in names

    def test_handler_di_dependency_filtered_from_arguments(self) -> "None":
        """Provide() dependencies must be excluded from prompts/list."""

        async def supply_secret() -> "str":
            return "shh"

        @get(
            "/with-di",
            mcp_prompt="needs_di",
            dependencies={"secret": _compat.make_provider(supply_secret, key="secret", scope="handler")},
        )
        async def needs_di(text: "FromQuery[str]", secret: "NamedDependency[str]") -> "str":
            return text

        plugin = LitestarMCP(config=MCPConfig())
        Litestar(route_handlers=[needs_di], plugins=[plugin])
        names = [a["name"] for a in plugin.discovered_prompts["needs_di"].get_arguments()]
        assert "text" in names
        assert "secret" not in names, "DI dependency leaked into advertised arguments"

    def test_introspect_handler_resolve_dependencies_failure_is_silent(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> "None":
        """resolve_handler_dependencies raising AttributeError omits only DI params without propagating."""

        @get("/broken-di", mcp_prompt="broken_di", sync_to_thread=False)
        def broken_di(topic: "FromQuery[str]") -> "str":
            return topic

        Litestar(route_handlers=[broken_di], plugins=[LitestarMCP(config=MCPConfig())])
        monkeypatch.setattr(
            _compat,
            "resolve_handler_dependencies",
            lambda _handler: (_ for _ in ()).throw(AttributeError("nope")),
        )
        assert extract_advertised_handler_arguments(broken_di) == [{"name": "topic", "required": True}]


class TestParseDocstringArgs:
    def test_google_style(self) -> "None":
        doc = """Do something.

        Args:
            x: First param.
            y: Second param.
        """
        result = _parse_docstring_args(doc)
        assert result == {"x": "First param.", "y": "Second param."}

    def test_multiline_description(self) -> "None":
        doc = """Do something.

        Args:
            code: The code to review. Can be
                multi-line description.
            style: Brief or detailed.
        """
        result = _parse_docstring_args(doc)
        assert result["code"] == "The code to review. Can be multi-line description."
        assert result["style"] == "Brief or detailed."

    def test_with_type_annotations(self) -> "None":
        doc = """Prompt.

        Args:
            name (str): User name.
            age (int): User age.
        """
        result = _parse_docstring_args(doc)
        assert result == {"name": "User name.", "age": "User age."}

    def test_empty_docstring(self) -> "None":
        assert _parse_docstring_args(None) == {}
        assert _parse_docstring_args("") == {}

    def test_no_args_section(self) -> "None":
        assert _parse_docstring_args("Just a description.") == {}

    def test_stops_at_next_section(self) -> "None":
        doc = """Prompt.

        Args:
            x: A param.

        Returns:
            Something.
        """
        result = _parse_docstring_args(doc)
        assert result == {"x": "A param."}
        assert "Returns" not in result

    def test_arguments_header(self) -> "None":
        doc = """Fn.

        Arguments:
            x: First.
        """
        assert _parse_docstring_args(doc) == {"x": "First."}

    def test_params_header(self) -> "None":
        doc = """Fn.

        Params:
            x: First.
        """
        assert _parse_docstring_args(doc) == {"x": "First."}

    def test_parameters_header(self) -> "None":
        doc = """Fn.

        Parameters:
            x: First.
        """
        assert _parse_docstring_args(doc) == {"x": "First."}

    def test_blank_line_between_params(self) -> "None":
        doc = """Fn.

        Args:
            x: First param.

            y: Second param.
        """
        result = _parse_docstring_args(doc)
        assert result == {"x": "First param.", "y": "Second param."}

    def test_stops_at_notes_section(self) -> "None":
        doc = """Fn.

        Args:
            x: A param.

        Notes:
            Some notes.
        """
        result = _parse_docstring_args(doc)
        assert result == {"x": "A param."}

    def test_continuation_line_with_colon_not_treated_as_param(self) -> "None":
        """I1 regression: a continuation line containing ``:`` (URL,
        ``Default: foo``, ``e.g.: bar``) must extend the current
        parameter's description, not introduce a phantom parameter.
        """
        doc = """Fn.

        Args:
            code: The code to review.
                Default: see config above.
                See also: https://example.com/docs
            style: Output style.
        """
        result = _parse_docstring_args(doc)
        assert result == {
            "code": ("The code to review. Default: see config above. See also: https://example.com/docs"),
            "style": "Output style.",
        }

    def test_empty_args_section(self) -> "None":
        """Args: header followed immediately by another section returns {}."""
        doc = """Fn.

        Args:

        Returns:
            Nothing.
        """
        assert _parse_docstring_args(doc) == {}

    def test_args_section_terminated_by_unindented_text(self) -> "None":
        """Unindented non-empty line ends the Args section."""
        doc = "Fn.\n\n        Args:\n            x: First.\nAfter args block.\n"
        assert _parse_docstring_args(doc) == {"x": "First."}

    def test_line_without_colon_appended_to_previous_param(self) -> "None":
        """Indented line w/o colon = continuation, not a new param."""
        doc = """Fn.

        Args:
            x: First param.
                additional notes without colon
        """
        assert _parse_docstring_args(doc) == {"x": "First param. additional notes without colon"}


# ---------------------------------------------------------------------------
# Registry tests
# ---------------------------------------------------------------------------


class TestRegistryPrompts:
    @pytest.fixture
    def registry(self) -> "Registry":
        return Registry()

    def test_register_prompt(self, registry: "Registry") -> "None":
        def my_prompt() -> "str":
            return "hello"

        registry.register_prompt("my_prompt", my_prompt, description="A prompt")
        assert "my_prompt" in registry.prompts
        assert registry.prompts["my_prompt"].name == "my_prompt"
        assert registry.prompts["my_prompt"].description == "A prompt"
        assert registry.prompts["my_prompt"].fn is my_prompt

    def test_register_prompt_falls_back_to_docstring(self, registry: "Registry") -> "None":
        def documented() -> "str":
            """Docstring description."""
            return ""

        registry.register_prompt("doc_prompt", documented)
        assert registry.prompts["doc_prompt"].description == "Docstring description."

    def test_register_prompt_handler(self, registry: "Registry") -> "None":
        @get("/", sync_to_thread=False)
        def handler() -> "dict[str, Any]":
            return {"messages": []}

        registry.register_prompt_handler("handler_prompt", handler, description="Handler prompt")
        assert "handler_prompt" in registry.prompts
        assert registry.prompts["handler_prompt"].handler is handler

    @pytest.mark.asyncio
    async def test_notify_prompts_list_changed(self, registry: "Registry") -> "None":
        from litestar_mcp.core.sse import SubscriptionManager

        subscription_manager = SubscriptionManager()
        registry.set_subscription_manager(subscription_manager)

        stream_id, stream = await subscription_manager.open("request-1", {"promptsListChanged": True})
        await anext(stream)

        await registry.notify_prompts_list_changed()

        data = await anext(stream)
        assert data["method"] == "notifications/prompts/list_changed"
        await subscription_manager.disconnect(stream_id)


# ---------------------------------------------------------------------------
# Result normalization tests
# ---------------------------------------------------------------------------


class TestNormalizePromptResult:
    def test_string_to_user_message(self) -> "None":
        result = _normalize_prompt_result("hello")
        assert result == [{"role": "user", "content": {"type": "text", "text": "hello"}}]

    def test_dict_wraps_in_list(self) -> "None":
        msg = {"role": "assistant", "content": {"type": "text", "text": "hi"}}
        assert _normalize_prompt_result(msg) == [msg]

    def test_dict_missing_keys_coerced(self) -> "None":
        result = _normalize_prompt_result({"text": "raw"})
        assert result == [{"role": "user", "content": {"type": "text", "text": "{'text': 'raw'}"}}]

    def test_list_passes_through(self) -> "None":
        msgs = [
            {"role": "user", "content": {"type": "text", "text": "q"}},
            {"role": "assistant", "content": {"type": "text", "text": "a"}},
        ]
        assert _normalize_prompt_result(msgs) == msgs

    def test_list_with_malformed_dict_coerced(self) -> "None":
        result = _normalize_prompt_result([{"text": "no role or content"}])
        assert result == [{"role": "user", "content": {"type": "text", "text": "{'text': 'no role or content'}"}}]

    def test_other_types_stringified(self) -> "None":
        result = _normalize_prompt_result(42)
        assert result == [{"role": "user", "content": {"type": "text", "text": "42"}}]

    def test_image_content_block_passes_through(self) -> "None":
        """Per MCP spec a message w/ image content survives normalization."""
        msg = {
            "role": "user",
            "content": {"type": "image", "data": "Zg==", "mimeType": "image/png"},
        }
        assert _normalize_prompt_result(msg) == [msg]

    def test_audio_content_block_passes_through(self) -> "None":
        msg = {
            "role": "user",
            "content": {"type": "audio", "data": "Zg==", "mimeType": "audio/wav"},
        }
        assert _normalize_prompt_result(msg) == [msg]

    def test_resource_link_content_block_passes_through(self) -> "None":
        msg = {
            "role": "user",
            "content": {"type": "resource_link", "uri": "file://x", "name": "x"},
        }
        assert _normalize_prompt_result(msg) == [msg]

    def test_resource_content_block_passes_through(self) -> "None":
        msg = {
            "role": "user",
            "content": {"type": "resource", "resource": {"uri": "file://x", "text": "y"}},
        }
        assert _normalize_prompt_result(msg) == [msg]

    def test_unwrapped_image_block_wrapped_in_user_envelope(self) -> "None":
        """Bare content block without role wrapped in user-role envelope."""
        block = {"type": "image", "data": "Zg==", "mimeType": "image/png"}
        result = _normalize_prompt_result(block)
        assert result == [{"role": "user", "content": block}]

    def test_image_missing_required_key_falls_back_to_string(self) -> "None":
        """Image block missing 'data' is malformed → stringified fallback."""
        block = {"type": "image", "mimeType": "image/png"}
        result = _normalize_prompt_result(block)
        assert result[0]["content"]["type"] == "text"
        assert "image" in result[0]["content"]["text"]

    def test_content_list_inside_message_preserved(self) -> "None":
        """A list of content blocks under message.content is not flattened."""
        blocks = [
            {"type": "text", "text": "hi"},
            {"type": "image", "data": "Zg==", "mimeType": "image/png"},
        ]
        msg = {"role": "user", "content": blocks}
        assert _normalize_prompt_result(msg) == [msg]


# ---------------------------------------------------------------------------
# Plugin registration tests
# ---------------------------------------------------------------------------


class TestPluginPromptRegistration:
    def test_registers_decorated_prompts(self) -> "None":
        @mcp_prompt(name="test_prompt", description="Test")
        def my_prompt(x: "str") -> "str":
            return x

        plugin = LitestarMCP(prompts=[my_prompt])
        assert "test_prompt" in plugin.discovered_prompts

    def test_rejects_undecorated_functions(self) -> "None":
        def not_a_prompt() -> "str":
            return ""

        with pytest.raises(ValueError, match="not decorated with @mcp_prompt"):
            LitestarMCP(prompts=[not_a_prompt])


# ---------------------------------------------------------------------------
# Integration: prompts/list and prompts/get via JSON-RPC
# ---------------------------------------------------------------------------


class TestPromptsListRPC:
    def test_empty_prompts_list(self) -> "None":
        app = _make_app_with_prompts()
        with TestClient(app) as client:
            data = _rpc(client, "prompts/list")
            assert data["result"]["prompts"] == []

    def test_lists_registered_prompts(self) -> "None":
        @mcp_prompt(name="summarize", title="Summarize", description="Summarize text")
        def summarize(text: "str") -> "str":
            return f"Summary of: {text}"

        app = _make_app_with_prompts(summarize)
        with TestClient(app) as client:
            data = _rpc(client, "prompts/list")
            prompts = data["result"]["prompts"]
            assert len(prompts) == 1
            assert prompts[0]["name"] == "summarize"
            assert prompts[0]["title"] == "Summarize"
            assert prompts[0]["description"] == "Summarize text"
            assert prompts[0]["arguments"] == [{"name": "text", "required": True}]

    def test_lists_prompt_with_icons_in_meta(self) -> "None":
        icons = [{"src": "https://example.com/icon.svg", "mimeType": "image/svg+xml", "sizes": ["any"]}]

        @mcp_prompt(name="fancy", description="Fancy prompt", icons=icons)
        def fancy() -> "str":
            return ""

        app = _make_app_with_prompts(fancy)
        with TestClient(app) as client:
            data = _rpc(client, "prompts/list")
            prompt = data["result"]["prompts"][0]
            assert prompt["icons"] == icons
            assert "_meta" not in prompt, "icons belong at top level per MCP Icons mixin, not in _meta"

    def test_lists_prompt_with_docstring_arg_descriptions(self) -> "None":
        @mcp_prompt(name="documented")
        def documented(code: "str", lang: "str" = "python") -> "str":
            """Review code.

            Args:
                code: The source code to review.
                lang: Programming language.
            """
            return code

        app = _make_app_with_prompts(documented)
        with TestClient(app) as client:
            data = _rpc(client, "prompts/list")
            args = data["result"]["prompts"][0]["arguments"]
            assert args[0]["name"] == "code"
            assert args[0]["description"] == "The source code to review."
            assert args[1]["name"] == "lang"
            assert args[1]["description"] == "Programming language."

    def test_lists_multiple_prompts(self) -> "None":
        @mcp_prompt(name="prompt_a")
        def a() -> "str":
            return ""

        @mcp_prompt(name="prompt_b")
        def b(x: "str" = "default") -> "str":
            return x

        app = _make_app_with_prompts(a, b)
        with TestClient(app) as client:
            data = _rpc(client, "prompts/list")
            names = [p["name"] for p in data["result"]["prompts"]]
            assert "prompt_a" in names
            assert "prompt_b" in names


class TestPromptsGetRPC:
    def test_get_sync_prompt(self) -> "None":
        @mcp_prompt(name="greet", description="Greet someone")
        def greet(name: "str") -> "str":
            return f"Hello, {name}!"

        app = _make_app_with_prompts(greet)
        with TestClient(app) as client:
            data = _rpc(
                client,
                "prompts/get",
                params={"name": "greet", "arguments": {"name": "World"}},
            )
            result = data["result"]
            assert result["description"] == "Greet someone"
            assert len(result["messages"]) == 1
            assert result["messages"][0]["role"] == "user"
            assert result["messages"][0]["content"]["text"] == "Hello, World!"

    def test_get_async_prompt(self) -> "None":
        @mcp_prompt(name="async_greet")
        async def async_greet(name: "str") -> "str":
            return f"Async hello, {name}!"

        app = _make_app_with_prompts(async_greet)
        with TestClient(app) as client:
            data = _rpc(
                client,
                "prompts/get",
                params={"name": "async_greet", "arguments": {"name": "Bob"}},
            )
            assert data["result"]["messages"][0]["content"]["text"] == "Async hello, Bob!"

    def test_get_prompt_returns_messages_list(self) -> "None":
        @mcp_prompt(name="multi_msg")
        def multi() -> "list[Any]":
            return [
                {"role": "user", "content": {"type": "text", "text": "Question"}},
                {"role": "assistant", "content": {"type": "text", "text": "Answer"}},
            ]

        app = _make_app_with_prompts(multi)
        with TestClient(app) as client:
            data = _rpc(client, "prompts/get", params={"name": "multi_msg"})
            messages = data["result"]["messages"]
            assert len(messages) == 2
            assert messages[0]["role"] == "user"
            assert messages[1]["role"] == "assistant"

    def test_get_nonexistent_prompt_error(self) -> "None":
        app = _make_app_with_prompts()
        with TestClient(app) as client:
            data = _rpc(client, "prompts/get", params={"name": "nonexistent"})
            assert "error" in data
            assert data["error"]["code"] == -32602

    def test_get_prompt_missing_name_error(self) -> "None":
        app = _make_app_with_prompts()
        with TestClient(app) as client:
            data = _rpc(client, "prompts/get", params={})
            assert "error" in data
            assert data["error"]["code"] == -32020

    def test_get_prompt_arguments_must_be_object(self) -> "None":
        @mcp_prompt(name="typed")
        def typed(name: "str") -> "str":
            return name

        app = _make_app_with_prompts(typed)
        with TestClient(app) as client:
            data = _rpc(
                client,
                "prompts/get",
                params={"name": "typed", "arguments": []},
            )
            assert "error" in data
            assert data["error"]["code"] == -32602

    def test_get_prompt_rejects_non_string_argument_values(self) -> "None":
        @mcp_prompt(name="typed")
        def typed(name: "str") -> "str":
            return name

        app = _make_app_with_prompts(typed)
        with TestClient(app) as client:
            data = _rpc(
                client,
                "prompts/get",
                params={"name": "typed", "arguments": {"name": 42}},
            )
            assert "error" in data
            assert data["error"]["code"] == -32602
            assert "must be a string" in data["error"]["message"]

    def test_get_prompt_invalid_arguments_error(self) -> "None":
        @mcp_prompt(name="strict")
        def strict(required_arg: "str") -> "str":
            return required_arg

        app = _make_app_with_prompts(strict)
        with TestClient(app) as client:
            data = _rpc(
                client,
                "prompts/get",
                params={"name": "strict", "arguments": {"wrong_arg": "val"}},
            )
            assert "error" in data


# ---------------------------------------------------------------------------
# Capability advertisement
# ---------------------------------------------------------------------------


class TestPromptsCapability:
    def test_server_discover_advertises_prompts_when_registered(self) -> "None":
        @mcp_prompt(name="any_prompt")
        def any_prompt() -> "str":
            return ""

        app = _make_app_with_prompts(any_prompt)
        with TestClient(app) as client:
            data = _rpc(client, "server/discover")
            capabilities = data["result"]["capabilities"]
            assert "prompts" in capabilities
            assert capabilities["prompts"]["listChanged"] is True

    def test_server_discover_omits_prompts_capability_when_none_registered(self) -> "None":
        """Per MCP spec, only advertise capabilities the server provides."""
        app = _make_app_with_prompts()
        with TestClient(app) as client:
            data = _rpc(client, "server/discover")
            assert "prompts" not in data["result"]["capabilities"]


# ---------------------------------------------------------------------------
# Handler-based prompt discovery via opt key
# ---------------------------------------------------------------------------


class TestHandlerBasedPromptDiscovery:
    def test_opt_key_prompt_discovered(self) -> "None":
        @get("/review", mcp_prompt="code_review", mcp_prompt_description="Review code")
        async def review_handler(code: "FromQuery[str]") -> "dict[str, Any]":
            return {"messages": [{"role": "user", "content": {"type": "text", "text": f"Review: {code}"}}]}

        plugin = LitestarMCP(config=MCPConfig())
        Litestar(route_handlers=[review_handler], plugins=[plugin])
        assert "code_review" in plugin.discovered_prompts

    def test_handler_prompt_get_e2e_dict_response(self) -> "None":
        """Handler returns {"messages": ...} — passed through directly."""

        @get("/greet-handler", mcp_prompt="handler_greet", mcp_prompt_description="Handler greet")
        async def greet_handler() -> "dict[str, Any]":
            return {"messages": [{"role": "assistant", "content": {"type": "text", "text": "Handler says hi"}}]}

        plugin = LitestarMCP(config=MCPConfig())
        app = Litestar(route_handlers=[greet_handler], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(
                client,
                "prompts/get",
                params={"name": "handler_greet"},
            )
            result = data["result"]
            assert result["description"] == "Handler greet"
            assert len(result["messages"]) == 1
            assert result["messages"][0]["role"] == "assistant"
            assert result["messages"][0]["content"]["text"] == "Handler says hi"

    def test_handler_prompt_get_e2e_normalized_response(self) -> "None":
        """Handler returns dict without 'messages' key — normalized via _normalize_prompt_result."""

        @get("/raw-handler", mcp_prompt="raw_prompt", mcp_prompt_description="Raw prompt")
        async def raw_handler() -> "dict[str, Any]":
            return {"role": "user", "content": {"type": "text", "text": "Normalized"}}

        plugin = LitestarMCP(config=MCPConfig())
        app = Litestar(route_handlers=[raw_handler], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(
                client,
                "prompts/get",
                params={"name": "raw_prompt"},
            )
            result = data["result"]
            assert result["description"] == "Raw prompt"
            assert result["messages"] == [{"role": "user", "content": {"type": "text", "text": "Normalized"}}]

    def test_handler_prompt_missing_required_arg_returns_invalid_params(self) -> "None":
        """MCP spec: missing a required prompt argument MUST surface as INVALID_PARAMS."""

        @get("/needs-code", mcp_prompt="needs_code", mcp_prompt_description="Needs code")
        async def needs_code(code: "FromQuery[str]") -> "dict[str, Any]":
            return {"messages": [{"role": "user", "content": {"type": "text", "text": code}}]}

        plugin = LitestarMCP(config=MCPConfig())
        app = Litestar(route_handlers=[needs_code], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(client, "prompts/get", params={"name": "needs_code", "arguments": {}})
            assert "error" in data
            assert data["error"]["code"] == -32602
            assert "code" in data["error"]["message"]

    def test_handler_prompt_unknown_arg_returns_invalid_params(self) -> "None":
        """Unknown prompt argument names MUST surface as INVALID_PARAMS."""

        @get("/typed-handler", mcp_prompt="typed_handler", mcp_prompt_description="Typed handler")
        async def typed_handler(name: "FromQuery[str]") -> "dict[str, Any]":
            return {"messages": [{"role": "user", "content": {"type": "text", "text": name}}]}

        plugin = LitestarMCP(config=MCPConfig())
        app = Litestar(route_handlers=[typed_handler], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(
                client,
                "prompts/get",
                params={"name": "typed_handler", "arguments": {"name": "x", "wrong": "y"}},
            )
            assert "error" in data
            assert data["error"]["code"] == -32602
            assert "wrong" in data["error"]["message"]


# ---------------------------------------------------------------------------
# Spec coverage: _meta echo on prompts/get
# ---------------------------------------------------------------------------


class TestPromptsGetMetaEcho:
    def test_handler_prompt_meta_passthrough(self) -> "None":
        """Handler-set _meta on the prompt result is preserved on the wire.

        MCP spec allows servers to attach ``_meta`` to ``GetPromptResult``;
        when a prompt handler explicitly returns it, the route layer must
        not strip it.
        """

        @get("/meta-handler", mcp_prompt="meta_prompt", mcp_prompt_description="Meta prompt")
        async def meta_handler() -> "dict[str, Any]":
            return {
                "messages": [{"role": "user", "content": {"type": "text", "text": "hi"}}],
                "_meta": {"trace_id": "abc-123"},
            }

        plugin = LitestarMCP(config=MCPConfig())
        app = Litestar(route_handlers=[meta_handler], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(client, "prompts/get", params={"name": "meta_prompt"})
            result = data["result"]
            assert result["_meta"]["trace_id"] == "abc-123"
            assert "io.modelcontextprotocol/serverInfo" in result["_meta"]


# ---------------------------------------------------------------------------
# Opt-key parity: title / arguments / icons
# ---------------------------------------------------------------------------


class TestHandlerPromptOptKeys:
    def test_opt_keys_carry_title_arguments_icons(self) -> "None":
        explicit_args = [{"name": "topic", "description": "Topic to summarise", "required": True}]
        icons = [{"src": "https://example.com/icon.svg", "mimeType": "image/svg+xml"}]

        @get(
            "/summarise",
            mcp_prompt="opt_summarise",
            mcp_prompt_title="Summarise",
            mcp_prompt_description="Summarise a topic",
            mcp_prompt_arguments=explicit_args,
            mcp_prompt_icons=icons,
        )
        async def summarise(topic: "FromQuery[str]") -> "dict[str, Any]":
            return {"messages": [{"role": "user", "content": {"type": "text", "text": topic}}]}

        plugin = LitestarMCP(config=MCPConfig())
        app = Litestar(route_handlers=[summarise], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(client, "prompts/list")
            entry = next(p for p in data["result"]["prompts"] if p["name"] == "opt_summarise")
            assert entry["title"] == "Summarise"
            assert entry["arguments"] == explicit_args
            assert entry["icons"] == icons


# ---------------------------------------------------------------------------
# Spec coverage: PromptArgument.title pass-through (BaseMetadata mixin)
# ---------------------------------------------------------------------------


class TestPromptArgumentTitle:
    def test_explicit_argument_title_passes_through(self) -> "None":
        """Per MCP spec, ``PromptArgument`` carries an optional ``title`` from
        the ``BaseMetadata`` mixin. It cannot be derived from a function
        signature; explicit ``arguments=[...]`` carries it through verbatim.
        """
        explicit = [
            {"name": "code", "title": "Source Code", "description": "The code", "required": True},
        ]

        @mcp_prompt(name="titled", arguments=explicit)
        def titled(code: "str") -> "str":
            return code

        app = _make_app_with_prompts(titled)
        with TestClient(app) as client:
            data = _rpc(client, "prompts/list")
            entry = next(p for p in data["result"]["prompts"] if p["name"] == "titled")
            assert entry["arguments"] == explicit
            assert entry["arguments"][0]["title"] == "Source Code"


# ---------------------------------------------------------------------------
# Error-mapping coverage: handler 4xx vs 5xx, fn exception INTERNAL_ERROR
# ---------------------------------------------------------------------------


class TestPromptErrorMapping:
    def test_standalone_fn_exception_maps_to_internal_error(self) -> "None":
        """Plain exceptions inside a standalone prompt fn surface as -32603."""

        @mcp_prompt(name="boom")
        def boom() -> "str":
            msg = "kaboom"
            raise RuntimeError(msg)

        app = _make_app_with_prompts(boom)
        with TestClient(app) as client:
            data = _rpc(client, "prompts/get", params={"name": "boom"})
            assert "error" in data
            assert data["error"]["code"] == -32603
            assert data["error"]["message"] == "Prompt execution failed"
            assert "detail" not in data["error"]["data"]
            assert "kaboom" not in str(data["error"])
            assert data["error"]["data"]["error"] == "RuntimeError"

    def test_handler_4xx_maps_to_internal_error(self) -> "None":
        """Handler execution failures surface as -32603 with structured data."""

        @get("/bad-handler", mcp_prompt="bad_4xx", mcp_prompt_description="Bad handler")
        async def bad_handler() -> "Response[dict[str, str]]":
            return Response(content={"error": "bad input"}, status_code=HTTP_400_BAD_REQUEST)

        plugin = LitestarMCP(config=MCPConfig())
        app = Litestar(route_handlers=[bad_handler], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(client, "prompts/get", params={"name": "bad_4xx"})
            assert "error" in data
            assert data["error"]["code"] == -32603
            assert data["error"]["data"] == {"statusCode": 400, "content": {"error": "bad input"}}

    def test_handler_5xx_maps_to_internal_error(self) -> "None":
        """Handler returning a 5xx Response surfaces as -32603 (INTERNAL_ERROR)."""

        @get("/boom-handler", mcp_prompt="bad_5xx", mcp_prompt_description="Boom handler")
        async def boom_handler() -> "Response[dict[str, str]]":
            return Response(content={"error": "boom"}, status_code=HTTP_500_INTERNAL_SERVER_ERROR)

        plugin = LitestarMCP(config=MCPConfig())
        app = Litestar(route_handlers=[boom_handler], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(client, "prompts/get", params={"name": "bad_5xx"})
            assert "error" in data
            assert data["error"]["code"] == -32603


class TestPromptFiltering:
    def test_handler_prompt_excluded_by_operations_hidden_from_list(self) -> "None":
        @get("/secret", mcp_prompt="secret_prompt", mcp_prompt_description="Secret")
        async def secret() -> "dict[str, Any]":
            return {"messages": [{"role": "user", "content": {"type": "text", "text": "x"}}]}

        plugin = LitestarMCP(config=MCPConfig(exclude_operations=["secret_prompt"]))
        app = Litestar(route_handlers=[secret], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(client, "prompts/list")
            names = [p["name"] for p in data["result"]["prompts"]]
            assert "secret_prompt" not in names

    def test_handler_prompt_excluded_by_operations_returns_invalid_params(self) -> "None":
        @get("/secret-get", mcp_prompt="secret_get", mcp_prompt_description="Secret")
        async def secret_get() -> "dict[str, Any]":
            return {"messages": [{"role": "user", "content": {"type": "text", "text": "x"}}]}

        plugin = LitestarMCP(config=MCPConfig(exclude_operations=["secret_get"]))
        app = Litestar(route_handlers=[secret_get], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(client, "prompts/get", params={"name": "secret_get"})
            assert "error" in data
            assert data["error"]["code"] == -32602
            assert "not found" in data["error"]["message"].lower()

    def test_handler_prompt_excluded_by_tags(self) -> "None":
        @get("/tagged", mcp_prompt="tagged_prompt", mcp_prompt_description="Tagged", tags=["internal"])
        async def tagged() -> "dict[str, Any]":
            return {"messages": [{"role": "user", "content": {"type": "text", "text": "x"}}]}

        plugin = LitestarMCP(config=MCPConfig(exclude_tags=["internal"]))
        app = Litestar(route_handlers=[tagged], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(client, "prompts/list")
            names = [p["name"] for p in data["result"]["prompts"]]
            assert "tagged_prompt" not in names

    def test_standalone_prompt_excluded_by_operations(self) -> "None":
        """fn-based prompts are subject to name-based filters too."""

        @mcp_prompt(name="hidden_fn")
        def hidden_fn() -> "str":
            return ""

        plugin = LitestarMCP(
            config=MCPConfig(exclude_operations=["hidden_fn"]),
            prompts=[hidden_fn],
        )
        app = Litestar(route_handlers=[], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(client, "prompts/list")
            assert data["result"]["prompts"] == []
            data = _rpc(client, "prompts/get", params={"name": "hidden_fn"})
            assert "error" in data
            assert data["error"]["code"] == -32602


# ---------------------------------------------------------------------------
# Manifest (.well-known/mcp-server.json) capability + filter parity with
# the JSON-RPC prompts/list responses.
# ---------------------------------------------------------------------------


class TestPromptsManifest:
    def test_removed_manifest_is_not_generated_without_prompts(self) -> "None":
        app = _make_app_with_prompts()
        with TestClient(app) as client:
            assert client.get("/.well-known/mcp-server.json").status_code == 404

    def test_removed_manifest_is_not_generated_with_prompts(self) -> "None":
        @mcp_prompt(name="hello")
        def hello() -> "str":
            return ""

        app = _make_app_with_prompts(hello)
        with TestClient(app) as client:
            assert client.get("/.well-known/mcp-server.json").status_code == 404

    def test_removed_manifest_stays_absent_with_filters(self) -> "None":

        @mcp_prompt(name="hidden")
        def hidden() -> "str":
            return ""

        plugin = LitestarMCP(
            config=MCPConfig(exclude_operations=["hidden"]),
            prompts=[hidden],
        )
        app = Litestar(route_handlers=[], plugins=[plugin])
        with TestClient(app) as client:
            assert client.get("/.well-known/mcp-server.json").status_code == 404


class TestCaptureAsgiResponseStatusZero:
    """Ensure a response ASGI app exiting without http.response.start fails as a 500 MCPToolErrorResult."""

    @pytest.mark.asyncio
    async def test_asgi_app_without_response_start_classified_as_500(self) -> "None":
        class SilentResponse(Response[None]):
            def to_asgi_response(self, *args: "Any", **kwargs: "Any") -> "Any":
                async def _silent_asgi(scope: "Any", receive: "Any", send: "Any") -> "None":
                    return

                return _silent_asgi

        @get("/silent-prompt")
        async def silent_handler() -> "Response[None]":
            return SilentResponse(content=None)

        app = Litestar(route_handlers=[silent_handler])
        with pytest.raises(MCPToolErrorResult) as exc_info:
            await execute_handler(silent_handler, app, {})
        assert exc_info.value.status_code == 500
        assert isinstance(exc_info.value.content, dict)
        assert "without sending" in exc_info.value.content["error"].lower()


class TestPromptHandlerErrorCodeMapping:
    """Prompt handler execution errors map by primitive, not raw HTTP status.

    Error contract (GH #48): prompt handler execution errors map to the
    primitive-level code (-32603 INTERNAL_ERROR) regardless of the handler's
    HTTP status; the status is preserved only in ``data.statusCode``. The same
    contract is enforced for resources in ``test_mcp_error_mapping.py``.
    """

    @pytest.mark.parametrize("status_code", [401, 403, 404, 409])
    def test_non_validation_4xx_maps_to_internal_error(self, status_code: "int") -> "None":
        @get(
            f"/handler-{status_code}",
            mcp_prompt=f"prompt_{status_code}",
            mcp_prompt_description="Handler that returns a non-validation 4xx",
        )
        async def handler() -> "Response[dict[str, Any]]":
            return Response({"error": "no"}, status_code=status_code)

        plugin = LitestarMCP(config=MCPConfig())
        app = Litestar(route_handlers=[handler], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(client, "prompts/get", params={"name": f"prompt_{status_code}"})
            assert "error" in data
            assert data["error"]["code"] == -32603, f"{status_code} must map to INTERNAL_ERROR, not INVALID_PARAMS"

    @pytest.mark.parametrize("status_code", [400, 422])
    def test_handler_validation_4xx_maps_to_internal_error(self, status_code: "int") -> "None":
        @get(
            f"/validation-{status_code}",
            mcp_prompt=f"prompt_v{status_code}",
            mcp_prompt_description="Handler that returns a validation 4xx",
        )
        async def handler() -> "Response[dict[str, Any]]":
            return Response({"error": "bad input"}, status_code=status_code)

        plugin = LitestarMCP(config=MCPConfig())
        app = Litestar(route_handlers=[handler], plugins=[plugin])
        with TestClient(app) as client:
            data = _rpc(client, "prompts/get", params={"name": f"prompt_v{status_code}"})
            assert "error" in data
            assert data["error"]["code"] == -32603, f"{status_code} must map to INTERNAL_ERROR"
            assert data["error"]["data"] == {"statusCode": status_code, "content": {"error": "bad input"}}


def test_litestar_mcp_accepts_prompt_and_skill_controller_instances_and_prompt_decorator() -> "None":
    """LitestarMCP accepts PromptController/SkillController instances and @prompt functions in prompts=[...]."""

    class OpsPrompts(PromptController):
        path = "/ops-prompts"
        prefix = "ops"
        instructions = "Follow ops runbook."

        @prompt(name="triage", description="Triage an incident.")
        async def triage(self, service: "str") -> "str":
            return f"Triage {service}"

    class DocsSkills(SkillController):
        path = "/docs-skills"
        prefix = "docs"

        def __init__(self, label: "str" = "Lookup") -> "None":
            super().__init__()
            self.label = label

        @prompt(name="lookup", description="Lookup docs.")
        async def lookup(self, topic: "str") -> "str":
            return f"{self.label} {topic}"

    @prompt(name="standalone_review", title="Standalone Review", description="Review a diff.")
    async def standalone_review(diff: "str") -> "str":
        return f"Reviewing: {diff}"

    plugin = LitestarMCP(
        config=MCPConfig(
            auth={"policy": "required"},
            route_opt={"custom_flag": True},
            prompt_controllers=[OpsPrompts()],
            skill_controllers=[DocsSkills(label="Search")],
        ),
        prompts=[standalone_review],
    )
    app = Litestar(route_handlers=[], plugins=[plugin])
    mcp_route = next(route for route in app.routes if route.path == "/mcp")
    mcp_handler = next(iter(getattr(mcp_route, "route_handlers", ())))
    assert mcp_handler.opt["auth"] == {"policy": "required"}
    assert mcp_handler.opt["custom_flag"] is True
    with TestClient(app) as client:
        assert "ops/triage" in plugin.discovered_prompts
        assert "docs/lookup" in plugin.discovered_prompts
        assert "standalone_review" in plugin.discovered_prompts
        reg = plugin.discovered_prompts["standalone_review"]
        assert [arg["name"] for arg in reg.get_arguments()] == ["diff"]

        triage_data = _rpc(client, "prompts/get", params={"name": "ops/triage", "arguments": {"service": "payments"}})
        triage_text = triage_data["result"]["messages"][0]["content"]["text"]
        assert "Follow ops runbook." in triage_text
        assert "Triage payments" in triage_text

        lookup_data = _rpc(client, "prompts/get", params={"name": "docs/lookup", "arguments": {"topic": "routing"}})
        lookup_text = lookup_data["result"]["messages"][0]["content"]["text"]
        assert lookup_text == "Search routing"

        review_data = _rpc(client, "prompts/get", params={"name": "standalone_review", "arguments": {"diff": "+1"}})
        review_text = review_data["result"]["messages"][0]["content"]["text"]
        assert review_text == "Reviewing: +1"


@pytest.mark.parametrize("field_name", ["prompt_controllers", "skill_controllers"])
def test_litestar_mcp_rejects_invalid_controller_entry(field_name: "str") -> "None":
    """Invalid entries in prompt_controllers or skill_controllers raise ImproperlyConfiguredException."""
    kwargs: dict[str, Any] = {field_name: ["not_a_controller"]}
    with pytest.raises(ImproperlyConfiguredException, match="PromptController"):
        LitestarMCP(config=MCPConfig(**kwargs))


def test_prompt_meta_emits_across_controller_route_and_standalone_surfaces() -> None:
    class TriagePrompts(PromptController):
        path = "/triage-prompts"
        prefix = "ops"

        @prompt(name="triage", title="Triage", description="Triage incident.", meta={"ui": {"surface": "panel"}})
        async def triage(self, service: str) -> str:
            return f"Triage {service}"

        @prompt(name="bare", title="   ", description="Bare prompt.", icons=[], meta={})
        async def bare(self) -> str:
            return "bare"

    @mcp_prompt(name="gold", description="Gold tier.", meta={"tier": "gold"})
    def gold() -> str:
        return "gold"

    @get(
        "/route-prompt",
        mcp_prompt="route_p",
        mcp_prompt_title="Route P",
        mcp_prompt_meta={"source": "route"},
        sync_to_thread=False,
    )
    def route_p() -> dict[str, Any]:
        return {"messages": [{"role": "user", "content": {"type": "text", "text": "hi"}}]}

    plugin = LitestarMCP(
        config=MCPConfig(prompt_controllers=[TriagePrompts]),
        prompts=[gold],
    )
    app = Litestar(route_handlers=[route_p], plugins=[plugin])
    with TestClient(app) as client:
        listed = {item["name"]: item for item in _rpc(client, "prompts/list")["result"]["prompts"]}

    assert listed["ops/triage"]["title"] == "Triage"
    assert listed["ops/triage"]["_meta"] == {"ui": {"surface": "panel"}}
    assert listed["gold"]["_meta"] == {"tier": "gold"}
    assert "title" not in listed["gold"]
    assert "icons" not in listed["gold"]
    assert listed["route_p"]["title"] == "Route P"
    assert listed["route_p"]["_meta"] == {"source": "route"}
    assert "title" not in listed["ops/bare"]
    assert "icons" not in listed["ops/bare"]
    assert "_meta" not in listed["ops/bare"]


@pytest.mark.parametrize(
    ("raw_title", "raw_icons", "raw_meta", "exp_title", "exp_icons", "exp_meta"),
    [
        (None, None, None, None, None, None),
        ("   ", [], {}, None, None, None),
        (
            "  Heading  ",
            [{"src": "https://example.com/a.svg"}],
            {"tier": "pro"},
            "Heading",
            [{"src": "https://example.com/a.svg"}],
            {"tier": "pro"},
        ),
    ],
    ids=["all_none", "empty_normalized", "populated"],
)
def test_prompt_registration_and_resource_template_normalize_and_hash(
    raw_title: str | None,
    raw_icons: list[dict[str, Any]] | None,
    raw_meta: dict[str, Any] | None,
    exp_title: str | None,
    exp_icons: list[dict[str, Any]] | None,
    exp_meta: dict[str, Any] | None,
) -> None:
    @get("/tpl/{slug:str}", sync_to_thread=False)
    def sample_handler(slug: FromPath[str]) -> str:
        return slug

    icons_in = [dict(item) for item in raw_icons] if raw_icons is not None else None
    meta_in = dict(raw_meta) if raw_meta is not None else None
    reg = PromptRegistration(
        name="p",
        handler=sample_handler,
        title=raw_title,
        icons=icons_in,
        meta=meta_in,
    )
    tpl = ResourceTemplate(
        name="r",
        template="ui://demo/{slug}.html",
        handler=sample_handler,
        title=raw_title,
        icons=icons_in,
        meta=meta_in,
    )
    if icons_in is not None:
        icons_in.append({"src": "https://example.com/mutated.svg"})
    if meta_in is not None:
        meta_in["mutated"] = True

    assert reg.title == exp_title
    assert reg.icons == exp_icons
    assert reg.meta == exp_meta
    assert tpl.title == exp_title
    assert tpl.icons == exp_icons
    assert tpl.meta == exp_meta
    assert len({reg}) == 1
    assert len({tpl}) == 1

    registry = Registry()
    registry.register_prompt("p", sample_handler, title=raw_title, icons=raw_icons, meta=raw_meta)
    registry.register_resource_template(
        "r",
        sample_handler,
        "ui://demo/{slug}.html",
        title=raw_title,
        icons=raw_icons,
        meta=raw_meta,
    )
    assert registry.prompts["p"].meta == exp_meta
    assert registry.templates["r"].title == exp_title
    assert registry.templates["r"].icons == exp_icons
    assert registry.templates["r"].meta == exp_meta


@pytest.mark.parametrize(
    ("reg_kwargs", "handler_opt", "expected_fields", "absent_fields"),
    [
        (
            {
                "title": "Reg Title",
                "icons": [{"src": "https://example.com/reg.svg"}],
                "meta": {"a": 1, "b": 2},
            },
            {
                "mcp_prompt_title": "  Opt Title  ",
                "mcp_prompt_icons": [{"src": "https://example.com/opt.svg"}],
                "mcp_prompt_meta": {"b": 9, "c": 3},
            },
            {
                "title": "Opt Title",
                "icons": [{"src": "https://example.com/opt.svg"}],
                "_meta": {"a": 1, "b": 9, "c": 3},
            },
            set(),
        ),
        (
            {
                "title": "Reg Title",
                "icons": [{"src": "https://example.com/reg.svg"}],
                "meta": {"a": 1},
            },
            {
                "mcp_prompt_title": "   ",
                "mcp_prompt_icons": [],
                "mcp_prompt_meta": {},
            },
            {
                "title": "Reg Title",
                "icons": [{"src": "https://example.com/reg.svg"}],
                "_meta": {"a": 1},
            },
            set(),
        ),
        (
            {"title": None, "icons": None, "meta": None},
            {},
            {},
            {"title", "icons", "_meta"},
        ),
    ],
    ids=["opt_precedence_and_shallow_merge", "empty_opt_falls_back_to_reg", "omits_all_empty_descriptors"],
)
def test_render_prompt_entry_opt_precedence_and_meta_shallow_merge(
    reg_kwargs: dict[str, Any],
    handler_opt: dict[str, Any],
    expected_fields: dict[str, Any],
    absent_fields: set[str],
) -> None:
    @get("/p", opt=handler_opt, sync_to_thread=False)
    def prompt_handler() -> dict[str, Any]:
        return {"messages": []}

    original_meta = dict(reg_kwargs["meta"]) if reg_kwargs["meta"] is not None else None
    reg = PromptRegistration(name="sample", handler=prompt_handler, **reg_kwargs)
    entry = render_prompt_entry(reg, MCPConfig())

    assert entry["name"] == "sample"
    assert entry | expected_fields == entry
    assert absent_fields.isdisjoint(entry.keys())
    assert reg.meta == original_meta


def test_prompts_inherit_router_and_controller_tags_for_exclusion_and_inclusion_filters() -> None:
    """Verify prompts inherit Router and PromptController tags when filtered by exclude_tags / include_tags."""

    class InternalPrompts(PromptController):
        path = "/ctrl-prompts"
        prefix = "ops"
        tags = ["internal"]

        @prompt(name="secret_runbook", description="Internal runbook.")
        async def secret_runbook(self) -> str:
            return "secret"

    @get("/router-hidden", mcp_prompt="router_hidden", sync_to_thread=False)
    def router_hidden() -> dict[str, Any]:
        return {"messages": [{"role": "user", "content": {"type": "text", "text": "hidden"}}]}

    @get("/public-prompt", mcp_prompt="public_prompt", sync_to_thread=False)
    def public_prompt() -> dict[str, Any]:
        return {"messages": [{"role": "user", "content": {"type": "text", "text": "public"}}]}

    internal_router = Router(path="/internal", tags=["internal"], route_handlers=[router_hidden, InternalPrompts])
    excluded_app = Litestar(
        route_handlers=[internal_router, public_prompt],
        plugins=[LitestarMCP(MCPConfig(exclude_tags=["internal"]))],
    )
    with TestClient(app=excluded_app) as client:
        listed = [item["name"] for item in _rpc(client, "prompts/list")["result"]["prompts"]]
        assert listed == ["public_prompt"]
        assert _rpc(client, "prompts/get", {"name": "router_hidden"})["error"]["code"] == -32602
        assert _rpc(client, "prompts/get", {"name": "ops/secret_runbook"})["error"]["code"] == -32602

    included_app = Litestar(
        route_handlers=[internal_router, public_prompt],
        plugins=[LitestarMCP(MCPConfig(include_tags=["internal"]))],
    )
    with TestClient(app=included_app) as client:
        inc_listed = {item["name"] for item in _rpc(client, "prompts/list")["result"]["prompts"]}
        assert inc_listed == {"router_hidden", "ops/secret_runbook"}
