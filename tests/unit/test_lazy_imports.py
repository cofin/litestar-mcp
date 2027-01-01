"""Unit tests verifying lazy imports and clean package boundary."""

import contextlib
import importlib
import importlib.util
import subprocess
import sys
import textwrap
from collections.abc import Callable, Iterator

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
        "AgentMode",
        "BufferedSessionStore",
        "ClassifierToolGate",
        "CompactionHook",
        "ContentPart",
        "ContextFilterHook",
        "FINISH_TASK_TOOL_NAME",
        "GoogleProvider",
        "HookContext",
        "HookSuppress",
        "ModelConsultTool",
        "ModelHookRequest",
        "OutputScreeningHook",
        "ReflectAndRetryHook",
        "RuntimeHook",
        "SessionRevisionConflictError",
        "SessionSnapshot",
        "SessionStateError",
        "ToolCallIntegrityHook",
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
        "ServiceTier",
        "ModelCapabilities",
        "GenerationOptions",
        "FallbackModelProvider",
        "Binary",
        "BinaryAnswer",
        "Choice",
        "ChoiceAnswer",
        "Classifier",
        "ClassifierResponse",
        "GeminiDecisionsClassifier",
        "LlmClassifier",
        "OpenAIDecisionsClassifier",
        "RefusalAnswer",
        "Score",
        "ScoreAnswer",
        "TypesafeDecisionsClassifier",
        "ClassifierNode",
        "DEFAULT_ROUTE",
        "Edge",
        "JoinNode",
        "RequestInput",
        "RetryConfig",
        "RouteDecision",
        "ToolNode",
        "WorkflowEvent",
        "WorkflowStatus",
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
            AttributeError, match=r"module 'litestar_mcp\.agent\.providers' has no attribute 'MissingProvider'"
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
    return name in {"litestar_mcp", "jwt", "cryptography"} or name.startswith((
        "litestar_mcp.acp",
        "litestar_mcp.mcp",
        "jwt.",
        "cryptography.",
    ))


@pytest.mark.parametrize(
    "export_name",
    [
        "OAuthAuthConfig",
        "OAuthMetadataConfig",
        "OAuthProxyConfig",
        "StaticTokenVerifier",
        "IntrospectionTokenVerifier",
        "JWTVerifier",
        "TokenInfoVerifier",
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
        "TokenInfoVerifier",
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
    return name in {"litestar_mcp", "opentelemetry", "jwt", "cryptography"} or name.startswith((
        "litestar_mcp.acp",
        "litestar_mcp.mcp",
        "opentelemetry.",
        "jwt.",
        "cryptography.",
    ))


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


@pytest.mark.parametrize("export_name", ["ReadinessReport", "ValidationIssue", "validate_mcp_readiness"])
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


_MISSING_ATTR = object()


@contextlib.contextmanager
def _isolated_sys_modules(predicate: Callable[[str], bool]) -> Iterator[None]:
    """Pop matching `sys.modules` entries and parent module attributes, restoring both in `finally:`."""
    saved_modules = {mod: sys.modules[mod] for mod in list(sys.modules.keys()) if predicate(mod)}
    saved_parent_attrs: dict[tuple[str, str], object] = {}
    for mod in saved_modules:
        if "." in mod:
            parent_name, attr_name = mod.rsplit(".", 1)
            parent_mod = sys.modules.get(parent_name)
            if parent_mod is not None and parent_name not in saved_modules:
                saved_parent_attrs[(parent_name, attr_name)] = getattr(parent_mod, attr_name, _MISSING_ATTR)
                if hasattr(parent_mod, attr_name):
                    delattr(parent_mod, attr_name)
        sys.modules.pop(mod, None)
    try:
        yield
    finally:
        for mod in list(sys.modules.keys()):
            if predicate(mod):
                if "." in mod:
                    parent_name, attr_name = mod.rsplit(".", 1)
                    parent_mod = sys.modules.get(parent_name)
                    if (
                        parent_mod is not None
                        and parent_name not in saved_modules
                        and (parent_name, attr_name) not in saved_parent_attrs
                        and hasattr(parent_mod, attr_name)
                    ):
                        delattr(parent_mod, attr_name)
                sys.modules.pop(mod, None)
        sys.modules.update(saved_modules)
        for (parent_name, attr_name), original_value in saved_parent_attrs.items():
            parent_mod = sys.modules.get(parent_name)
            if parent_mod is None:
                continue
            if original_value is _MISSING_ATTR:
                if hasattr(parent_mod, attr_name):
                    delattr(parent_mod, attr_name)
            else:
                setattr(parent_mod, attr_name, original_value)


def _is_transports_isolation_module(name: str) -> bool:
    return name in {
        "litestar_mcp.mcp.transports",
        "a2a",
        "websockets",
        "opentelemetry",
        "jwt",
        "cryptography",
        "google.genai",
    } or name.startswith((
        "litestar_mcp.mcp.transports.",
        "litestar_mcp.acp",
        "litestar_mcp.a2a",
        "a2a.",
        "websockets.",
        "opentelemetry.",
        "jwt.",
        "cryptography.",
        "google.genai.",
    ))


def _is_composition_or_transport_isolation_module(name: str) -> bool:
    return name in {
        "litestar_mcp",
        "litestar_mcp.mcp",
        "litestar_mcp.mcp._network",
        "litestar_mcp.mcp.providers",
        "litestar_mcp.mcp.transforms",
        "litestar_mcp.mcp.codemode",
        "litestar_mcp.mcp.proxy",
        "litestar_mcp.mcp.openapi_import",
        "litestar_mcp.mcp.transports",
        "a2a",
        "websockets",
        "opentelemetry",
        "jwt",
        "cryptography",
        "google.genai",
    } or name.startswith((
        "litestar_mcp.mcp.transports.",
        "litestar_mcp.acp",
        "litestar_mcp.a2a",
        "litestar_mcp.agent",
        "litestar_mcp.queues",
        "a2a.",
        "websockets.",
        "opentelemetry.",
        "jwt.",
        "cryptography.",
        "google.genai.",
    ))


@pytest.mark.parametrize(
    ("export_name", "module_path"),
    [
        ("BaseMCPClientTransport", "litestar_mcp.mcp.transports.base"),
        ("ClientGroup", "litestar_mcp.mcp.transports.group"),
        ("LegacySSEClientTransport", "litestar_mcp.mcp.transports.legacy_sse"),
        ("LitestarStoreOAuthTokenStorage", "litestar_mcp.mcp.transports.oauth"),
        ("MCPClientConfigPolicy", "litestar_mcp.mcp.transports.config_loader"),
        ("MCPClientServerConfig", "litestar_mcp.mcp.transports.config_loader"),
        ("MCPClientTransport", "litestar_mcp.mcp.transports.base"),
        ("MCPServersConfig", "litestar_mcp.mcp.transports.config_loader"),
        ("MemoryOAuthTokenStorage", "litestar_mcp.mcp.transports.oauth"),
        ("OAuthClientConfig", "litestar_mcp.mcp.transports.oauth"),
        ("OAuthClientError", "litestar_mcp.mcp.transports.oauth"),
        ("OAuthClientProvider", "litestar_mcp.mcp.transports.oauth"),
        ("OAuthTokenSet", "litestar_mcp.mcp.transports.oauth"),
        ("OAuthTokenStorage", "litestar_mcp.mcp.transports.oauth"),
        ("StdioClientTransport", "litestar_mcp.mcp.transports.stdio"),
        ("StdioServerCommandPolicy", "litestar_mcp.mcp.transports.stdio"),
        ("StreamableHTTPTransport", "litestar_mcp.mcp.transports.streamable_http"),
        ("ToolNamespaceCollisionError", "litestar_mcp.mcp.transports.group"),
        ("build_transports_from_config", "litestar_mcp.mcp.transports.config_loader"),
        ("load_client_group", "litestar_mcp.mcp.transports.config_loader"),
        ("load_mcp_servers_config", "litestar_mcp.mcp.transports.config_loader"),
    ],
)
def test_transports_package_lazy_exports(export_name: str, module_path: str) -> None:
    """litestar_mcp.mcp.transports exposes all client exports lazily via __all__, __dir__, and __getattr__."""
    with _isolated_sys_modules(_is_transports_isolation_module):
        import litestar_mcp.mcp.transports as transports_pkg

        assert "litestar_mcp.mcp.transports.base" not in sys.modules
        assert "litestar_mcp.mcp.transports.streamable_http" not in sys.modules
        assert "litestar_mcp.mcp.transports.stdio" not in sys.modules
        assert "litestar_mcp.mcp.transports.legacy_sse" not in sys.modules
        assert "litestar_mcp.mcp.transports.oauth" not in sys.modules
        assert "litestar_mcp.mcp.transports.group" not in sys.modules
        assert "litestar_mcp.mcp.transports.config_loader" not in sys.modules

        assert export_name in transports_pkg.__all__
        assert export_name in dir(transports_pkg)

        resolved = getattr(transports_pkg, export_name)
        canonical_module = importlib.import_module(module_path)
        assert resolved is getattr(canonical_module, export_name)
        assert "litestar_mcp.acp" not in sys.modules
        assert "a2a" not in sys.modules
        assert "websockets" not in sys.modules
        assert "opentelemetry" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules


def test_transports_package_single_export_keeps_siblings_unloaded() -> None:
    """Resolving StreamableHTTPTransport does not eagerly load stdio, SSE, OAuth, group, or config_loader."""
    with _isolated_sys_modules(_is_transports_isolation_module):
        import litestar_mcp.mcp.transports as transports_pkg

        transport_cls = transports_pkg.StreamableHTTPTransport
        assert transport_cls.__name__ == "StreamableHTTPTransport"
        assert "litestar_mcp.mcp.transports.streamable_http" in sys.modules
        assert "litestar_mcp.mcp.transports.stdio" not in sys.modules
        assert "litestar_mcp.mcp.transports.legacy_sse" not in sys.modules
        assert "litestar_mcp.mcp.transports.oauth" not in sys.modules
        assert "litestar_mcp.mcp.transports.group" not in sys.modules
        assert "litestar_mcp.mcp.transports.config_loader" not in sys.modules


@pytest.mark.parametrize("missing_attr", ["Missing", "NonExistentTransport"])
def test_transports_package_unknown_attribute_raises_attribute_error(missing_attr: str) -> None:
    """Accessing an unknown attribute on litestar_mcp.mcp.transports raises AttributeError."""
    import litestar_mcp.mcp.transports as transports_pkg

    with pytest.raises(
        AttributeError, match=rf"module 'litestar_mcp\.mcp\.transports' has no attribute '{missing_attr}'"
    ):
        getattr(transports_pkg, missing_attr)


@pytest.mark.parametrize(
    ("export_name", "module_path"),
    [
        ("LocalProvider", "litestar_mcp.mcp.providers"),
        ("MountedServerProvider", "litestar_mcp.mcp.providers"),
        ("Namespace", "litestar_mcp.mcp.transforms"),
        ("OutboundURLPolicy", "litestar_mcp.mcp._network"),
        ("PipelineCatalog", "litestar_mcp.mcp.transforms"),
        ("PromptDescriptor", "litestar_mcp.mcp.providers"),
        ("Provider", "litestar_mcp.mcp.providers"),
        ("ProxyProvider", "litestar_mcp.mcp.providers"),
        ("ResourceDescriptor", "litestar_mcp.mcp.providers"),
        ("ResourceTemplateDescriptor", "litestar_mcp.mcp.providers"),
        ("ScopedProvider", "litestar_mcp.mcp.providers"),
        ("ToolDescriptor", "litestar_mcp.mcp.providers"),
        ("ToolTransform", "litestar_mcp.mcp.transforms"),
        ("Transform", "litestar_mcp.mcp.transforms"),
        ("URLPolicyError", "litestar_mcp.mcp._network"),
        ("VersionFilter", "litestar_mcp.mcp.transforms"),
        ("Visibility", "litestar_mcp.mcp.transforms"),
        ("CodeMode", "litestar_mcp.mcp.codemode"),
        ("CodeModeConfig", "litestar_mcp.mcp.codemode"),
        ("CodeModeError", "litestar_mcp.mcp.codemode"),
        ("HeaderForwardingPolicy", "litestar_mcp.mcp.proxy"),
        ("ProxyConfig", "litestar_mcp.mcp.proxy"),
        ("create_proxy", "litestar_mcp.mcp.proxy"),
        ("OpenAPIImportConfig", "litestar_mcp.mcp.openapi_import"),
        ("OpenAPIProvider", "litestar_mcp.mcp.openapi_import"),
        ("import_openapi", "litestar_mcp.mcp.openapi_import"),
        ("ClientGroup", "litestar_mcp.mcp.transports.group"),
        ("LegacySSEClientTransport", "litestar_mcp.mcp.transports.legacy_sse"),
        ("MCPClientTransport", "litestar_mcp.mcp.transports.base"),
        ("OAuthClientConfig", "litestar_mcp.mcp.transports.oauth"),
        ("OAuthClientProvider", "litestar_mcp.mcp.transports.oauth"),
        ("StdioClientTransport", "litestar_mcp.mcp.transports.stdio"),
        ("StreamableHTTPTransport", "litestar_mcp.mcp.transports.streamable_http"),
        ("load_client_group", "litestar_mcp.mcp.transports.config_loader"),
        ("load_mcp_servers_config", "litestar_mcp.mcp.transports.config_loader"),
    ],
)
def test_mcp_package_lazy_composition_and_transport_exports(export_name: str, module_path: str) -> None:
    """litestar_mcp.mcp resolves composition, OpenAPI, and transport exports lazily."""
    with _isolated_sys_modules(_is_composition_or_transport_isolation_module):
        import litestar_mcp.mcp as mcp_pkg

        assert "litestar_mcp.mcp._network" not in sys.modules
        assert "litestar_mcp.mcp.providers" not in sys.modules
        assert "litestar_mcp.mcp.transforms" not in sys.modules
        assert "litestar_mcp.mcp.codemode" not in sys.modules
        assert "litestar_mcp.mcp.proxy" not in sys.modules
        assert "litestar_mcp.mcp.openapi_import" not in sys.modules
        assert "litestar_mcp.mcp.transports" not in sys.modules

        assert export_name in mcp_pkg.__all__
        assert export_name in dir(mcp_pkg)

        resolved = getattr(mcp_pkg, export_name)
        canonical_module = importlib.import_module(module_path)
        assert resolved is getattr(canonical_module, export_name)
        assert "litestar_mcp.acp" not in sys.modules
        assert "litestar_mcp.a2a" not in sys.modules
        assert "litestar_mcp.agent" not in sys.modules
        assert "litestar_mcp.queues" not in sys.modules
        assert "a2a" not in sys.modules
        assert "websockets" not in sys.modules
        assert "opentelemetry" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules


@pytest.mark.parametrize(
    ("export_name", "module_path"),
    [
        ("Provider", "litestar_mcp.mcp.providers"),
        ("LocalProvider", "litestar_mcp.mcp.providers"),
        ("MountedServerProvider", "litestar_mcp.mcp.providers"),
        ("ProxyProvider", "litestar_mcp.mcp.providers"),
        ("Transform", "litestar_mcp.mcp.transforms"),
        ("Namespace", "litestar_mcp.mcp.transforms"),
        ("ToolTransform", "litestar_mcp.mcp.transforms"),
        ("Visibility", "litestar_mcp.mcp.transforms"),
        ("VersionFilter", "litestar_mcp.mcp.transforms"),
        ("CodeMode", "litestar_mcp.mcp.codemode"),
        ("CodeModeConfig", "litestar_mcp.mcp.codemode"),
        ("create_proxy", "litestar_mcp.mcp.proxy"),
        ("OutboundURLPolicy", "litestar_mcp.mcp._network"),
        ("HeaderForwardingPolicy", "litestar_mcp.mcp.proxy"),
        ("OpenAPIImportConfig", "litestar_mcp.mcp.openapi_import"),
        ("OpenAPIProvider", "litestar_mcp.mcp.openapi_import"),
        ("MCPClientTransport", "litestar_mcp.mcp.transports.base"),
        ("StreamableHTTPTransport", "litestar_mcp.mcp.transports.streamable_http"),
        ("StdioClientTransport", "litestar_mcp.mcp.transports.stdio"),
        ("LegacySSEClientTransport", "litestar_mcp.mcp.transports.legacy_sse"),
        ("ClientGroup", "litestar_mcp.mcp.transports.group"),
        ("OAuthClientConfig", "litestar_mcp.mcp.transports.oauth"),
        ("OAuthClientProvider", "litestar_mcp.mcp.transports.oauth"),
        ("MCPClientConfigPolicy", "litestar_mcp.mcp.transports.config_loader"),
        ("load_mcp_servers_config", "litestar_mcp.mcp.transports.config_loader"),
        ("load_client_group", "litestar_mcp.mcp.transports.config_loader"),
    ],
)
def test_root_package_lazy_composition_and_transport_exports(export_name: str, module_path: str) -> None:
    """Root litestar_mcp resolves composition, OpenAPI, and transport exports lazily without optional extras."""
    with _isolated_sys_modules(_is_composition_or_transport_isolation_module):
        import litestar_mcp
        import litestar_mcp.mcp

        assert litestar_mcp.mcp is not None
        assert "litestar_mcp.mcp._network" not in sys.modules
        assert "litestar_mcp.mcp.providers" not in sys.modules
        assert "litestar_mcp.mcp.transforms" not in sys.modules
        assert "litestar_mcp.mcp.codemode" not in sys.modules
        assert "litestar_mcp.mcp.proxy" not in sys.modules
        assert "litestar_mcp.mcp.openapi_import" not in sys.modules
        assert "litestar_mcp.mcp.transports" not in sys.modules
        assert "litestar_mcp.acp" not in sys.modules
        assert "litestar_mcp.a2a" not in sys.modules
        assert "litestar_mcp.agent" not in sys.modules
        assert "litestar_mcp.queues" not in sys.modules
        assert "a2a" not in sys.modules
        assert "websockets" not in sys.modules
        assert "opentelemetry" not in sys.modules

        assert export_name in litestar_mcp.__all__
        assert export_name in dir(litestar_mcp)

        resolved = getattr(litestar_mcp, export_name)
        canonical_module = importlib.import_module(module_path)
        assert resolved is getattr(canonical_module, export_name)
        assert "litestar_mcp.acp" not in sys.modules
        assert "litestar_mcp.a2a" not in sys.modules
        assert "litestar_mcp.agent" not in sys.modules
        assert "litestar_mcp.queues" not in sys.modules
        assert "a2a" not in sys.modules
        assert "websockets" not in sys.modules
        assert "opentelemetry" not in sys.modules
        assert "jwt" not in sys.modules
        assert "cryptography" not in sys.modules


@pytest.mark.parametrize("missing_attr", ["MissingRootExport", "MissingTransport"])
def test_root_package_unknown_attribute_raises_attribute_error(missing_attr: str) -> None:
    """Accessing an unknown attribute on root litestar_mcp raises AttributeError."""
    import litestar_mcp

    with pytest.raises(AttributeError, match=rf"module 'litestar_mcp' has no attribute '{missing_attr}'"):
        getattr(litestar_mcp, missing_attr)


_COMPLETION_AND_ELICITATION_EXPORTS: list[tuple[str, str]] = [
    ("CompletionArgument", "litestar_mcp.mcp.completions"),
    ("CompletionContext", "litestar_mcp.mcp.completions"),
    ("CompletionRef", "litestar_mcp.mcp.completions"),
    ("CompletionRegistration", "litestar_mcp.mcp.completions"),
    ("CompletionRegistry", "litestar_mcp.mcp.completions"),
    ("CompletionResult", "litestar_mcp.mcp.completions"),
    ("mcp_completion", "litestar_mcp.mcp.completions"),
    ("Elicit", "litestar_mcp.mcp.elicitation"),
    ("ElicitationDeclinedError", "litestar_mcp.mcp.elicitation"),
    ("ElicitationResponse", "litestar_mcp.mcp.elicitation"),
    ("Resolve", "litestar_mcp.mcp.elicitation"),
]


def _is_completion_or_elicitation_isolation_module(name: str) -> bool:
    return name in {
        "litestar_mcp",
        "litestar_mcp.mcp",
        "litestar_mcp.mcp.completions",
        "litestar_mcp.mcp.elicitation",
        "uvicorn",
        "granian",
        "a2a",
        "websockets",
        "opentelemetry",
        "jwt",
        "cryptography",
        "google.genai",
        "pydantic",
    } or name.startswith((
        "litestar_mcp.acp",
        "litestar_mcp.a2a",
        "litestar_mcp.queues",
        "uvicorn.",
        "granian.",
        "a2a.",
        "websockets.",
        "opentelemetry.",
        "jwt.",
        "cryptography.",
        "google.genai.",
        "pydantic.",
    ))


@pytest.mark.parametrize(("export_name", "module_path"), _COMPLETION_AND_ELICITATION_EXPORTS)
def test_mcp_package_lazy_completions_and_elicitation_exports(export_name: str, module_path: str) -> None:
    """litestar_mcp.mcp exposes completion and elicitation symbols lazily via __all__, __dir__, and __getattr__."""
    with _isolated_sys_modules(_is_completion_or_elicitation_isolation_module):
        import litestar_mcp.mcp as mcp_pkg

        assert "litestar_mcp.mcp.completions" not in sys.modules
        assert "litestar_mcp.mcp.elicitation" not in sys.modules
        assert export_name in mcp_pkg.__all__
        assert export_name in dir(mcp_pkg)

        resolved = getattr(mcp_pkg, export_name)
        canonical_module = importlib.import_module(module_path)
        assert resolved is getattr(canonical_module, export_name)
        assert "uvicorn" not in sys.modules
        assert "granian" not in sys.modules
        assert "a2a" not in sys.modules
        assert "litestar_mcp.acp" not in sys.modules
        assert "websockets" not in sys.modules
        assert "google.genai" not in sys.modules
        assert "litestar_mcp.queues" not in sys.modules
        assert "opentelemetry" not in sys.modules
        assert "pydantic" not in sys.modules


@pytest.mark.parametrize(("export_name", "module_path"), _COMPLETION_AND_ELICITATION_EXPORTS)
def test_root_package_lazy_completions_and_elicitation_exports(export_name: str, module_path: str) -> None:
    """Root litestar_mcp resolves completion and elicitation symbols via __getattr__, __dir__, and __all__."""
    import litestar_mcp

    assert export_name in litestar_mcp.__all__
    assert export_name in dir(litestar_mcp)
    resolved = getattr(litestar_mcp, export_name)
    canonical_module = importlib.import_module(module_path)
    assert resolved is getattr(canonical_module, export_name)


def test_root_import_keeps_optional_extras_and_servers_unloaded() -> None:
    """Importing litestar_mcp in a clean subprocess never imports optional extras or ASGI servers."""
    script = (
        "import sys; import litestar_mcp; "
        "forbidden = ("
        "'uvicorn', 'granian', 'a2a', 'litestar_mcp.a2a', 'litestar_mcp.acp', "
        "'litestar_mcp.queues', 'litestar_mcp.agent', 'litestar_mcp.agent.classifiers', "
        "'websockets', 'google.genai', 'google.auth', 'opentelemetry', 'jwt', 'cryptography'"
        "); "
        "loaded = [name for name in forbidden if any(m == name or m.startswith(f'{name}.') for m in sys.modules)]; "
        "assert not loaded, f'Unexpectedly imported modules: {loaded}'"
    )
    subprocess.run([sys.executable, "-c", script], check=True)  # noqa: S603

    completions_and_elicitation_script = textwrap.dedent(
        """
        import sys
        import litestar_mcp
        for mod in list(sys.modules):
            if mod in {'litestar_mcp.mcp.completions', 'litestar_mcp.mcp.elicitation'} or mod.startswith(
                ('litestar_queues', 'pydantic')
            ):
                sys.modules.pop(mod, None)
        import litestar_mcp.mcp.completions
        import litestar_mcp.mcp.elicitation
        forbidden = (
            'uvicorn',
            'granian',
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
        assert not loaded, f'Unexpectedly imported modules from completions/elicitation: {loaded}'
        """
    )
    subprocess.run([sys.executable, "-c", completions_and_elicitation_script], check=True)  # noqa: S603


def _is_agent_classifier_isolation_module(name: str) -> bool:
    return name in {
        "litestar_mcp.agent",
        "litestar_mcp.agent.models",
        "google.genai",
        "google.auth",
    } or name.startswith(("litestar_mcp.agent.classifiers", "google.genai.", "google.auth."))


def test_agent_package_import_keeps_classifiers_models_and_google_unloaded() -> None:
    """Importing litestar_mcp.agent leaves classifiers, models, google.genai, and google.auth unloaded."""
    with _isolated_sys_modules(_is_agent_classifier_isolation_module):
        import litestar_mcp.agent as agent_pkg

        assert agent_pkg is not None
        assert "litestar_mcp.agent.classifiers" not in sys.modules
        assert "litestar_mcp.agent.models" not in sys.modules
        assert "google.genai" not in sys.modules
        assert "google.auth" not in sys.modules


@pytest.mark.parametrize(
    "symbol",
    [
        "Binary",
        "BinaryAnswer",
        "Choice",
        "ChoiceAnswer",
        "Classifier",
        "ClassifierResponse",
        "GeminiDecisionsClassifier",
        "LlmClassifier",
        "OpenAIDecisionsClassifier",
        "RefusalAnswer",
        "Score",
        "ScoreAnswer",
        "TypesafeDecisionsClassifier",
    ],
)
def test_agent_classifier_reexports_keep_google_unloaded(symbol: str) -> None:
    """Resolving any classifier export via litestar_mcp.agent keeps google.genai and google.auth unloaded."""
    with _isolated_sys_modules(_is_agent_classifier_isolation_module):
        import litestar_mcp.agent as agent_pkg

        assert "litestar_mcp.agent.classifiers" not in sys.modules
        assert "google.genai" not in sys.modules
        assert "google.auth" not in sys.modules

        resolved = getattr(agent_pkg, symbol)
        assert resolved is not None
        assert "google.genai" not in sys.modules
        assert "google.auth" not in sys.modules

        import litestar_mcp.agent.classifiers as classifiers_pkg

        assert resolved is getattr(classifiers_pkg, symbol)


def _is_agent_workflow_isolation_module(name: str) -> bool:
    return name in {"litestar_mcp.agent", "litestar_mcp.agent.workflow", "opentelemetry"} or name.startswith(
        "opentelemetry."
    )


def test_agent_workflow_reexports_keep_workflow_and_otel_lazy() -> None:
    """Importing litestar_mcp.agent leaves workflow and opentelemetry unloaded until resolved."""
    with _isolated_sys_modules(_is_agent_workflow_isolation_module):
        import litestar_mcp.agent as agent_pkg

        assert "litestar_mcp.agent.workflow" not in sys.modules
        assert "opentelemetry" not in sys.modules

        resolved = agent_pkg.WorkflowEngine
        assert resolved.__name__ == "WorkflowEngine"
        assert "litestar_mcp.agent.workflow" in sys.modules
        assert "opentelemetry" not in sys.modules


def test_classifiers_package_lazy_exports_and_unknown_attribute() -> None:
    """litestar_mcp.agent.classifiers resolves adapters lazily and rejects unknown attribute names."""
    with _isolated_sys_modules(_is_agent_classifier_isolation_module):
        import litestar_mcp.agent.classifiers as classifiers_pkg

        assert "litestar_mcp.agent.classifiers._types" not in sys.modules
        assert "litestar_mcp.agent.classifiers.gemini" not in sys.modules
        assert "litestar_mcp.agent.classifiers.openai" not in sys.modules
        assert "litestar_mcp.agent.classifiers.typesafe" not in sys.modules
        assert "litestar_mcp.agent.classifiers.llm" not in sys.modules
        assert "google.genai" not in sys.modules
        assert "google.auth" not in sys.modules

        assert "GeminiDecisionsClassifier" in dir(classifiers_pkg)
        assert classifiers_pkg.Binary.__name__ == "Binary"
        assert "litestar_mcp.agent.classifiers._types" in sys.modules
        assert "litestar_mcp.agent.classifiers.gemini" not in sys.modules
        assert "litestar_mcp.agent.classifiers.openai" not in sys.modules
        assert "litestar_mcp.agent.classifiers.typesafe" not in sys.modules
        assert "litestar_mcp.agent.classifiers.llm" not in sys.modules
        assert "google.genai" not in sys.modules
        assert "google.auth" not in sys.modules

        assert classifiers_pkg.OpenAIDecisionsClassifier.__name__ == "OpenAIDecisionsClassifier"
        assert "litestar_mcp.agent.classifiers.openai" in sys.modules
        assert "litestar_mcp.agent.classifiers.gemini" not in sys.modules
        assert "litestar_mcp.agent.classifiers.typesafe" not in sys.modules
        assert "litestar_mcp.agent.classifiers.llm" not in sys.modules
        assert "google.genai" not in sys.modules
        assert "google.auth" not in sys.modules

        missing_attr = "MissingClassifier"
        with pytest.raises(
            AttributeError, match=r"module 'litestar_mcp\.agent\.classifiers' has no attribute 'MissingClassifier'"
        ):
            getattr(classifiers_pkg, missing_attr)


@pytest.mark.parametrize(
    ("export_name", "submodule"),
    [
        ("Binary", "_types"),
        ("BinaryAnswer", "_types"),
        ("Choice", "_types"),
        ("ChoiceAnswer", "_types"),
        ("Classifier", "_types"),
        ("ClassifierResponse", "_types"),
        ("GeminiDecisionsClassifier", "gemini"),
        ("LlmClassifier", "llm"),
        ("OpenAIDecisionsClassifier", "openai"),
        ("RefusalAnswer", "_types"),
        ("Score", "_types"),
        ("ScoreAnswer", "_types"),
        ("TypesafeDecisionsClassifier", "typesafe"),
    ],
)
def test_classifiers_package_resolves_all_exports_lazily(export_name: str, submodule: str) -> None:
    """litestar_mcp.agent.classifiers exposes all 13 symbols lazily via __all__, __dir__, and __getattr__."""
    with _isolated_sys_modules(_is_agent_classifier_isolation_module):
        import litestar_mcp.agent.classifiers as classifiers_pkg

        assert export_name in classifiers_pkg.__all__
        assert export_name in dir(classifiers_pkg)
        assert f"litestar_mcp.agent.classifiers.{submodule}" not in sys.modules

        resolved = getattr(classifiers_pkg, export_name)
        canonical_module = importlib.import_module(f"litestar_mcp.agent.classifiers.{submodule}")
        assert resolved is getattr(canonical_module, export_name)
        assert "google.genai" not in sys.modules
        assert "google.auth" not in sys.modules


def _is_agent_hook_or_provider_isolation_module(name: str) -> bool:
    return name in {
        "litestar_mcp.agent",
        "litestar_mcp.agent.spec",
        "litestar_mcp.agent.runtime",
        "litestar_mcp.agent.hooks",
        "litestar_mcp.agent.sessions",
        "litestar_mcp.agent.providers",
        "google.genai",
        "google.auth",
        "litestar_queues",
        "a2a",
    } or name.startswith(("litestar_mcp.agent.providers.", "google.genai.", "google.auth.", "litestar_queues.", "a2a."))


def test_agent_package_import_keeps_runtime_hooks_providers_and_extras_unloaded() -> None:
    """Importing litestar_mcp.agent leaves hooks, runtime, google provider, and optional extras unloaded."""
    with _isolated_sys_modules(_is_agent_hook_or_provider_isolation_module):
        import litestar_mcp.agent as agent_pkg

        assert agent_pkg is not None
        assert "litestar_mcp.agent.hooks" not in sys.modules
        assert "litestar_mcp.agent.runtime" not in sys.modules
        assert "litestar_mcp.agent.sessions" not in sys.modules
        assert "litestar_mcp.agent.spec" not in sys.modules
        assert "litestar_mcp.agent.providers" not in sys.modules
        assert "litestar_mcp.agent.providers.google" not in sys.modules
        assert "google.genai" not in sys.modules
        assert "google.auth" not in sys.modules
        assert "litestar_queues" not in sys.modules
        assert "a2a" not in sys.modules


def test_providers_google_lazy_export_keeps_google_genai_unloaded() -> None:
    """Accessing litestar_mcp.agent.providers.GoogleProvider resolves lazily without loading google.genai."""
    with _isolated_sys_modules(_is_agent_hook_or_provider_isolation_module):
        import litestar_mcp.agent.providers as providers_pkg

        assert "litestar_mcp.agent.providers.google" not in sys.modules
        assert "google.genai" not in sys.modules
        assert "google.auth" not in sys.modules

        provider_cls = providers_pkg.GoogleProvider
        assert provider_cls.__name__ == "GoogleProvider"
        assert "litestar_mcp.agent.providers.google" in sys.modules
        assert "google.genai" not in sys.modules
        assert "google.auth" not in sys.modules
        assert "litestar_queues" not in sys.modules
        assert "a2a" not in sys.modules


@pytest.mark.parametrize(
    ("export_name", "module_path"),
    [
        ("AgentMode", "litestar_mcp.agent.spec"),
        ("ContentPart", "litestar_mcp.agent.spec"),
        ("FINISH_TASK_TOOL_NAME", "litestar_mcp.agent.spec"),
        ("HookContext", "litestar_mcp.agent.runtime"),
        ("HookSuppress", "litestar_mcp.agent.runtime"),
        ("ModelHookRequest", "litestar_mcp.agent.runtime"),
        ("RuntimeHook", "litestar_mcp.agent.runtime"),
        ("ClassifierToolGate", "litestar_mcp.agent.hooks"),
        ("CompactionHook", "litestar_mcp.agent.hooks"),
        ("ContextFilterHook", "litestar_mcp.agent.hooks"),
        ("ModelConsultTool", "litestar_mcp.agent.hooks"),
        ("OutputScreeningHook", "litestar_mcp.agent.hooks"),
        ("ReflectAndRetryHook", "litestar_mcp.agent.hooks"),
        ("ToolCallIntegrityHook", "litestar_mcp.agent.hooks"),
        ("BufferedSessionStore", "litestar_mcp.agent.sessions"),
        ("SessionRevisionConflictError", "litestar_mcp.agent.sessions"),
        ("SessionSnapshot", "litestar_mcp.agent.sessions"),
        ("SessionStateError", "litestar_mcp.agent.sessions"),
        ("GoogleProvider", "litestar_mcp.agent.providers.google"),
    ],
)
def test_agent_runtime_and_provider_exports_resolve_lazily(export_name: str, module_path: str) -> None:
    """Resolving runtime, hook, session, and provider symbols on litestar_mcp.agent keeps extras unloaded."""
    with _isolated_sys_modules(_is_agent_hook_or_provider_isolation_module):
        import litestar_mcp.agent as agent_pkg

        assert "litestar_mcp.agent.hooks" not in sys.modules
        assert "litestar_mcp.agent.runtime" not in sys.modules
        assert "litestar_mcp.agent.providers.google" not in sys.modules
        assert "google.genai" not in sys.modules

        assert export_name in agent_pkg.__all__
        assert export_name in dir(agent_pkg)

        resolved = getattr(agent_pkg, export_name)
        canonical_module = importlib.import_module(module_path)
        assert resolved is getattr(canonical_module, export_name)
        assert "google.genai" not in sys.modules
        assert "google.auth" not in sys.modules
        assert "litestar_queues" not in sys.modules
        assert "a2a" not in sys.modules
        if module_path != "litestar_mcp.agent.runtime":
            assert "litestar_mcp.agent.runtime" not in sys.modules


def _is_agent_bridge_or_environment_isolation_module(name: str) -> bool:
    return name in {
        "litestar_mcp.agent",
        "litestar_mcp.agent.environment",
        "litestar_mcp.agent.bridges",
        "litestar_mcp.a2a",
        "google.genai",
        "a2a",
    } or name.startswith(("litestar_mcp.agent.bridges.", "litestar_mcp.a2a.", "google.genai.", "a2a."))


@pytest.mark.parametrize(
    ("export_name", "module_path"),
    [
        ("AgentEnvironment", "litestar_mcp.agent.environment"),
        ("EnvironmentAccessError", "litestar_mcp.agent.environment"),
        ("EnvironmentScope", "litestar_mcp.agent.environment"),
        ("LocalEnvironment", "litestar_mcp.agent.environment"),
        ("workflow_to_mcp", "litestar_mcp.agent.bridges.mcp"),
    ],
)
def test_agent_bridge_and_environment_lazy_exports_keep_a2a_unloaded(export_name: str, module_path: str) -> None:
    """Environment and bridge symbols on litestar_mcp.agent resolve lazily via __getattr__ without loading a2a."""
    with _isolated_sys_modules(_is_agent_bridge_or_environment_isolation_module):
        import litestar_mcp.agent as agent_pkg

        assert "litestar_mcp.agent.environment" not in sys.modules
        assert "litestar_mcp.agent.bridges.a2a" not in sys.modules
        assert "a2a" not in sys.modules
        assert export_name in agent_pkg.__all__
        assert export_name in dir(agent_pkg)

        resolved = getattr(agent_pkg, export_name)
        canonical_module = importlib.import_module(module_path)
        assert resolved is getattr(canonical_module, export_name)
        assert "a2a" not in sys.modules
        assert "litestar_mcp.a2a" not in sys.modules
        assert "google.genai" not in sys.modules


def test_bridges_lazy_a2a_to_tools_export() -> None:
    """litestar_mcp.agent.bridges lists a2a_to_tools and workflow_to_mcp lazily without importing a2a."""
    with _isolated_sys_modules(_is_agent_bridge_or_environment_isolation_module):
        import litestar_mcp.agent.bridges as bridges_pkg

        assert "a2a_to_tools" in bridges_pkg.__all__
        assert "workflow_to_mcp" in bridges_pkg.__all__
        assert "a2a_to_tools" in dir(bridges_pkg)
        assert "workflow_to_mcp" in dir(bridges_pkg)
        assert "litestar_mcp.agent.bridges.a2a" not in sys.modules
        assert "litestar_mcp.agent.bridges.mcp" not in sys.modules
        assert "a2a" not in sys.modules

        resolved = bridges_pkg.workflow_to_mcp
        assert callable(resolved)
        assert "a2a" not in sys.modules
        assert "litestar_mcp.a2a" not in sys.modules
        assert "litestar_mcp.agent.bridges.a2a" not in sys.modules


def test_base_import_and_app_creation_without_click_rich_or_uvicorn() -> None:
    """Core imports and Litestar(plugins=[LitestarMCP()]) work with click, rich, rich_click, and uvicorn absent."""
    script = textwrap.dedent(
        """
        import sys
        for blocked in ("click", "click.core", "click.exceptions", "rich", "rich.console", "rich_click", "uvicorn"):
            sys.modules[blocked] = None

        from litestar import Litestar
        import litestar_mcp
        import litestar_mcp.acp
        from litestar_mcp import LitestarMCP
        from litestar_mcp.core.exceptions import MissingDependencyError

        app = Litestar(plugins=[LitestarMCP()])
        assert app is not None
        assert "litestar_mcp.mcp.cli" not in sys.modules
        assert "litestar_mcp.acp.cli" not in sys.modules

        for cli_mod in ("litestar_mcp.mcp.cli", "litestar_mcp.acp.cli"):
            try:
                __import__(cli_mod)
            except MissingDependencyError as exc:
                assert "litestar-mcp[cli]" in str(exc)
            else:
                raise AssertionError(f"Expected MissingDependencyError for {cli_mod}")
        """
    )
    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script], check=False, capture_output=True, text=True
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


def test_base_import_and_app_creation_do_not_eagerly_load_httpx_or_cli() -> None:
    """Core imports and Litestar(plugins=[LitestarMCP()]) stay free of httpx, stdio, click, rich, and uvicorn."""
    script = textwrap.dedent(
        """
        import sys
        from litestar import Litestar
        import litestar_mcp
        from litestar_mcp import LitestarMCP

        app = Litestar(plugins=[LitestarMCP()])
        assert app is not None
        for forbidden in ("httpx", "litestar_mcp.mcp.stdio", "click", "rich", "rich_click", "uvicorn"):
            assert forbidden not in sys.modules, f"Unexpected eager import: {forbidden}"

        assert litestar_mcp.MCPStdioContext.__name__ == "MCPStdioContext"
        """
    )
    completed = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script], check=False, capture_output=True, text=True
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout
