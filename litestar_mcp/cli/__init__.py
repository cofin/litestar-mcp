"""CLI commands and planning models for `litestar-mcp`."""

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from litestar_mcp.cli.dev import (
        DevServerPlan as DevServerPlan,
    )
    from litestar_mcp.cli.dev import (
        build_dev_plan as build_dev_plan,
    )
    from litestar_mcp.cli.dev import (
        dev_command as dev_command,
    )
    from litestar_mcp.cli.dev import (
        resolve_asgi_server as resolve_asgi_server,
    )
    from litestar_mcp.cli.dev import (
        run_dev_server as run_dev_server,
    )
    from litestar_mcp.cli.inspect import (
        InspectCompletionSummary as InspectCompletionSummary,
    )
    from litestar_mcp.cli.inspect import (
        InspectPromptSummary as InspectPromptSummary,
    )
    from litestar_mcp.cli.inspect import (
        InspectReport as InspectReport,
    )
    from litestar_mcp.cli.inspect import (
        InspectResourceSummary as InspectResourceSummary,
    )
    from litestar_mcp.cli.inspect import (
        InspectSkillSummary as InspectSkillSummary,
    )
    from litestar_mcp.cli.inspect import (
        InspectToolSummary as InspectToolSummary,
    )
    from litestar_mcp.cli.inspect import (
        build_inspect_report as build_inspect_report,
    )
    from litestar_mcp.cli.inspect import (
        inspect_command as inspect_command,
    )
    from litestar_mcp.cli.install import (
        HOST_TARGETS as HOST_TARGETS,
    )
    from litestar_mcp.cli.install import (
        HostTargetSpec as HostTargetSpec,
    )
    from litestar_mcp.cli.install import (
        InstallPlan as InstallPlan,
    )
    from litestar_mcp.cli.install import (
        InstallResult as InstallResult,
    )
    from litestar_mcp.cli.install import (
        apply_host_install as apply_host_install,
    )
    from litestar_mcp.cli.install import (
        install_command as install_command,
    )
    from litestar_mcp.cli.install import (
        plan_host_install as plan_host_install,
    )
    from litestar_mcp.cli.install import (
        resolve_host_config_path as resolve_host_config_path,
    )

__all__ = (
    "HOST_TARGETS",
    "DevServerPlan",
    "HostTargetSpec",
    "InspectCompletionSummary",
    "InspectPromptSummary",
    "InspectReport",
    "InspectResourceSummary",
    "InspectSkillSummary",
    "InspectToolSummary",
    "InstallPlan",
    "InstallResult",
    "apply_host_install",
    "build_dev_plan",
    "build_inspect_report",
    "dev_command",
    "inspect_command",
    "install_command",
    "plan_host_install",
    "resolve_asgi_server",
    "resolve_host_config_path",
    "run_dev_server",
)

_EXPORT_MODULE_MAP: dict[str, str] = {
    "DevServerPlan": "litestar_mcp.cli.dev",
    "HOST_TARGETS": "litestar_mcp.cli.install",
    "HostTargetSpec": "litestar_mcp.cli.install",
    "InspectCompletionSummary": "litestar_mcp.cli.inspect",
    "InspectPromptSummary": "litestar_mcp.cli.inspect",
    "InspectReport": "litestar_mcp.cli.inspect",
    "InspectResourceSummary": "litestar_mcp.cli.inspect",
    "InspectSkillSummary": "litestar_mcp.cli.inspect",
    "InspectToolSummary": "litestar_mcp.cli.inspect",
    "InstallPlan": "litestar_mcp.cli.install",
    "InstallResult": "litestar_mcp.cli.install",
    "apply_host_install": "litestar_mcp.cli.install",
    "build_dev_plan": "litestar_mcp.cli.dev",
    "build_inspect_report": "litestar_mcp.cli.inspect",
    "dev_command": "litestar_mcp.cli.dev",
    "inspect_command": "litestar_mcp.cli.inspect",
    "install_command": "litestar_mcp.cli.install",
    "plan_host_install": "litestar_mcp.cli.install",
    "resolve_asgi_server": "litestar_mcp.cli.dev",
    "resolve_host_config_path": "litestar_mcp.cli.install",
    "run_dev_server": "litestar_mcp.cli.dev",
}


def __getattr__(name: str) -> Any:
    """Lazily resolve CLI commands and plan models from their submodules.

    Args:
        name: Attribute name requested from `litestar_mcp.cli`.

    Returns:
        Resolved attribute from its owning submodule.

    Raises:
        AttributeError: If `name` is not exported by `litestar_mcp.cli`.
    """
    module_path = _EXPORT_MODULE_MAP.get(name)
    if module_path is not None:
        module = importlib.import_module(module_path)
        return getattr(module, name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)


def __dir__() -> list[str]:
    """Return available module attributes including lazy exports.

    Returns:
        Sorted list of module attribute names.
    """
    return sorted({*globals(), *__all__})
