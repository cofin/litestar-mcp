"""Unit tests verifying lazy imports and clean package boundary."""

import importlib.util
import subprocess
import sys
import textwrap

import pytest


def test_root_import_does_not_load_agent_runtime_or_heavy_dependencies() -> None:
    """Importing litestar_mcp does not import google.genai, litestar_queues, or agent runtime."""
    saved_modules = {
        mod: sys.modules[mod]
        for mod in list(sys.modules.keys())
        if mod.startswith(("google.genai", "litestar_queues", "litestar_mcp.agent.runtime"))
    }
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp

        assert hasattr(litestar_mcp, "PromptController")
        assert hasattr(litestar_mcp, "SkillController")
        assert hasattr(litestar_mcp, "tool")
        assert hasattr(litestar_mcp, "prompt")

        assert "google.genai" not in sys.modules
        assert "litestar_queues" not in sys.modules
        assert "litestar_mcp.agent.runtime" not in sys.modules
    finally:
        sys.modules.update(saved_modules)


def test_agent_lazy_attribute_resolution() -> None:
    """Accessing attributes on litestar_mcp.agent resolves lazily."""
    from litestar_mcp import agent

    agent_cls = agent.Agent
    assert agent_cls is not None
    assert agent_cls.__name__ == "Agent"

    workflow_cls = agent.DynamicWorkflow
    assert workflow_cls is not None


@pytest.mark.parametrize(
    "symbol",
    [
        "ANONYMOUS_OWNER",
        "SessionStore",
        "MemorySessionStore",
        "LitestarStoreSessionStore",
        "ChatRequest",
        "TurnResult",
        "SessionHistory",
        "SessionNotFoundError",
        "ProviderReplay",
        "AnthropicProvider",
        "AnthropicThinking",
        "AnthropicOutputConfig",
        "OpenAIProvider",
        "AzureOpenAIProvider",
        "OpenAIReasoning",
        "ChatProfile",
        "OpenAICompatibleProvider",
        "OpenRouterProvider",
        "OllamaProvider",
        "BedrockProvider",
        "AwsCredentials",
        "ProviderDialect",
        "ProviderHTTPError",
        "ProviderStreamError",
        "ProviderTransport",
    ],
)
def test_agent_public_reexports(symbol: str) -> None:
    """Public session, controller, and provider symbols are exported on litestar_mcp.agent."""
    import litestar_mcp.agent as agent_pkg

    assert symbol in agent_pkg.__all__
    assert symbol in dir(agent_pkg)
    assert getattr(agent_pkg, symbol) is not None


def test_providers_package_lazy_exports_and_unknown_attribute() -> None:
    """litestar_mcp.agent.providers resolves adapters lazily and rejects unknown names."""
    saved_modules = {
        mod: sys.modules[mod]
        for mod in list(sys.modules.keys())
        if mod.startswith(("litestar_mcp.agent.providers", "botocore"))
    }
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp.agent.providers as providers_pkg

        assert "litestar_mcp.agent.providers.anthropic" not in sys.modules
        assert "litestar_mcp.agent.providers.bedrock" not in sys.modules
        assert "botocore" not in sys.modules

        assert "AnthropicProvider" in dir(providers_pkg)
        assert providers_pkg.AnthropicProvider.__name__ == "AnthropicProvider"
        assert "litestar_mcp.agent.providers.bedrock" not in sys.modules

        missing_attr = "MissingProvider"
        with pytest.raises(
            AttributeError,
            match=r"module 'litestar_mcp\.agent\.providers' has no attribute 'MissingProvider'",
        ):
            getattr(providers_pkg, missing_attr)
    finally:
        sys.modules.update(saved_modules)


@pytest.mark.parametrize(
    "symbol",
    [
        "Tool",
        "ToolCall",
        "ToolResult",
        "tool",
        "ToolContext",
        "TelemetryConfig",
        "SpanManager",
        "encode_json",
        "decode_json",
        "to_json",
        "from_json",
    ],
)
def test_core_public_reexports(symbol: str) -> None:
    """Protocol-agnostic primitives and serialization helpers are exported on litestar_mcp.core."""
    import litestar_mcp.core as core_pkg

    assert symbol in core_pkg.__all__
    assert symbol in dir(core_pkg)
    assert getattr(core_pkg, symbol) is not None


def test_core_serialization_exports_and_unknown_attribute() -> None:
    """Core serialization exports encode_json/decode_json and core raises AttributeError on unknown names."""
    import litestar_mcp.core as core_pkg
    from litestar_mcp.core import serialization

    assert "encode_json" in serialization.__all__
    assert "decode_json" in serialization.__all__

    missing_attr = "NonExistent"
    with pytest.raises(AttributeError, match=r"module 'litestar_mcp\.core' has no attribute 'NonExistent'"):
        getattr(core_pkg, missing_attr)


@pytest.mark.parametrize("export_name", ["ACPConfig", "LitestarACP"])
def test_root_import_keeps_acp_and_websockets_lazy(export_name: str) -> None:
    """Importing litestar_mcp or litestar_mcp.mcp never imports litestar_mcp.acp or websockets."""
    saved_modules = {
        mod: sys.modules[mod]
        for mod in list(sys.modules.keys())
        if mod == "litestar_mcp" or mod.startswith(("litestar_mcp.acp", "litestar_mcp.mcp", "websockets"))
    }
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp
        import litestar_mcp.mcp

        assert litestar_mcp.mcp is not None
        assert "litestar_mcp.acp" not in sys.modules
        assert "websockets" not in sys.modules
        assert export_name in dir(litestar_mcp)

        resolved = getattr(litestar_mcp, export_name)
        assert resolved.__name__ == export_name
        assert "litestar_mcp.acp" in sys.modules
        assert "websockets" not in sys.modules
    finally:
        for mod in list(sys.modules.keys()):
            if mod == "litestar_mcp" or mod.startswith(("litestar_mcp.acp", "litestar_mcp.mcp", "websockets")):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)


def _is_oauth_isolation_module(name: str) -> bool:
    return name in {"litestar_mcp", "jwt", "cryptography"} or name.startswith(
        ("litestar_mcp.acp", "litestar_mcp.mcp", "jwt.", "cryptography.")
    )


@pytest.mark.parametrize(
    "export_name",
    [
        "OAuthAuthConfig",
        "OAuthMetadataConfig",
        "OAuthProxyConfig",
        "StaticTokenVerifier",
        "IntrospectionTokenVerifier",
        "JWTVerifier",
        "TokenVerifier",
        "VerifiedToken",
        "ProtectedResourceMetadata",
        "UpstreamOAuthProviderConfig",
    ],
)
def test_root_import_keeps_oauth_and_pyjwt_lazy(export_name: str) -> None:
    """Importing litestar_mcp resolves OAuth exports lazily without importing pyjwt or cryptography."""
    saved_modules = {mod: sys.modules[mod] for mod in list(sys.modules.keys()) if _is_oauth_isolation_module(mod)}
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp
        import litestar_mcp.mcp

        assert "litestar_mcp.acp" not in sys.modules
        assert "litestar_mcp.mcp.auth.verifiers" not in sys.modules
        assert "litestar_mcp.mcp.auth.proxy" not in sys.modules
        assert "litestar_mcp.mcp.auth.routes" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules
        assert export_name in litestar_mcp.__all__
        assert export_name in dir(litestar_mcp)

        resolved = getattr(litestar_mcp, export_name)
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules

        import litestar_mcp.mcp.auth as auth_pkg

        assert resolved is getattr(auth_pkg, export_name)
    finally:
        for mod in list(sys.modules.keys()):
            if _is_oauth_isolation_module(mod):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)


@pytest.mark.parametrize(
    "export_name",
    [
        "IntrospectionTokenVerifier",
        "JWTVerifier",
        "MCPOAuthMiddleware",
        "OAuthAuthConfig",
        "OAuthMetadataConfig",
        "OAuthProxyConfig",
        "OAuthProxyService",
        "ProtectedResourceMetadata",
        "StaticTokenVerifier",
        "TokenVerificationError",
        "TokenVerifier",
        "UpstreamOAuthProviderConfig",
        "VerifiedToken",
        "discover_oidc_provider",
        "github_oauth_provider",
        "google_oauth_provider",
        "oidc_provider",
    ],
)
def test_mcp_package_lazy_oauth_exports(export_name: str) -> None:
    """litestar_mcp.mcp exposes OAuth exports lazily via __all__, __dir__, and __getattr__."""
    saved_modules = {mod: sys.modules[mod] for mod in list(sys.modules.keys()) if _is_oauth_isolation_module(mod)}
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp.mcp as mcp_pkg

        assert "litestar_mcp.mcp.auth.verifiers" not in sys.modules
        assert "litestar_mcp.mcp.auth.proxy" not in sys.modules
        assert "litestar_mcp.mcp.auth.routes" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules
        assert export_name in mcp_pkg.__all__
        assert export_name in dir(mcp_pkg)

        resolved = getattr(mcp_pkg, export_name)
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules

        import litestar_mcp.mcp.auth as auth_pkg

        assert resolved is getattr(auth_pkg, export_name)
    finally:
        for mod in list(sys.modules.keys()):
            if _is_oauth_isolation_module(mod):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)


@pytest.mark.parametrize("missing_attr", ["MissingMCPExport", "MissingMiddleware"])
def test_mcp_package_unknown_attribute_raises_attribute_error(missing_attr: str) -> None:
    """Accessing an unknown attribute on litestar_mcp.mcp raises AttributeError."""
    import litestar_mcp.mcp as mcp_pkg

    with pytest.raises(AttributeError, match=rf"module 'litestar_mcp\.mcp' has no attribute '{missing_attr}'"):
        getattr(mcp_pkg, missing_attr)


def test_jwt_verifier_defers_pyjwt_import_until_instantiation() -> None:
    """Accessing litestar_mcp.JWTVerifier returns the class without importing jwt until instantiation."""
    saved_modules = {mod: sys.modules[mod] for mod in list(sys.modules.keys()) if _is_oauth_isolation_module(mod)}
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp
        from litestar_mcp.core.exceptions import MissingDependencyError

        verifier_cls = litestar_mcp.JWTVerifier
        assert verifier_cls.__name__ == "JWTVerifier"
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules

        if importlib.util.find_spec("jwt") is not None:
            verifier = verifier_cls(
                issuer="https://issuer.example.com",
                audience="mcp-api",
                jwks_uri="https://issuer.example.com/.well-known/jwks.json",
            )
            assert verifier is not None
            assert "jwt" in sys.modules
        else:
            with pytest.raises(MissingDependencyError, match="pyjwt"):
                verifier_cls(
                    issuer="https://issuer.example.com",
                    audience="mcp-api",
                    jwks_uri="https://issuer.example.com/.well-known/jwks.json",
                )
    finally:
        for mod in list(sys.modules.keys()):
            if _is_oauth_isolation_module(mod):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)


def _is_middleware_or_validator_isolation_module(name: str) -> bool:
    return name in {"litestar_mcp", "opentelemetry", "jwt", "cryptography"} or name.startswith(
        ("litestar_mcp.acp", "litestar_mcp.mcp", "opentelemetry.", "jwt.", "cryptography.")
    )


@pytest.mark.parametrize(
    "export_name",
    [
        "MCPMiddleware",
        "ResponseCachingMiddleware",
        "RateLimitingMiddleware",
        "RetryMiddleware",
        "ErrorHandlingMiddleware",
        "TimingMiddleware",
        "LoggingMiddleware",
        "TelemetryMiddleware",
    ],
)
def test_root_import_keeps_middleware_and_otel_lazy(export_name: str) -> None:
    """Importing litestar_mcp resolves middleware lazily without importing opentelemetry, jwt, or cryptography."""
    saved_modules = {
        mod: sys.modules[mod] for mod in list(sys.modules.keys()) if _is_middleware_or_validator_isolation_module(mod)
    }
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp
        import litestar_mcp.mcp

        assert "litestar_mcp.mcp.middleware" not in sys.modules
        assert "litestar_mcp.mcp._middleware_policies" not in sys.modules
        assert "opentelemetry" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules
        assert export_name in litestar_mcp.__all__
        assert export_name in dir(litestar_mcp)

        resolved = getattr(litestar_mcp, export_name)
        assert "opentelemetry" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules

        import litestar_mcp.mcp.middleware as middleware_mod

        assert resolved is getattr(middleware_mod, export_name)
    finally:
        for mod in list(sys.modules.keys()):
            if _is_middleware_or_validator_isolation_module(mod):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)


@pytest.mark.parametrize(
    "export_name",
    [
        "MCP_CACHE_STORE_NAME",
        "ErrorHandlingMiddleware",
        "LoggingMiddleware",
        "MCPMiddleware",
        "RateLimitingMiddleware",
        "ResponseCachingMiddleware",
        "RetryMiddleware",
        "TelemetryMiddleware",
        "TimingMiddleware",
    ],
)
def test_mcp_package_lazy_middleware_exports(export_name: str) -> None:
    """litestar_mcp.mcp exposes middleware exports lazily via __all__, __dir__, and __getattr__."""
    saved_modules = {
        mod: sys.modules[mod] for mod in list(sys.modules.keys()) if _is_middleware_or_validator_isolation_module(mod)
    }
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp.mcp as mcp_pkg

        assert "litestar_mcp.mcp.middleware" not in sys.modules
        assert "litestar_mcp.mcp._middleware_policies" not in sys.modules
        assert "opentelemetry" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules
        assert export_name in mcp_pkg.__all__
        assert export_name in dir(mcp_pkg)

        resolved = getattr(mcp_pkg, export_name)
        assert "opentelemetry" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules

        import litestar_mcp.mcp.middleware as middleware_mod

        assert resolved is getattr(middleware_mod, export_name)
    finally:
        for mod in list(sys.modules.keys()):
            if _is_middleware_or_validator_isolation_module(mod):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)


@pytest.mark.parametrize(
    "export_name",
    [
        "ReadinessReport",
        "ValidationIssue",
        "validate_mcp_readiness",
    ],
)
def test_root_import_keeps_validator_lazy(export_name: str) -> None:
    """Importing litestar_mcp resolves validator exports lazily without importing opentelemetry, jwt, or cryptography."""
    saved_modules = {
        mod: sys.modules[mod] for mod in list(sys.modules.keys()) if _is_middleware_or_validator_isolation_module(mod)
    }
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp
        import litestar_mcp.mcp

        assert "opentelemetry" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules
        assert export_name in litestar_mcp.__all__
        assert export_name in dir(litestar_mcp)

        resolved = getattr(litestar_mcp, export_name)
        assert "opentelemetry" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules

        import litestar_mcp.mcp.validator as validator_mod

        assert resolved is getattr(validator_mod, export_name)
    finally:
        for mod in list(sys.modules.keys()):
            if _is_middleware_or_validator_isolation_module(mod):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)


@pytest.mark.parametrize(
    "export_name",
    [
        "ReadinessReport",
        "ValidationIssue",
        "validate_mcp_readiness",
        "validate_oauth_readiness",
        "validate_tool_catalog",
    ],
)
def test_mcp_package_lazy_validator_exports(export_name: str) -> None:
    """litestar_mcp.mcp exposes validator exports lazily via __all__, __dir__, and __getattr__."""
    saved_modules = {
        mod: sys.modules[mod] for mod in list(sys.modules.keys()) if _is_middleware_or_validator_isolation_module(mod)
    }
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp.mcp as mcp_pkg

        assert "opentelemetry" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules
        assert export_name in mcp_pkg.__all__
        assert export_name in dir(mcp_pkg)

        resolved = getattr(mcp_pkg, export_name)
        assert "opentelemetry" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules

        import litestar_mcp.mcp.validator as validator_mod

        assert resolved is getattr(validator_mod, export_name)
    finally:
        for mod in list(sys.modules.keys()):
            if _is_middleware_or_validator_isolation_module(mod):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)


def test_telemetry_middleware_defers_opentelemetry_until_span_manager_enabled() -> None:
    """Resolving TelemetryMiddleware does not import opentelemetry until SpanManager(enable_spans=True) runs."""
    saved_modules = {
        mod: sys.modules[mod] for mod in list(sys.modules.keys()) if _is_middleware_or_validator_isolation_module(mod)
    }
    for mod in saved_modules:
        sys.modules.pop(mod, None)

    try:
        import litestar_mcp
        from litestar_mcp.core.observability import TelemetryConfig

        middleware_cls = litestar_mcp.TelemetryMiddleware
        assert middleware_cls.__name__ == "TelemetryMiddleware"
        assert "opentelemetry" not in sys.modules

        disabled_mw = middleware_cls(telemetry=TelemetryConfig(enable_spans=False))
        assert disabled_mw is not None
        assert "opentelemetry" not in sys.modules

        enabled_mw = middleware_cls(telemetry=TelemetryConfig(enable_spans=True))
        assert enabled_mw is not None
        if importlib.util.find_spec("opentelemetry") is not None:
            assert "opentelemetry" in sys.modules
    finally:
        for mod in list(sys.modules.keys()):
            if _is_middleware_or_validator_isolation_module(mod):
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)


def test_ui_subpackage_keeps_optional_extras_and_pydantic_unloaded() -> None:
    """Importing litestar_mcp and litestar_mcp.mcp.ui never imports optional extras or pydantic."""
    clean_subprocess_script = (
        "import sys; import litestar_mcp; import litestar_mcp.mcp.ui; "
        "strict_extras = ('a2a', 'litestar_mcp.a2a', 'litestar_mcp.acp', 'websockets', "
        "'google.genai', 'opentelemetry'); "
        "loaded = [name for name in strict_extras if any(m == name or m.startswith(f'{name}.') for m in sys.modules)]; "
        "assert not loaded, f'Unexpectedly imported optional extras: {loaded}'"
    )
    subprocess.run([sys.executable, "-c", clean_subprocess_script], check=True)  # noqa: S603

    ui_isolation_script = textwrap.dedent(
        """
        import sys
        import litestar_mcp
        for mod in list(sys.modules):
            if mod == 'litestar_mcp.mcp.ui' or mod.startswith(('litestar_mcp.mcp.ui.', 'litestar_queues', 'pydantic')):
                sys.modules.pop(mod, None)
        import litestar_mcp.mcp.ui as ui
        _ = ui.UISurface
        _ = ui.export_aistudio_project
        forbidden = (
            'a2a',
            'litestar_mcp.a2a',
            'litestar_mcp.acp',
            'websockets',
            'google.genai',
            'litestar_queues',
            'opentelemetry',
            'pydantic',
        )
        loaded = [name for name in forbidden if any(m == name or m.startswith(f'{name}.') for m in sys.modules)]
        assert not loaded, f'Unexpectedly imported modules from ui: {loaded}'
        """
    )
    subprocess.run([sys.executable, "-c", ui_isolation_script], check=True)  # noqa: S603


@pytest.mark.parametrize(
    "entry_module",
    [
        "litestar_mcp.mcp.config",
        "litestar_mcp.utils",
        "litestar_mcp.mcp.service",
        "litestar_mcp.mcp.ui",
        "litestar_mcp",
    ],
)
def test_mcp_config_and_ui_imports_stay_cycle_free_and_lazy(entry_module: str) -> None:
    """Importing config, utils, service, ui, or root succeeds without cycles and keeps builder/aistudio lazy."""
    script = (
        "import importlib, sys; "
        f"importlib.import_module({entry_module!r}); "
        "assert 'litestar_mcp.mcp.ui.builder' not in sys.modules; "
        "assert 'litestar_mcp.mcp.ui.aistudio' not in sys.modules"
    )
    subprocess.run([sys.executable, "-c", script], check=True)  # noqa: S603


def test_ui_subpackage_resolves_builder_and_aistudio_lazily_and_rejects_unknown() -> None:
    """Accessing UISurface/export_aistudio_project on litestar_mcp.mcp.ui resolves lazily; unknown names raise AttributeError."""
    script = textwrap.dedent(
        """
        import sys
        import litestar_mcp.mcp.ui as ui
        assert 'litestar_mcp.mcp.ui.builder' not in sys.modules
        assert 'litestar_mcp.mcp.ui.aistudio' not in sys.modules
        surface_cls = ui.UISurface
        assert surface_cls.__name__ == 'UISurface'
        assert 'litestar_mcp.mcp.ui.builder' in sys.modules
        assert 'litestar_mcp.mcp.ui.aistudio' not in sys.modules
        exporter = ui.export_aistudio_project
        assert callable(exporter)
        assert 'litestar_mcp.mcp.ui.aistudio' in sys.modules
        try:
            getattr(ui, 'MissingUIExport')
        except AttributeError as exc:
            assert 'MissingUIExport' in str(exc)
        else:
            raise AssertionError('Expected AttributeError for MissingUIExport')
        """
    )
    subprocess.run([sys.executable, "-c", script], check=True)  # noqa: S603
