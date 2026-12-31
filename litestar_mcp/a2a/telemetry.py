"""OpenTelemetry wiring for the A2A SDK."""

import logging
from typing import TYPE_CHECKING, Any

from a2a.plugins import get_global, sequential

from litestar_mcp.core.observability._spans import SpanManager

if TYPE_CHECKING:
    from a2a.plugins.manager import PluginManager

    from litestar_mcp.core.observability import TelemetryConfig

__all__ = ("build_a2a_plugins", "traces_a2a_requests")

_logger = logging.getLogger(__name__)


class _ConfiguredTracer:
    """Tracer for the SDK plugin that follows `TelemetryConfig`, including a changing `provider_factory`."""

    def __init__(self, telemetry: "TelemetryConfig", trace: "Any") -> "None":
        self._spans = SpanManager(telemetry)
        self._trace = trace
        self._attributes = dict(telemetry.resource_attributes)

    def get_tracer(self, *_args: "Any", **_kwargs: "Any") -> "_ConfiguredTracer":
        """Return this tracer for any instrumentation name, so spans use `TelemetryConfig.tracer_name`."""
        return self

    def start_span(self, name: "str", **kwargs: "Any") -> "Any":
        """Start a span with the configured provider and resource attributes."""
        tracer = self._spans._get_tracer()  # noqa: SLF001
        if tracer is None:
            return self._trace.INVALID_SPAN
        return tracer.start_span(name, attributes=self._attributes, **kwargs)


def build_a2a_plugins(telemetry: "TelemetryConfig | None") -> "PluginManager | None":
    """Build the SDK plugins that trace A2A requests.

    Pass the result as `plugins` when you create your own SDK request handler.
    Plugins registered with `a2a.plugins.set_global` keep running.

    Args:
        telemetry: Tracing configuration. Spans are off unless `enable_spans` is set.

    Returns:
        A plugin manager, or `None` when tracing is off, OpenTelemetry is not
        installed, or the global plugins already trace A2A requests.
    """
    if telemetry is None or not telemetry.enable_spans:
        return None
    try:
        from a2a.plugins.otel import OpenTelemetryPlugin
    except ImportError:
        _logger.warning("A2A telemetry is enabled, but a2a OpenTelemetry is not installed. No spans will be reported.")
        return None
    try:
        from opentelemetry import trace
    except ImportError:
        _logger.warning("A2A telemetry is enabled, but OpenTelemetry is not installed. No spans will be reported.")
        return None
    current = get_global()
    if traces_a2a_requests(current):
        return None
    tracer: Any = _ConfiguredTracer(telemetry, trace)
    return sequential(current, OpenTelemetryPlugin(tracer_provider=tracer))


def traces_a2a_requests(manager: "Any") -> "bool":
    """Return whether an SDK plugin manager, or one nested in it, includes the OpenTelemetry plugin."""
    return any(
        plugin.name == "opentelemetry" or traces_a2a_requests(plugin) for plugin in getattr(manager, "plugins", ())
    )
