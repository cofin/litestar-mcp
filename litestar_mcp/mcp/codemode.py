"""AST-sandboxed `CodeMode` catalog search, schema inspection, and script execution transform."""

import ast
import copy
import math
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, ClassVar, Final, cast

import anyio
import anyio.lowlevel
import msgspec

from litestar_mcp.core.exceptions import LitestarMCPError
from litestar_mcp.core.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS, JSONRPCError, JSONRPCErrorException
from litestar_mcp.core.serialization import encode_json
from litestar_mcp.mcp.providers import ToolDescriptor
from litestar_mcp.mcp.transforms import BaseTransform, PipelineCatalog, ToolCallNext, _version_rank

if TYPE_CHECKING:
    from litestar_mcp.mcp.service import MCPRequestContext

__all__ = (
    "CodeMode",
    "CodeModeConfig",
    "CodeModeError",
)

_CHECKPOINT_INTERVAL: Final[int] = 64
_MAX_POW_EXPONENT: Final[int] = 64
_MAX_INT_STR_LENGTH: Final[int] = 128
_MAX_ROUND_NDIGITS: Final[int] = 100
_MAX_RESULT_DEPTH: Final[int] = 64
_MAX_CONTAINER_DEPTH: Final[int] = 16
_MIN_RESULT_BUDGET: Final[int] = 4_096
_RESULT_BUDGET_FACTOR: Final[int] = 4
_CONTAINER_TYPES: Final[tuple[type[Any], ...]] = (list, tuple, dict, set, frozenset)
_SCALAR_HASHABLE_TYPES: Final[tuple[type[Any], ...]] = (type(None), bool, int, float, str, bytes)
_DEFAULT_SEARCH_LIMIT: Final[int] = 10
_DISTINCT_META_TOOL_COUNT: Final[int] = 3
_MIN_INT_BASE: Final[int] = 2
_MAX_INT_BASE: Final[int] = 36
_ONE_ARG: Final[int] = 1
_TWO_ARGS: Final[int] = 2
_THREE_ARGS: Final[int] = 3

_ALLOWED_BINOPS: Final[tuple[type[ast.operator], ...]] = (
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
)
_ALLOWED_UNARYOPS: Final[tuple[type[ast.unaryop], ...]] = (ast.UAdd, ast.USub, ast.Not)
_ALLOWED_BOOLOPS: Final[tuple[type[ast.boolop], ...]] = (ast.And, ast.Or)
_ALLOWED_CMPOPS: Final[tuple[type[ast.cmpop], ...]] = (
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.Is,
    ast.IsNot,
    ast.In,
    ast.NotIn,
)
_ALLOWED_EXPR_CONTEXTS: Final[tuple[type[ast.expr_context], ...]] = (ast.Load, ast.Store)
_ALLOWED_AST_NODES: Final[frozenset[type[ast.AST]]] = frozenset(
    (
        ast.Module,
        ast.Expr,
        ast.Assign,
        ast.AugAssign,
        ast.If,
        ast.For,
        ast.Break,
        ast.Continue,
        ast.Pass,
        ast.Await,
        ast.Call,
        ast.Name,
        ast.Constant,
        ast.List,
        ast.Tuple,
        ast.Set,
        ast.Dict,
        ast.Subscript,
        ast.Slice,
        ast.Attribute,
        ast.BinOp,
        ast.UnaryOp,
        ast.BoolOp,
        ast.Compare,
        ast.IfExp,
        ast.ListComp,
        ast.DictComp,
        ast.comprehension,
        ast.keyword,
        *_ALLOWED_BINOPS,
        *_ALLOWED_UNARYOPS,
        *_ALLOWED_BOOLOPS,
        *_ALLOWED_CMPOPS,
        *_ALLOWED_EXPR_CONTEXTS,
    )
)

_DICT_METHODS: Final[frozenset[str]] = frozenset({"get", "keys", "values", "items", "copy"})
_LIST_METHODS: Final[frozenset[str]] = frozenset({"count", "index", "copy"})
_STR_METHODS: Final[frozenset[str]] = frozenset(
    {
        "lower",
        "upper",
        "strip",
        "lstrip",
        "rstrip",
        "startswith",
        "endswith",
        "split",
        "rsplit",
        "splitlines",
        "join",
        "replace",
        "find",
        "rfind",
        "count",
        "title",
        "capitalize",
        "isdigit",
        "isalpha",
        "isalnum",
    }
)
_ALLOWED_METHODS_BY_TYPE: Final[dict[type[Any], frozenset[str]]] = {
    dict: _DICT_METHODS,
    list: _LIST_METHODS,
    str: _STR_METHODS,
}
_ALL_ALLOWED_METHODS: Final[frozenset[str]] = _DICT_METHODS | _LIST_METHODS | _STR_METHODS
_SAFE_ITERABLE_TYPES: Final[frozenset[type[Any]]] = frozenset((list, tuple, set, frozenset, dict, str, range))
_SAFE_SUBSCRIPT_TYPES: Final[frozenset[type[Any]]] = frozenset((dict, list, tuple, str, range))
_BUILTIN_NAMES: Final[frozenset[str]] = frozenset(
    {
        "abs",
        "all",
        "any",
        "bool",
        "call_tool",
        "dict",
        "enumerate",
        "float",
        "int",
        "len",
        "list",
        "max",
        "min",
        "range",
        "round",
        "set",
        "sorted",
        "str",
        "sum",
        "tuple",
        "zip",
    }
)
_ZERO_ARG_STR_METHODS: Final[frozenset[str]] = frozenset(
    {"lower", "upper", "title", "capitalize", "isdigit", "isalpha", "isalnum"}
)
_STRIP_STR_METHODS: Final[frozenset[str]] = frozenset({"strip", "lstrip", "rstrip"})
_PREFIX_STR_METHODS: Final[frozenset[str]] = frozenset({"startswith", "endswith"})
_SPLIT_STR_METHODS: Final[frozenset[str]] = frozenset({"split", "rsplit"})


class CodeModeError(LitestarMCPError, ValueError):
    """Raised when a `CodeMode` script violates syntax, security, or resource limits."""


class CodeModeConfig(msgspec.Struct, frozen=True, kw_only=True):
    """Security and naming configuration for the `CodeMode` catalog transform."""

    search_tool_name: str = "search_tools"
    """Name of the synthesized catalog search meta-tool."""
    schema_tool_name: str = "get_tool_schema"
    """Name of the synthesized schema inspection meta-tool."""
    execute_tool_name: str = "execute_code"
    """Name of the synthesized AST-sandboxed execution meta-tool."""
    enable_execute: bool = True
    """Whether to advertise and allow `execute_code` alongside read-only catalog tools."""
    hide_underlying_tools: bool = True
    """Hide catalog tools from `tools/list` and direct `tools/call` unless listed in `passthrough_tools`."""
    passthrough_tools: tuple[str, ...] = ()
    """Underlying tool names that stay directly visible and callable alongside meta-tools."""
    max_search_results: int = 20
    """Maximum entries returned per `search_tools` invocation."""
    max_code_bytes: int = 8_192
    """Maximum UTF-8 byte length accepted by `execute_code`."""
    max_ast_nodes: int = 200
    """Maximum AST nodes permitted in one `execute_code` program."""
    max_ast_depth: int = 32
    """Maximum AST nesting depth permitted in one `execute_code` program."""
    max_tool_calls: int = 16
    """Maximum `call_tool` invocations permitted per `execute_code` run."""
    max_loop_iterations: int = 1_000
    """Maximum cumulative loop, comprehension, and bounded-builtin iterations per run."""
    max_steps: int = 10_000
    """Maximum total AST evaluation steps permitted per `execute_code` run."""
    max_collection_size: int = 10_000
    """Maximum element count permitted in any `range`, container, or comprehension output."""
    max_string_length: int = 65_536
    """Maximum character length permitted for any string constructed inside `execute_code`."""
    max_int_bits: int = 256
    """Maximum integer bit-length permitted for numeric operations inside `execute_code`."""
    timeout_seconds: float = 10.0
    """Positive finite wall-clock timeout in seconds for one `execute_code` run."""

    def __post_init__(self) -> "None":
        """Validate meta-tool names, positive integer bounds, and finite timeout."""
        meta_names = (
            ("search_tool_name", self.search_tool_name),
            ("schema_tool_name", self.schema_tool_name),
            ("execute_tool_name", self.execute_tool_name),
        )
        for field_name, raw_name in meta_names:
            name_val: Any = raw_name
            if not isinstance(name_val, str) or not name_val.strip():
                msg = f"{field_name} must be a non-empty string, got {name_val!r}"
                raise ValueError(msg)
        if len({self.search_tool_name, self.schema_tool_name, self.execute_tool_name}) != _DISTINCT_META_TOOL_COUNT:
            msg = "CodeMode meta-tool names must be distinct"
            raise ValueError(msg)

        raw_passthrough: Any = self.passthrough_tools
        if not isinstance(raw_passthrough, tuple):
            msg = f"passthrough_tools must be a tuple of strings, got {type(raw_passthrough).__name__}"
            raise TypeError(msg)
        for entry in raw_passthrough:
            if not isinstance(entry, str) or not entry.strip():
                msg = f"passthrough_tools entries must be non-empty strings, got {entry!r}"
                raise ValueError(msg)

        int_limits: tuple[tuple[str, Any], ...] = (
            ("max_search_results", self.max_search_results),
            ("max_code_bytes", self.max_code_bytes),
            ("max_ast_nodes", self.max_ast_nodes),
            ("max_ast_depth", self.max_ast_depth),
            ("max_tool_calls", self.max_tool_calls),
            ("max_loop_iterations", self.max_loop_iterations),
            ("max_steps", self.max_steps),
            ("max_collection_size", self.max_collection_size),
            ("max_string_length", self.max_string_length),
            ("max_int_bits", self.max_int_bits),
        )
        for field_name, limit_val in int_limits:
            if isinstance(limit_val, bool) or not isinstance(limit_val, int) or limit_val <= 0:
                msg = f"{field_name} must be a positive integer, got {limit_val!r}"
                raise ValueError(msg)

        raw_timeout: Any = self.timeout_seconds
        if (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, (int, float))
            or not math.isfinite(raw_timeout)
            or raw_timeout <= 0
        ):
            msg = f"timeout_seconds must be a positive finite number, got {raw_timeout!r}"
            raise ValueError(msg)


class _BreakLoopError(Exception):
    """Internal control-flow signal raised by `break` inside a `CodeMode` loop."""


class _ContinueLoopError(Exception):
    """Internal control-flow signal raised by `continue` inside a `CodeMode` loop."""


class _ToolCallAwaitable:
    """Deferred tool invocation descriptor created by `call_tool(...)` and consumed by `await`."""

    __slots__ = ("arguments", "consumed", "name")

    def __init__(self, name: "str", arguments: "dict[str, Any]") -> "None":
        self.name = name
        self.arguments = arguments
        self.consumed = False


class _BoundSafeMethod:
    """Exact-type-checked method reference bound to a `dict`, `list`, or `str` receiver."""

    __slots__ = ("method_name", "target")

    def __init__(self, target: "Any", method_name: "str") -> "None":
        self.target = target
        self.method_name = method_name


class _SafeBuiltin:
    """Sealed handle identifying one allowlisted `CodeMode` builtin function."""

    __slots__ = ("name",)

    def __init__(self, name: "str") -> "None":
        self.name = name


class _BoundedIterator:
    """Single-use lazy iterator wrapper returned by `enumerate` and `zip`."""

    __slots__ = ("_iterator",)

    def __init__(self, iterator: "Iterator[Any]") -> "None":
        self._iterator = iterator

    def raw_iterator(self) -> "Iterator[Any]":
        """Return the underlying iterator for consumption by `_bounded_iter`."""
        return self._iterator


_INTERNAL_SANDBOX_TYPES: Final[tuple[type[Any], ...]] = (
    _ToolCallAwaitable,
    _BoundSafeMethod,
    _SafeBuiltin,
    _BoundedIterator,
)


class _ExecutionState:
    """Mutable per-run resource accounting for one `execute_code` evaluation."""

    __slots__ = ("config", "loop_iterations", "steps", "tool_calls")

    def __init__(self, config: "CodeModeConfig") -> "None":
        self.config = config
        self.steps = 0
        self.loop_iterations = 0
        self.tool_calls = 0

    async def tick(self) -> "None":
        """Charge one AST evaluation step and yield cooperatively every 64 steps."""
        self.steps += 1
        if self.steps > self.config.max_steps:
            msg = f"Script exceeded maximum evaluation steps ({self.config.max_steps})"
            raise CodeModeError(msg)
        if self.steps % _CHECKPOINT_INTERVAL == 0:
            await anyio.lowlevel.checkpoint()

    def charge_iteration(self) -> "None":
        """Charge one loop, comprehension, or builtin iteration against `max_loop_iterations`."""
        self.loop_iterations += 1
        if self.loop_iterations > self.config.max_loop_iterations:
            msg = f"Script exceeded maximum loop iterations ({self.config.max_loop_iterations})"
            raise CodeModeError(msg)

    def charge_tool_call(self) -> "None":
        """Charge one `call_tool` invocation against `max_tool_calls`."""
        self.tool_calls += 1
        if self.tool_calls > self.config.max_tool_calls:
            msg = f"Script exceeded maximum call_tool invocations ({self.config.max_tool_calls})"
            raise CodeModeError(msg)

    def check_int(self, value: "int") -> "int":
        """Ensure an integer stays within `max_int_bits`."""
        if value.bit_length() > self.config.max_int_bits:
            msg = f"Integer exceeded maximum bit length ({self.config.max_int_bits})"
            raise CodeModeError(msg)
        return value

    def check_str(self, value: "str") -> "str":
        """Ensure a string stays within `max_string_length`."""
        if len(value) > self.config.max_string_length:
            msg = f"String exceeded maximum length ({self.config.max_string_length})"
            raise CodeModeError(msg)
        return value

    def check_collection_size(self, size: "int") -> "None":
        """Ensure a collection element count stays within `max_collection_size`."""
        if size > self.config.max_collection_size:
            msg = f"Collection exceeded maximum size ({self.config.max_collection_size})"
            raise CodeModeError(msg)


def _is_strict_int(value: "Any") -> "bool":
    """Return `True` for `int` values excluding `bool`."""
    return isinstance(value, int) and not isinstance(value, bool)


def _is_numeric(value: "Any") -> "bool":
    """Return `True` for numeric `int` or `float` operands."""
    return isinstance(value, (int, float))


def _is_safe_iterable(value: "Any") -> "bool":
    """Return `True` when `value` is an exact allowlisted iterable or `_BoundedIterator`."""
    return type(value) in _SAFE_ITERABLE_TYPES or isinstance(value, _BoundedIterator)


def _raw_iter(value: "Any") -> "Iterator[Any]":
    """Obtain an iterator from an already validated safe iterable."""
    if isinstance(value, _BoundedIterator):
        return value.raw_iterator()
    iterator: Iterator[Any] = iter(value)
    return iterator


def _validate_assign_target(target: "ast.AST") -> "None":
    """Validate an assignment or loop target is strictly `Name` or a flat `Tuple` of `Name`."""
    if isinstance(target, ast.Name):
        if target.id.startswith("_"):
            msg = f"Identifier starting with '_' is forbidden: {target.id!r}"
            raise CodeModeError(msg)
        return
    if isinstance(target, ast.Tuple):
        if not target.elts:
            msg = "Empty tuple unpacking target is not permitted"
            raise CodeModeError(msg)
        for elt in target.elts:
            if not isinstance(elt, ast.Name):
                msg = f"Unsupported unpacking target node: {type(elt).__name__}"
                raise CodeModeError(msg)
            if elt.id.startswith("_"):
                msg = f"Identifier starting with '_' is forbidden: {elt.id!r}"
                raise CodeModeError(msg)
        return
    msg = f"Unsupported assignment target: {type(target).__name__}"
    raise CodeModeError(msg)


def _validate_attribute_node(node: "ast.Attribute") -> "None":
    """Validate an `ast.Attribute` node against underscore and allowlist rules."""
    if node.attr.startswith("_"):
        msg = f"Attribute starting with '_' is forbidden: {node.attr!r}"
        raise CodeModeError(msg)
    if not isinstance(node.ctx, ast.Load):
        msg = "Attribute assignment is forbidden in CodeMode"
        raise CodeModeError(msg)
    if node.attr not in _ALL_ALLOWED_METHODS:
        msg = f"Attribute {node.attr!r} is not in the CodeMode method allowlist"
        raise CodeModeError(msg)


def _validate_binding_node(node: "ast.AST") -> "None":
    """Validate targets and keyword/comprehension constraints on binding AST nodes."""
    if isinstance(node, ast.Assign):
        for target in node.targets:
            _validate_assign_target(target)
        return
    if isinstance(node, ast.AugAssign):
        if not isinstance(node.target, ast.Name):
            msg = "Augmented assignment target must be a simple variable name"
            raise CodeModeError(msg)
        if node.target.id.startswith("_"):
            msg = f"Identifier starting with '_' is forbidden: {node.target.id!r}"
            raise CodeModeError(msg)
        return
    if isinstance(node, ast.For):
        _validate_assign_target(node.target)
        return
    if isinstance(node, ast.comprehension):
        if node.is_async:
            msg = "Async comprehensions are forbidden in CodeMode"
            raise CodeModeError(msg)
        _validate_assign_target(node.target)
        return
    if isinstance(node, ast.keyword):
        if node.arg is None:
            msg = "Keyword argument unpacking (**kwargs) is forbidden in CodeMode"
            raise CodeModeError(msg)
        if node.arg.startswith("_"):
            msg = f"Keyword argument starting with '_' is forbidden: {node.arg!r}"
            raise CodeModeError(msg)


def _validate_ast_node(node: "ast.AST", config: "CodeModeConfig") -> "None":
    """Validate per-node semantic and security constraints for one AST node."""
    if type(node) not in _ALLOWED_AST_NODES:
        msg = f"Forbidden syntax node in CodeMode script: {type(node).__name__}"
        raise CodeModeError(msg)
    if isinstance(node, ast.Name) and node.id.startswith("_"):
        msg = f"Identifier starting with '_' is forbidden: {node.id!r}"
        raise CodeModeError(msg)
    if isinstance(node, ast.Attribute):
        _validate_attribute_node(node)
    elif isinstance(node, ast.Subscript) and not isinstance(node.ctx, ast.Load):
        msg = "Subscript mutation is forbidden in CodeMode"
        raise CodeModeError(msg)
    elif isinstance(node, (ast.Assign, ast.AugAssign, ast.For, ast.comprehension, ast.keyword)):
        _validate_binding_node(node)
    elif isinstance(node, ast.Dict) and any(key is None for key in node.keys):
        msg = "Dictionary unpacking (**mapping) is forbidden in CodeMode"
        raise CodeModeError(msg)
    elif isinstance(node, ast.Constant):
        _validate_constant_literal(node.value, config)


def _validate_constant_literal(value: "Any", config: "CodeModeConfig") -> "None":
    """Validate literal type and size bounds on an `ast.Constant` value."""
    if value is None or isinstance(value, bool):
        return
    if isinstance(value, int):
        if value.bit_length() > config.max_int_bits:
            msg = f"Integer literal exceeded maximum bit length ({config.max_int_bits})"
            raise CodeModeError(msg)
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            msg = "Non-finite float literal is forbidden in CodeMode"
            raise CodeModeError(msg)
        return
    if isinstance(value, str):
        if len(value) > config.max_string_length:
            msg = f"String literal exceeded maximum length ({config.max_string_length})"
            raise CodeModeError(msg)
        return
    msg = f"Unsupported literal type in CodeMode: {type(value).__name__}"
    raise CodeModeError(msg)


def _parse_and_validate(code: "str", config: "CodeModeConfig") -> "ast.Module":
    """Enforce UTF-8 byte cap, parse Python AST, and validate node count, depth, and allowlist."""
    if len(code.encode("utf-8")) > config.max_code_bytes:
        msg = f"Code length exceeded maximum byte limit ({config.max_code_bytes})"
        raise CodeModeError(msg)
    try:
        tree = ast.parse(code, mode="exec")
    except (SyntaxError, RecursionError, MemoryError) as exc:
        msg = f"CodeMode script failed to parse: {exc}"
        raise CodeModeError(msg) from exc

    node_count = 0
    stack: list[tuple[ast.AST, int, bool]] = [(tree, 0, False)]
    while stack:
        current, depth, in_loop = stack.pop()
        if depth > config.max_ast_depth:
            msg = f"AST nesting depth exceeded maximum ({config.max_ast_depth})"
            raise CodeModeError(msg)
        node_count += 1
        if node_count > config.max_ast_nodes:
            msg = f"AST node count exceeded maximum ({config.max_ast_nodes})"
            raise CodeModeError(msg)
        if isinstance(current, (ast.Break, ast.Continue)) and not in_loop:
            msg = f"{type(current).__name__} outside loop is forbidden in CodeMode"
            raise CodeModeError(msg)
        _validate_ast_node(current, config)
        next_depth = depth + 1
        if isinstance(current, ast.For):
            stack.append((current.target, next_depth, in_loop))
            stack.append((current.iter, next_depth, in_loop))
            stack.extend((body_stmt, next_depth, True) for body_stmt in current.body)
            stack.extend((else_stmt, next_depth, False) for else_stmt in current.orelse)
        else:
            stack.extend((child, next_depth, in_loop) for child in ast.iter_child_nodes(current))
    return tree


class _BoundedStringWriter:
    """Bounded incremental string formatter protecting `str()` against DAG amplification."""

    __slots__ = ("_chunks", "_max_len", "_remaining")

    def __init__(self, max_len: "int") -> "None":
        self._chunks: list[str] = []
        self._max_len = max_len
        self._remaining = max_len

    def append(self, text: "str") -> "None":
        """Append `text` if the remaining character budget permits."""
        if len(text) > self._remaining:
            msg = f"String exceeded maximum length ({self._max_len})"
            raise CodeModeError(msg)
        self._chunks.append(text)
        self._remaining -= len(text)

    def render(self, item: "Any", depth: "int", *, quoted_str: "bool") -> "None":
        """Recursively render `item` within depth and character budgets."""
        if depth > _MAX_RESULT_DEPTH:
            msg = "String formatting exceeded maximum nesting depth"
            raise CodeModeError(msg)
        if isinstance(item, _INTERNAL_SANDBOX_TYPES):
            msg = "Internal sandbox objects cannot be converted to str"
            raise CodeModeError(msg)
        item_type = type(item)
        if item_type is str:
            self.append(repr(item) if quoted_str else item)
            return
        if item is None or item_type in (bool, int, float, range):
            self.append(str(item))
            return
        if item_type in (list, tuple):
            self._render_sequence(item, item_type is tuple, depth)
            return
        if item_type in (set, frozenset):
            self._render_set(item, item_type is frozenset, depth)
            return
        if item_type is dict:
            self._render_dict(item, depth)
            return
        msg = f"Cannot convert {item_type.__name__!r} to str in CodeMode"
        raise CodeModeError(msg)

    def _render_sequence(self, items: "Sequence[Any]", is_tuple: "bool", depth: "int") -> "None":
        open_ch, close_ch = ("(", ")") if is_tuple else ("[", "]")
        self.append(open_ch)
        for idx, elem in enumerate(items):
            if idx:
                self.append(", ")
            self.render(elem, depth + 1, quoted_str=True)
        if is_tuple and len(items) == _ONE_ARG:
            self.append(",")
        self.append(close_ch)

    def _render_set(self, items: "set[Any] | frozenset[Any]", is_frozen: "bool", depth: "int") -> "None":
        if not items:
            self.append("frozenset()" if is_frozen else "set()")
            return
        self.append("{")
        for idx, elem in enumerate(items):
            if idx:
                self.append(", ")
            self.render(elem, depth + 1, quoted_str=True)
        self.append("}")

    def _render_dict(self, mapping: "dict[Any, Any]", depth: "int") -> "None":
        self.append("{")
        for idx, (k, v) in enumerate(mapping.items()):
            if idx:
                self.append(", ")
            self.render(k, depth + 1, quoted_str=True)
            self.append(": ")
            self.render(v, depth + 1, quoted_str=True)
        self.append("}")

    def finish(self) -> "str":
        """Join accumulated chunks into the final bounded string."""
        return "".join(self._chunks)


def _safe_str_format(value: "Any", max_len: "int") -> "str":
    """Render `value` as a string while bounding total output length against DAG amplification."""
    if type(value) is str:
        if len(value) > max_len:
            msg = f"String exceeded maximum length ({max_len})"
            raise CodeModeError(msg)
        return value
    writer = _BoundedStringWriter(max_len)
    writer.render(value, 0, quoted_str=False)
    return writer.finish()


def _check_hashable_key(key: "Any") -> "None":
    """Allow only scalar hashables as `dict` keys and `set` elements to prevent tuple DAG hashing DoS."""
    if type(key) not in _SCALAR_HASHABLE_TYPES:
        msg = f"Unhashable or unsupported key/element type in CodeMode: {type(key).__name__!r}"
        raise CodeModeError(msg)


def _container_children(node: "Any") -> "Iterator[Any]":
    """Yield direct child values of a container without triggering custom mapping/sequence dunders."""
    if isinstance(node, dict):
        for key, val in dict.items(node):
            yield key
            yield val
        return
    yield from node


def _check_container_budget(value: "Any", config: "CodeModeConfig") -> "None":
    """Enforce bounded container nesting depth and structural node count using iterative DAG memoization."""
    if not isinstance(value, _CONTAINER_TYPES):
        return
    max_nodes = max(config.max_collection_size * _RESULT_BUDGET_FACTOR, _MIN_RESULT_BUDGET)
    memo: dict[int, tuple[int, int]] = {}
    in_progress: set[int] = set()
    stack: list[tuple[Any, bool]] = [(value, False)]
    while stack:
        node, visited = stack.pop()
        node_id = id(node)
        if node_id in memo:
            continue
        if not visited:
            if node_id in in_progress:
                msg = "Cyclic container is not permitted in CodeMode"
                raise CodeModeError(msg)
            if len(node) > max_nodes:
                msg = f"Container exceeded maximum structural node budget ({max_nodes})"
                raise CodeModeError(msg)
            in_progress.add(node_id)
            stack.append((node, True))
            stack.extend(
                (child, False)
                for child in _container_children(node)
                if isinstance(child, _CONTAINER_TYPES) and id(child) not in memo
            )
        else:
            in_progress.discard(node_id)
            max_child_depth = 0
            total_nodes = 1
            for child in _container_children(node):
                if isinstance(child, _CONTAINER_TYPES):
                    child_depth, child_nodes = memo[id(child)]
                    max_child_depth = max(max_child_depth, child_depth)
                    total_nodes += child_nodes
                else:
                    total_nodes += 1
                if total_nodes > max_nodes:
                    msg = f"Container exceeded maximum structural node budget ({max_nodes})"
                    raise CodeModeError(msg)
            node_depth = max_child_depth + 1
            if node_depth > _MAX_CONTAINER_DEPTH:
                msg = f"Container exceeded maximum nesting depth ({_MAX_CONTAINER_DEPTH})"
                raise CodeModeError(msg)
            memo[node_id] = (node_depth, total_nodes)


def _validate_result_value(value: "Any", config: "CodeModeConfig") -> "None":
    """Verify the final script result contains no internal wrappers or exponential DAG expansion."""
    max_nodes = max(config.max_collection_size * _RESULT_BUDGET_FACTOR, _MIN_RESULT_BUDGET)
    max_chars = config.max_string_length * _RESULT_BUDGET_FACTOR
    visited_nodes = 0
    total_chars = 0
    stack: list[tuple[Any, int]] = [(value, 0)]
    while stack:
        current, depth = stack.pop()
        if depth > _MAX_RESULT_DEPTH:
            msg = "Script result exceeded maximum nesting depth"
            raise CodeModeError(msg)
        visited_nodes += 1
        if visited_nodes > max_nodes:
            msg = "Script result exceeded maximum serialized element budget"
            raise CodeModeError(msg)
        if isinstance(current, _INTERNAL_SANDBOX_TYPES):
            msg = "Script result cannot contain unawaited call_tool or internal sandbox objects"
            raise CodeModeError(msg)
        if isinstance(current, str):
            total_chars += len(current)
            if total_chars > max_chars:
                msg = "Script result exceeded maximum total string length"
                raise CodeModeError(msg)
        elif isinstance(current, float):
            if not math.isfinite(current):
                msg = "Script result cannot contain non-finite floats"
                raise CodeModeError(msg)
        elif isinstance(current, Mapping):
            for k, v in current.items():
                if not isinstance(k, str):
                    msg = f"Script result mapping keys must be strings, got {type(k).__name__}"
                    raise CodeModeError(msg)
                total_chars += len(k)
                if total_chars > max_chars:
                    msg = "Script result exceeded maximum total string length"
                    raise CodeModeError(msg)
                stack.append((v, depth + 1))
        elif isinstance(current, (list, tuple, set, frozenset)):
            stack.extend((elem, depth + 1) for elem in current)


def _build_structured_result(payload: "dict[str, Any]") -> "dict[str, Any]":
    """Build a non-error MCP `CallToolResult` carrying both text JSON and `structuredContent`."""
    return {
        "content": [{"type": "text", "text": encode_json(payload).decode("utf-8")}],
        "structuredContent": payload,
        "isError": False,
    }


def _build_error_result(message: "str") -> "dict[str, Any]":
    """Build an `isError: True` MCP `CallToolResult` carrying a JSON error object."""
    return {
        "content": [{"type": "text", "text": encode_json({"error": message}).decode("utf-8")}],
        "isError": True,
    }


def _check_no_kwargs(name: "str", kwargs: "dict[str, Any]") -> "None":
    """Reject unexpected keyword arguments for a builtin or method."""
    if kwargs:
        msg = f"{name}() does not accept keyword arguments"
        raise CodeModeError(msg)


def _check_allowed_kwargs(name: "str", kwargs: "dict[str, Any]", allowed: "frozenset[str]") -> "None":
    """Reject any keyword arguments outside `allowed`."""
    unknown = set(kwargs) - allowed
    if unknown:
        msg = f"{name}() received unsupported keyword arguments: {sorted(unknown)}"
        raise CodeModeError(msg)


def _extract_opt_arg(
    func_name: "str",
    args: "list[Any]",
    kwargs: "dict[str, Any]",
    pos_index: "int",
    kw_name: "str",
    default: "Any" = None,
) -> "Any":
    """Extract an optional argument supplied positionally at `pos_index` or by keyword `kw_name`."""
    has_pos = len(args) > pos_index
    if has_pos and kw_name in kwargs:
        msg = f"{func_name}() received multiple values for {kw_name!r}"
        raise CodeModeError(msg)
    if has_pos:
        return args[pos_index]
    return kwargs.get(kw_name, default)


def _check_arg_range(name: "str", args: "list[Any]", minimum: "int", maximum: "int") -> "None":
    """Ensure positional argument count for `name` falls within `[minimum, maximum]`."""
    count = len(args)
    if count < minimum or count > maximum:
        msg = f"{name}() expected between {minimum} and {maximum} positional arguments, got {count}"
        raise CodeModeError(msg)


def _apply_membership_cmp(
    op: "ast.In | ast.NotIn", left: "Any", right: "Any", evaluator: "_ASTSandboxEvaluator"
) -> "bool":
    """Evaluate `in` or `not in` on allowlisted iterables."""
    cfg = evaluator.config
    if isinstance(right, _BoundedIterator):
        _check_container_budget(left, cfg)
        found = False
        for item in evaluator.bounded_iter(right):
            _check_container_budget(item, cfg)
            if item == left:
                found = True
                break
    elif type(right) in _SAFE_ITERABLE_TYPES:
        if type(right) in (set, frozenset, dict):
            _check_hashable_key(left)
        else:
            _check_container_budget(left, cfg)
            _check_container_budget(right, cfg)
        try:
            found = bool(left in right)
        except TypeError as exc:
            msg = f"Invalid membership comparison: {exc}"
            raise CodeModeError(msg) from exc
    else:
        msg = f"Membership test not permitted on {type(right).__name__!r}"
        raise CodeModeError(msg)
    return found if isinstance(op, ast.In) else not found


def _apply_ordering_cmp(op: "ast.cmpop", left: "Any", right: "Any") -> "bool":
    """Evaluate `<`, `<=`, `>`, or `>=` safely."""
    try:
        if isinstance(op, ast.Lt):
            return bool(left < right)
        if isinstance(op, ast.LtE):
            return bool(left <= right)
        if isinstance(op, ast.Gt):
            return bool(left > right)
        if isinstance(op, ast.GtE):
            return bool(left >= right)
    except TypeError as exc:
        msg = f"Invalid comparison operands: {exc}"
        raise CodeModeError(msg) from exc
    msg = f"Unsupported comparison operator: {type(op).__name__}"
    raise CodeModeError(msg)


def _apply_cmp(op: "ast.cmpop", left: "Any", right: "Any", evaluator: "_ASTSandboxEvaluator") -> "bool":
    """Evaluate one comparison operator safely."""
    if isinstance(op, ast.Is):
        return left is right
    if isinstance(op, ast.IsNot):
        return left is not right
    if isinstance(op, (ast.In, ast.NotIn)):
        return _apply_membership_cmp(op, left, right, evaluator)
    _check_container_budget(left, evaluator.config)
    _check_container_budget(right, evaluator.config)
    if isinstance(op, ast.Eq):
        return bool(left == right)
    if isinstance(op, ast.NotEq):
        return bool(left != right)
    return _apply_ordering_cmp(op, left, right)


class _ASTSandboxEvaluator:
    """Async tree-walking AST evaluator enforcing `CodeModeConfig` security and resource caps."""

    __slots__ = ("_call_next", "_context", "_meta_tool_names", "_state", "_visible_tool_names")

    def __init__(
        self,
        *,
        config: "CodeModeConfig",
        visible_tool_names: "frozenset[str]",
        meta_tool_names: "frozenset[str]",
        context: "MCPRequestContext | None",
        call_next: "ToolCallNext",
    ) -> "None":
        self._state = _ExecutionState(config)
        self._visible_tool_names = visible_tool_names
        self._meta_tool_names = meta_tool_names
        self._context = context
        self._call_next = call_next

    @property
    def config(self) -> "CodeModeConfig":
        """Active `CodeModeConfig` governing sandbox bounds."""
        return self._state.config

    def bounded_iter(self, iterable: "Any", *, max_items: "int | None" = None) -> "Iterator[Any]":
        """Iterate a safe iterable while charging `max_loop_iterations` and `max_collection_size`."""
        if not _is_safe_iterable(iterable):
            msg = f"Object of type {type(iterable).__name__!r} is not iterable in CodeMode"
            raise CodeModeError(msg)
        cap = self._state.config.max_collection_size
        limit = cap if max_items is None else min(max_items, cap)
        count = 0
        try:
            for item in _raw_iter(iterable):
                self._state.charge_iteration()
                count += 1
                if count > limit:
                    msg = f"Collection exceeded maximum size ({cap})"
                    raise CodeModeError(msg)
                yield item
        except ValueError as exc:
            msg = f"Iteration error: {exc}"
            raise CodeModeError(msg) from exc

    async def execute(self, tree: "ast.Module") -> "Any":
        """Execute a validated `ast.Module` and return `result` or the last expression value."""
        env: dict[str, Any] = {}
        last_expr_value: Any = None
        for stmt in tree.body:
            if isinstance(stmt, ast.Expr):
                await self._state.tick()
                last_expr_value = await self._eval_expr(stmt.value, env)
            else:
                await self._exec_stmt(stmt, env)
        final_value = env.get("result", last_expr_value)
        _validate_result_value(final_value, self._state.config)
        return final_value

    async def _exec_block(self, statements: "Sequence[ast.stmt]", env: "dict[str, Any]") -> "None":
        """Execute a sequence of statements inside `env`."""
        for stmt in statements:
            await self._exec_stmt(stmt, env)

    async def _exec_stmt(self, stmt: "ast.stmt", env: "dict[str, Any]") -> "None":
        """Execute one AST statement."""
        await self._state.tick()
        if isinstance(stmt, ast.Pass):
            return
        if isinstance(stmt, ast.Expr):
            await self._eval_expr(stmt.value, env)
            return
        if isinstance(stmt, ast.Assign):
            value = await self._eval_expr(stmt.value, env)
            for target in stmt.targets:
                self._assign_target(env, target, value)
            return
        if isinstance(stmt, ast.AugAssign):
            target = cast("ast.Name", stmt.target)
            if target.id not in env:
                msg = f"Undefined variable in augmented assignment: {target.id!r}"
                raise CodeModeError(msg)
            rhs = await self._eval_expr(stmt.value, env)
            env[target.id] = self._apply_binop(stmt.op, env[target.id], rhs)
            return
        if isinstance(stmt, ast.If):
            condition = await self._eval_expr(stmt.test, env)
            branch = stmt.body if condition else stmt.orelse
            await self._exec_block(branch, env)
            return
        if isinstance(stmt, ast.For):
            await self._exec_for(stmt, env)
            return
        if isinstance(stmt, ast.Break):
            raise _BreakLoopError
        if isinstance(stmt, ast.Continue):
            raise _ContinueLoopError
        msg = f"Unsupported statement: {type(stmt).__name__}"
        raise CodeModeError(msg)

    async def _exec_for(self, stmt: "ast.For", env: "dict[str, Any]") -> "None":
        """Execute a bounded `for` loop with `break`, `continue`, and `else` support."""
        iterable = await self._eval_expr(stmt.iter, env)
        broke = False
        for item in self.bounded_iter(iterable):
            await self._state.tick()
            self._assign_target(env, stmt.target, item)
            try:
                await self._exec_block(stmt.body, env)
            except _ContinueLoopError:
                continue
            except _BreakLoopError:
                broke = True
                break
        if not broke and stmt.orelse:
            await self._exec_block(stmt.orelse, env)

    def _assign_target(self, env: "dict[str, Any]", target: "ast.AST", value: "Any") -> "None":
        """Bind `value` to a validated `Name` or flat `Tuple` of `Name` targets."""
        if isinstance(target, ast.Name):
            env[target.id] = value
            return
        tuple_target = cast("ast.Tuple", target)
        expected = len(tuple_target.elts)
        items = list(self.bounded_iter(value, max_items=expected + 1))
        if len(items) != expected:
            msg = f"Unpacking expected {expected} values, got {len(items)}"
            raise CodeModeError(msg)
        for elt, item in zip(tuple_target.elts, items, strict=True):
            name_node = cast("ast.Name", elt)
            env[name_node.id] = item

    async def _eval_expr(self, node: "ast.expr", env: "dict[str, Any]") -> "Any":
        """Evaluate one AST expression via dispatch table."""
        await self._state.tick()
        handler = self._EXPR_DISPATCH.get(type(node))
        if handler is None:
            msg = f"Unsupported expression: {type(node).__name__}"
            raise CodeModeError(msg)
        return await handler(self, node, env)

    async def _eval_constant(self, node: "ast.Constant", env: "dict[str, Any]") -> "Any":
        return node.value

    async def _eval_name(self, node: "ast.Name", env: "dict[str, Any]") -> "Any":
        if node.id in env:
            return env[node.id]
        if node.id in _BUILTIN_NAMES:
            return _SafeBuiltin(node.id)
        msg = f"Undefined variable: {node.id!r}"
        raise CodeModeError(msg)

    async def _eval_list(self, node: "ast.List", env: "dict[str, Any]") -> "list[Any]":
        self._state.check_collection_size(len(node.elts))
        result = [await self._eval_expr(elt, env) for elt in node.elts]
        _check_container_budget(result, self._state.config)
        return result

    async def _eval_tuple(self, node: "ast.Tuple", env: "dict[str, Any]") -> "tuple[Any, ...]":
        self._state.check_collection_size(len(node.elts))
        result = tuple([await self._eval_expr(elt, env) for elt in node.elts])
        _check_container_budget(result, self._state.config)
        return result

    async def _eval_set(self, node: "ast.Set", env: "dict[str, Any]") -> "set[Any]":
        self._state.check_collection_size(len(node.elts))
        out: set[Any] = set()
        for elt in node.elts:
            item = await self._eval_expr(elt, env)
            _check_hashable_key(item)
            out.add(item)
        return out

    async def _eval_dict(self, node: "ast.Dict", env: "dict[str, Any]") -> "dict[Any, Any]":
        self._state.check_collection_size(len(node.keys))
        out: dict[Any, Any] = {}
        for key_node, val_node in zip(node.keys, node.values, strict=True):
            if key_node is None:
                msg = "Dictionary unpacking is forbidden in CodeMode"
                raise CodeModeError(msg)
            key = await self._eval_expr(key_node, env)
            _check_hashable_key(key)
            val = await self._eval_expr(val_node, env)
            out[key] = val
        _check_container_budget(out, self._state.config)
        return out

    async def _eval_attribute(self, node: "ast.Attribute", env: "dict[str, Any]") -> "_BoundSafeMethod":
        target = await self._eval_expr(node.value, env)
        allowed = _ALLOWED_METHODS_BY_TYPE.get(type(target))
        if allowed is None or node.attr not in allowed:
            msg = f"Attribute {node.attr!r} is not permitted on {type(target).__name__!r}"
            raise CodeModeError(msg)
        return _BoundSafeMethod(target, node.attr)

    async def _eval_subscript(self, node: "ast.Subscript", env: "dict[str, Any]") -> "Any":
        target = await self._eval_expr(node.value, env)
        if type(target) not in _SAFE_SUBSCRIPT_TYPES:
            msg = f"Indexing is not permitted on {type(target).__name__!r}"
            raise CodeModeError(msg)
        if isinstance(node.slice, ast.Slice):
            return await self._eval_slice(target, node.slice, env)
        index = await self._eval_expr(node.slice, env)
        if type(target) is dict:
            _check_hashable_key(index)
        try:
            return target[index]
        except (KeyError, IndexError, TypeError) as exc:
            msg = f"Subscript lookup failed: {exc}"
            raise CodeModeError(msg) from exc

    async def _eval_slice(self, target: "Any", slice_node: "ast.Slice", env: "dict[str, Any]") -> "Any":
        lower = await self._eval_expr(slice_node.lower, env) if slice_node.lower is not None else None
        upper = await self._eval_expr(slice_node.upper, env) if slice_node.upper is not None else None
        step = await self._eval_expr(slice_node.step, env) if slice_node.step is not None else None
        for bound in (lower, upper, step):
            if bound is not None and not _is_strict_int(bound):
                msg = f"Slice indices must be integers or None, got {type(bound).__name__!r}"
                raise CodeModeError(msg)
        try:
            sliced = target[slice(lower, upper, step)]
        except (TypeError, ValueError, IndexError, OverflowError) as exc:
            msg = f"Slice evaluation failed: {exc}"
            raise CodeModeError(msg) from exc
        if type(sliced) is str:
            return self._state.check_str(sliced)
        if type(sliced) in (list, tuple, range):
            self._state.check_collection_size(len(sliced))
        return sliced

    async def _eval_binop(self, node: "ast.BinOp", env: "dict[str, Any]") -> "Any":
        left = await self._eval_expr(node.left, env)
        right = await self._eval_expr(node.right, env)
        return self._apply_binop(node.op, left, right)

    async def _eval_unaryop(self, node: "ast.UnaryOp", env: "dict[str, Any]") -> "Any":
        operand = await self._eval_expr(node.operand, env)
        if isinstance(node.op, ast.Not):
            return not operand
        if not _is_numeric(operand):
            msg = f"Unary operator requires numeric operand, got {type(operand).__name__!r}"
            raise CodeModeError(msg)
        res = +operand if isinstance(node.op, ast.UAdd) else -operand
        if isinstance(res, int):
            return self._state.check_int(res)
        return res

    async def _eval_boolop(self, node: "ast.BoolOp", env: "dict[str, Any]") -> "Any":
        is_and = isinstance(node.op, ast.And)
        result: Any = None
        for expr in node.values:
            result = await self._eval_expr(expr, env)
            if (is_and and not result) or (not is_and and result):
                return result
        return result

    async def _eval_compare(self, node: "ast.Compare", env: "dict[str, Any]") -> "bool":
        left = await self._eval_expr(node.left, env)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            right = await self._eval_expr(comparator, env)
            if not _apply_cmp(op, left, right, self):
                return False
            left = right
        return True

    async def _eval_ifexp(self, node: "ast.IfExp", env: "dict[str, Any]") -> "Any":
        condition = await self._eval_expr(node.test, env)
        branch = node.body if condition else node.orelse
        return await self._eval_expr(branch, env)

    async def _eval_listcomp(self, node: "ast.ListComp", env: "dict[str, Any]") -> "list[Any]":
        output: list[Any] = []

        async def _emit(comp_env: "dict[str, Any]") -> "None":
            self._state.check_collection_size(len(output) + 1)
            item = await self._eval_expr(node.elt, comp_env)
            _check_container_budget(item, self._state.config)
            output.append(item)

        await self._walk_generators(node.generators, 0, dict(env), _emit)
        _check_container_budget(output, self._state.config)
        return output

    async def _eval_dictcomp(self, node: "ast.DictComp", env: "dict[str, Any]") -> "dict[Any, Any]":
        output: dict[Any, Any] = {}

        async def _emit(comp_env: "dict[str, Any]") -> "None":
            key = await self._eval_expr(node.key, comp_env)
            _check_hashable_key(key)
            val = await self._eval_expr(node.value, comp_env)
            _check_container_budget(val, self._state.config)
            is_new = key not in output
            if is_new:
                self._state.check_collection_size(len(output) + 1)
            output[key] = val

        await self._walk_generators(node.generators, 0, dict(env), _emit)
        _check_container_budget(output, self._state.config)
        return output

    async def _walk_generators(
        self,
        generators: "Sequence[ast.comprehension]",
        index: "int",
        comp_env: "dict[str, Any]",
        emit: "Callable[[dict[str, Any]], Any]",
    ) -> "None":
        """Recursively evaluate bounded comprehension generators."""
        if index >= len(generators):
            await emit(comp_env)
            return
        gen = generators[index]
        iterable = await self._eval_expr(gen.iter, comp_env)
        for item in self.bounded_iter(iterable):
            await self._state.tick()
            self._assign_target(comp_env, gen.target, item)
            matched = True
            for cond in gen.ifs:
                if not await self._eval_expr(cond, comp_env):
                    matched = False
                    break
            if matched:
                await self._walk_generators(generators, index + 1, comp_env, emit)

    async def _eval_await(self, node: "ast.Await", env: "dict[str, Any]") -> "Any":
        awaitable = await self._eval_expr(node.value, env)
        if not isinstance(awaitable, _ToolCallAwaitable):
            msg = "Only call_tool(...) expressions may be awaited in CodeMode"
            raise CodeModeError(msg)
        if awaitable.consumed:
            msg = "Tool call awaitable cannot be awaited more than once"
            raise CodeModeError(msg)
        awaitable.consumed = True
        try:
            context = replace(self._context, _run_inline=True) if self._context is not None else None
            return await self._call_next(awaitable.name, dict(awaitable.arguments), context)
        except JSONRPCErrorException as exc:
            msg = f"Tool {awaitable.name!r} failed: {exc.error.message}"
            raise CodeModeError(msg) from exc

    async def _eval_call(self, node: "ast.Call", env: "dict[str, Any]") -> "Any":
        callee = await self._eval_expr(node.func, env)
        args = [await self._eval_expr(arg, env) for arg in node.args]
        kwargs: dict[str, Any] = {}
        for kw in node.keywords:
            if kw.arg is None:
                msg = "Keyword argument unpacking is forbidden in CodeMode"
                raise CodeModeError(msg)
            kwargs[kw.arg] = await self._eval_expr(kw.value, env)
        if isinstance(callee, _SafeBuiltin):
            return self._invoke_builtin(callee.name, args, kwargs)
        if isinstance(callee, _BoundSafeMethod):
            return self._invoke_method(callee, args, kwargs)
        msg = f"Calling {type(callee).__name__!r} is not permitted in CodeMode"
        raise CodeModeError(msg)

    def _apply_binop(self, op: "ast.operator", left: "Any", right: "Any") -> "Any":
        """Apply a binary operator with pre-execution synchronous DoS guards."""
        handler = self._BINOP_DISPATCH.get(type(op))
        if handler is None:
            msg = f"Unsupported binary operator: {type(op).__name__}"
            raise CodeModeError(msg)
        return handler(self, left, right)

    def _op_add(self, left: "Any", right: "Any") -> "Any":
        if type(left) is str and type(right) is str:
            if len(left) + len(right) > self._state.config.max_string_length:
                msg = f"String concatenation exceeded maximum length ({self._state.config.max_string_length})"
                raise CodeModeError(msg)
            return left + right
        if type(left) is type(right) and type(left) in (list, tuple):
            self._state.check_collection_size(len(left) + len(right))
            result = left + right
            _check_container_budget(result, self._state.config)
            return result
        if _is_numeric(left) and _is_numeric(right):
            res = left + right
            if isinstance(res, int):
                return self._state.check_int(res)
            if not math.isfinite(res):
                msg = "Numeric overflow in addition"
                raise CodeModeError(msg)
            return res
        msg = f"Unsupported operand types for +: {type(left).__name__!r} and {type(right).__name__!r}"
        raise CodeModeError(msg)

    def _op_sub(self, left: "Any", right: "Any") -> "Any":
        if type(left) is set and type(right) is set:
            return left - right
        if _is_numeric(left) and _is_numeric(right):
            res = left - right
            if isinstance(res, int):
                return self._state.check_int(res)
            if not math.isfinite(res):
                msg = "Numeric overflow in subtraction"
                raise CodeModeError(msg)
            return res
        msg = f"Unsupported operand types for -: {type(left).__name__!r} and {type(right).__name__!r}"
        raise CodeModeError(msg)

    def _op_mult(self, left: "Any", right: "Any") -> "Any":
        if type(left) is str and isinstance(right, int):
            return self._repeat_str(left, right)
        if isinstance(left, int) and type(right) is str:
            return self._repeat_str(right, left)
        if (type(left) is list or type(left) is tuple) and isinstance(right, int):
            return self._repeat_seq(left, right)
        if isinstance(left, int) and (type(right) is list or type(right) is tuple):
            return self._repeat_seq(right, left)
        if isinstance(left, int) and isinstance(right, int):
            if left.bit_length() + right.bit_length() > self._state.config.max_int_bits:
                msg = f"Integer multiplication exceeded maximum bit length ({self._state.config.max_int_bits})"
                raise CodeModeError(msg)
            return self._state.check_int(left * right)
        if _is_numeric(left) and _is_numeric(right):
            res = left * right
            if not math.isfinite(res):
                msg = "Numeric overflow in multiplication"
                raise CodeModeError(msg)
            return res
        msg = f"Unsupported operand types for *: {type(left).__name__!r} and {type(right).__name__!r}"
        raise CodeModeError(msg)

    def _repeat_str(self, text: "str", count: "int") -> "str":
        if count <= 0:
            return ""
        if count > self._state.config.max_string_length or len(text) * count > self._state.config.max_string_length:
            msg = f"String repetition exceeded maximum length ({self._state.config.max_string_length})"
            raise CodeModeError(msg)
        try:
            return text * count
        except OverflowError as exc:
            msg = f"String repetition overflowed: {exc}"
            raise CodeModeError(msg) from exc

    def _repeat_seq(self, seq: "list[Any] | tuple[Any, ...]", count: "int") -> "list[Any] | tuple[Any, ...]":
        if count <= 0:
            return [] if type(seq) is list else ()
        if count > self._state.config.max_collection_size or len(seq) * count > self._state.config.max_collection_size:
            msg = f"Sequence repetition exceeded maximum size ({self._state.config.max_collection_size})"
            raise CodeModeError(msg)
        try:
            result = seq * count
        except OverflowError as exc:
            msg = f"Sequence repetition overflowed: {exc}"
            raise CodeModeError(msg) from exc
        _check_container_budget(result, self._state.config)
        return result

    def _op_div(self, left: "Any", right: "Any") -> "float":
        if not (_is_numeric(left) and _is_numeric(right)):
            msg = f"Division requires numeric operands, got {type(left).__name__!r} and {type(right).__name__!r}"
            raise CodeModeError(msg)
        try:
            res = left / right
        except (ZeroDivisionError, OverflowError) as exc:
            msg = f"Division failed: {exc}"
            raise CodeModeError(msg) from exc
        if not math.isfinite(res):
            msg = "Numeric overflow in division"
            raise CodeModeError(msg)
        return float(res)

    def _op_floordiv(self, left: "Any", right: "Any") -> "Any":
        if not (_is_numeric(left) and _is_numeric(right)):
            msg = f"Floor division requires numeric operands, got {type(left).__name__!r} and {type(right).__name__!r}"
            raise CodeModeError(msg)
        try:
            res = left // right
        except (ZeroDivisionError, OverflowError) as exc:
            msg = f"Floor division failed: {exc}"
            raise CodeModeError(msg) from exc
        if isinstance(res, int):
            return self._state.check_int(res)
        if not math.isfinite(res):
            msg = "Numeric overflow in floor division"
            raise CodeModeError(msg)
        return res

    def _op_mod(self, left: "Any", right: "Any") -> "Any":
        if not (_is_numeric(left) and _is_numeric(right)):
            msg = "Modulo operator supports numeric operands only"
            raise CodeModeError(msg)
        try:
            res = left % right
        except (ZeroDivisionError, OverflowError) as exc:
            msg = f"Modulo failed: {exc}"
            raise CodeModeError(msg) from exc
        if isinstance(res, int):
            return self._state.check_int(res)
        if not math.isfinite(res):
            msg = "Numeric error in modulo"
            raise CodeModeError(msg)
        return res

    def _op_pow(self, left: "Any", right: "Any") -> "Any":
        if not (_is_numeric(left) and _is_numeric(right)):
            msg = "Exponentiation requires numeric operands only"
            raise CodeModeError(msg)
        if isinstance(right, float) and not math.isfinite(right):
            msg = "Exponent must be finite"
            raise CodeModeError(msg)
        if abs(right) > _MAX_POW_EXPONENT:
            msg = f"Exponent magnitude exceeded limit ({_MAX_POW_EXPONENT})"
            raise CodeModeError(msg)
        if (
            isinstance(left, int)
            and isinstance(right, int)
            and right > 0
            and abs(left).bit_length() * right > self._state.config.max_int_bits
        ):
            msg = f"Exponentiation result would exceed maximum bit length ({self._state.config.max_int_bits})"
            raise CodeModeError(msg)
        try:
            res = left**right
        except (OverflowError, ZeroDivisionError, ValueError) as exc:
            msg = f"Exponentiation failed: {exc}"
            raise CodeModeError(msg) from exc
        if isinstance(res, complex):
            msg = "Complex results are not supported in CodeMode"
            raise CodeModeError(msg)
        if isinstance(res, int):
            return self._state.check_int(res)
        if not math.isfinite(res):
            msg = "Numeric overflow in exponentiation"
            raise CodeModeError(msg)
        return res

    def _invoke_builtin(self, name: "str", args: "list[Any]", kwargs: "dict[str, Any]") -> "Any":
        handler = self._BUILTIN_DISPATCH.get(name)
        if handler is None:
            msg = f"Builtin {name!r} is not permitted in CodeMode"
            raise CodeModeError(msg)
        return handler(self, args, kwargs)

    def _builtin_call_tool(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "_ToolCallAwaitable":
        _check_allowed_kwargs("call_tool", kwargs, frozenset({"name", "arguments"}))
        _check_arg_range("call_tool", args, 0, _TWO_ARGS)
        tool_name = _extract_opt_arg("call_tool", args, kwargs, 0, "name")
        if not isinstance(tool_name, str) or not tool_name:
            msg = "call_tool() requires a non-empty string tool name"
            raise CodeModeError(msg)
        raw_args = _extract_opt_arg("call_tool", args, kwargs, 1, "arguments")
        if raw_args is None:
            call_args: dict[str, Any] = {}
        elif isinstance(raw_args, Mapping):
            call_args = dict(raw_args)
        else:
            msg = f"call_tool() 'arguments' must be a mapping or None, got {type(raw_args).__name__}"
            raise CodeModeError(msg)
        if tool_name in self._meta_tool_names:
            msg = f"Recursive invocation of CodeMode meta-tool {tool_name!r} is forbidden"
            raise CodeModeError(msg)
        if tool_name not in self._visible_tool_names:
            msg = f"Tool not found or not visible: {tool_name}"
            raise CodeModeError(msg)
        _validate_result_value(call_args, self._state.config)
        _check_container_budget(call_args, self._state.config)
        self._state.charge_tool_call()
        return _ToolCallAwaitable(tool_name, call_args)

    def _builtin_len(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "int":
        _check_no_kwargs("len", kwargs)
        _check_arg_range("len", args, _ONE_ARG, _ONE_ARG)
        if type(args[0]) not in _SAFE_ITERABLE_TYPES:
            msg = f"len() is not permitted on {type(args[0]).__name__!r}"
            raise CodeModeError(msg)
        return len(args[0])

    def _builtin_bool(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "bool":
        _check_no_kwargs("bool", kwargs)
        _check_arg_range("bool", args, 0, _ONE_ARG)
        return bool(args[0]) if args else False

    def _builtin_int(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "int":
        _check_no_kwargs("int", kwargs)
        _check_arg_range("int", args, 0, _TWO_ARGS)
        if not args:
            return 0
        raw = args[0]
        if len(args) == _TWO_ARGS:
            base = args[1]
            if not isinstance(raw, str) or not _is_strict_int(base):
                msg = "int(x, base) requires a string and integer base"
                raise CodeModeError(msg)
            if len(raw) > _MAX_INT_STR_LENGTH:
                msg = f"int() string input exceeded maximum length ({_MAX_INT_STR_LENGTH})"
                raise CodeModeError(msg)
            if base != 0 and not (_MIN_INT_BASE <= base <= _MAX_INT_BASE):
                msg = f"int() base must be 0 or between {_MIN_INT_BASE} and {_MAX_INT_BASE}"
                raise CodeModeError(msg)
            try:
                return self._state.check_int(int(raw, base))
            except ValueError as exc:
                msg = f"Invalid integer literal: {exc}"
                raise CodeModeError(msg) from exc
        if isinstance(raw, str):
            if len(raw) > _MAX_INT_STR_LENGTH:
                msg = f"int() string input exceeded maximum length ({_MAX_INT_STR_LENGTH})"
                raise CodeModeError(msg)
            try:
                return self._state.check_int(int(raw))
            except ValueError as exc:
                msg = f"Invalid integer literal: {exc}"
                raise CodeModeError(msg) from exc
        if isinstance(raw, int):
            return self._state.check_int(int(raw))
        if isinstance(raw, float):
            if not math.isfinite(raw):
                msg = "Cannot convert non-finite float to int"
                raise CodeModeError(msg)
            if abs(raw) >= 1.0 and math.frexp(abs(raw))[1] > self._state.config.max_int_bits:
                msg = f"Float value exceeds maximum integer bit length ({self._state.config.max_int_bits})"
                raise CodeModeError(msg)
            return self._state.check_int(int(raw))
        msg = f"int() cannot convert {type(raw).__name__!r}"
        raise CodeModeError(msg)

    def _builtin_float(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "float":
        _check_no_kwargs("float", kwargs)
        _check_arg_range("float", args, 0, _ONE_ARG)
        if not args:
            return 0.0
        raw = args[0]
        if isinstance(raw, str):
            if len(raw) > _MAX_INT_STR_LENGTH:
                msg = f"float() string input exceeded maximum length ({_MAX_INT_STR_LENGTH})"
                raise CodeModeError(msg)
            try:
                res = float(raw)
            except ValueError as exc:
                msg = f"Invalid float literal: {exc}"
                raise CodeModeError(msg) from exc
        elif _is_numeric(raw):
            try:
                res = float(raw)
            except OverflowError as exc:
                msg = f"Float overflow: {exc}"
                raise CodeModeError(msg) from exc
        else:
            msg = f"float() cannot convert {type(raw).__name__!r}"
            raise CodeModeError(msg)
        if not math.isfinite(res):
            msg = "Non-finite float values are not permitted in CodeMode"
            raise CodeModeError(msg)
        return res

    def _builtin_str(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "str":
        _check_no_kwargs("str", kwargs)
        _check_arg_range("str", args, 0, _ONE_ARG)
        if not args:
            return ""
        return _safe_str_format(args[0], self._state.config.max_string_length)

    def _builtin_abs(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "int | float":
        _check_no_kwargs("abs", kwargs)
        _check_arg_range("abs", args, _ONE_ARG, _ONE_ARG)
        raw = args[0]
        if not _is_numeric(raw):
            msg = f"abs() requires a numeric operand, got {type(raw).__name__!r}"
            raise CodeModeError(msg)
        res = abs(raw)
        if isinstance(res, int):
            return self._state.check_int(res)
        return float(res)

    def _builtin_round(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "int | float":
        _check_no_kwargs("round", kwargs)
        _check_arg_range("round", args, _ONE_ARG, _TWO_ARGS)
        raw = args[0]
        if not _is_numeric(raw):
            msg = f"round() requires a numeric operand, got {type(raw).__name__!r}"
            raise CodeModeError(msg)
        if len(args) == _ONE_ARG:
            res = round(raw)
            return self._state.check_int(res) if isinstance(res, int) else float(res)
        ndigits = args[1]
        if ndigits is None:
            res = round(raw)
            return self._state.check_int(res) if isinstance(res, int) else float(res)
        if not _is_strict_int(ndigits) or abs(ndigits) > _MAX_ROUND_NDIGITS:
            msg = f"round() ndigits must be an integer within ±{_MAX_ROUND_NDIGITS}"
            raise CodeModeError(msg)
        res = round(raw, ndigits)
        if isinstance(res, int):
            return self._state.check_int(res)
        return float(res)

    def _builtin_range(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "range":
        _check_no_kwargs("range", kwargs)
        _check_arg_range("range", args, _ONE_ARG, _THREE_ARGS)
        for arg in args:
            if not _is_strict_int(arg):
                msg = f"range() arguments must be integers, got {type(arg).__name__!r}"
                raise CodeModeError(msg)
            self._state.check_int(arg)
        if len(args) == _ONE_ARG:
            start, stop, step = 0, args[0], 1
        elif len(args) == _TWO_ARGS:
            start, stop, step = args[0], args[1], 1
        else:
            start, stop, step = args[0], args[1], args[2]
        if step == 0:
            msg = "range() arg 3 must not be zero"
            raise CodeModeError(msg)
        size = max(0, (stop - start + step - 1) // step) if step > 0 else max(0, (start - stop - step - 1) // (-step))
        self._state.check_collection_size(size)
        return range(start, stop, step)

    def _builtin_list(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "list[Any]":
        _check_no_kwargs("list", kwargs)
        _check_arg_range("list", args, 0, _ONE_ARG)
        if not args:
            return []
        result = list(self.bounded_iter(args[0]))
        _check_container_budget(result, self._state.config)
        return result

    def _builtin_tuple(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "tuple[Any, ...]":
        _check_no_kwargs("tuple", kwargs)
        _check_arg_range("tuple", args, 0, _ONE_ARG)
        if not args:
            return ()
        result = tuple(self.bounded_iter(args[0]))
        _check_container_budget(result, self._state.config)
        return result

    def _builtin_set(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "set[Any]":
        _check_no_kwargs("set", kwargs)
        _check_arg_range("set", args, 0, _ONE_ARG)
        if not args:
            return set()
        out: set[Any] = set()
        for item in self.bounded_iter(args[0]):
            _check_hashable_key(item)
            out.add(item)
        return out

    def _builtin_dict(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "dict[Any, Any]":
        _check_arg_range("dict", args, 0, _ONE_ARG)
        out: dict[Any, Any] = {}
        if args:
            source = args[0]
            if type(source) is dict:
                for key in self.bounded_iter(source):
                    _check_hashable_key(key)
                    out[key] = source[key]
            else:
                for pair in self.bounded_iter(source):
                    if type(pair) not in (tuple, list) or len(pair) != _TWO_ARGS:
                        msg = "dict() iterable elements must be 2-element sequences"
                        raise CodeModeError(msg)
                    _check_hashable_key(pair[0])
                    out[pair[0]] = pair[1]
        for key, value in kwargs.items():
            _check_hashable_key(key)
            out[key] = value
            self._state.check_collection_size(len(out))
        _check_container_budget(out, self._state.config)
        return out

    def _builtin_sum(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "int | float":
        _check_allowed_kwargs("sum", kwargs, frozenset({"start"}))
        _check_arg_range("sum", args, _ONE_ARG, _TWO_ARGS)
        start = _extract_opt_arg("sum", args, kwargs, 1, "start", 0)
        if not _is_numeric(start):
            msg = "sum() accepts numeric values only"
            raise CodeModeError(msg)
        total: int | float = start
        for item in self.bounded_iter(args[0]):
            if not _is_numeric(item):
                msg = "sum() accepts numeric values only"
                raise CodeModeError(msg)
            total = total + item
            if isinstance(total, int):
                self._state.check_int(total)
            elif not math.isfinite(total):
                msg = "Numeric overflow in sum()"
                raise CodeModeError(msg)
        return total

    def _builtin_min_max(self, name: "str", args: "list[Any]", kwargs: "dict[str, Any]") -> "Any":
        _check_allowed_kwargs(name, kwargs, frozenset({"default"}))
        if not args:
            msg = f"{name}() expected at least 1 positional argument"
            raise CodeModeError(msg)
        if len(args) == _ONE_ARG:
            items = list(self.bounded_iter(args[0]))
            if not items:
                if "default" in kwargs:
                    return kwargs["default"]
                msg = f"{name}() arg is an empty sequence"
                raise CodeModeError(msg)
        else:
            if "default" in kwargs:
                msg = f"Cannot specify default for {name}() with multiple positional arguments"
                raise CodeModeError(msg)
            self._state.check_collection_size(len(args))
            items = args
        chosen = items[0]
        _check_container_budget(chosen, self._state.config)
        pick_min = name == "min"
        for candidate in items[1:]:
            _check_container_budget(candidate, self._state.config)
            try:
                better = (candidate < chosen) if pick_min else (candidate > chosen)
            except TypeError as exc:
                msg = f"{name}() cannot compare operands: {exc}"
                raise CodeModeError(msg) from exc
            if better:
                chosen = candidate
        return chosen

    def _builtin_min(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "Any":
        return self._builtin_min_max("min", args, kwargs)

    def _builtin_max(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "Any":
        return self._builtin_min_max("max", args, kwargs)

    def _builtin_sorted(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "list[Any]":
        if "key" in kwargs:
            msg = "sorted() does not permit 'key' callables in CodeMode"
            raise CodeModeError(msg)
        _check_allowed_kwargs("sorted", kwargs, frozenset({"reverse"}))
        _check_arg_range("sorted", args, _ONE_ARG, _ONE_ARG)
        reverse = bool(kwargs.get("reverse", False))
        items = list(self.bounded_iter(args[0]))
        for item in items:
            _check_container_budget(item, self._state.config)
        try:
            return sorted(items, reverse=reverse)
        except TypeError as exc:
            msg = f"sorted() failed to compare elements: {exc}"
            raise CodeModeError(msg) from exc

    def _builtin_any(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "bool":
        _check_no_kwargs("any", kwargs)
        _check_arg_range("any", args, _ONE_ARG, _ONE_ARG)
        return any(self.bounded_iter(args[0]))

    def _builtin_all(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "bool":
        _check_no_kwargs("all", kwargs)
        _check_arg_range("all", args, _ONE_ARG, _ONE_ARG)
        return all(self.bounded_iter(args[0]))

    def _builtin_enumerate(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "_BoundedIterator":
        _check_allowed_kwargs("enumerate", kwargs, frozenset({"start"}))
        _check_arg_range("enumerate", args, _ONE_ARG, _TWO_ARGS)
        if not _is_safe_iterable(args[0]):
            msg = f"Object of type {type(args[0]).__name__!r} is not iterable in CodeMode"
            raise CodeModeError(msg)
        start = _extract_opt_arg("enumerate", args, kwargs, 1, "start", 0)
        if not _is_strict_int(start):
            msg = f"enumerate() start must be an integer, got {type(start).__name__!r}"
            raise CodeModeError(msg)
        self._state.check_int(start)
        source = _raw_iter(args[0])
        state = self._state

        def _gen() -> "Iterator[tuple[int, Any]]":
            idx = start
            for item in source:
                state.check_int(idx)
                yield (idx, item)
                idx += 1

        return _BoundedIterator(_gen())

    def _builtin_zip(self, args: "list[Any]", kwargs: "dict[str, Any]") -> "_BoundedIterator":
        _check_allowed_kwargs("zip", kwargs, frozenset({"strict"}))
        strict = bool(kwargs.get("strict", False))
        for arg in args:
            if not _is_safe_iterable(arg):
                msg = f"Object of type {type(arg).__name__!r} is not iterable in CodeMode"
                raise CodeModeError(msg)
        iterators = [_raw_iter(arg) for arg in args]
        return _BoundedIterator(zip(*iterators, strict=strict))

    def _invoke_method(self, bound: "_BoundSafeMethod", args: "list[Any]", kwargs: "dict[str, Any]") -> "Any":
        target_type = type(bound.target)
        if target_type is dict:
            return self._invoke_dict_method(bound.target, bound.method_name, args, kwargs)
        if target_type is list:
            return self._invoke_list_method(bound.target, bound.method_name, args, kwargs)
        if target_type is str:
            return self._invoke_str_method(bound.target, bound.method_name, args, kwargs)
        msg = f"Method call not permitted on {target_type.__name__!r}"
        raise CodeModeError(msg)

    def _invoke_dict_method(
        self, target: "dict[Any, Any]", method: "str", args: "list[Any]", kwargs: "dict[str, Any]"
    ) -> "Any":
        _check_no_kwargs(f"dict.{method}", kwargs)
        if method == "get":
            _check_arg_range("dict.get", args, _ONE_ARG, _TWO_ARGS)
            _check_hashable_key(args[0])
            return target.get(args[0], args[1] if len(args) == _TWO_ARGS else None)
        _check_arg_range(f"dict.{method}", args, 0, 0)
        self._state.check_collection_size(len(target))
        if method == "keys":
            result: Any = list(target.keys())
        elif method == "values":
            result = list(target.values())
        elif method == "items":
            result = list(target.items())
        else:
            result = target.copy()
        _check_container_budget(result, self._state.config)
        return result

    def _invoke_list_method(
        self, target: "list[Any]", method: "str", args: "list[Any]", kwargs: "dict[str, Any]"
    ) -> "Any":
        _check_no_kwargs(f"list.{method}", kwargs)
        if method == "copy":
            _check_arg_range("list.copy", args, 0, 0)
            self._state.check_collection_size(len(target))
            copied = target.copy()
            _check_container_budget(copied, self._state.config)
            return copied
        if method == "count":
            _check_arg_range("list.count", args, _ONE_ARG, _ONE_ARG)
            _check_container_budget(target, self._state.config)
            _check_container_budget(args[0], self._state.config)
            return target.count(args[0])
        _check_arg_range("list.index", args, _ONE_ARG, _THREE_ARGS)
        _check_container_budget(target, self._state.config)
        _check_container_budget(args[0], self._state.config)
        try:
            return target.index(*args)
        except (ValueError, TypeError, OverflowError) as exc:
            msg = f"list.index() failed: {exc}"
            raise CodeModeError(msg) from exc

    def _invoke_str_method(self, target: "str", method: "str", args: "list[Any]", kwargs: "dict[str, Any]") -> "Any":
        if method == "join":
            return self._str_join(target, args, kwargs)
        if method == "replace":
            return self._str_replace(target, args, kwargs)
        if method in _SPLIT_STR_METHODS:
            return self._str_split(target, method, args, kwargs)
        if method == "splitlines":
            return self._str_splitlines(target, args, kwargs)
        return self._invoke_simple_str_method(target, method, args, kwargs)

    def _invoke_simple_str_method(
        self, target: "str", method: "str", args: "list[Any]", kwargs: "dict[str, Any]"
    ) -> "Any":
        _check_no_kwargs(f"str.{method}", kwargs)
        if method in _ZERO_ARG_STR_METHODS:
            _check_arg_range(f"str.{method}", args, 0, 0)
            res = getattr(target, method)()
            return self._state.check_str(res) if isinstance(res, str) else res
        if method in _STRIP_STR_METHODS:
            _check_arg_range(f"str.{method}", args, 0, _ONE_ARG)
            if args and args[0] is not None and not isinstance(args[0], str):
                msg = f"str.{method}() argument must be str or None"
                raise CodeModeError(msg)
            return getattr(target, method)(*args)
        if method in _PREFIX_STR_METHODS:
            return self._str_prefix_method(target, method, args)
        _check_arg_range(f"str.{method}", args, _ONE_ARG, _THREE_ARGS)
        if not isinstance(args[0], str):
            msg = f"str.{method}() substring must be str"
            raise CodeModeError(msg)
        try:
            return getattr(target, method)(*args)
        except (TypeError, OverflowError) as exc:
            msg = f"str.{method}() failed: {exc}"
            raise CodeModeError(msg) from exc

    def _str_prefix_method(self, target: "str", method: "str", args: "list[Any]") -> "bool":
        _check_arg_range(f"str.{method}", args, _ONE_ARG, _THREE_ARGS)
        prefix = args[0]
        if not isinstance(prefix, str) and not (
            type(prefix) is tuple and all(isinstance(part, str) for part in prefix)
        ):
            msg = f"str.{method}() prefix must be str or tuple of str"
            raise CodeModeError(msg)
        try:
            return bool(getattr(target, method)(*args))
        except (TypeError, OverflowError) as exc:
            msg = f"str.{method}() failed: {exc}"
            raise CodeModeError(msg) from exc

    def _str_join(self, target: "str", args: "list[Any]", kwargs: "dict[str, Any]") -> "str":
        _check_no_kwargs("str.join", kwargs)
        _check_arg_range("str.join", args, _ONE_ARG, _ONE_ARG)
        parts: list[str] = []
        total_len = 0
        sep_len = len(target)
        max_len = self._state.config.max_string_length
        for item in self.bounded_iter(args[0]):
            if not isinstance(item, str):
                msg = f"str.join() expected str items, got {type(item).__name__!r}"
                raise CodeModeError(msg)
            total_len += len(item) + (sep_len if parts else 0)
            if total_len > max_len:
                msg = f"str.join() result exceeded maximum length ({max_len})"
                raise CodeModeError(msg)
            parts.append(item)
        return target.join(parts)

    def _str_replace(self, target: "str", args: "list[Any]", kwargs: "dict[str, Any]") -> "str":
        _check_allowed_kwargs("str.replace", kwargs, frozenset({"count"}))
        _check_arg_range("str.replace", args, _TWO_ARGS, _THREE_ARGS)
        old, new = args[0], args[1]
        if not isinstance(old, str) or not isinstance(new, str):
            msg = "str.replace() requires str arguments"
            raise CodeModeError(msg)
        count = _extract_opt_arg("str.replace", args, kwargs, 2, "count", -1)
        if not _is_strict_int(count):
            msg = f"str.replace() count must be an integer, got {type(count).__name__!r}"
            raise CodeModeError(msg)
        if count > self._state.config.max_string_length or (
            count < -1 and abs(count) > self._state.config.max_string_length
        ):
            msg = f"str.replace() count exceeded maximum length ({self._state.config.max_string_length})"
            raise CodeModeError(msg)
        if count == 0:
            return self._state.check_str(target)
        occurrences = target.count(old)
        effective = min(occurrences, count) if count > 0 else occurrences
        predicted_len = len(target) + effective * (len(new) - len(old))
        if predicted_len > self._state.config.max_string_length:
            msg = f"str.replace() result exceeded maximum length ({self._state.config.max_string_length})"
            raise CodeModeError(msg)
        try:
            return target.replace(old, new, count)
        except OverflowError as exc:
            msg = f"str.replace() overflowed: {exc}"
            raise CodeModeError(msg) from exc

    def _str_split(self, target: "str", method: "str", args: "list[Any]", kwargs: "dict[str, Any]") -> "list[str]":
        _check_allowed_kwargs(f"str.{method}", kwargs, frozenset({"sep", "maxsplit"}))
        _check_arg_range(f"str.{method}", args, 0, _TWO_ARGS)
        sep = _extract_opt_arg(f"str.{method}", args, kwargs, 0, "sep")
        maxsplit = _extract_opt_arg(f"str.{method}", args, kwargs, 1, "maxsplit", -1)
        if sep is not None and not isinstance(sep, str):
            msg = f"str.{method}() sep must be str or None"
            raise CodeModeError(msg)
        if sep == "":
            msg = f"str.{method}() empty separator"
            raise CodeModeError(msg)
        if not _is_strict_int(maxsplit):
            msg = f"str.{method}() maxsplit must be an integer"
            raise CodeModeError(msg)
        max_parts = self._state.config.max_collection_size
        if maxsplit > max_parts or (maxsplit < -1 and abs(maxsplit) > max_parts):
            msg = f"str.{method}() maxsplit exceeded maximum collection size ({max_parts})"
            raise CodeModeError(msg)
        if sep is not None:
            occurrences = target.count(sep)
            parts_count = (min(occurrences, maxsplit) if maxsplit >= 0 else occurrences) + 1
            self._state.check_collection_size(parts_count)
            try:
                return cast("list[str]", getattr(target, method)(sep, maxsplit))
            except OverflowError as exc:
                msg = f"str.{method}() overflowed: {exc}"
                raise CodeModeError(msg) from exc
        probe_limit = maxsplit if 0 <= maxsplit < max_parts else max_parts
        try:
            parts = cast("list[str]", getattr(target, method)(None, probe_limit))
        except OverflowError as exc:
            msg = f"str.{method}() overflowed: {exc}"
            raise CodeModeError(msg) from exc
        self._state.check_collection_size(len(parts))
        return parts

    def _str_splitlines(self, target: "str", args: "list[Any]", kwargs: "dict[str, Any]") -> "list[str]":
        _check_allowed_kwargs("str.splitlines", kwargs, frozenset({"keepends"}))
        _check_arg_range("str.splitlines", args, 0, _ONE_ARG)
        keepends = bool(_extract_opt_arg("str.splitlines", args, kwargs, 0, "keepends", False))
        max_parts = self._state.config.max_collection_size
        if target.count("\n") > max_parts or target.count("\r") > max_parts:
            msg = f"str.splitlines() exceeded maximum collection size ({max_parts})"
            raise CodeModeError(msg)
        lines = target.splitlines(keepends)
        self._state.check_collection_size(len(lines))
        return lines

    _EXPR_DISPATCH: ClassVar[dict[type[ast.expr], Callable[["_ASTSandboxEvaluator", Any, dict[str, Any]], Any]]] = {
        ast.Constant: _eval_constant,
        ast.Name: _eval_name,
        ast.List: _eval_list,
        ast.Tuple: _eval_tuple,
        ast.Set: _eval_set,
        ast.Dict: _eval_dict,
        ast.Attribute: _eval_attribute,
        ast.Subscript: _eval_subscript,
        ast.BinOp: _eval_binop,
        ast.UnaryOp: _eval_unaryop,
        ast.BoolOp: _eval_boolop,
        ast.Compare: _eval_compare,
        ast.IfExp: _eval_ifexp,
        ast.ListComp: _eval_listcomp,
        ast.DictComp: _eval_dictcomp,
        ast.Await: _eval_await,
        ast.Call: _eval_call,
    }

    _BINOP_DISPATCH: ClassVar[dict[type[ast.operator], Callable[["_ASTSandboxEvaluator", Any, Any], Any]]] = {
        ast.Add: _op_add,
        ast.Sub: _op_sub,
        ast.Mult: _op_mult,
        ast.Div: _op_div,
        ast.FloorDiv: _op_floordiv,
        ast.Mod: _op_mod,
        ast.Pow: _op_pow,
    }

    _BUILTIN_DISPATCH: ClassVar[dict[str, Callable[["_ASTSandboxEvaluator", list[Any], dict[str, Any]], Any]]] = {
        "abs": _builtin_abs,
        "all": _builtin_all,
        "any": _builtin_any,
        "bool": _builtin_bool,
        "call_tool": _builtin_call_tool,
        "dict": _builtin_dict,
        "enumerate": _builtin_enumerate,
        "float": _builtin_float,
        "int": _builtin_int,
        "len": _builtin_len,
        "list": _builtin_list,
        "max": _builtin_max,
        "min": _builtin_min,
        "range": _builtin_range,
        "round": _builtin_round,
        "set": _builtin_set,
        "sorted": _builtin_sorted,
        "str": _builtin_str,
        "sum": _builtin_sum,
        "tuple": _builtin_tuple,
        "zip": _builtin_zip,
    }


class CodeMode(BaseTransform):
    """Transform replacing a tool catalog with search, schema, and sandboxed execution meta-tools."""

    __slots__ = ("_config", "_meta_tool_names", "_passthrough_set")

    def __init__(self, config: "CodeModeConfig | None" = None) -> "None":
        """Initialize a stateless `CodeMode` transform.

        Args:
            config: Optional security and naming configuration. Defaults to `CodeModeConfig()`.
        """
        raw_config: Any = config
        resolved = CodeModeConfig() if raw_config is None else raw_config
        if not isinstance(resolved, CodeModeConfig):
            msg = f"config must be a CodeModeConfig or None, got {type(resolved).__name__}"
            raise TypeError(msg)
        self._config = resolved
        self._passthrough_set = frozenset(resolved.passthrough_tools)
        self._meta_tool_names = frozenset(
            (resolved.search_tool_name, resolved.schema_tool_name, resolved.execute_tool_name)
        )

    @property
    def config(self) -> "CodeModeConfig":
        """Immutable `CodeModeConfig` governing meta-tool names and sandbox bounds."""
        return self._config

    def _build_meta_descriptors(self) -> "list[ToolDescriptor]":
        """Construct descriptors for the active `CodeMode` meta-tools."""
        cfg = self._config
        read_only_annotations = {
            "readOnlyHint": True,
            "idempotentHint": True,
            "destructiveHint": False,
            "openWorldHint": False,
        }
        descriptors: list[ToolDescriptor] = [
            ToolDescriptor(
                name=cfg.search_tool_name,
                description="Search available MCP tools by case-insensitive keywords and optional tags.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Case-insensitive keyword query across tool name, description, and tags.",
                            "default": "",
                        },
                        "tags": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "Optional tags that matching tools must include.",
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": cfg.max_search_results,
                            "default": min(_DEFAULT_SEARCH_LIMIT, cfg.max_search_results),
                            "description": "Maximum number of matching tools to return.",
                        },
                    },
                    "additionalProperties": False,
                },
                annotations=read_only_annotations,
            ),
            ToolDescriptor(
                name=cfg.schema_tool_name,
                description="Inspect full inputSchema, outputSchema, annotations, and metadata for named tools.",
                input_schema={
                    "type": "object",
                    "properties": {
                        "names": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "List of tool names to inspect.",
                        },
                    },
                    "required": ["names"],
                    "additionalProperties": False,
                },
                annotations=read_only_annotations,
            ),
        ]
        if cfg.enable_execute:
            descriptors.append(
                ToolDescriptor(
                    name=cfg.execute_tool_name,
                    description=(
                        "Execute an AST-sandboxed Python script orchestrating visible MCP tools via "
                        "await call_tool(name, arguments)."
                    ),
                    input_schema={
                        "type": "object",
                        "properties": {
                            "code": {
                                "type": "string",
                                "description": "Sandboxed Python source code assigning `result` or a final expression.",
                            },
                        },
                        "required": ["code"],
                        "additionalProperties": False,
                    },
                    annotations={"readOnlyHint": False},
                )
            )
        return descriptors

    async def transform_tools(
        self, tools: "Sequence[ToolDescriptor]", context: "MCPRequestContext | None"
    ) -> "list[ToolDescriptor]":
        """Replace or augment `tools` with `CodeMode` meta-tools and any passthrough tools."""
        meta_descriptors = self._build_meta_descriptors()
        active_meta_names = {desc.name for desc in meta_descriptors}
        if self._config.hide_underlying_tools:
            retained = [
                desc for desc in tools if desc.name in self._passthrough_set and desc.name not in active_meta_names
            ]
        else:
            retained = [desc for desc in tools if desc.name not in active_meta_names]
        return [*meta_descriptors, *retained]

    async def transform_tool_call(
        self,
        name: "str",
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None",
        call_next: "ToolCallNext",
        *,
        catalog: "PipelineCatalog | None" = None,
    ) -> "dict[str, Any]":
        """Handle `CodeMode` meta-tool invocations and block direct calls to hidden tools."""
        cfg = self._config
        if name == cfg.search_tool_name:
            return await self._handle_search_tools(arguments, catalog)
        if name == cfg.schema_tool_name:
            return await self._handle_get_tool_schema(arguments, catalog)
        if name == cfg.execute_tool_name:
            if not cfg.enable_execute:
                raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Tool not found: {name}"))
            return await self._handle_execute_code(arguments, context, call_next, catalog)
        if cfg.hide_underlying_tools and name not in self._passthrough_set:
            raise JSONRPCErrorException(JSONRPCError(code=INVALID_PARAMS, message=f"Tool not found: {name}"))
        return await call_next(name, arguments, context)

    async def _require_catalog_tools(self, catalog: "PipelineCatalog | None") -> "list[ToolDescriptor]":
        """Resolve inner visible tool descriptors fresh for the active request."""
        if catalog is None:
            raise JSONRPCErrorException(
                JSONRPCError(
                    code=INTERNAL_ERROR,
                    message="CodeMode requires a PipelineCatalog to resolve inner tools",
                )
            )
        tools = await catalog.list_tools()
        return [tool for tool in tools if tool.name not in self._meta_tool_names]

    async def _handle_search_tools(
        self, arguments: "dict[str, Any]", catalog: "PipelineCatalog | None"
    ) -> "dict[str, Any]":
        """Execute the `search_tools` meta-tool against the caller's live catalog."""
        raw_query = arguments.get("query", "")
        if raw_query is None:
            raw_query = ""
        if not isinstance(raw_query, str):
            raise JSONRPCErrorException(
                JSONRPCError(code=INVALID_PARAMS, message="search_tools 'query' must be a string")
            )

        raw_tags = arguments.get("tags")
        required_tags: frozenset[str] = frozenset()
        if raw_tags is not None:
            if not isinstance(raw_tags, (list, tuple)) or any(not isinstance(tag, str) for tag in raw_tags):
                raise JSONRPCErrorException(
                    JSONRPCError(code=INVALID_PARAMS, message="search_tools 'tags' must be a list of strings")
                )
            required_tags = frozenset(tag.lower() for tag in raw_tags)

        raw_limit = arguments.get("limit", _DEFAULT_SEARCH_LIMIT)
        if raw_limit is None:
            raw_limit = _DEFAULT_SEARCH_LIMIT
        if not _is_strict_int(raw_limit):
            raise JSONRPCErrorException(
                JSONRPCError(code=INVALID_PARAMS, message="search_tools 'limit' must be an integer")
            )
        clamped_limit = max(1, min(raw_limit, self._config.max_search_results))

        tools = await self._require_catalog_tools(catalog)
        tokens = [tok for tok in raw_query.lower().split() if tok]
        matched: list[ToolDescriptor] = []
        for tool in tools:
            tool_tags_lower = {tag.lower() for tag in tool.tags}
            if required_tags and not required_tags.issubset(tool_tags_lower):
                continue
            if tokens:
                haystack = " ".join((tool.name, tool.description, *tool.tags)).lower()
                if not all(token in haystack for token in tokens):
                    continue
            matched.append(tool)

        entries = [
            {
                "name": tool.name,
                "description": tool.description,
                "tags": list(tool.tags),
                "version": tool.version,
            }
            for tool in matched[:clamped_limit]
        ]
        return _build_structured_result({"tools": entries, "total": len(matched)})

    async def _handle_get_tool_schema(
        self, arguments: "dict[str, Any]", catalog: "PipelineCatalog | None"
    ) -> "dict[str, Any]":
        """Execute the `get_tool_schema` meta-tool against the caller's live catalog."""
        raw_names = arguments.get("names")
        if not isinstance(raw_names, (list, tuple)) or any(not isinstance(item, str) for item in raw_names):
            raise JSONRPCErrorException(
                JSONRPCError(code=INVALID_PARAMS, message="get_tool_schema 'names' must be a list of strings")
            )

        tools = await self._require_catalog_tools(catalog)
        by_name: dict[str, ToolDescriptor] = {}
        for tool in tools:
            existing = by_name.get(tool.name)
            if existing is None or _version_rank(tool.version) > _version_rank(existing.version):
                by_name[tool.name] = tool

        schemas: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        seen_missing: set[str] = set()
        for requested_name in raw_names:
            desc = by_name.get(requested_name)
            if desc is None:
                if requested_name not in seen_missing:
                    missing.append(requested_name)
                    seen_missing.add(requested_name)
                continue
            entry: dict[str, Any] = {
                "description": desc.description,
                "inputSchema": copy.deepcopy(desc.input_schema),
                "version": desc.version,
            }
            if desc.output_schema is not None:
                entry["outputSchema"] = copy.deepcopy(desc.output_schema)
            if desc.annotations is not None:
                entry["annotations"] = copy.deepcopy(desc.annotations)
            schemas[requested_name] = entry

        return _build_structured_result({"schemas": schemas, "missing": missing})

    async def _handle_execute_code(
        self,
        arguments: "dict[str, Any]",
        context: "MCPRequestContext | None",
        call_next: "ToolCallNext",
        catalog: "PipelineCatalog | None",
    ) -> "dict[str, Any]":
        """Execute a sandboxed script via the AST evaluator under a wall-clock timeout."""
        raw_code = arguments.get("code")
        if not isinstance(raw_code, str):
            raise JSONRPCErrorException(
                JSONRPCError(code=INVALID_PARAMS, message="execute_code 'code' must be a string")
            )

        tools = await self._require_catalog_tools(catalog)
        visible_names = frozenset(tool.name for tool in tools)
        try:
            tree = _parse_and_validate(raw_code, self._config)
            evaluator = _ASTSandboxEvaluator(
                config=self._config,
                visible_tool_names=visible_names,
                meta_tool_names=self._meta_tool_names,
                context=context,
                call_next=call_next,
            )
            with anyio.fail_after(self._config.timeout_seconds):
                result_value = await evaluator.execute(tree)
            return _build_structured_result({"result": result_value})
        except CodeModeError as exc:
            return _build_error_result(str(exc))
        except RecursionError:
            return _build_error_result("CodeMode script exceeded maximum recursion depth")
        except TimeoutError:
            return _build_error_result(f"CodeMode script exceeded timeout of {self._config.timeout_seconds}s")
        except (TypeError, ValueError) as exc:
            return _build_error_result(f"CodeMode result serialization failed: {exc}")
