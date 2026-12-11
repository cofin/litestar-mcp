"""Unit tests for AST-sandboxed `CodeMode` catalog search, schema inspection, and execution."""

import ast
import textwrap
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any, cast

import anyio
import pytest

from litestar_mcp.core.exceptions import LitestarMCPError
from litestar_mcp.core.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS, JSONRPCError, JSONRPCErrorException
from litestar_mcp.core.serialization import decode_json
from litestar_mcp.mcp import codemode as codemode_mod
from litestar_mcp.mcp import transforms as transforms_mod
from litestar_mcp.mcp.codemode import CodeMode, CodeModeConfig, CodeModeError
from litestar_mcp.mcp.providers import ToolDescriptor
from litestar_mcp.mcp.service import MCPRequestContext
from litestar_mcp.mcp.transforms import (
    Transform,
    VersionFilter,
    Visibility,
    apply_tool_transforms,
    run_tool_call_pipeline,
)


def _ctx(
    *,
    client_id: str = "client-1",
    owner_id: str | None = "tenant-a",
    meta: dict[str, Any] | None = None,
) -> MCPRequestContext:
    """Create a test `MCPRequestContext` with optional frozen metadata."""
    frozen = MappingProxyType(meta) if meta is not None else None
    return MCPRequestContext(client_id=client_id, owner_id=owner_id, meta=frozen)


def _async_tools(
    tools: Sequence[ToolDescriptor],
) -> Callable[[MCPRequestContext | None], Awaitable[Sequence[ToolDescriptor]]]:
    """Build an async descriptor loader returning `tools`."""

    async def _loader(_context: MCPRequestContext | None) -> Sequence[ToolDescriptor]:
        return tools

    return _loader


class _DictSubclass(dict[str, Any]):
    """Custom `dict` subclass used to verify exact `type(obj)` attribute checks."""


class _StrSubclass(str):
    """Custom `str` subclass used to verify exact `type(obj)` attribute checks."""

    __slots__ = ()


def test_codemode_lazy_import_and_module_hygiene() -> None:
    """`CodeMode` symbols resolve via `transforms.py`, inherit cleanly, and stay cycle-free without `eval`/`exec`."""
    assert transforms_mod.CodeMode is CodeMode
    assert transforms_mod.CodeModeConfig is CodeModeConfig
    assert transforms_mod.CodeModeError is CodeModeError
    assert issubclass(CodeModeError, LitestarMCPError)
    assert issubclass(CodeModeError, ValueError)
    assert isinstance(CodeMode(), Transform)

    repo_root = Path(__file__).resolve().parents[2]
    source_text = (repo_root / "litestar_mcp" / "mcp" / "codemode.py").read_text(encoding="utf-8")
    tree = ast.parse(source_text)

    imported: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)

    forbidden_imports = {
        "__future__",
        "litestar_mcp.mcp.registry",
        "litestar_mcp.mcp.service",
        "litestar_mcp.mcp.plugin",
        "litestar_mcp.mcp.app",
        "a2a",
        "google",
        "litestar_queues",
        "opentelemetry",
        "jwt",
        "websockets",
    }
    assert not (imported & forbidden_imports)

    forbidden_calls = {
        node.func.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}
    }
    assert not forbidden_calls
    assert codemode_mod.__all__ == ("CodeMode", "CodeModeConfig", "CodeModeError")


@pytest.mark.parametrize(
    ("kwargs", "exc_type"),
    [
        ({"search_tool_name": ""}, ValueError),
        ({"search_tool_name": "   "}, ValueError),
        ({"schema_tool_name": ""}, ValueError),
        ({"execute_tool_name": "  "}, ValueError),
        ({"search_tool_name": "dup", "schema_tool_name": "dup"}, ValueError),
        ({"search_tool_name": "dup", "execute_tool_name": "dup"}, ValueError),
        ({"schema_tool_name": "dup", "execute_tool_name": "dup"}, ValueError),
        ({"passthrough_tools": cast("Any", ["health"])}, TypeError),
        ({"passthrough_tools": ("",)}, ValueError),
        ({"passthrough_tools": ("  ",)}, ValueError),
        ({"max_search_results": 0}, ValueError),
        ({"max_search_results": -1}, ValueError),
        ({"max_search_results": True}, ValueError),
        ({"max_code_bytes": 0}, ValueError),
        ({"max_ast_nodes": 0}, ValueError),
        ({"max_ast_depth": 0}, ValueError),
        ({"max_tool_calls": 0}, ValueError),
        ({"max_loop_iterations": 0}, ValueError),
        ({"max_steps": 0}, ValueError),
        ({"max_collection_size": 0}, ValueError),
        ({"max_string_length": 0}, ValueError),
        ({"max_int_bits": 0}, ValueError),
        ({"timeout_seconds": 0}, ValueError),
        ({"timeout_seconds": -0.5}, ValueError),
        ({"timeout_seconds": float("inf")}, ValueError),
        ({"timeout_seconds": float("nan")}, ValueError),
        ({"timeout_seconds": True}, ValueError),
    ],
)
def test_codemode_config_validation_errors(kwargs: dict[str, Any], exc_type: type[Exception]) -> None:
    """`CodeModeConfig` rejects empty/duplicate meta-tool names and non-positive or non-finite bounds."""
    with pytest.raises(exc_type):
        CodeModeConfig(**kwargs)


def test_codemode_constructor_rejects_non_config() -> None:
    """`CodeMode` rejects non-`CodeModeConfig` values."""
    with pytest.raises(TypeError, match="CodeModeConfig"):
        CodeMode(config=cast("Any", {"enable_execute": False}))


@pytest.mark.asyncio
async def test_transform_tools_hides_catalog_and_preserves_passthrough() -> None:
    """`transform_tools` exposes meta-tools, omits `execute_code` when disabled, and preserves `passthrough_tools`."""
    catalog_tools = [
        ToolDescriptor(name="health", description="Health check", tags=("ops",)),
        ToolDescriptor(name="create_invoice", description="Create invoice", tags=("billing",)),
        ToolDescriptor(name="delete_user", description="Delete user", tags=("admin",)),
    ]

    default_cm = CodeMode()
    default_listed = await apply_tool_transforms([default_cm], catalog_tools, _ctx())
    assert [tool.name for tool in default_listed] == ["search_tools", "get_tool_schema", "execute_code"]
    assert default_cm.config.enable_execute is True

    read_only_cm = CodeMode(CodeModeConfig(enable_execute=False))
    read_only_listed = await apply_tool_transforms([read_only_cm], catalog_tools, _ctx())
    assert [tool.name for tool in read_only_listed] == ["search_tools", "get_tool_schema"]

    passthrough_cm = CodeMode(CodeModeConfig(passthrough_tools=("health",)))
    passthrough_listed = await apply_tool_transforms([passthrough_cm], catalog_tools, _ctx())
    assert [tool.name for tool in passthrough_listed] == ["search_tools", "get_tool_schema", "execute_code", "health"]

    visible_all_cm = CodeMode(CodeModeConfig(hide_underlying_tools=False))
    visible_all_listed = await apply_tool_transforms([visible_all_cm], catalog_tools, _ctx())
    assert [tool.name for tool in visible_all_listed] == [
        "search_tools",
        "get_tool_schema",
        "execute_code",
        "health",
        "create_invoice",
        "delete_user",
    ]

    custom_cm = CodeMode(
        CodeModeConfig(
            search_tool_name="find_tools",
            schema_tool_name="inspect_tools",
            execute_tool_name="run_script",
            passthrough_tools=("health",),
        )
    )
    custom_listed = await apply_tool_transforms([custom_cm], catalog_tools, _ctx())
    assert [tool.name for tool in custom_listed] == ["find_tools", "inspect_tools", "run_script", "health"]


@pytest.mark.asyncio
async def test_stateless_pipeline_enforces_visibility_and_version_per_tenant() -> None:
    """Stateless `run_tool_call_pipeline` reflects inner `Visibility` and `VersionFilter` per tenant with zero list cache."""
    raw_tools = [
        ToolDescriptor(
            name="alpha_report",
            description="Tenant A revenue report",
            tags=("tenant-a", "reports"),
            version="2.0.0",
            input_schema={"type": "object", "properties": {"month": {"type": "string"}}, "required": ["month"]},
            output_schema={"type": "object", "properties": {"total": {"type": "integer"}}},
            annotations={"readOnlyHint": True},
        ),
        ToolDescriptor(
            name="beta_ledger",
            description="Tenant B accounting ledger",
            tags=("tenant-b", "reports"),
            version="2.0.0",
        ),
        ToolDescriptor(name="shared_ping", description="Shared ping v1", tags=("shared",), version="1.0.0"),
        ToolDescriptor(name="shared_ping", description="Shared ping v2", tags=("shared",), version="2.0.0"),
    ]

    def _tenant_visibility(_kind: str, descriptor: Any, ctx: MCPRequestContext | None) -> bool:
        if "shared" in descriptor.tags:
            return True
        return ctx is not None and ctx.owner_id is not None and ctx.owner_id in descriptor.tags

    transforms: list[Transform] = [
        VersionFilter(min_version="2.0.0", deduplicate="highest"),
        Visibility(_tenant_visibility),
        CodeMode(),
    ]

    invocations: list[tuple[str, str | None, str | None]] = []

    async def terminal(
        name: str, args: dict[str, Any], ctx: MCPRequestContext | None, ver: str | None, exact: bool
    ) -> dict[str, Any]:
        invocations.append((name, ctx.owner_id if ctx is not None else None, ver))
        return {"tool": name, "args": args, "version": ver, "exact": exact}

    ctx_a = _ctx(owner_id="tenant-a")
    ctx_b = _ctx(owner_id="tenant-b")

    results: dict[str, dict[str, Any]] = {}

    async def _run_tenant_a() -> None:
        results["search_a"] = await run_tool_call_pipeline(
            transforms, "search_tools", {"query": ""}, ctx_a, terminal, list_tools=_async_tools(raw_tools)
        )
        results["schema_a"] = await run_tool_call_pipeline(
            transforms,
            "get_tool_schema",
            {"names": ["alpha_report", "beta_ledger", "shared_ping"]},
            ctx_a,
            terminal,
            list_tools=_async_tools(raw_tools),
        )
        results["exec_a_ok"] = await run_tool_call_pipeline(
            transforms,
            "execute_code",
            {"code": 'r = await call_tool("shared_ping", {"ok": True})\nresult = r'},
            ctx_a,
            terminal,
            list_tools=_async_tools(raw_tools),
        )
        results["exec_a_denied"] = await run_tool_call_pipeline(
            transforms,
            "execute_code",
            {"code": 'result = await call_tool("beta_ledger", {})'},
            ctx_a,
            terminal,
            list_tools=_async_tools(raw_tools),
        )

    async def _run_tenant_b() -> None:
        results["search_b"] = await run_tool_call_pipeline(
            transforms, "search_tools", {"query": ""}, ctx_b, terminal, list_tools=_async_tools(raw_tools)
        )
        results["schema_b"] = await run_tool_call_pipeline(
            transforms,
            "get_tool_schema",
            {"names": ["alpha_report", "beta_ledger"]},
            ctx_b,
            terminal,
            list_tools=_async_tools(raw_tools),
        )
        results["exec_b_ok"] = await run_tool_call_pipeline(
            transforms,
            "execute_code",
            {"code": 'result = await call_tool("beta_ledger", {"year": 2026})'},
            ctx_b,
            terminal,
            list_tools=_async_tools(raw_tools),
        )
        results["exec_b_denied"] = await run_tool_call_pipeline(
            transforms,
            "execute_code",
            {"code": 'result = await call_tool("alpha_report", {"month": "jan"})'},
            ctx_b,
            terminal,
            list_tools=_async_tools(raw_tools),
        )

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run_tenant_a)
        tg.start_soon(_run_tenant_b)

    assert [t["name"] for t in results["search_a"]["structuredContent"]["tools"]] == ["alpha_report", "shared_ping"]
    assert [t["version"] for t in results["search_a"]["structuredContent"]["tools"]] == ["2.0.0", "2.0.0"]
    assert [t["name"] for t in results["search_b"]["structuredContent"]["tools"]] == ["beta_ledger", "shared_ping"]

    schema_a = results["schema_a"]["structuredContent"]
    assert set(schema_a["schemas"].keys()) == {"alpha_report", "shared_ping"}
    assert schema_a["missing"] == ["beta_ledger"]
    assert schema_a["schemas"]["alpha_report"]["outputSchema"] == {
        "type": "object",
        "properties": {"total": {"type": "integer"}},
    }
    assert schema_a["schemas"]["alpha_report"]["annotations"] == {"readOnlyHint": True}
    assert schema_a["schemas"]["alpha_report"]["version"] == "2.0.0"

    schema_b = results["schema_b"]["structuredContent"]
    assert set(schema_b["schemas"].keys()) == {"beta_ledger"}
    assert schema_b["missing"] == ["alpha_report"]

    assert results["exec_a_ok"]["isError"] is False
    assert results["exec_a_ok"]["structuredContent"]["result"]["version"] == "2.0.0"
    assert results["exec_a_denied"]["isError"] is True
    assert results["exec_b_ok"]["isError"] is False
    assert results["exec_b_ok"]["structuredContent"]["result"]["tool"] == "beta_ledger"
    assert results["exec_b_denied"]["isError"] is True

    assert ("beta_ledger", "tenant-a", "2.0.0") not in invocations
    assert ("alpha_report", "tenant-b", "2.0.0") not in invocations


@pytest.mark.parametrize(
    ("max_search_results", "search_args", "expected_names", "expected_total"),
    [
        (20, {"query": ""}, ["create_invoice", "refund_invoice", "list_users"], 3),
        (20, {"query": None, "limit": None}, ["create_invoice", "refund_invoice", "list_users"], 3),
        (2, {"query": ""}, ["create_invoice", "refund_invoice"], 3),
        (20, {"query": "INVOICE"}, ["create_invoice", "refund_invoice"], 2),
        (20, {"query": "invoice write"}, ["create_invoice"], 1),
        (20, {"query": "customer directory"}, ["list_users"], 1),
        (20, {"tags": ["billing"]}, ["create_invoice", "refund_invoice"], 2),
        (20, {"tags": ["BILLING", "write"]}, ["create_invoice"], 1),
        (20, {"tags": ["missing"]}, [], 0),
        (2, {"query": "", "limit": 0}, ["create_invoice"], 3),
        (2, {"query": "", "limit": 99}, ["create_invoice", "refund_invoice"], 3),
    ],
)
@pytest.mark.asyncio
async def test_search_tools_filtering_and_limit_clamping(
    max_search_results: int,
    search_args: dict[str, Any],
    expected_names: list[str],
    expected_total: int,
) -> None:
    """`search_tools` performs case-insensitive multi-token matching, tag filtering, and limit clamping."""
    tools = [
        ToolDescriptor(name="create_invoice", description="Issue invoice", tags=("billing", "write"), version="1.2.0"),
        ToolDescriptor(
            name="refund_invoice", description="Refund invoice", tags=("billing", "refund"), version="1.0.0"
        ),
        ToolDescriptor(name="list_users", description="Customer directory lookup", tags=("users", "read")),
    ]
    cm = CodeMode(CodeModeConfig(max_search_results=max_search_results))

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    res = await run_tool_call_pipeline(
        [cm], "search_tools", search_args, _ctx(), terminal, list_tools=_async_tools(tools)
    )
    assert res["isError"] is False
    structured = res["structuredContent"]
    assert structured["total"] == expected_total
    assert [entry["name"] for entry in structured["tools"]] == expected_names
    assert decode_json(res["content"][0]["text"]) == structured


@pytest.mark.asyncio
async def test_get_tool_schema_returns_deep_copied_schemas_and_deduplicated_missing() -> None:
    """`get_tool_schema` returns deep-copied schemas and deduplicates missing tool names."""
    input_schema: dict[str, Any] = {"type": "object", "properties": {"id": {"type": "string"}}}
    output_schema: dict[str, Any] = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    annotations: dict[str, Any] = {"readOnlyHint": True}
    tools = [
        ToolDescriptor(
            name="get_item",
            description="Fetch an item",
            input_schema=input_schema,
            output_schema=output_schema,
            annotations=annotations,
            version="3.1.0",
        ),
        ToolDescriptor(name="simple_ping", description="Simple ping"),
    ]
    cm = CodeMode()

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    res = await run_tool_call_pipeline(
        [cm],
        "get_tool_schema",
        {"names": ["get_item", "simple_ping", "ghost", "ghost"]},
        _ctx(),
        terminal,
        list_tools=_async_tools(tools),
    )
    assert res["isError"] is False
    structured = res["structuredContent"]
    assert structured["missing"] == ["ghost"]
    assert structured["schemas"]["get_item"] == {
        "description": "Fetch an item",
        "inputSchema": input_schema,
        "outputSchema": output_schema,
        "annotations": annotations,
        "version": "3.1.0",
    }
    assert structured["schemas"]["simple_ping"] == {
        "description": "Simple ping",
        "inputSchema": {"type": "object", "properties": {}},
        "version": None,
    }
    structured["schemas"]["get_item"]["inputSchema"]["properties"]["id"]["type"] = "mutated"
    assert input_schema["properties"]["id"]["type"] == "string"


@pytest.mark.asyncio
async def test_execute_code_happy_path_chaining_comprehensions_and_safe_methods() -> None:
    """`execute_code` chains multiple `await call_tool(...)` calls with comprehensions, loops, and safe methods."""
    tools = [
        ToolDescriptor(name="list_users", description="List users"),
        ToolDescriptor(name="summarize_users", description="Summarize active users"),
    ]

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        if name == "list_users":
            return {
                "items": [
                    {"name": " alice ", "active": True, "score": 10},
                    {"name": " bob ", "active": False, "score": 5},
                    {"name": " charlie ", "active": True, "score": 25},
                ],
                "role": args.get("role"),
            }
        if name == "summarize_users":
            joined = ",".join(args["names"])
            return {"joined": joined, "total_score": args["total_score"]}
        return {"unexpected": name}

    script = textwrap.dedent(
        """
        users = await call_tool("list_users", {"role": "admin"})
        active = [u["name"].strip().upper() for u in users["items"] if u.get("active", False)]
        scores = {u["name"].strip(): u["score"] for u in users["items"] if u.get("active")}
        total = 0
        for idx, val in enumerate(sorted(scores.values(), reverse=True)):
            if idx > 5:
                break
            total += val
        summary = await call_tool("summarize_users", {"names": active, "total_score": total})
        result = {
            "names": active,
            "count": len(active),
            "total": sum(scores.values()),
            "label": "high" if total > 30 else "low",
            "copied_keys": sorted(scores.copy().keys()),
            "list_index": active.copy().index("CHARLIE"),
            "joined": "|".join(active),
            "summary": summary,
        }
        """
    )

    res = await run_tool_call_pipeline(
        [CodeMode()], "execute_code", {"code": script}, _ctx(), terminal, list_tools=_async_tools(tools)
    )
    assert res["isError"] is False, res
    expected_result = {
        "names": ["ALICE", "CHARLIE"],
        "count": 2,
        "total": 35,
        "label": "high",
        "copied_keys": ["alice", "charlie"],
        "list_index": 1,
        "joined": "ALICE|CHARLIE",
        "summary": {"joined": "ALICE,CHARLIE", "total_score": 35},
    }
    assert res["structuredContent"] == {"result": expected_result}
    decoded_text = decode_json(res["content"][0]["text"])
    assert decoded_text["result"]["names"] == ["ALICE", "CHARLIE"]
    assert decoded_text["result"]["summary"] == {"joined": "ALICE,CHARLIE", "total_score": 35}


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("1 + 2 * 3", 7),
        ("x = 4\nx * 5", 20),
        ("result = None\n99", None),
        ("x = 1", None),
        ("a, b = (10, 20)\nresult = a + b", 30),
        (
            "total = 0\nfor i in range(6):\n    if i % 2 == 0:\n        continue\n    total += i\nelse:\n    total += 100\nresult = total",
            109,
        ),
        ("result = 1 < 2 <= 2 < 5 and (3 in [1, 2, 3]) and (4 not in (1, 2))", True),
        ('result = "  Hello World  ".strip().lower().title().startswith(("Hello", "Hi"))', True),
        ('result = "line1\\nline2".splitlines()', ["line1", "line2"]),
        ('result = dict([("a", 1)], b=2)', {"a": 1, "b": 2}),
        ('result = ("a" * 1000).replace("a", "b" * 1000, 1)[:6]', "bbbbbb"),
        ('result = "a-b-c".rsplit("-", 1)', ["a-b", "c"]),
        ("result = [min([3, 1, 2]), max([3, 1, 2]), any([0, 1]), all([1, 2])]", [1, 3, True, True]),
        ('result = list(zip(["a", "b"], [1, 2]))', [("a", 1), ("b", 2)]),
        (
            'result = [len(set([1, 1, 2])), bool(0), float("2.5"), int("ff", 16), round(1.6), abs(-4)]',
            [2, False, 2.5, 255, 2, 4],
        ),
        (
            'result = [str([1, 2]), "abc".capitalize(), "123".isdigit(), "abc".isalpha(), "ab1".isalnum()]',
            ["[1, 2]", "Abc", True, True, True],
        ),
        ('result = ["ababa".find("ba"), "ababa".rfind("ba"), "ababa".count("ba"), [1, 2, 1].count(1)]', [1, 3, 2, 2]),
        ("result = (2 ** 8) // 4 + (7 % 4)", 67),
        ("result = [not False, +5, -5, 10 / 4, False and (1 / 0), True or (1 / 0)]", [True, 5, -5, 2.5, False, True]),
        (
            "result = [1 == 1, 1 != 2, None is None, 1 is not None, 3 > 2, 2 >= 2]",
            [True, True, True, True, True, True],
        ),
        ('result = (0, "a") in enumerate(["a", "b"])', True),
        ("result = sorted(list({1, 2, 3} - {2}))", [1, 3]),
        ("result = [list(range(1, 6, 2)), list(range(6, 0, -2))]", [[1, 3, 5], [6, 4, 2]]),
        ("result = [min(3, 1, 2), max(3, 1, 2), min([], default=0), max([], default=9)]", [1, 3, 0, 9]),
        ('result = list(enumerate(["a", "b"], start=1))', [(1, "a"), (2, "b")]),
        ("result = list(zip([1, 2], [3, 4], strict=True))", [(1, 3), (2, 4)]),
        (
            "result = [int(), int(3.9), float(), float(3), str(), list(), tuple(), round(3.5), round(3.14, None)]",
            [0, 3, 0.0, 3.0, "", [], (), 4, 3],
        ),
        (
            'result = [str(None), str(True), str((1,)), str(set()), str({1}), str({"a": 1})]',
            ["None", "True", "(1,)", "set()", "{1}", "{'a': 1}"],
        ),
        (
            'result = ["  hi  ".lstrip(), "  hi  ".rstrip(), "hello".endswith("lo"), "a  b".split(), "aaa".replace("a", "b", 0)]',
            ["hi  ", "  hi", True, ["a", "b"], "aaa"],
        ),
        (
            'result = [dict({"a": 1}), sorted({"a": 1, "b": 2}.items()), [1] + [2], (1,) + (2,), "a" + "b"]',
            [{"a": 1}, [("a", 1), ("b", 2)], [1, 2], (1, 2), "ab"],
        ),
        ('result = await call_tool(name="echo", arguments={"x": 1})', {"name": "echo", "args": {"x": 1}}),
        ('result = await call_tool("echo")', {"name": "echo", "args": {}}),
    ],
)
@pytest.mark.asyncio
async def test_execute_code_expression_and_control_flow_semantics(code: str, expected: Any) -> None:
    """`execute_code` handles last-expression returns, explicit `result = None`, unpacking, and loop `else`."""

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    res = await run_tool_call_pipeline(
        [CodeMode()],
        "execute_code",
        {"code": code},
        _ctx(),
        terminal,
        list_tools=_async_tools([ToolDescriptor(name="echo", description="Echo tool")]),
    )
    assert res["isError"] is False
    assert res["structuredContent"] == {"result": expected}


@pytest.mark.parametrize(
    "attack_code",
    [
        "import os",
        "from os import system",
        "().__class__.__mro__",
        '"".__class__.__subclasses__()',
        "__builtins__",
        "_private = 1",
        '"{0.__class__.__mro__}".format(1)',
        '"{x.__class__}".format_map({"x": 1})',
        'f"{1}"',
        "eval('1')",
        "exec('1')",
        "open('/etc/passwd')",
        "while True:\n    pass",
        "def f():\n    pass",
        "async def f():\n    pass",
        "class X:\n    pass",
        "lambda x: x",
        "try:\n    x = 1\nexcept:\n    pass",
        "with x:\n    pass",
        "x = 1\ndel x",
        "raise ValueError()",
        "assert False",
        "global x",
        "(x := 1)",
        "[*[1, 2]]",
        '{**{"a": 1}}',
        'dict(a=1, **{"b": 2})',
        "{x for x in [1, 2]}",
        "(x for x in [1, 2])",
        "2 ** 10_000_000",
        "(2 ** 60) ** 5",
        "1 << 10_000_000",
        "1 >> 2",
        "1 & 2",
        "1 | 2",
        "1 ^ 2",
        "~1",
        "1 @ 2",
        '"a" * 10_000_000',
        '10_000_000 * "a"',
        "[0] * 10_000_000",
        "(0,) * 10_000_000",
        's = "a"\ns *= 10_000_000',
        "x = 2\nx **= 10_000_000",
        '"%99999999s" % "a"',
        '("a" * 1000).replace("a", "b" * 1000)',
        '("a" * 1000).join(["x"] * 100)',
        '"a".zfill(10_000_000)',
        '"a".expandtabs(10_000_000)',
        '"a".center(10_000_000)',
        '"a".ljust(10_000_000)',
        '"a".rjust(10_000_000)',
        '"a".translate({})',
        '"a".encode()',
        "range(10_000_000)",
        "list(range(100_000))",
        "sum(range(100_000))",
        "sum([[1], [2]], [])",
        "sorted([1, 2], key=len)",
        "[x for x in range(2_000)]",
        "{x: x for x in range(2_000)}",
        'int("9" * 129)',
        'int("9" * 100)',
        "a = [1]\na[0] = 2",
        "a = {}\na.foo = 1",
        "a = [1]\na[0] += 1",
        'await call_tool("execute_code", {"code": "1 + 1"})',
        'await call_tool("search_tools", {})',
        'await call_tool("get_tool_schema", {"names": ["echo"]})',
        'await call_tool("nonexistent_tool", {})',
        'call_tool("echo", {"msg": "forgot_await"})',
        'a = ["x" * 1000] * 100\nb = [a] * 100\nstr(b)',
        'a = ["x" * 1000] * 100\nb = [a] * 100\nresult = b',
        "1 / 0",
        "syntax error :::",
        "[" * 40 + "1" + "]" * 40,
        "x = 1\n" * 2_000,
        "x = 1\n" * 60,
        "for i in range(40):\n    for j in range(40):\n        pass",
        '("a," * 11_000).split(",")',
        "1 + 2j",
        'b"bytes"',
        "(-2) ** 0.5",
        "{[1]: 2 for x in [1]}",
        "2 ** 60 * 2 ** 60 * 2 ** 60 * 2 ** 60 * 2 ** 60",
        "range(1, 5, 0)",
        "range(1.5)",
        "list(zip([1, 2], [3], strict=True))",
        "min([])",
        "max([])",
        "min(1, 2, default=0)",
        'min(1, "a")',
        'sorted([1, "a"])',
        "sorted([1], bad=1)",
        'int("not-a-number")',
        "int(1e300)",
        'int("10", 99)',
        'float("inf")',
        'float("nan")',
        'float("bad")',
        "round(1.5, 200)",
        'round("a")',
        'abs("a")',
        "dict([(1, 2, 3)])",
        "set([[1]])",
        "len(42)",
        "len([1], bad=1)",
        "list(42)",
        "1 in 42",
        '"a" + 1',
        '1 - "a"',
        '1 / "a"',
        "1 // 0",
        "1 % 0",
        "0 ** -1",
        "1e200 ** 10",
        '"a" * "b"',
        '("a" * 40_000) + ("b" * 40_000)',
        "([0] * 6_000) + ([0] * 6_000)",
        '("a " * 11_000).split()',
        '("a\\n" * 11_000).splitlines()',
        '"abc".split("")',
        '"abc".replace("a", "b", count="bad")',
        '"abc".join([1, 2])',
        "[1, 2].index(99)",
        "[1, 2][10]",
        "[1, 2][::0]",
        '[1, 2]["bad":]',
        "a, b = [1, 2, 3]",
        "x += 1",
        "await 1",
        'call_tool("echo", 123)',
        'call_tool("echo", name="echo")',
        'call_tool("echo", bad=1)',
        '{1: "non-string-key"}',
        "a = (1, 2)\nfor i in range(40):\n    a = (a, a)\nresult = {a}",
        "a = [1, 2]\nb = [1, 2]\nfor i in range(40):\n    a = [a, a]\n    b = [b, b]\nresult = (a == b)",
        "a = 1\nfor i in range(500):\n    a = [a]",
        "{(1, 2)}",
        "{(1, 2): 1}",
        "set([(1, 2)])",
        "dict([((1, 2), 1)])",
        '{"a": 1}.get((1, 2))',
        '(1, 2) in {"a": 1}',
        "break",
        "continue",
        "if True:\n    break",
        "for i in range(2):\n    pass\nelse:\n    break",
        "for i in range(2):\n    pass\nelse:\n    continue",
        '"" * (2 ** 100)',
        "[] * (2 ** 100)",
        "() * (2 ** 100)",
        '"abc".replace("a", "b", 2 ** 100)',
        '"a,b".split(",", 2 ** 100)',
        '"a b".split(None, 2 ** 100)',
        'call_tool("echo", {"x": call_tool("echo", {})})',
        'call_tool("echo", {"x": len})',
        'call_tool("echo", {"x": "".strip})',
        'call_tool("echo", {"x": enumerate([1])})',
    ],
)
@pytest.mark.asyncio
async def test_sandbox_rejects_attack_and_dos_scripts(attack_code: str) -> None:
    """Every sandbox breakout attempt and synchronous-DoS vector fails closed with `isError: True`."""
    tools = [ToolDescriptor(name="echo", description="Echo input")]
    called = 0

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        nonlocal called
        called += 1
        return {"name": name, "args": args}

    res = await run_tool_call_pipeline(
        [CodeMode()], "execute_code", {"code": attack_code}, _ctx(), terminal, list_tools=_async_tools(tools)
    )
    assert res["isError"] is True
    assert "structuredContent" not in res
    assert called == 0


@pytest.mark.asyncio
async def test_sandbox_enforces_step_limit_tool_call_limit_and_timeout() -> None:
    """`CodeMode` enforces `max_steps`, `max_tool_calls`, cooperative checkpointing, and `timeout_seconds`."""
    tools = [
        ToolDescriptor(name="fast", description="Fast tool"),
        ToolDescriptor(name="slow", description="Slow tool"),
    ]
    call_count = 0

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        if name == "slow":
            await anyio.sleep(0.3)
        return {"ok": True, "n": call_count}

    step_cm = CodeMode(CodeModeConfig(max_steps=40))
    step_res = await run_tool_call_pipeline(
        [step_cm],
        "execute_code",
        {"code": "total = 0\nfor i in range(30):\n    total += i\nresult = total"},
        _ctx(),
        terminal,
        list_tools=_async_tools(tools),
    )
    assert step_res["isError"] is True
    assert "steps" in step_res["content"][0]["text"]

    call_cap_cm = CodeMode(CodeModeConfig(max_tool_calls=2))
    call_cap_res = await run_tool_call_pipeline(
        [call_cap_cm],
        "execute_code",
        {"code": 'for i in range(3):\n    await call_tool("fast", {"i": i})'},
        _ctx(),
        terminal,
        list_tools=_async_tools(tools),
    )
    assert call_cap_res["isError"] is True
    assert call_count == 2

    timeout_cm = CodeMode(CodeModeConfig(timeout_seconds=0.05))
    timeout_res = await run_tool_call_pipeline(
        [timeout_cm],
        "execute_code",
        {"code": 'result = await call_tool("slow", {})'},
        _ctx(),
        terminal,
        list_tools=_async_tools(tools),
    )
    assert timeout_res["isError"] is True
    assert "timeout" in timeout_res["content"][0]["text"]

    background_ticks = 0

    async def _ticker() -> None:
        nonlocal background_ticks
        await anyio.lowlevel.checkpoint()
        background_ticks += 1

    async def _run_loop() -> None:
        loop_res = await run_tool_call_pipeline(
            [CodeMode()],
            "execute_code",
            {"code": "total = 0\nfor i in range(150):\n    total += i\nresult = total"},
            _ctx(),
            terminal,
            list_tools=_async_tools(tools),
        )
        assert loop_res["isError"] is False
        assert loop_res["structuredContent"] == {"result": 11_175}

    async with anyio.create_task_group() as tg:
        tg.start_soon(_run_loop)
        tg.start_soon(_ticker)
    assert background_ticks == 1


@pytest.mark.asyncio
async def test_exact_type_attribute_allowlist_rejects_subclasses() -> None:
    """Attribute allowlist checks exact `type(obj)` and rejects methods on `dict`/`str` subclasses."""
    tools = [ToolDescriptor(name="subclassed", description="Returns custom subclasses")]

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"d": _DictSubclass(a=1), "s": _StrSubclass("HELLO")}

    dict_res = await run_tool_call_pipeline(
        [CodeMode()],
        "execute_code",
        {"code": 'out = await call_tool("subclassed", {})\nresult = out["d"].get("a")'},
        _ctx(),
        terminal,
        list_tools=_async_tools(tools),
    )
    assert dict_res["isError"] is True

    str_res = await run_tool_call_pipeline(
        [CodeMode()],
        "execute_code",
        {"code": 'out = await call_tool("subclassed", {})\nresult = out["s"].lower()'},
        _ctx(),
        terminal,
        list_tools=_async_tools(tools),
    )
    assert str_res["isError"] is True


@pytest.mark.asyncio
async def test_direct_hidden_tool_call_and_disabled_execute_rejected() -> None:
    """Direct `tools/call` rejects hidden tools and disabled `execute_code` with `INVALID_PARAMS`."""
    tools = [
        ToolDescriptor(name="secret_tool", description="Hidden tool"),
        ToolDescriptor(name="health", description="Passthrough health check"),
    ]

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"called": name, "args": args}

    cm = CodeMode(CodeModeConfig(passthrough_tools=("health",)))
    with pytest.raises(JSONRPCErrorException) as hidden_exc:
        await run_tool_call_pipeline([cm], "secret_tool", {}, _ctx(), terminal, list_tools=_async_tools(tools))
    assert hidden_exc.value.error.code == INVALID_PARAMS
    assert hidden_exc.value.error.message == "Tool not found: secret_tool"

    health_res = await run_tool_call_pipeline([cm], "health", {}, _ctx(), terminal, list_tools=_async_tools(tools))
    assert health_res == {"called": "health", "args": {}}

    open_cm = CodeMode(CodeModeConfig(hide_underlying_tools=False))
    open_res = await run_tool_call_pipeline(
        [open_cm], "secret_tool", {}, _ctx(), terminal, list_tools=_async_tools(tools)
    )
    assert open_res == {"called": "secret_tool", "args": {}}

    no_exec_cm = CodeMode(CodeModeConfig(enable_execute=False))
    with pytest.raises(JSONRPCErrorException) as disabled_exc:
        await run_tool_call_pipeline(
            [no_exec_cm], "execute_code", {"code": "1 + 1"}, _ctx(), terminal, list_tools=_async_tools(tools)
        )
    assert disabled_exc.value.error.code == INVALID_PARAMS
    assert disabled_exc.value.error.message == "Tool not found: execute_code"


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("search_tools", {"query": ""}),
        ("get_tool_schema", {"names": ["echo"]}),
        ("execute_code", {"code": "1 + 1"}),
    ],
)
@pytest.mark.asyncio
async def test_codemode_missing_catalog_raises_internal_error(tool_name: str, arguments: dict[str, Any]) -> None:
    """Invoking any `CodeMode` meta-tool with `catalog=None` fails closed with `INTERNAL_ERROR`."""
    cm = CodeMode()

    async def call_next(name: str, args: dict[str, Any], _c: MCPRequestContext | None) -> dict[str, Any]:
        return {"name": name, "args": args}

    with pytest.raises(JSONRPCErrorException) as exc:
        await cm.transform_tool_call(tool_name, arguments, _ctx(), call_next, catalog=None)
    assert exc.value.error.code == INTERNAL_ERROR


@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("search_tools", {"query": 123}),
        ("search_tools", {"tags": "not-a-list"}),
        ("search_tools", {"tags": [123]}),
        ("search_tools", {"limit": True}),
        ("search_tools", {"limit": "10"}),
        ("get_tool_schema", {}),
        ("get_tool_schema", {"names": "not-a-list"}),
        ("get_tool_schema", {"names": [42]}),
        ("execute_code", {}),
        ("execute_code", {"code": 123}),
    ],
)
@pytest.mark.asyncio
async def test_codemode_invalid_meta_tool_params_raise_invalid_params(
    tool_name: str, arguments: dict[str, Any]
) -> None:
    """Malformed meta-tool arguments raise `JSONRPCErrorException(INVALID_PARAMS)`."""

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    with pytest.raises(JSONRPCErrorException) as exc:
        await run_tool_call_pipeline([CodeMode()], tool_name, arguments, _ctx(), terminal, list_tools=_async_tools([]))
    assert exc.value.error.code == INVALID_PARAMS


@pytest.mark.asyncio
async def test_execute_code_wraps_inner_jsonrpc_error_as_is_error() -> None:
    """When an inner tool raises `JSONRPCErrorException`, `execute_code` returns `isError: True`."""
    tools = [ToolDescriptor(name="failing", description="Always fails")]

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message="bad inner arg"))

    res = await run_tool_call_pipeline(
        [CodeMode()],
        "execute_code",
        {"code": 'result = await call_tool("failing", {"x": 1})'},
        _ctx(),
        terminal,
        list_tools=_async_tools(tools),
    )
    assert res["isError"] is True
    assert "bad inner arg" in res["content"][0]["text"]


@pytest.mark.asyncio
async def test_get_tool_schema_keeps_highest_ranked_version() -> None:
    """`get_tool_schema` picks the highest-ranked version across SemVer, opaque, and unversioned tools."""
    tools = [
        ToolDescriptor(name="calc", description="unversioned", version=None),
        ToolDescriptor(name="calc", description="opaque", version="v1"),
        ToolDescriptor(name="calc", description="v1", version="1.0.0"),
        ToolDescriptor(name="calc", description="v2", version="2.0.0"),
        ToolDescriptor(name="calc", description="v1.5", version="1.5.0"),
    ]

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    res = await run_tool_call_pipeline(
        [CodeMode()],
        "get_tool_schema",
        {"names": ["calc"]},
        _ctx(),
        terminal,
        list_tools=_async_tools(tools),
    )
    assert res["isError"] is False
    calc_schema = res["structuredContent"]["schemas"]["calc"]
    assert calc_schema["version"] == "2.0.0"
    assert calc_schema["description"] == "v2"


def _make_deep_dag() -> list[Any]:
    """Build a binary list DAG of depth 40 for comparison DoS regression tests."""
    node: list[Any] = [1, 2]
    for _ in range(40):
        node = [node, node]
    return node


@pytest.mark.asyncio
async def test_execute_code_rejects_double_await_and_tool_returned_dag_comparisons() -> None:
    """Re-awaiting a `call_tool` handle and comparing DAGs returned by a tool fail closed."""
    calls = 0
    dag_a = _make_deep_dag()
    dag_b = _make_deep_dag()

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if name == "dag":
            return {"a": dag_a, "b": dag_b}
        return {"ok": True, "calls": calls}

    tools = [
        ToolDescriptor(name="echo", description="Echo"),
        ToolDescriptor(name="dag", description="Return deep DAG"),
    ]

    double_await_res = await run_tool_call_pipeline(
        [CodeMode()],
        "execute_code",
        {"code": 't = call_tool("echo", {})\na = await t\nb = await t\nresult = [a, b]'},
        _ctx(),
        terminal,
        list_tools=_async_tools(tools),
    )
    assert double_await_res["isError"] is True
    assert "more than once" in double_await_res["content"][0]["text"]
    assert calls == 1

    dag_cmp_res = await run_tool_call_pipeline(
        [CodeMode()],
        "execute_code",
        {"code": 'd = await call_tool("dag", {})\nresult = (d["a"] == d["b"])'},
        _ctx(),
        terminal,
        list_tools=_async_tools(tools),
    )
    assert dag_cmp_res["isError"] is True


@pytest.mark.asyncio
async def test_execute_code_catches_recursion_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """`RecursionError` raised during AST evaluation is caught as `isError: True`."""

    async def _boom(_self: Any, _tree: Any) -> Any:
        msg = "simulated recursion depth overflow"
        raise RecursionError(msg)

    monkeypatch.setattr(codemode_mod._ASTSandboxEvaluator, "execute", _boom)

    async def terminal(
        name: str, args: dict[str, Any], _c: MCPRequestContext | None, _v: str | None, _e: bool
    ) -> dict[str, Any]:
        return {"name": name, "args": args}

    res = await run_tool_call_pipeline(
        [CodeMode()],
        "execute_code",
        {"code": "1 + 1"},
        _ctx(),
        terminal,
        list_tools=_async_tools([]),
    )
    assert res["isError"] is True
    assert "recursion" in res["content"][0]["text"].lower()
