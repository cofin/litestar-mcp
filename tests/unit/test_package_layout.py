"""Tests for the package layout and the lazy A2A root exports."""

import importlib
import subprocess
import sys
from pathlib import Path

import pytest

import litestar_mcp
from litestar_mcp.core.exceptions import MissingDependencyError


def test_root_exposes_a2a_names_lazily() -> None:
    pytest.importorskip("a2a")
    a2a = importlib.import_module("litestar_mcp.a2a")

    assert "A2AConfig" in dir(litestar_mcp)
    assert litestar_mcp.A2AConfig is a2a.A2AConfig
    assert litestar_mcp.LitestarA2A is a2a.LitestarA2A
    assert "LitestarA2A" not in litestar_mcp.__all__


def _run_import_isolation_script(script: str) -> None:
    subprocess.run([sys.executable, "-c", script], check=True)  # noqa: S603


def test_root_import_does_not_import_a2a() -> None:
    script = (
        "import sys; import litestar_mcp; import litestar_mcp.mcp.bridge; "
        "assert 'a2a' not in sys.modules; assert 'litestar_mcp.a2a' not in sys.modules"
    )

    _run_import_isolation_script(script)


def test_root_import_does_not_import_oauth_or_acp_extras() -> None:
    script = (
        "import sys; import litestar_mcp; import litestar_mcp.mcp; "
        "assert 'jwt' not in sys.modules; assert 'cryptography' not in sys.modules; "
        "assert 'litestar_mcp.acp' not in sys.modules; "
        "assert 'litestar_mcp.mcp.auth.verifiers' not in sys.modules; "
        "assert 'litestar_mcp.mcp.auth.proxy' not in sys.modules"
    )

    _run_import_isolation_script(script)


def test_root_import_keeps_composition_and_transports_lazy() -> None:
    script = (
        "import sys; import litestar_mcp; import litestar_mcp.mcp; "
        "forbidden = ("
        "'litestar_mcp.mcp._network', 'litestar_mcp.mcp.providers', "
        "'litestar_mcp.mcp.transforms', 'litestar_mcp.mcp.codemode', "
        "'litestar_mcp.mcp.proxy', 'litestar_mcp.mcp.openapi_import', "
        "'litestar_mcp.mcp.transports', 'litestar_mcp.acp', 'litestar_mcp.a2a', "
        "'litestar_mcp.agent', 'litestar_mcp.queues', 'a2a', 'websockets', "
        "'opentelemetry', 'jwt', 'cryptography', 'google.genai'"
        "); "
        "loaded = [name for name in forbidden if any(m == name or m.startswith(f'{name}.') for m in sys.modules)]; "
        "assert not loaded, f'Unexpectedly imported modules: {loaded}'"
    )

    _run_import_isolation_script(script)


def test_transports_package_import_keeps_submodules_lazy() -> None:
    script = (
        "import sys; import litestar_mcp.mcp.transports; "
        "forbidden = ("
        "'litestar_mcp.mcp.transports.base', "
        "'litestar_mcp.mcp.transports.streamable_http', "
        "'litestar_mcp.mcp.transports.stdio', "
        "'litestar_mcp.mcp.transports.legacy_sse', "
        "'litestar_mcp.mcp.transports.oauth', "
        "'litestar_mcp.mcp.transports.group', "
        "'litestar_mcp.mcp.transports.config_loader', "
        "'litestar_mcp.acp', 'a2a', 'websockets', 'opentelemetry', 'jwt', 'cryptography'"
        "); "
        "loaded = [name for name in forbidden if any(m == name or m.startswith(f'{name}.') for m in sys.modules)]; "
        "assert not loaded, f'Unexpectedly imported transport submodules: {loaded}'"
    )

    _run_import_isolation_script(script)


def test_missing_a2a_sdk_raises_missing_dependency(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("litestar_mcp.a2a", "litestar_mcp.a2a.config", "litestar_mcp.a2a.plugin"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.delattr(litestar_mcp, "a2a", raising=False)
    monkeypatch.setitem(sys.modules, "a2a", None)

    with pytest.raises(MissingDependencyError, match="a2a-sdk"):
        _ = litestar_mcp.LitestarA2A


def test_unknown_root_attribute_raises_attribute_error() -> None:
    with pytest.raises(AttributeError, match="does_not_exist"):
        _ = litestar_mcp.does_not_exist


def test_top_level_package_holds_only_subpackages() -> None:
    package_dir = Path(litestar_mcp.__file__).parent
    modules = sorted(path.name for path in package_dir.glob("*.py"))

    assert modules == ["__init__.py", "__metadata__.py", "_cli_compat.py", "_compat.py", "_http.py", "_v2.py"]


def test_root_exposes_cli_subpackage_and_unknown_attributes_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    cli_mod = importlib.import_module("litestar_mcp.cli")

    assert "cli" in dir(litestar_mcp)
    assert "cli" not in litestar_mcp.__all__
    assert litestar_mcp.cli is cli_mod

    monkeypatch.delattr(litestar_mcp, "cli", raising=False)
    cli_attr = "cli"
    assert getattr(litestar_mcp, cli_attr) is cli_mod

    with pytest.raises(AttributeError, match="does_not_exist"):
        _ = litestar_mcp.mcp.does_not_exist
    with pytest.raises(AttributeError, match="does_not_exist"):
        _ = cli_mod.does_not_exist


def test_root_and_agent_subpackage_isolation_subprocess() -> None:
    """Clean subprocess imports keep environment and a2a.file_uri_policy unloaded until accessed."""
    root_script = (
        "import sys; import litestar_mcp; "
        "assert 'litestar_mcp.agent.environment' not in sys.modules; "
        "assert 'litestar_mcp.a2a.file_uri_policy' not in sys.modules; "
        "assert 'a2a' not in sys.modules"
    )
    _run_import_isolation_script(root_script)

    agent_script = (
        "import sys; import litestar_mcp.agent as agent_pkg; "
        "assert 'litestar_mcp.agent.environment' not in sys.modules; "
        "assert 'litestar_mcp.agent.bridges.a2a' not in sys.modules; "
        "assert 'litestar_mcp.a2a' not in sys.modules; "
        "assert 'a2a' not in sys.modules; "
        "assert agent_pkg.LocalEnvironment.__name__ == 'LocalEnvironment'; "
        "assert 'litestar_mcp.agent.environment' in sys.modules; "
        "assert 'a2a' not in sys.modules"
    )
    _run_import_isolation_script(agent_script)
