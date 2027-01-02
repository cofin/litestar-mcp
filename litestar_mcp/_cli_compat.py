"""Optional CLI and Rich compatibility facade for ``rich-click``, ``click``, and ``rich``."""

import importlib
import re
import sys
from typing import TYPE_CHECKING, Any

from litestar.exceptions import MissingDependencyException

from litestar_mcp.core.exceptions import MissingDependencyError
from litestar_mcp.core.serialization import format_json

if TYPE_CHECKING:
    from types import ModuleType

__all__ = (
    "JSON",
    "RICH_INSTALLED",
    "Console",
    "LitestarCLIPrimitives",
    "PlainConsole",
    "PlainTable",
    "PlainText",
    "Table",
    "Text",
    "create_console",
    "echo_error",
    "echo_json",
    "load_click_module",
    "load_litestar_cli_primitives",
    "strip_rich_markup",
)

_RICH_MARKUP_RE = re.compile(r"(\\*)\[(/?(?:[a-zA-Z][a-zA-Z0-9_ ]*)?)\]|(\\*)\[")
_CLI_OPTIONAL_PACKAGES = frozenset({"click", "rich", "rich_click"})


class LitestarCLIPrimitives:
    """Resolved Litestar CLI group and environment classes."""

    __slots__ = ("env", "group")

    def __init__(self, *, group: Any, env: Any) -> None:
        self.group = group
        self.env = env


def strip_rich_markup(text: str) -> str:
    """Strip unescaped Rich markup tags and unescape literal brackets.

    Args:
        text: String that may contain Rich markup tags such as ``[bold]`` or ``[/]``.

    Returns:
        Plain text with unescaped tags removed and escaped brackets preserved.
    """

    def _replace(match: re.Match[str]) -> str:
        tag_slashes = match.group(1)
        tag_body = match.group(2)
        if tag_body is not None:
            collapsed = "\\" * (len(tag_slashes) // 2)
            if len(tag_slashes) % 2 == 1:
                return f"{collapsed}[{tag_body}]"
            if tag_body == "":
                return f"{collapsed}[]"
            return collapsed
        literal_slashes = match.group(3)
        if len(literal_slashes) % 2 == 1:
            collapsed = "\\" * (len(literal_slashes) // 2)
            return f"{collapsed}["
        return match.group(0)

    return _RICH_MARKUP_RE.sub(_replace, text)


class PlainText:
    """Plain-text replacement for ``rich.text.Text``."""

    __slots__ = ("_parts",)

    def __init__(self, text: str = "", style: str = "", **kwargs: Any) -> None:
        del style, kwargs
        self._parts: list[str] = [text] if text else []

    def append(self, text: str, style: str | None = None) -> "PlainText":
        """Append plain text segments while ignoring Rich style arguments."""
        del style
        self._parts.append(text)
        return self

    def __str__(self) -> str:
        return "".join(self._parts)


class PlainTable:
    """Plain-text replacement for ``rich.table.Table``."""

    __slots__ = ("_columns", "_rows", "show_header", "title")

    def __init__(self, *, title: str | None = None, show_header: bool = True, **kwargs: Any) -> None:
        del kwargs
        self.title = title
        self.show_header = show_header
        self._columns: list[str] = []
        self._rows: list[tuple[str, ...]] = []

    def add_column(self, header: str = "", **kwargs: Any) -> None:
        """Register a table column header."""
        del kwargs
        self._columns.append(strip_rich_markup(str(header)))

    def add_row(self, *renderables: Any, **kwargs: Any) -> None:
        """Append a row of plain-text cells."""
        del kwargs
        self._rows.append(tuple(strip_rich_markup(str(cell)) for cell in renderables))

    def __str__(self) -> str:
        col_count = max([len(self._columns), *(len(row) for row in self._rows)], default=0)
        if col_count == 0:
            return strip_rich_markup(self.title) if self.title else ""

        headers = [*self._columns, *([""] * (col_count - len(self._columns)))]
        padded_rows = [(*row, *([""] * (col_count - len(row)))) for row in self._rows]
        show_headers = self.show_header and any(headers)
        grid = [headers, *padded_rows] if show_headers else padded_rows
        widths = [max((len(row[idx]) for row in grid), default=0) for idx in range(col_count)]

        lines: list[str] = []
        if self.title:
            lines.append(strip_rich_markup(self.title))
        if show_headers:
            lines.append("  ".join(headers[idx].ljust(widths[idx]) for idx in range(col_count)).rstrip())
            lines.append("  ".join("-" * widths[idx] for idx in range(col_count)).rstrip())
        lines.extend("  ".join(row[idx].ljust(widths[idx]) for idx in range(col_count)).rstrip() for row in padded_rows)
        return "\n".join(lines)


class PlainConsole:
    """Plain stdout or stderr console fallback used when ``rich`` is not installed."""

    __slots__ = ("_file", "_stderr")

    def __init__(self, *, stderr: bool = False, file: Any = None, **kwargs: Any) -> None:
        del kwargs
        self._stderr = stderr
        self._file = file

    def print(self, *objects: Any, sep: str = " ", end: str = "\n", markup: bool = True, **kwargs: Any) -> None:
        """Write rendered values after optionally stripping Rich markup tags."""
        del kwargs
        rendered = [strip_rich_markup(obj) if markup and isinstance(obj, str) else str(obj) for obj in objects]
        stream = self._file if self._file is not None else (sys.stderr if self._stderr else sys.stdout)
        stream.write(f"{sep.join(rendered)}{end}")
        stream.flush()


def _is_missing_package(exc: ModuleNotFoundError, packages: frozenset[str]) -> bool:
    missing = exc.name
    if not missing:
        return False
    return missing.split(".", 1)[0] in packages


_rich_installed: bool
if TYPE_CHECKING:
    from rich.console import Console
    from rich.json import JSON
    from rich.table import Table
    from rich.text import Text

    _rich_installed = True
else:
    try:
        from rich.console import Console
        from rich.json import JSON
        from rich.table import Table
        from rich.text import Text
    except ModuleNotFoundError as exc:
        if not _is_missing_package(exc, frozenset({"rich"})):
            raise
        _rich_installed = False
        Console = PlainConsole
        JSON = None
        Table = PlainTable
        Text = PlainText
    else:
        _rich_installed = True

RICH_INSTALLED: bool = _rich_installed


def create_console(*, stderr: bool = False) -> Any:
    """Create a Rich ``Console`` when ``rich`` is installed, else ``PlainConsole``.

    Args:
        stderr: Whether console output should write to standard error.

    Returns:
        Configured console instance.
    """
    return Console(stderr=stderr)


def load_click_module() -> Any:
    """Resolve the Click module, preferring ``rich_click`` when installed.

    Returns:
        Imported ``rich_click`` or ``click`` module.

    Raises:
        MissingDependencyError: When neither ``rich_click`` nor ``click`` is installed.
    """
    try:
        return importlib.import_module("rich_click")
    except ModuleNotFoundError as exc:
        if not _is_missing_package(exc, frozenset({"rich_click", "rich"})):
            raise
    try:
        return importlib.import_module("click")
    except ModuleNotFoundError as exc:
        if not _is_missing_package(exc, frozenset({"click"})):
            raise
        raise MissingDependencyError(package="click", extra="cli") from exc


def load_litestar_cli_primitives() -> LitestarCLIPrimitives:
    """Resolve Litestar CLI classes, checking public ``litestar.cli`` before ``litestar.cli._utils``.

    Returns:
        Resolved ``LitestarCLIPrimitives`` carrying ``group`` and ``env``.

    Raises:
        MissingDependencyError: When Litestar CLI dependencies (``click``, ``rich``, or ``rich_click``)
            are unavailable.
    """
    last_error: ImportError | None = None
    resolved: dict[str, Any] = {}

    for module_name in ("litestar.cli", "litestar.cli._utils"):
        module, last_error = _try_import(module_name, last_error)
        _collect_attrs(module, resolved, ("LitestarGroup", "LitestarEnv"))
        if "LitestarGroup" in resolved and "LitestarEnv" in resolved:
            return LitestarCLIPrimitives(group=resolved["LitestarGroup"], env=resolved["LitestarEnv"])

    package = _missing_package_name(last_error)
    distribution = "litestar" if package in {"rich", "rich_click"} else "litestar-mcp"
    raise MissingDependencyError(package=package, extra="cli", distribution=distribution) from last_error


def echo_json(data: Any, *, indent: int = 2, pretty: bool = False, console: Any | None = None) -> None:
    """Write JSON output to stdout, using Rich formatting only for interactive ``pretty=True`` output.

    Args:
        data: JSON-serializable payload.
        indent: Spaces per indentation level for formatted JSON.
        pretty: When ``True`` and ``rich`` is installed, print via ``rich.json.JSON``.
            Machine-readable JSON commands pass ``pretty=False`` so stdout remains pure JSON.
        console: Optional target console used when ``pretty=True``.
    """
    if pretty and RICH_INSTALLED:
        target = console if console is not None else create_console()
        target.print(JSON.from_data(data))
        return
    click_module = load_click_module()
    click_module.echo(format_json(data, indent=indent))


def echo_error(message: str, detail: str | None = None, *, console: Any | None = None) -> None:
    """Write a diagnostic error message to standard error.

    Args:
        message: Headline error text (may include Rich markup when ``rich`` is installed).
        detail: Optional secondary error detail line.
        console: Optional stderr console instance.
    """
    target = console if console is not None else create_console(stderr=True)
    target.print(message)
    if detail is not None:
        target.print(detail, markup=False)


def _try_import(module_name: str, last_error: ImportError | None) -> tuple["ModuleType | None", ImportError | None]:
    try:
        return importlib.import_module(module_name), last_error
    except MissingDependencyException as exc:
        return None, exc
    except ModuleNotFoundError as exc:
        if not _is_missing_package(exc, _CLI_OPTIONAL_PACKAGES):
            raise
        return None, exc


def _collect_attrs(module: "ModuleType | None", target: dict[str, Any], names: tuple[str, ...]) -> None:
    if module is None:
        return
    for name in names:
        if name in target:
            continue
        value = getattr(module, name, None)
        if value is not None:
            target[name] = value


def _missing_package_name(error: ImportError | None) -> str:
    missing_name = getattr(error, "name", None) if error is not None else None
    if not missing_name and error is not None:
        missing_name = getattr(getattr(error, "__cause__", None), "name", None)
    top_level = missing_name.split(".", 1)[0] if isinstance(missing_name, str) and missing_name else None
    if top_level in _CLI_OPTIONAL_PACKAGES:
        return top_level
    return "click"
