"""Unit tests for composable, reversible MCP transforms and SemVer filtering."""

import ast
import copy
import logging
import sys
import types
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal, cast

import pytest

from litestar_mcp.core.jsonrpc import INVALID_PARAMS, JSONRPCErrorException
from litestar_mcp.mcp import transforms as transforms_mod
from litestar_mcp.mcp.providers import (
    VERSION_META_KEY,
    LocalProvider,
    PromptDescriptor,
    ResourceDescriptor,
    ResourceTemplateDescriptor,
    ScopedProvider,
    ToolDescriptor,
)
from litestar_mcp.mcp.service import MCPRequestContext
from litestar_mcp.mcp.transforms import (
    BaseTransform,
    Namespace,
    PipelineCatalog,
    PrimitiveKind,
    PromptGetNext,
    ResourceReadNext,
    ToolCallNext,
    ToolTransform,
    Transform,
    VersionFilter,
    Visibility,
    apply_prompt_transforms,
    apply_resource_transforms,
    apply_template_transforms,
    apply_tool_transforms,
    parse_version_key,
    run_prompt_get_pipeline,
    run_resource_read_pipeline,
    run_tool_call_pipeline,
)
from litestar_mcp.utils import match_uri


def _ctx(
    *, client_id: str = "client-1", owner_id: str | None = "owner-1", meta: dict[str, Any] | None = None
) -> MCPRequestContext:
    """Create a test `MCPRequestContext` with optional frozen metadata."""
    frozen = MappingProxyType(meta) if meta is not None else None
    return MCPRequestContext(client_id=client_id, owner_id=owner_id, meta=frozen)


def _async_const(items: Sequence[Any]) -> Callable[[MCPRequestContext | None], Awaitable[Sequence[Any]]]:
    """Build an async list callback returning `items`."""

    async def _loader(_context: MCPRequestContext | None) -> Sequence[Any]:
        return items

    return _loader


class _MultiCallTransform(BaseTransform):
    """Test transform invoking `call_next` for each requested tool name in one RPC."""

    __slots__ = ("_targets",)

    def __init__(self, targets: Sequence[str]) -> None:
        self._targets = tuple(targets)

    async def transform_tool_call(
        self,
        name: str,
        arguments: dict[str, Any],
        context: MCPRequestContext | None,
        call_next: ToolCallNext,
        *,
        catalog: PipelineCatalog | None = None,
    ) -> dict[str, Any]:
        assert catalog is not None
        listed = await catalog.list_tools()
        results = [await call_next(target, arguments, context) for target in self._targets]
        return {"listed_count": len(listed), "results": results}


@pytest.mark.asyncio
async def test_base_transform_passthrough_and_protocol() -> None:
    """`BaseTransform` satisfies `Transform` and passes all list and call hooks through unchanged."""
    base = BaseTransform()
    assert isinstance(base, Transform)

    tools = [ToolDescriptor(name="ping")]
    resources = [ResourceDescriptor(uri="app://status", name="status")]
    templates = [ResourceTemplateDescriptor(uri_template="app://items/{id}", name="items")]
    prompts = [PromptDescriptor(name="hello")]
    ctx = _ctx()

    assert await apply_tool_transforms([base], tools, ctx) == tools
    assert await apply_resource_transforms([base], resources, ctx) == resources
    assert await apply_template_transforms([base], templates, ctx) == templates
    assert await apply_prompt_transforms([base], prompts, ctx) == prompts

    async def tool_terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args, "version": ver, "exact": exact}

    async def res_terminal(uri: str, _c: MCPRequestContext | None, ver: str | None, exact: bool) -> dict[str, Any]:
        return {"uri": uri, "version": ver, "exact": exact}

    async def prompt_terminal(
        name: str, args: dict[str, str], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args, "version": ver, "exact": exact}

    assert await run_tool_call_pipeline([base], "ping", {"a": 1}, ctx, tool_terminal) == {
        "name": "ping",
        "args": {"a": 1},
        "version": None,
        "exact": False,
    }
    assert await run_resource_read_pipeline([base], "app://status", ctx, res_terminal) == {
        "uri": "app://status",
        "version": None,
        "exact": False,
    }
    assert await run_prompt_get_pipeline([base], "hello", {"who": "world"}, ctx, prompt_terminal) == {
        "name": "hello",
        "args": {"who": "world"},
        "version": None,
        "exact": False,
    }


@pytest.mark.asyncio
async def test_pipeline_catalog_and_lazy_layer_cache() -> None:
    """`PipelineCatalog` exposes version selection and `_LayerCache` skips listing unless queried."""
    empty_catalog = PipelineCatalog()
    initial_has_version = empty_catalog.has_selected_version
    initial_selected_is_none = empty_catalog.selected_version is None
    assert initial_has_version is False
    assert initial_selected_is_none is True
    assert await empty_catalog.list_tools() == []
    assert await empty_catalog.list_resources() == []
    assert await empty_catalog.list_resource_templates() == []
    assert await empty_catalog.list_prompts() == []

    empty_catalog.select_version(None)
    selected_after_none_is_none = empty_catalog.selected_version is None
    assert empty_catalog.has_selected_version is True
    assert selected_after_none_is_none is True
    empty_catalog.select_version("2.1.0")
    assert empty_catalog.selected_version == "2.1.0"

    list_calls = 0

    async def counting_list(_ctx: MCPRequestContext | None) -> Sequence[ToolDescriptor]:
        nonlocal list_calls
        list_calls += 1
        return [ToolDescriptor(name="create", tags=("public",), version="1.0.0")]

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args, "version": ver, "exact": exact}

    await run_tool_call_pipeline(
        [ToolTransform("create", name="create_item"), Namespace("billing")],
        "billing_create_item",
        {},
        _ctx(),
        terminal,
        list_tools=counting_list,
    )
    assert list_calls == 0

    await run_tool_call_pipeline(
        [Visibility.allow(tags=["public"]), VersionFilter(min_version="1.0.0")],
        "create",
        {},
        _ctx(),
        terminal,
        list_tools=counting_list,
    )
    assert list_calls == 1

    await run_tool_call_pipeline(
        [Visibility.allow(tags=["public"]), VersionFilter(min_version="1.0.0")],
        "create",
        {},
        _ctx(),
        terminal,
        list_tools=counting_list,
    )
    assert list_calls == 2


@pytest.mark.asyncio
async def test_pipeline_isolates_selected_version_across_repeated_call_next() -> None:
    """Repeated `call_next` invocations in one RPC keep per-call `selected_version` isolated."""
    list_calls = 0

    async def list_tools(_ctx: MCPRequestContext | None) -> Sequence[ToolDescriptor]:
        nonlocal list_calls
        list_calls += 1
        return [
            ToolDescriptor(name="alpha", version="1.0.0"),
            ToolDescriptor(name="alpha", version="2.0.0"),
            ToolDescriptor(name="beta", version="1.0.0"),
            ToolDescriptor(name="gamma", version=None),
            ToolDescriptor(name="gamma", version="3.0.0"),
        ]

    recorded: list[tuple[str, str | None, bool]] = []

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        recorded.append((name, ver, exact))
        return {"name": name, "version": ver, "exact": exact}

    outcome = await run_tool_call_pipeline(
        [
            VersionFilter(max_version="2.0.0", include_unversioned=True, deduplicate="highest"),
            _MultiCallTransform(["alpha", "beta", "gamma"]),
        ],
        "meta_exec",
        {},
        _ctx(),
        terminal,
        list_tools=list_tools,
    )

    assert list_calls == 1
    assert outcome["listed_count"] == 3
    assert recorded == [("alpha", "2.0.0", True), ("beta", "1.0.0", True), ("gamma", None, True)]


@pytest.mark.parametrize(
    ("prefix", "separator", "resource_mode"),
    [
        ("", "_", "path"),
        ("-billing", "_", "path"),
        ("_billing", "_", "path"),
        ("has space", "_", "path"),
        ("bad.dot", "_", "path"),
        ("bad/slash", "_", "path"),
        ("billing\n", "_", "path"),
        ("a" * 65, "_", "path"),
        ("billing", "", "path"),
        ("billing", " ", "path"),
        ("billing", "_\t", "path"),
        ("billing", "_", "unknown"),
    ],
)
def test_namespace_rejects_invalid_configuration(prefix: str, separator: str, resource_mode: str) -> None:
    """`Namespace` validates prefix regex, non-whitespace separator, and resource mode."""
    with pytest.raises(ValueError):
        Namespace(prefix, separator=separator, resource_mode=cast("Any", resource_mode))


@pytest.mark.parametrize(
    (
        "resource_mode",
        "raw_uri",
        "expected_uri",
        "raw_template",
        "expected_template",
        "concrete_ns_uri",
        "concrete_raw",
    ),
    [
        (
            "path",
            "db://users/42",
            "db://billing/users/42",
            "db://users/{user_id}",
            "db://billing/users/{user_id}",
            "db://billing/users/99",
            "db://users/99",
        ),
        (
            "path",
            "file:///etc/hosts",
            "file://billing//etc/hosts",
            "file:///docs/{slug}",
            "file://billing//docs/{slug}",
            "file://billing//docs/intro",
            "file:///docs/intro",
        ),
        (
            "path",
            "config/app.json",
            "billing_config/app.json",
            "items/{item_id}",
            "billing_items/{item_id}",
            "billing_items/7",
            "items/7",
        ),
        (
            "scheme",
            "db://users/42",
            "billing+db://users/42",
            "db://users/{user_id}",
            "billing+db://users/{user_id}",
            "billing+db://users/99",
            "db://users/99",
        ),
        (
            "scheme",
            "config/app.json",
            "billing+config/app.json",
            "items/{item_id}",
            "billing+items/{item_id}",
            "billing+items/7",
            "items/7",
        ),
    ],
)
@pytest.mark.asyncio
async def test_namespace_round_trips_all_primitives(
    resource_mode: Literal["path", "scheme"],
    raw_uri: str,
    expected_uri: str,
    raw_template: str,
    expected_template: str,
    concrete_ns_uri: str,
    concrete_raw: str,
) -> None:
    """`Namespace` prefixes tools/prompts and reversibly transforms resource URIs and templates."""
    ns = Namespace("billing", separator="_", resource_mode=resource_mode)
    assert ns.prefix == "billing"
    assert ns.separator == "_"
    assert ns.resource_mode == resource_mode

    tools = await apply_tool_transforms([ns], [ToolDescriptor(name="charge", tags=("pay",), version="1.0.0")], None)
    assert [t.name for t in tools] == ["billing_charge"]
    assert tools[0].original_name == "charge"
    assert tools[0].tags == ("pay",)
    assert tools[0].version == "1.0.0"

    prompts = await apply_prompt_transforms([ns], [PromptDescriptor(name="summary", version="1.0.0")], None)
    assert [p.name for p in prompts] == ["billing_summary"]
    assert prompts[0].original_name == "summary"

    resources = await apply_resource_transforms([ns], [ResourceDescriptor(uri=raw_uri, name="res")], None)
    assert resources[0].uri == expected_uri
    assert resources[0].original_uri == raw_uri

    templates = await apply_template_transforms(
        [ns], [ResourceTemplateDescriptor(uri_template=raw_template, name="tpl")], None
    )
    assert templates[0].uri_template == expected_template
    assert templates[0].original_template == raw_template
    assert match_uri(templates[0].uri_template, concrete_ns_uri) is not None

    async def tool_term(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    async def res_term(uri: str, _c: MCPRequestContext | None, _v: str | None, _e: bool) -> dict[str, Any]:
        return {"uri": uri}

    async def prompt_term(
        name: str, args: dict[str, str], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    assert await run_tool_call_pipeline([ns], "billing_charge", {"amt": 5}, None, tool_term) == {
        "name": "charge",
        "args": {"amt": 5},
    }
    assert await run_resource_read_pipeline([ns], expected_uri, None, res_term) == {"uri": raw_uri}
    assert await run_resource_read_pipeline([ns], concrete_ns_uri, None, res_term) == {"uri": concrete_raw}
    assert await run_prompt_get_pipeline([ns], "billing_summary", {"id": "1"}, None, prompt_term) == {
        "name": "summary",
        "args": {"id": "1"},
    }


@pytest.mark.parametrize(
    ("resource_mode", "bad_uri"),
    [
        ("path", "db://other/users/1"),
        ("path", "db://billing_extra/users/1"),
        ("path", "other_config/app.json"),
        ("path", "billing_"),
        ("path", "billing_db://users/1"),
        ("scheme", "other+db://users/1"),
        ("scheme", "db://users/1"),
        ("scheme", "billing+://users/1"),
        ("scheme", "other+config/app.json"),
        ("scheme", "billing+"),
    ],
)
@pytest.mark.asyncio
async def test_namespace_denies_mismatched_calls(resource_mode: Literal["path", "scheme"], bad_uri: str) -> None:
    """`Namespace` denies tool, prompt, and resource invocations lacking its exact prefix."""
    ns = Namespace("billing", resource_mode=resource_mode)

    async def res_term(uri: str, _c: MCPRequestContext | None, _v: str | None, _e: bool) -> dict[str, Any]:
        return {"uri": uri}

    with pytest.raises(JSONRPCErrorException) as res_exc:
        await run_resource_read_pipeline([ns], bad_uri, None, res_term)
    assert res_exc.value.error.code == INVALID_PARAMS

    async def tool_term(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    with pytest.raises(JSONRPCErrorException) as tool_exc:
        await run_tool_call_pipeline([ns], "billing_", {}, None, tool_term)
    assert tool_exc.value.error.code == INVALID_PARAMS

    with pytest.raises(JSONRPCErrorException) as unprefixed_tool_exc:
        await run_tool_call_pipeline([ns], "charge", {}, None, tool_term)
    assert unprefixed_tool_exc.value.error.code == INVALID_PARAMS

    async def prompt_term(
        name: str, args: dict[str, str], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    with pytest.raises(JSONRPCErrorException) as prompt_exc:
        await run_prompt_get_pipeline([ns], "summary", {}, None, prompt_term)
    assert prompt_exc.value.error.code == INVALID_PARAMS


@pytest.mark.parametrize(
    ("kwargs", "exc_type"),
    [
        ({"target": ""}, ValueError),
        ({"target": "   "}, ValueError),
        ({"target": "a", "name": "  "}, ValueError),
        ({"target": "a", "arg_renames": {"x": "same", "y": "same"}}, ValueError),
        ({"target": "a", "arg_renames": {"": "x"}}, ValueError),
        ({"target": "a", "arg_renames": {"x": ""}}, ValueError),
        ({"target": "a", "arg_renames": {"x": "y"}, "hidden_args": {"x": 1}}, ValueError),
        ({"target": "a", "arg_renames": {"x": "y"}, "hidden_args": {"y": 1}}, ValueError),
        ({"target": "a", "hidden_args": {"": 1}}, ValueError),
        ({"target": "a", "arg_descriptions": {"": "desc"}}, ValueError),
        ({"target": "a", "arg_descriptions": {"x": cast("Any", 123)}}, TypeError),
    ],
)
def test_tool_transform_validation_errors(kwargs: dict[str, Any], exc_type: type[Exception]) -> None:
    """`ToolTransform` validates target, rename uniqueness, and non-overlapping hidden args."""
    with pytest.raises(exc_type):
        ToolTransform(**kwargs)


@pytest.mark.asyncio
async def test_tool_transform_reshapes_schema_immutably() -> None:
    """`ToolTransform` reshapes schema immutably, merges metadata, and preserves tags and version."""
    original_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "old id"},
            "limit": {"type": "integer", "description": "max rows"},
            "tenant_id": {"type": "string", "description": "internal tenant"},
        },
        "required": ["id", "tenant_id"],
    }
    original_meta: dict[str, Any] = {"ui": {"panel": "default", "size": "sm"}, "owner": "core"}
    original_desc = ToolDescriptor(
        name="create",
        description="Original description",
        title="Original Title",
        input_schema=original_schema,
        meta=original_meta,
        version="2.0.0",
        tags=("billing", "write"),
        source_provider="local",
    )
    untouched_desc = ToolDescriptor(name="ping", description="Ping")
    schema_snapshot = copy.deepcopy(original_schema)
    meta_snapshot = copy.deepcopy(original_meta)

    transform = ToolTransform(
        "create",
        name="create_item",
        description="Create a billing item",
        title="Create Item",
        arg_renames={"id": "item_id"},
        arg_descriptions={"item_id": "Public item identifier", "limit": "Row limit"},
        hidden_args={"tenant_id": {"org": "acme"}},
        extra_meta={"ui": {"size": "lg"}, "category": "commerce"},
    )
    assert transform.target == "create"
    assert transform.name == "create_item"
    assert transform.external_name == "create_item"

    listed = await apply_tool_transforms([transform], [original_desc, untouched_desc], None)
    assert [t.name for t in listed] == ["create_item", "ping"]
    reshaped = listed[0]
    assert reshaped.description == "Create a billing item"
    assert reshaped.title == "Create Item"
    assert reshaped.tags == ("billing", "write")
    assert reshaped.version == "2.0.0"
    assert reshaped.source_provider == "local"
    assert reshaped.original_name == "create"
    assert list(reshaped.input_schema["properties"].keys()) == ["item_id", "limit"]
    assert reshaped.input_schema["properties"]["item_id"]["description"] == "Public item identifier"
    assert reshaped.input_schema["properties"]["limit"]["description"] == "Row limit"
    assert "tenant_id" not in reshaped.input_schema["properties"]
    assert reshaped.input_schema["required"] == ["item_id"]
    assert reshaped.meta == {"ui": {"panel": "default", "size": "lg"}, "owner": "core", "category": "commerce"}
    assert original_desc.input_schema == schema_snapshot
    assert original_desc.meta == meta_snapshot

    orig_key_desc_transform = ToolTransform(
        "create",
        arg_renames={"id": "item_id"},
        arg_descriptions={"id": "Matched via original key"},
        hidden_args={"tenant_id": "t1"},
        extra_meta={"added": True},
    )
    no_meta_desc = ToolDescriptor(name="create", input_schema=copy.deepcopy(original_schema), meta=None)
    listed_orig_key = await apply_tool_transforms([orig_key_desc_transform], [no_meta_desc], None)
    assert listed_orig_key[0].input_schema["properties"]["item_id"]["description"] == "Matched via original key"
    assert listed_orig_key[0].meta == {"added": True}


@pytest.mark.asyncio
async def test_tool_transform_routes_arguments_and_rejects_stale_or_hidden_keys() -> None:
    """`ToolTransform` routes renamed args, deep-copies hidden args, and rejects old tool/arg names."""
    hidden_payload = {"org": "acme", "scopes": ["write"]}
    transform = ToolTransform(
        "create", name="create_item", arg_renames={"id": "item_id"}, hidden_args={"tenant_id": hidden_payload}
    )
    hidden_payload["org"] = "mutated_outside"

    received_calls: list[tuple[str, dict[str, Any]]] = []

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        received_calls.append((name, copy.deepcopy(args)))
        if isinstance(args.get("tenant_id"), dict):
            args["tenant_id"]["org"] = "mutated_by_handler"
        return {"ok": True}

    caller_args = {"item_id": "42", "limit": 5}
    await run_tool_call_pipeline([transform], "create_item", caller_args, None, terminal)
    await run_tool_call_pipeline([transform], "create_item", caller_args, None, terminal)
    assert caller_args == {"item_id": "42", "limit": 5}
    assert received_calls == [
        ("create", {"id": "42", "limit": 5, "tenant_id": {"org": "acme", "scopes": ["write"]}}),
        ("create", {"id": "42", "limit": 5, "tenant_id": {"org": "acme", "scopes": ["write"]}}),
    ]

    await run_tool_call_pipeline([transform], "ping", {"x": 1}, None, terminal)
    assert received_calls[-1] == ("ping", {"x": 1})

    with pytest.raises(JSONRPCErrorException) as old_name_exc:
        await run_tool_call_pipeline([transform], "create", {"id": "42"}, None, terminal)
    assert old_name_exc.value.error.code == INVALID_PARAMS
    assert old_name_exc.value.error.message == "Tool not found: create"

    with pytest.raises(JSONRPCErrorException) as hidden_arg_exc:
        await run_tool_call_pipeline([transform], "create_item", {"item_id": "42", "tenant_id": "evil"}, None, terminal)
    assert hidden_arg_exc.value.error.code == INVALID_PARAMS

    with pytest.raises(JSONRPCErrorException) as stale_arg_exc:
        await run_tool_call_pipeline([transform], "create_item", {"id": "42"}, None, terminal)
    assert stale_arg_exc.value.error.code == INVALID_PARAMS


@pytest.mark.asyncio
async def test_tool_transform_swapped_renames_and_empty_required() -> None:
    """`ToolTransform` supports swapped argument renames and omits `required` when all required args are hidden."""
    desc = ToolDescriptor(
        name="swap",
        input_schema={
            "type": "object",
            "properties": {"a": {"type": "string"}, "b": {"type": "string"}, "secret": {"type": "string"}},
            "required": ["secret"],
        },
    )
    transform = ToolTransform("swap", arg_renames={"a": "b", "b": "a"}, hidden_args={"secret": "token-placeholder"})
    listed = await apply_tool_transforms([transform], [desc], None)
    assert "required" not in listed[0].input_schema

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    result = await run_tool_call_pipeline([transform], "swap", {"a": "first", "b": "second"}, None, terminal)
    assert result == {"name": "swap", "args": {"b": "first", "a": "second", "secret": "token-placeholder"}}


@pytest.mark.asyncio
async def test_composition_tool_transform_and_namespace_symmetry() -> None:
    """Composing `[ToolTransform(...), Namespace(...)]` maps forward on list and backward on call."""
    raw_tools = [
        ToolDescriptor(
            name="create",
            input_schema={
                "type": "object",
                "properties": {"id": {"type": "string"}, "secret": {"type": "string"}},
                "required": ["id", "secret"],
            },
            tags=("public",),
            version="2.0.0",
        ),
        ToolDescriptor(name="create", version="1.0.0", tags=("public",)),
        ToolDescriptor(name="audit", version="2.0.0", tags=("internal",)),
    ]

    inner_first: list[Transform] = [
        VersionFilter(min_version="2.0.0", deduplicate="highest"),
        Visibility.deny(tags=["internal"]),
        ToolTransform("create", name="create_item", arg_renames={"id": "item_id"}, hidden_args={"secret": "s"}),
        Namespace("billing"),
    ]
    outer_first: list[Transform] = [
        Namespace("billing"),
        ToolTransform(
            "billing_create", name="billing_create_item", arg_renames={"id": "item_id"}, hidden_args={"secret": "s"}
        ),
        Visibility.deny(tags=["internal"]),
        VersionFilter(min_version="2.0.0", deduplicate="highest"),
    ]

    listed_a = await apply_tool_transforms(inner_first, raw_tools, _ctx())
    listed_b = await apply_tool_transforms(outer_first, raw_tools, _ctx())
    assert [t.name for t in listed_a] == ["billing_create_item"]
    assert [t.name for t in listed_b] == ["billing_create_item"]
    assert list(listed_a[0].input_schema["properties"]) == ["item_id"]
    assert list(listed_b[0].input_schema["properties"]) == ["item_id"]

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args, "version": ver, "exact": exact}

    out_a = await run_tool_call_pipeline(
        inner_first, "billing_create_item", {"item_id": "42"}, _ctx(), terminal, list_tools=_async_const(raw_tools)
    )
    out_b = await run_tool_call_pipeline(
        outer_first, "billing_create_item", {"item_id": "42"}, _ctx(), terminal, list_tools=_async_const(raw_tools)
    )
    expected = {"name": "create", "args": {"id": "42", "secret": "s"}, "version": "2.0.0", "exact": True}
    assert out_a == expected
    assert out_b == expected

    with pytest.raises(JSONRPCErrorException):
        await run_tool_call_pipeline(
            inner_first, "billing_audit", {}, _ctx(), terminal, list_tools=_async_const(raw_tools)
        )
    with pytest.raises(JSONRPCErrorException):
        await run_tool_call_pipeline(
            outer_first, "billing_audit", {}, _ctx(), terminal, list_tools=_async_const(raw_tools)
        )
    with pytest.raises(JSONRPCErrorException):
        await run_tool_call_pipeline(
            inner_first,
            "billing_create_item",
            {"item_id": "42"},
            _ctx(meta={VERSION_META_KEY: "1.0.0"}),
            terminal,
            list_tools=_async_const(raw_tools),
        )
    with pytest.raises(JSONRPCErrorException):
        await run_tool_call_pipeline(
            outer_first,
            "billing_create_item",
            {"item_id": "42"},
            _ctx(meta={VERSION_META_KEY: "1.0.0"}),
            terminal,
            list_tools=_async_const(raw_tools),
        )


def test_visibility_constructor_validation() -> None:
    """`Visibility` validates callability and requires `names` or `tags` on `allow`/`deny`."""
    with pytest.raises(TypeError, match="callable"):
        Visibility(cast("Any", "not-callable"))
    with pytest.raises(ValueError, match="at least one"):
        Visibility.allow()
    with pytest.raises(ValueError, match="at least one"):
        Visibility.deny()
    with pytest.raises(TypeError, match="collection of strings"):
        Visibility.allow(tags=cast("Any", "public"))
    with pytest.raises(TypeError, match="collection of strings"):
        Visibility.deny(names=cast("Any", "secret"))


@pytest.mark.asyncio
async def test_stateless_visibility_tags_templates_and_per_request_context() -> None:
    """`Visibility` enforces tag, template, and per-request context policies with zero prior list calls."""
    tools = [
        ToolDescriptor(name="public_search", tags=("public",)),
        ToolDescriptor(name="secret_admin", tags=("secret",)),
    ]
    resources = [
        ResourceDescriptor(uri="doc://readme", name="readme", tags=("public",)),
        ResourceDescriptor(uri="doc://vault", name="vault", tags=("secret",)),
    ]
    templates = [
        ResourceTemplateDescriptor(uri_template="users://{user_id}", name="user_tpl", tags=("public",)),
        ResourceTemplateDescriptor(uri_template="doc://{slug}", name="catch_all", tags=("public",)),
    ]
    prompts = [
        PromptDescriptor(name="welcome", tags=("public",)),
        PromptDescriptor(name="root_prompt", tags=("secret",)),
    ]

    async def tool_term(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args, "version": ver, "exact": exact}

    async def res_term(uri: str, _c: MCPRequestContext | None, ver: str | None, exact: bool) -> dict[str, Any]:
        return {"uri": uri, "version": ver, "exact": exact}

    async def prompt_term(
        name: str, args: dict[str, str], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args, "version": ver, "exact": exact}

    allow_public = Visibility.allow(tags=["public"])
    deny_secret = Visibility.deny(tags=["secret"])

    assert (
        await run_tool_call_pipeline(
            [allow_public], "public_search", {}, _ctx(), tool_term, list_tools=_async_const(tools)
        )
    )["name"] == "public_search"
    with pytest.raises(JSONRPCErrorException) as exc_tool:
        await run_tool_call_pipeline(
            [allow_public], "secret_admin", {}, _ctx(), tool_term, list_tools=_async_const(tools)
        )
    assert exc_tool.value.error.code == INVALID_PARAMS

    with pytest.raises(JSONRPCErrorException):
        await run_tool_call_pipeline(
            [deny_secret], "secret_admin", {}, _ctx(), tool_term, list_tools=_async_const(tools)
        )

    assert (
        await run_resource_read_pipeline(
            [allow_public],
            "users://42",
            _ctx(),
            res_term,
            list_resources=_async_const(resources),
            list_resource_templates=_async_const(templates),
        )
    )["uri"] == "users://42"

    with pytest.raises(JSONRPCErrorException) as exc_static_shadow:
        await run_resource_read_pipeline(
            [deny_secret],
            "doc://vault",
            _ctx(),
            res_term,
            list_resources=_async_const(resources),
            list_resource_templates=_async_const(templates),
        )
    assert exc_static_shadow.value.error.code == INVALID_PARAMS

    allow_by_template_name = Visibility.allow(names=["users://{user_id}"])
    assert (
        await run_resource_read_pipeline(
            [allow_by_template_name],
            "users://77",
            _ctx(),
            res_term,
            list_resources=_async_const(resources),
            list_resource_templates=_async_const(templates),
        )
    )["uri"] == "users://77"

    assert (
        await run_prompt_get_pipeline(
            [allow_public], "welcome", {}, _ctx(), prompt_term, list_prompts=_async_const(prompts)
        )
    )["name"] == "welcome"
    with pytest.raises(JSONRPCErrorException):
        await run_prompt_get_pipeline(
            [deny_secret], "root_prompt", {}, _ctx(), prompt_term, list_prompts=_async_const(prompts)
        )

    async def tenant_predicate(kind: PrimitiveKind, descriptor: Any, context: MCPRequestContext | None) -> bool:
        if "secret" not in getattr(descriptor, "tags", ()):
            return True
        return context is not None and context.owner_id == "admin"

    tenant_vis = Visibility(tenant_predicate)
    admin_ctx = _ctx(owner_id="admin")
    guest_ctx = _ctx(owner_id="guest")

    assert [t.name for t in await apply_tool_transforms([tenant_vis], tools, admin_ctx)] == [
        "public_search",
        "secret_admin",
    ]
    assert [t.name for t in await apply_tool_transforms([tenant_vis], tools, guest_ctx)] == ["public_search"]
    assert (
        await run_tool_call_pipeline(
            [tenant_vis], "secret_admin", {}, admin_ctx, tool_term, list_tools=_async_const(tools)
        )
    )["name"] == "secret_admin"
    with pytest.raises(JSONRPCErrorException):
        await run_tool_call_pipeline(
            [tenant_vis], "secret_admin", {}, guest_ctx, tool_term, list_tools=_async_const(tools)
        )


@pytest.mark.asyncio
async def test_visibility_fail_closed_exceptions_selective_flags_and_isolated_calls(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`Visibility` fails closed on sync/async predicate errors, respects include flags, and supports `catalog=None`."""

    def sync_boom(_kind: PrimitiveKind, _desc: Any, _ctx: MCPRequestContext | None) -> bool:
        msg = "sync failure"
        raise RuntimeError(msg)

    async def async_boom(_kind: PrimitiveKind, _desc: Any, _ctx: MCPRequestContext | None) -> bool:
        msg = "async failure"
        raise ValueError(msg)

    tools = [ToolDescriptor(name="alpha")]
    resources = [ResourceDescriptor(uri="app://a", name="a")]
    prompts = [PromptDescriptor(name="p")]

    async def tool_term(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    async def res_term(uri: str, _c: MCPRequestContext | None, _v: str | None, _e: bool) -> dict[str, Any]:
        return {"uri": uri}

    async def prompt_term(
        name: str, args: dict[str, str], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    with caplog.at_level(logging.WARNING, logger="litestar_mcp.mcp.transforms"):
        assert await apply_tool_transforms([Visibility(sync_boom)], tools, _ctx()) == []
        assert await apply_resource_transforms([Visibility(async_boom)], resources, _ctx()) == []
        assert await apply_prompt_transforms([Visibility(async_boom)], prompts, _ctx()) == []

        with pytest.raises(JSONRPCErrorException) as exc_sync:
            await run_tool_call_pipeline(
                [Visibility(sync_boom)], "alpha", {}, _ctx(), tool_term, list_tools=_async_const(tools)
            )
        assert exc_sync.value.error.code == INVALID_PARAMS

        with pytest.raises(JSONRPCErrorException) as exc_async:
            await run_resource_read_pipeline(
                [Visibility(async_boom)], "app://a", _ctx(), res_term, list_resources=_async_const(resources)
            )
        assert exc_async.value.error.code == INVALID_PARAMS

        with pytest.raises(JSONRPCErrorException) as exc_prompt:
            await run_prompt_get_pipeline(
                [Visibility(async_boom)], "p", {}, _ctx(), prompt_term, list_prompts=_async_const(prompts)
            )
        assert exc_prompt.value.error.code == INVALID_PARAMS
    assert any("Visibility predicate failed" in rec.message for rec in caplog.records)

    tools_only_deny = Visibility.deny(names=["alpha", "app://a", "p"], include_resources=False, include_prompts=False)
    assert await apply_resource_transforms([tools_only_deny], resources, _ctx()) == resources
    assert await apply_prompt_transforms([tools_only_deny], prompts, _ctx()) == prompts
    assert (await run_resource_read_pipeline([tools_only_deny], "app://a", _ctx(), res_term))["uri"] == "app://a"
    assert (await run_prompt_get_pipeline([tools_only_deny], "p", {}, _ctx(), prompt_term))["name"] == "p"

    allow_stub = Visibility.allow(names=["alpha", "app://a", "p"])

    async def next_tool(name: str, args: dict[str, Any], _c: MCPRequestContext | None) -> dict[str, Any]:
        return {"name": name, "args": args}

    async def next_res(uri: str, _c: MCPRequestContext | None) -> dict[str, Any]:
        return {"uri": uri}

    async def next_prompt(name: str, args: dict[str, str], _c: MCPRequestContext | None) -> dict[str, Any]:
        return {"name": name, "args": args}

    assert await allow_stub.transform_tool_call("alpha", {}, None, next_tool, catalog=None) == {
        "name": "alpha",
        "args": {},
    }
    assert await allow_stub.transform_resource_read("app://a", None, next_res, catalog=None) == {"uri": "app://a"}
    assert await allow_stub.transform_prompt_get("p", {}, None, next_prompt, catalog=None) == {"name": "p", "args": {}}
    with pytest.raises(JSONRPCErrorException):
        await allow_stub.transform_tool_call("blocked", {}, None, next_tool, catalog=None)
    with pytest.raises(JSONRPCErrorException):
        await allow_stub.transform_resource_read("app://blocked", None, next_res, catalog=None)
    with pytest.raises(JSONRPCErrorException):
        await allow_stub.transform_prompt_get("blocked", {}, None, next_prompt, catalog=None)


@pytest.mark.asyncio
async def test_visibility_multi_version_narrows_to_allowed_version() -> None:
    """`Visibility` denies hidden versions explicitly and narrows default calls away from denied versions."""
    tools = [
        ToolDescriptor(name="search", version="1.0.0", tags=("public",)),
        ToolDescriptor(name="search", version="2.0.0", tags=("secret",)),
    ]

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "version": ver, "exact": exact}

    vis = Visibility.deny(tags=["secret"])
    out = await run_tool_call_pipeline([vis], "search", {}, _ctx(), terminal, list_tools=_async_const(tools))
    assert out == {"name": "search", "version": "1.0.0", "exact": True}

    with pytest.raises(JSONRPCErrorException) as exc:
        await run_tool_call_pipeline(
            [vis], "search", {}, _ctx(meta={VERSION_META_KEY: "2.0.0"}), terminal, list_tools=_async_const(tools)
        )
    assert exc.value.error.code == INVALID_PARAMS


@pytest.mark.parametrize(
    ("lower", "higher"),
    [
        ("1.0.0-alpha", "1.0.0-alpha.1"),
        ("1.0.0-alpha.1", "1.0.0-alpha.beta"),
        ("1.0.0-alpha.beta", "1.0.0-beta"),
        ("1.0.0-beta", "1.0.0-beta.2"),
        ("1.0.0-beta.2", "1.0.0-beta.11"),
        ("1.0.0-beta.11", "1.0.0-rc.1"),
        ("1.0.0-rc.1", "1.0.0"),
        ("1.0.0", "1.2"),
        ("1.2.0", "2.0.0"),
        ("1", "1.0.1"),
    ],
)
def test_parse_version_key_ordering(lower: str, higher: str) -> None:
    """`parse_version_key` orders SemVer 2.0.0 releases and prereleases accurately."""
    assert parse_version_key(lower) < parse_version_key(higher)
    assert parse_version_key("1.0.0+build.1") == parse_version_key("1.0.0")
    assert parse_version_key("1.2") == parse_version_key("1.2.0")


@pytest.mark.parametrize(
    ("bad_version", "exc_type"),
    [
        ("", ValueError),
        ("   ", ValueError),
        ("v1.0.0", ValueError),
        ("1.2.3.4", ValueError),
        ("01.0.0", ValueError),
        ("1.0.0-01", ValueError),
        ("1.0.0-", ValueError),
        ("1.0.0+", ValueError),
        ("not-a-version", ValueError),
        (cast("Any", 123), TypeError),
    ],
)
def test_parse_version_key_rejects_invalid_inputs(bad_version: Any, exc_type: type[Exception]) -> None:
    """`parse_version_key` raises `ValueError` or `TypeError` on malformed inputs."""
    with pytest.raises(exc_type):
        parse_version_key(bad_version)


def test_version_filter_constructor_validation() -> None:
    """`VersionFilter` validates bounds ordering, deduplication mode, and collection types."""
    with pytest.raises(ValueError, match="cannot exceed"):
        VersionFilter(min_version="2.0.0", max_version="1.0.0")
    with pytest.raises(ValueError, match="Invalid deduplicate"):
        VersionFilter(deduplicate=cast("Any", "lowest"))
    with pytest.raises(TypeError, match="collection of strings"):
        VersionFilter(include_versions=cast("Any", "1.0.0"))
    with pytest.raises(TypeError, match="collection of strings"):
        VersionFilter(exclude_versions=cast("Any", "1.0.0"))


@pytest.mark.parametrize(
    ("min_v", "max_v", "include_unversioned", "deduplicate", "expected_versions"),
    [
        ("1.0.0-alpha", "1.2.0", False, "all", ["1.0.0-alpha", "1.0.0", "1.2.0"]),
        ("1.0.0", "2.0.0", False, "highest", ["2.0.0"]),
        ("1.0.0", "1.5.0", False, "highest", ["1.2.0"]),
        (None, "0.9.0", True, "highest", [None]),
        (None, "0.9.0", False, "highest", []),
    ],
)
@pytest.mark.asyncio
async def test_version_filter_list_filtering_and_deduplication(
    min_v: str | None,
    max_v: str | None,
    include_unversioned: bool,
    deduplicate: Literal["highest", "all"],
    expected_versions: list[str | None],
) -> None:
    """`VersionFilter` filters by SemVer range, unversioned flag, and deduplication policy."""
    raw_tools = [
        ToolDescriptor(name="search", version=None),
        ToolDescriptor(name="search", version="1.0.0-alpha"),
        ToolDescriptor(name="search", version="1.0.0"),
        ToolDescriptor(name="search", version="1.2.0"),
        ToolDescriptor(name="search", version="2.0.0"),
    ]
    vf = VersionFilter(
        min_version=min_v, max_version=max_v, include_unversioned=include_unversioned, deduplicate=deduplicate
    )
    listed = await apply_tool_transforms([vf], raw_tools, _ctx())
    assert [t.version for t in listed] == expected_versions


@pytest.mark.asyncio
async def test_stateless_version_filter_calls_across_tools_resources_templates_and_prompts() -> None:
    """`VersionFilter` enforces SemVer selection across tools, resources, templates, and prompts statelessly."""
    tools = [
        ToolDescriptor(name="search", version=None),
        ToolDescriptor(name="search", version="1.0.0"),
        ToolDescriptor(name="search", version="2.0.0"),
    ]
    resources = [
        ResourceDescriptor(uri="doc://guide", name="guide", version="1.0.0"),
        ResourceDescriptor(uri="doc://guide", name="guide", version="2.0.0"),
    ]
    templates = [
        ResourceTemplateDescriptor(uri_template="users://{id}", name="users", version="1.0.0"),
        ResourceTemplateDescriptor(uri_template="users://{id}", name="users", version="2.0.0"),
    ]
    prompts = [PromptDescriptor(name="greet", version="1.0.0"), PromptDescriptor(name="greet", version="2.0.0")]

    async def tool_term(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "version": ver, "exact": exact}

    async def res_term(uri: str, _c: MCPRequestContext | None, ver: str | None, exact: bool) -> dict[str, Any]:
        return {"uri": uri, "version": ver, "exact": exact}

    async def prompt_term(
        name: str, args: dict[str, str], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "version": ver, "exact": exact}

    unversioned_only = VersionFilter(max_version="0.5.0", include_unversioned=True, deduplicate="highest")
    assert await run_tool_call_pipeline(
        [unversioned_only], "search", {}, _ctx(), tool_term, list_tools=_async_const(tools)
    ) == {"name": "search", "version": None, "exact": True}

    highest_vf = VersionFilter(min_version="1.0.0", max_version="2.0.0", deduplicate="highest")
    assert await run_tool_call_pipeline(
        [highest_vf], "search", {}, _ctx(), tool_term, list_tools=_async_const(tools)
    ) == {"name": "search", "version": "2.0.0", "exact": True}
    assert await run_tool_call_pipeline(
        [highest_vf], "search", {}, _ctx(meta={VERSION_META_KEY: "2.0.0"}), tool_term, list_tools=_async_const(tools)
    ) == {"name": "search", "version": "2.0.0", "exact": True}
    with pytest.raises(JSONRPCErrorException) as hidden_ver_exc:
        await run_tool_call_pipeline(
            [highest_vf],
            "search",
            {},
            _ctx(meta={VERSION_META_KEY: "1.0.0"}),
            tool_term,
            list_tools=_async_const(tools),
        )
    assert hidden_ver_exc.value.error.code == INVALID_PARAMS

    all_vf = VersionFilter(include_versions=["1.0.0", "2.0.0"], exclude_versions=["1.5.0"], deduplicate="all")
    assert await run_tool_call_pipeline(
        [all_vf], "search", {}, _ctx(meta={VERSION_META_KEY: "1.0.0"}), tool_term, list_tools=_async_const(tools)
    ) == {"name": "search", "version": "1.0.0", "exact": True}
    assert await run_resource_read_pipeline(
        [all_vf],
        "doc://guide",
        _ctx(meta={VERSION_META_KEY: "1.0.0"}),
        res_term,
        list_resources=_async_const(resources),
        list_resource_templates=_async_const(templates),
    ) == {"uri": "doc://guide", "version": "1.0.0", "exact": True}
    assert await run_resource_read_pipeline(
        [all_vf],
        "users://55",
        _ctx(meta={VERSION_META_KEY: "1.0.0"}),
        res_term,
        list_resources=_async_const(resources),
        list_resource_templates=_async_const(templates),
    ) == {"uri": "users://55", "version": "1.0.0", "exact": True}
    assert await run_prompt_get_pipeline(
        [all_vf], "greet", {}, _ctx(meta={VERSION_META_KEY: "1.0.0"}), prompt_term, list_prompts=_async_const(prompts)
    ) == {"name": "greet", "version": "1.0.0", "exact": True}
    assert await run_prompt_get_pipeline(
        [all_vf], "greet", {}, _ctx(), prompt_term, list_prompts=_async_const(prompts)
    ) == {"name": "greet", "version": "2.0.0", "exact": True}

    with pytest.raises(JSONRPCErrorException):
        await run_prompt_get_pipeline(
            [all_vf],
            "greet",
            {},
            _ctx(meta={VERSION_META_KEY: "3.0.0"}),
            prompt_term,
            list_prompts=_async_const(prompts),
        )

    with pytest.raises(JSONRPCErrorException):
        await all_vf.transform_tool_call("search", {}, _ctx(), cast("Any", tool_term), catalog=None)
    with pytest.raises(JSONRPCErrorException):
        await all_vf.transform_resource_read("doc://guide", _ctx(), cast("Any", res_term), catalog=None)
    with pytest.raises(JSONRPCErrorException):
        await all_vf.transform_prompt_get("greet", {}, _ctx(), cast("Any", prompt_term), catalog=None)


@pytest.mark.parametrize("bad_meta_version", [123, None, "", "   ", "not-semver", "01.0.0"])
@pytest.mark.asyncio
async def test_version_filter_rejects_invalid_request_meta_version(bad_meta_version: Any) -> None:
    """`VersionFilter` rejects non-string or invalid SemVer values in `context.meta[VERSION_META_KEY]`."""
    tools = [ToolDescriptor(name="search", version="1.0.0")]
    vf = VersionFilter(deduplicate="all")

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "version": ver, "exact": exact}

    with pytest.raises(JSONRPCErrorException) as exc:
        await run_tool_call_pipeline(
            [vf],
            "search",
            {},
            _ctx(meta={VERSION_META_KEY: bad_meta_version}),
            terminal,
            list_tools=_async_const(tools),
        )
    assert exc.value.error.code == INVALID_PARAMS


@pytest.mark.asyncio
async def test_scoped_provider_with_real_transforms() -> None:
    """`ScopedProvider` composes with real `Namespace`, `ToolTransform`, `Visibility`, and `VersionFilter`."""
    calls: list[tuple[str, dict[str, Any], str | None, bool]] = []

    async def list_tools(_ctx: MCPRequestContext | None) -> Sequence[ToolDescriptor]:
        return [
            ToolDescriptor(name="create", version="1.0.0", tags=("public",)),
            ToolDescriptor(name="create", version="2.0.0", tags=("public",)),
            ToolDescriptor(name="nuke", version="2.0.0", tags=("danger",)),
        ]

    async def call_tool(
        name: str, args: dict[str, Any], _ctx: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        calls.append((name, dict(args), ver, exact))
        return {"content": [{"type": "text", "text": f"{name}:{ver}:{exact}"}], "isError": False}

    local = LocalProvider(name="billing_local", list_tools=list_tools, call_tool=call_tool)
    scoped = ScopedProvider(
        local,
        transforms=[
            VersionFilter(max_version="2.0.0", deduplicate="highest"),
            Visibility.deny(tags=["danger"]),
            ToolTransform("create", name="create_item", arg_renames={"id": "item_id"}),
            Namespace("billing"),
        ],
    )

    listed = await scoped.list_tools(_ctx())
    assert [t.name for t in listed] == ["billing_create_item"]
    result = await scoped.call_tool("billing_create_item", {"item_id": "9"}, _ctx())
    assert result["content"][0]["text"] == "create:2.0.0:True"
    assert calls == [("create", {"id": "9"}, "2.0.0", True)]

    with pytest.raises(JSONRPCErrorException):
        await scoped.call_tool("billing_nuke", {}, _ctx())


@pytest.mark.parametrize("resource_mode", ["path", "scheme"])
@pytest.mark.asyncio
async def test_stacked_namespaces_round_trip(resource_mode: Literal["path", "scheme"]) -> None:
    """Stacked `Namespace` transforms compose reversibly across tools, prompts, resources, and templates."""
    stack: list[Transform] = [
        Namespace("sub", resource_mode=resource_mode),
        Namespace("top", resource_mode=resource_mode),
    ]
    listed_tools = await apply_tool_transforms(stack, [ToolDescriptor(name="ping")], None)
    listed_resources = await apply_resource_transforms(stack, [ResourceDescriptor(uri="db://a/b", name="ab")], None)
    listed_templates = await apply_template_transforms(
        stack, [ResourceTemplateDescriptor(uri_template="db://items/{id}", name="items")], None
    )
    listed_prompts = await apply_prompt_transforms(stack, [PromptDescriptor(name="ask")], None)

    assert listed_tools[0].name == "top_sub_ping"
    assert listed_tools[0].original_name == "ping"
    assert listed_prompts[0].name == "top_sub_ask"

    async def tool_term(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    async def res_term(uri: str, _c: MCPRequestContext | None, _v: str | None, _e: bool) -> dict[str, Any]:
        return {"uri": uri}

    async def prompt_term(
        name: str, args: dict[str, str], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    assert await run_tool_call_pipeline(stack, "top_sub_ping", {}, None, tool_term) == {"name": "ping", "args": {}}
    assert await run_resource_read_pipeline(stack, listed_resources[0].uri, None, res_term) == {"uri": "db://a/b"}
    concrete_template_uri = listed_templates[0].uri_template.replace("{id}", "12")
    assert match_uri(listed_templates[0].uri_template, concrete_template_uri) == {"id": "12"}
    assert await run_resource_read_pipeline(stack, concrete_template_uri, None, res_term) == {"uri": "db://items/12"}
    assert await run_prompt_get_pipeline(stack, "top_sub_ask", {}, None, prompt_term) == {"name": "ask", "args": {}}


@pytest.mark.asyncio
async def test_version_filter_stacked_and_static_template_fallback() -> None:
    """Stacked `VersionFilter`s, template fallback under `deduplicate='all'`, and malformed templates behave safely."""
    vf_inner = VersionFilter(min_version="1.0.0", deduplicate="all")
    vf_outer = VersionFilter(max_version="2.0.0", deduplicate="highest")
    assert vf_inner.min_version == "1.0.0"
    assert vf_outer.max_version == "2.0.0"
    assert vf_outer.include_unversioned is True
    assert vf_outer.deduplicate == "highest"

    tools = [
        ToolDescriptor(name="search", version="0.5.0"),
        ToolDescriptor(name="search", version="1.0.0"),
        ToolDescriptor(name="search", version="2.0.0"),
        ToolDescriptor(name="search", version="3.0.0"),
        ToolDescriptor(name="search", version="corrupt-version"),
    ]
    listed = await apply_tool_transforms([vf_inner, vf_outer], tools, _ctx())
    assert [t.version for t in listed] == ["2.0.0"]

    async def tool_term(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "version": ver, "exact": exact}

    assert await run_tool_call_pipeline(
        [vf_inner, vf_outer], "search", {}, _ctx(), tool_term, list_tools=_async_const(tools)
    ) == {"name": "search", "version": "2.0.0", "exact": True}

    resources = [ResourceDescriptor(uri="doc://guide", name="guide", version="1.0.0")]
    templates = [
        ResourceTemplateDescriptor(uri_template="doc://{unclosed", name="broken", version="2.0.0"),
        ResourceTemplateDescriptor(uri_template="doc://{slug}", name="slug_tpl", version="2.0.0"),
    ]
    assert [r.version for r in await apply_resource_transforms([vf_outer], resources, _ctx())] == ["1.0.0"]
    assert [t.name for t in await apply_template_transforms([vf_outer], templates, _ctx())] == ["broken", "slug_tpl"]

    async def res_term(uri: str, _c: MCPRequestContext | None, ver: str | None, exact: bool) -> dict[str, Any]:
        return {"uri": uri, "version": ver, "exact": exact}

    assert await run_resource_read_pipeline(
        [VersionFilter(deduplicate="all")],
        "doc://guide",
        _ctx(meta={VERSION_META_KEY: "2.0.0"}),
        res_term,
        list_resources=_async_const(resources),
        list_resource_templates=_async_const(templates),
    ) == {"uri": "doc://guide", "version": "2.0.0", "exact": True}

    assert await run_resource_read_pipeline(
        [VersionFilter(min_version="2.0.0", deduplicate="highest")],
        "doc://guide",
        _ctx(),
        res_term,
        list_resources=_async_const(resources),
        list_resource_templates=_async_const(templates),
    ) == {"uri": "doc://guide", "version": "2.0.0", "exact": True}


def test_transforms_lazy_codemode_exports_and_import_hygiene(monkeypatch: pytest.MonkeyPatch) -> None:
    """`transforms.py` lazily forwards `CodeMode` symbols, rejects unknown attributes, and stays cycle-free."""
    assert {"CodeMode", "CodeModeConfig", "CodeModeError"}.issubset(set(dir(transforms_mod)))

    missing_attr = "NoSuchSymbol"
    with pytest.raises(AttributeError, match=r"module 'litestar_mcp\.mcp\.transforms' has no attribute 'NoSuchSymbol'"):
        getattr(transforms_mod, missing_attr)

    fake_codemode = types.ModuleType("litestar_mcp.mcp.codemode")
    sentinel_cm = object()
    sentinel_cfg = object()
    sentinel_err = object()
    setattr(fake_codemode, "CodeMode", sentinel_cm)
    setattr(fake_codemode, "CodeModeConfig", sentinel_cfg)
    setattr(fake_codemode, "CodeModeError", sentinel_err)
    monkeypatch.setitem(sys.modules, "litestar_mcp.mcp.codemode", fake_codemode)

    assert transforms_mod.CodeMode is sentinel_cm
    assert transforms_mod.CodeModeConfig is sentinel_cfg
    assert transforms_mod.CodeModeError is sentinel_err

    repo_root = Path(__file__).resolve().parents[2]
    source_text = (repo_root / "litestar_mcp" / "mcp" / "transforms.py").read_text(encoding="utf-8")
    tree = ast.parse(source_text)
    imported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)

    forbidden = {
        "__future__",
        "litestar_mcp.mcp.registry",
        "litestar_mcp.mcp.service",
        "litestar_mcp.mcp.plugin",
        "litestar_mcp.mcp.app",
        "litestar_mcp.mcp.codemode",
    }
    assert not (imported & forbidden)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("versions", "expected_selected"),
    [
        ([("v1", ("public",)), ("v2", ("secret",))], "v1"),
        ([(None, ("public",)), ("2026-01", ("public",)), ("bad-ver", ("secret",))], "2026-01"),
        ([("2026-01", ("public",)), ("1.0.0", ("public",)), ("2.0.0", ("secret",))], "1.0.0"),
    ],
)
async def test_visibility_handles_opaque_non_semver_versions(
    versions: list[tuple[str | None, tuple[str, ...]]], expected_selected: str | None
) -> None:
    """`Visibility` ranks `None < opaque str < valid SemVer` without crashing on opaque versions."""
    tools = [ToolDescriptor(name="search", version=ver, tags=tags) for ver, tags in versions]

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "version": ver, "exact": exact}

    out = await run_tool_call_pipeline(
        [Visibility.deny(tags=["secret"])], "search", {}, _ctx(), terminal, list_tools=_async_const(tools)
    )
    assert out == {"name": "search", "version": expected_selected, "exact": True}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "expected_method", "expected_count", "received_count"),
    [
        ("tool", "transform_tool_call", 3, 2),
        ("resource", "transform_resource_read", 2, 1),
        ("prompt", "transform_prompt_get", 3, 2),
    ],
)
async def test_invocation_pipeline_call_next_rejects_missing_context(
    kind: Literal["tool", "resource", "prompt"], expected_method: str, expected_count: int, received_count: int
) -> None:
    """`call_next` raises `TypeError` when a transform omits the context argument."""

    class MissingContextTransform(BaseTransform):
        async def transform_tool_call(
            self,
            name: str,
            arguments: dict[str, Any],
            context: MCPRequestContext | None,
            call_next: ToolCallNext,
            *,
            catalog: PipelineCatalog | None = None,
        ) -> dict[str, Any]:
            return cast("dict[str, Any]", await cast("Any", call_next)(name, arguments))

        async def transform_resource_read(
            self,
            uri: str,
            context: MCPRequestContext | None,
            call_next: ResourceReadNext,
            *,
            catalog: PipelineCatalog | None = None,
        ) -> dict[str, Any]:
            return cast("dict[str, Any]", await cast("Any", call_next)(uri))

        async def transform_prompt_get(
            self,
            name: str,
            arguments: dict[str, str],
            context: MCPRequestContext | None,
            call_next: PromptGetNext,
            *,
            catalog: PipelineCatalog | None = None,
        ) -> dict[str, Any]:
            return cast("dict[str, Any]", await cast("Any", call_next)(name, arguments))

    async def tool_or_prompt_terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _ver: str | None, _exact: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    async def resource_terminal(
        uri: str, _c: MCPRequestContext | None, _ver: str | None, _exact: bool
    ) -> dict[str, Any]:
        return {"uri": uri}

    match = f"{expected_method} call_next expects {expected_count} arguments, got {received_count}"
    with pytest.raises(TypeError, match=match):
        if kind == "tool":
            await run_tool_call_pipeline([MissingContextTransform()], "ping", {}, _ctx(), tool_or_prompt_terminal)
        elif kind == "resource":
            await run_resource_read_pipeline([MissingContextTransform()], "res://item", _ctx(), resource_terminal)
        else:
            await run_prompt_get_pipeline([MissingContextTransform()], "greet", {}, _ctx(), tool_or_prompt_terminal)
