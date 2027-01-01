"""Litestar MCP Plugin implementation."""

import copy
import inspect
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Literal, cast

from litestar import Controller, Litestar, Request, Router
from litestar.exceptions import ImproperlyConfiguredException
from litestar.handlers import BaseRouteHandler
from litestar.plugins import CLIPlugin, InitPlugin, ReceiveRoutePlugin

from litestar_mcp._compat import (
    HAS_PROVIDER,
    find_owning_app,
    get_app_dependency_scope,
    iter_child_handlers,
    make_provider,
    prepare_dynamic_handlers,
    register_provider,
    register_typed_provider,
)
from litestar_mcp.core import _typing
from litestar_mcp.core._asyncapi import build_mcp_sse_metadata
from litestar_mcp.core.schema_builder import (
    clear_handler_schema_caches,
    generate_schema_for_handler,
    validate_mcp_header_schema,
)
from litestar_mcp.core.sse import SubscriptionManager
from litestar_mcp.mcp.config import MCPConfig, MCPSkillsConfig, MCPTaskConfig
from litestar_mcp.mcp.elicitation import extract_elicitation_specs, make_elicitation_dependency
from litestar_mcp.mcp.executor import register_route_path_parameters
from litestar_mcp.mcp.prompt_controller import PromptController
from litestar_mcp.mcp.registry import PromptRegistration, Registry, _same_handler, resolve_descriptor_fields
from litestar_mcp.mcp.routes import MCPController, validate_mcp_request_headers
from litestar_mcp.mcp.service import MCPHandlerService, MCPRequestContext
from litestar_mcp.mcp.skill_controller import SkillController
from litestar_mcp.mcp.skills import SkillCatalog
from litestar_mcp.mcp.tasks import MCPTaskRuntime, MCPTaskStore, TaskRecord
from litestar_mcp.mcp.tool_handlers import build_tool_route_handler
from litestar_mcp.utils import (
    classify_resource_uri,
    clean_meta,
    get_all_mcp_metadata,
    get_handler_function,
    get_mcp_metadata,
    resolve_app_store,
    set_mcp_metadata,
)

_logger = logging.getLogger(__name__)

TASK_STORE_NAME = "litestar_mcp_tasks"

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from click import Group
    from litestar.config.app import AppConfig
    from litestar.connection import ASGIConnection
    from litestar.routes import BaseRoute
    from litestar.types import ASGIApp, Guard
    from litestar_queues import QueuePlugin

    from litestar_mcp.core.tools import Tool
    from litestar_mcp.mcp.app import MCP
    from litestar_mcp.mcp.auth.proxy import OAuthProxyService
    from litestar_mcp.mcp.completions import CompletionRegistration
    from litestar_mcp.mcp.config import MCPOptKeys
    from litestar_mcp.mcp.providers import Provider
    from litestar_mcp.mcp.transforms import Transform

__all__ = (
    "TASK_STORE_NAME",
    "LitestarMCP",
)


class LitestarMCP(InitPlugin, CLIPlugin, ReceiveRoutePlugin):
    """Litestar plugin for Model Context Protocol integration."""

    def __init__(
        self,
        config: "MCPConfig | None" = None,
        prompts: "Sequence[Callable[..., Any] | BaseRouteHandler] | None" = None,
        completions: "Sequence[Any] | None" = None,
    ) -> "None":
        """Initialize the MCP plugin.

        Args:
            config: Plugin configuration. Defaults to `MCPConfig()`.
            prompts: Optional sequence of standalone prompt functions
                decorated with `@mcp_prompt` or `@prompt`.
            completions: Optional sequence of completion callbacks,
                `@mcp_completion`-decorated callables, or `CompletionRegistration` objects.
        """
        self._config = config or MCPConfig()
        self._registry = Registry()
        self._app: Litestar | None = None
        self._shutdown_completed: bool = False
        self._dynamic_handlers: list[Any] = []
        self._dynamic_handler_routes: dict[tuple[tuple[str, ...], tuple[str, ...]], BaseRouteHandler] = {}

        for provider in self._config.providers:
            self._registry.add_provider(provider)
        for transform in self._config.transforms:
            self._registry.add_transform(transform)

        for entry in self._config.prompt_controllers:
            self.register_dynamic_handler(self._coerce_controller_class(entry, PromptController))
        for entry in self._config.skill_controllers:
            self.register_dynamic_handler(self._coerce_controller_class(entry, SkillController))

        if prompts:
            for prompt_item in prompts:
                callable_fn, metadata = self._unwrap_prompt_callable(prompt_item)
                self._registry.register_prompt(
                    name=metadata["name"],
                    fn=callable_fn,
                    title=metadata.get("title"),
                    description=metadata.get("description"),
                    arguments=metadata.get("arguments"),
                    icons=metadata.get("icons"),
                    meta=metadata.get("meta"),
                    version=metadata.get("version"),
                )
        for item in (*self._config.completions, *(completions or ())):
            self._registry.register_completion(item)
        self._subscription_manager = SubscriptionManager(
            max_streams=self._config.subscription_max_streams,
            queue_capacity=self._config.stream_queue_capacity,
            channels=self._config.subscription_channels,
        )
        self._task_store: MCPTaskStore | None = None
        self._oauth_proxy_service: OAuthProxyService | None = None
        if self._config.task_config is not None:
            self._ensure_task_store(self._config.task_config)
        self._skill_catalog: SkillCatalog | None = (
            SkillCatalog.from_config(self._config.skills) if isinstance(self._config.skills, MCPSkillsConfig) else None
        )
        if self._skill_catalog is not None:
            self._skill_catalog.bind_app(None, registry=self._registry)

    @property
    def config(self) -> "MCPConfig":
        """Get the plugin configuration."""
        return self._config

    @property
    def registry(self) -> "Registry":
        """Get the central registry."""
        return self._registry

    @property
    def task_store(self) -> "MCPTaskStore | None":
        """Get the task store."""
        return self._task_store

    @property
    def skill_catalog(self) -> "SkillCatalog | None":
        """Get the skill catalog."""
        return self._skill_catalog

    @property
    def discovered_tools(self) -> "dict[str, BaseRouteHandler]":
        """Get discovered MCP tools."""
        return self._registry.tools

    @property
    def discovered_resources(self) -> "dict[str, BaseRouteHandler]":
        """Get discovered MCP resources."""
        return self._registry.resources

    @property
    def discovered_prompts(self) -> "dict[str, PromptRegistration]":
        """Get discovered MCP prompts."""
        return self._registry.prompts

    def add_provider(self, provider: "Provider") -> "None":
        """Register an additional MCP `Provider` on this plugin's registry.

        Args:
            provider: Object satisfying the `Provider` protocol.
        """
        self._registry.add_provider(provider)

    def add_transform(self, transform: "Transform") -> "None":
        """Register an additional reversible `Transform` on this plugin's registry.

        Args:
            transform: Object satisfying the `Transform` protocol.
        """
        self._registry.add_transform(transform)

    def register_completion(
        self,
        handler: "Any",
        *,
        prompt: "str | None" = None,
        resource_template: "str | None" = None,
        argument: "str | None" = None,
        dependencies: "Mapping[str, Any] | None" = None,
    ) -> "tuple[CompletionRegistration, ...]":
        """Register a completion handler or decorated callable on the plugin registry.

        Args:
            handler: Callable, `@mcp_completion`-decorated callable, or `CompletionRegistration`.
            prompt: Optional prompt name to scope completions to.
            resource_template: Optional resource template URI to scope completions to.
            argument: Optional argument name within `prompt` or `resource_template`.
            dependencies: Optional explicit dependency overrides bound to the handler.

        Returns:
            Tuple of created `CompletionRegistration` entries.
        """
        return self._registry.register_completion(
            handler,
            prompt=prompt,
            resource_template=resource_template,
            argument=argument,
            dependencies=dependencies,
        )

    def mount(
        self,
        server: "MCP | LitestarMCP",
        *,
        namespace: "str | None" = None,
        transforms: "Sequence[Transform] | None" = None,
    ) -> "Provider":
        """Mount another `MCP` or `LitestarMCP` server in-process as a provider.

        Args:
            server: Child `MCP` or `LitestarMCP` server instance to compose.
            namespace: Optional namespace prefix applied as the outermost `Namespace` transform.
            transforms: Optional ordered transforms applied before any `namespace` prefix.

        Returns:
            The registered `MountedServerProvider` or `ScopedProvider`.

        Raises:
            ValueError: If `server` is this plugin or wraps this plugin, or if `namespace` is invalid.
            TypeError: If `server` is not an `MCP` or `LitestarMCP` instance, or if `transforms` is invalid.
        """
        if server is self or getattr(server, "plugin", None) is self:
            msg = "Cannot mount an MCP server onto itself"
            raise ValueError(msg)

        from litestar_mcp.mcp.providers import MountedServerProvider, ScopedProvider

        raw_transforms: Any = transforms
        if raw_transforms is not None and isinstance(raw_transforms, (str, bytes)):
            msg = "transforms must be a sequence of Transform instances, not str or bytes"
            raise TypeError(msg)

        composed_transforms: list[Transform] = list(transforms) if transforms is not None else []
        if composed_transforms:
            from litestar_mcp.mcp.transforms import Transform as TransformProtocol

            for transform in composed_transforms:
                raw_transform: object = transform
                if not isinstance(raw_transform, TransformProtocol):
                    msg = (
                        f"Every entry in transforms must satisfy the Transform protocol, "
                        f"got {type(raw_transform).__name__}"
                    )
                    raise TypeError(msg)
        if namespace is not None:
            from litestar_mcp.mcp.transforms import Namespace

            composed_transforms.append(Namespace(namespace))

        mounted: Provider = MountedServerProvider(server, name=namespace)
        if composed_transforms:
            mounted = ScopedProvider(mounted, transforms=composed_transforms, name=mounted.name)

        self._registry.add_provider(mounted)
        return mounted

    def register_dynamic_handler(self, handler: "Any") -> "None":
        """Register a dynamic route handler on the plugin.

        This is typically used by the wrapper class to register decorated
        tools and resources.
        """
        if isinstance(handler, BaseRouteHandler):
            paths_attr = getattr(handler, "paths", None)
            if paths_attr:
                path_key = tuple(sorted(str(p) for p in paths_attr))
                raw_methods = getattr(handler, "http_methods", None) or ()
                methods_key = tuple(sorted(str(getattr(m, "value", m)).upper() for m in raw_methods))
                route_key = (path_key, methods_key)
                existing = self._dynamic_handler_routes.get(route_key)
                if existing is not None:
                    if _same_handler(existing, handler):
                        return
                    msg = (
                        f"Conflicting dynamic MCP route handler for paths {list(path_key)} "
                        f"and methods {list(methods_key)}"
                    )
                    raise ImproperlyConfiguredException(msg)
                self._dynamic_handler_routes[route_key] = handler
        elif handler in self._dynamic_handlers:
            return
        if handler not in self._dynamic_handlers:
            self._dynamic_handlers.append(handler)
        if self._app is not None:
            prepared_source: Any = self._prepare_entry_for_init(handler)
            self._discover_mcp_routes([prepared_source], register_primitives=False, mutate_handlers=True)
            prepared_entries = prepare_dynamic_handlers(prepared_source, self._app)
            prepared_handlers: list[BaseRouteHandler] = []
            for prepared_handler, path_params in prepared_entries:
                register_route_path_parameters(self._app, prepared_handler, path_params)
                prepared_handlers.append(prepared_handler)
            self._discover_mcp_routes(prepared_handlers, register_primitives=True, mutate_handlers=False)
            for prepared_handler in prepared_handlers:
                if any(
                    _same_handler(registered, prepared_handler)
                    for registered in self._registry.versioned_tools.values()
                ):
                    validate_mcp_header_schema(_tool_header_validation_schema(prepared_handler))

    def register_tool(
        self,
        tool: "Tool",
        *,
        guards: "Sequence[Guard] | None" = None,
        dependencies: "dict[str, Any] | None" = None,
    ) -> "None":
        """Register a Tool instance with the MCP plugin."""
        route_handler = build_tool_route_handler(
            tool,
            base_path=self._config.base_path,
            guards=guards,
            dependencies=dependencies,
        )
        opt_keys = self._config.opt_keys
        output_policy = tool.output_schema_policy
        if output_policy is not None:
            copied_policy: Any = (
                copy.deepcopy(dict(output_policy)) if isinstance(output_policy, dict) else output_policy
            )
            route_handler.opt.setdefault(opt_keys.output_schema, copied_policy)
        if tool.title:
            route_handler.opt.setdefault(opt_keys.tool_title, tool.title)
        if tool.icons:
            route_handler.opt.setdefault(opt_keys.tool_icons, [copy.deepcopy(dict(item)) for item in tool.icons])
        if tool.meta:
            route_handler.opt.setdefault(opt_keys.tool_meta, copy.deepcopy(dict(tool.meta)))

        if tool.title or tool.icons or tool.meta:
            fn = get_handler_function(route_handler)
            existing_meta: dict[str, Any] = dict(
                get_mcp_metadata(fn, kind="tool") or {"type": "tool", "name": tool.name}
            )
            if tool.title:
                existing_meta["title"] = tool.title
            if tool.icons:
                icon_items: list[dict[str, Any]] = [copy.deepcopy(dict(item)) for item in tool.icons]
                existing_meta["icons"] = icon_items
            if tool.meta:
                meta_payload: dict[str, Any] = copy.deepcopy(dict(tool.meta))
                existing_meta["meta"] = meta_payload
            set_mcp_metadata(fn, existing_meta, kind="tool")

        self.register_dynamic_handler(route_handler)

    def _bind_app(self, app: "Litestar") -> "None":
        """Bind the owning Litestar app instance once routes are registered."""
        self._app = app
        if self._skill_catalog is not None:
            self._skill_catalog.bind_app(app, registry=self._registry)

    def receive_route(self, route: "BaseRoute") -> "None":
        """Capture the owning Litestar app and discover route-bound MCP primitives as routes mount."""
        raw_handlers = getattr(route, "route_handlers", None)
        if isinstance(raw_handlers, (list, tuple)):
            handlers = [h for h in raw_handlers if isinstance(h, BaseRouteHandler)]
        else:
            single = getattr(route, "route_handler", None)
            handlers = [single] if isinstance(single, BaseRouteHandler) else []

        if self._app is None:
            for handler in handlers:
                found_app = find_owning_app(handler)
                if found_app is not None:
                    self._bind_app(found_app)
                    break
        elif self._skill_catalog is not None:
            self._skill_catalog.bind_app(self._app, registry=self._registry)

        eligible = [h for h in handlers if not _is_options_only_handler(h)]
        if eligible:
            self._discover_mcp_routes(eligible, mutate_handlers=False)

    def on_cli_init(self, cli: "Group") -> "None":
        """Configure CLI commands for MCP operations."""
        from litestar_mcp.mcp.cli import mcp_group

        cli.add_command(mcp_group)

    def _register_dependencies(self, app_config: "AppConfig") -> "dict[str, Any]":
        """Register MCP plugin providers on app_config and return MCP router dependencies."""

        def provide_mcp_config() -> MCPConfig:
            return self._config

        def provide_registry() -> Registry:
            return self._registry

        def provide_task_store() -> MCPTaskStore | None:
            return self._task_store

        async def provide_task_store_managed() -> AsyncIterator[MCPTaskStore | None]:
            try:
                yield self._task_store
            finally:
                if self._app is not None:
                    await self.on_shutdown(self._app)

        def provide_skill_catalog() -> SkillCatalog | None:
            return self._skill_catalog

        def provide_discovered_tools() -> dict[str, BaseRouteHandler]:
            return self._registry.tools

        def provide_discovered_resources() -> dict[str, BaseRouteHandler]:
            return self._registry.resources

        def provide_discovered_prompts() -> dict[str, PromptRegistration]:
            return self._registry.prompts

        def provide_mcp_context(request: Request[Any, Any, Any]) -> MCPRequestContext | None:
            return MCPRequestContext.from_request(request)

        app_scope = get_app_dependency_scope(app_config)
        register_provider(
            app_config,
            name="mcp_context",
            factory=provide_mcp_context,
            dep_type=MCPRequestContext,
            scope="handler",
            sync_to_thread=False,
        )
        app_config.signature_namespace.setdefault("MCPRequestContext", MCPRequestContext)
        register_provider(
            app_config,
            name="skill_catalog",
            factory=provide_skill_catalog,
            dep_type=SkillCatalog,
            scope=app_scope,
            sync_to_thread=False,
        )
        register_typed_provider(
            app_config,
            dep_type=MCPConfig,
            factory=provide_mcp_config,
            scope=app_scope,
            sync_to_thread=False,
        )
        register_typed_provider(
            app_config,
            dep_type=Registry,
            factory=provide_registry,
            scope=app_scope,
            sync_to_thread=False,
        )
        register_typed_provider(
            app_config,
            dep_type=MCPTaskStore,
            factory=provide_task_store,
            scope=app_scope,
            sync_to_thread=False,
        )
        task_store_provider = (
            make_provider(provide_task_store_managed, key="task_store", scope=app_scope)
            if HAS_PROVIDER
            else make_provider(provide_task_store, key="task_store", scope=app_scope, sync_to_thread=False)
        )
        return {
            "config": make_provider(provide_mcp_config, key="config", scope=app_scope, sync_to_thread=False),
            "registry": make_provider(provide_registry, key="registry", scope=app_scope, sync_to_thread=False),
            "task_store": task_store_provider,
            "discovered_tools": make_provider(
                provide_discovered_tools, key="discovered_tools", scope="handler", sync_to_thread=False
            ),
            "discovered_resources": make_provider(
                provide_discovered_resources, key="discovered_resources", scope="handler", sync_to_thread=False
            ),
            "discovered_prompts": make_provider(
                provide_discovered_prompts, key="discovered_prompts", scope="handler", sync_to_thread=False
            ),
        }

    def on_app_init(self, app_config: "AppConfig") -> "AppConfig":
        """Initialize the MCP integration when the Litestar app starts."""
        for dyn_handler in list(self._dynamic_handlers):
            if not _is_handler_registered(dyn_handler, app_config.route_handlers):
                app_config.route_handlers.append(dyn_handler)
        self._prepare_controllers_for_init(app_config.route_handlers)
        self._discover_mcp_routes(app_config.route_handlers, mutate_handlers=True)
        self._registry.set_subscription_manager(self._subscription_manager)
        self._configure_task_runtime(app_config)
        store_binders: list[Any] = [mw for mw in self._config.middleware if callable(getattr(mw, "bind_store", None))]
        if store_binders:
            from litestar_mcp.mcp._middleware_policies import MCP_CACHE_STORE_NAME

            cache_store = resolve_app_store(app_config, MCP_CACHE_STORE_NAME)
            for mw in store_binders:
                mw.bind_store(cache_store)

        router_deps = self._register_dependencies(app_config)

        router_kwargs: dict[str, Any] = {
            "path": self._config.base_path,
            "route_handlers": [MCPController],
            "tags": ["mcp"],
            "include_in_schema": self._config.include_in_schema,
            "dependencies": router_deps,
        }
        if self._config.guards is not None:
            if self._config.oauth is not None:
                router_kwargs["guards"] = [_wrap_oauth_guard(guard) for guard in self._config.guards]
            else:
                router_kwargs["guards"] = self._config.guards
        oauth_config = self._config.oauth
        if oauth_config is not None:
            from litestar_mcp.mcp.auth import (
                OAUTH_PROXY_STORE_NAME,
                MCPOAuthMiddleware,
                OAuthProxyService,
                build_oauth_proxy_router,
                build_protected_resource_metadata_router,
            )

            mcp_config = self._config
            oauth_middleware = MCPOAuthMiddleware(
                oauth_config,
                base_path=mcp_config.base_path,
                header_validator=lambda req: validate_mcp_request_headers(req, mcp_config),
            )
            router_kwargs["middleware"] = [_wrap_oauth_middleware(oauth_middleware)]
            app_config.route_handlers.append(
                build_protected_resource_metadata_router(
                    oauth_config,
                    base_path=mcp_config.base_path,
                    include_in_schema=mcp_config.include_in_schema,
                )
            )
            if oauth_config.proxy is not None:
                proxy_store = oauth_config.proxy.store or resolve_app_store(
                    app_config,
                    OAUTH_PROXY_STORE_NAME,
                )
                self._oauth_proxy_service = OAuthProxyService(
                    oauth_config.proxy,
                    store=proxy_store,
                )
                app_config.route_handlers.append(
                    build_oauth_proxy_router(
                        self._oauth_proxy_service,
                        include_in_schema=mcp_config.include_in_schema,
                    )
                )
        router_opt: dict[str, Any] = dict(self._config.route_opt) if self._config.route_opt is not None else {}
        if self._config.auth is not None:
            router_opt["auth"] = self._config.auth
        if router_opt:
            router_kwargs["opt"] = router_opt
        router_kwargs["route_handlers"] = [self._build_mcp_controller(router_opt)]

        mcp_router = Router(**router_kwargs)
        app_config.route_handlers.append(mcp_router)
        app_config.lifespan.append(self.lifespan)
        return app_config

    @asynccontextmanager
    async def lifespan(self, app: "Litestar") -> "AsyncIterator[None]":
        """Manage MCP startup discovery and graceful shutdown teardown across app lifespan."""
        self.on_startup(app)
        try:
            yield
        finally:
            await self.on_shutdown(app)

    def on_startup(self, app: "Litestar") -> "None":
        """Perform discovery after app is fully initialized and routes are built."""
        self._shutdown_completed = False
        self._bind_app(app)
        all_handlers: list[BaseRouteHandler] = []
        for route in app.routes:
            raw_handlers = getattr(route, "route_handlers", None)
            if isinstance(raw_handlers, (list, tuple)):
                all_handlers.extend(
                    h for h in raw_handlers if isinstance(h, BaseRouteHandler) and not _is_options_only_handler(h)
                )
        _logger.debug("Plugin on_startup executing...")
        self._subscription_manager.start()
        self._discover_mcp_routes(all_handlers, mutate_handlers=False)
        for handler in self._registry.versioned_tools.values():
            validate_mcp_header_schema(_tool_header_validation_schema(handler))

        task_config = self._config.task_config
        executor = task_config.executor if task_config is not None else None
        if (
            task_config is not None
            and executor is not None
            and not isinstance(executor, (bool, str))
            and self._task_store is not None
        ):
            service = MCPHandlerService(
                config=self._config,
                discovered_tools=self._registry.tools,
                discovered_resources=self._registry.resources,
                discovered_prompts=self._registry.prompts,
                app_ref=app,
                registry=self._registry,
                task_store=self._task_store,
                skill_catalog=self._skill_catalog,
            )
            runtime = MCPTaskRuntime(
                app=app,
                task_store=self._task_store,
                run_attempt=service.run_task_attempt,
            )
            executor.bind(runtime)

        invalidators: list[Any] = [mw for mw in self._config.middleware if callable(getattr(mw, "invalidate", None))]

        def invalidate_router() -> "None":
            _logger.debug("invalidate_router callback triggered")
            if hasattr(app.state, "mcp_router"):
                _logger.debug("Deleting mcp_router from app state")
                delattr(app.state, "mcp_router")
            for mw in invalidators:
                mw.invalidate()

        existing_callback = getattr(app.state, "mcp_router_invalidation_callback", None)
        if existing_callback is not None:
            self._registry.unregister_change_callback(existing_callback)
        self._registry.register_change_callback(invalidate_router)
        app.state.mcp_router_invalidation_callback = invalidate_router
        _logger.debug("Registered invalidate_router callback on registry: %s", id(self._registry))

    async def on_shutdown(self, app: "Litestar") -> "None":
        """Clean up resources on application shutdown."""
        if self._shutdown_completed:
            return
        self._shutdown_completed = True
        _logger.debug("Plugin on_shutdown executing...")
        callback = getattr(app.state, "mcp_router_invalidation_callback", None)
        if callback is not None:
            self._registry.unregister_change_callback(callback)
            delattr(app.state, "mcp_router_invalidation_callback")
            _logger.debug("Unregistered invalidate_router callback from registry")
        for provider in self._registry.providers:
            close_fn = getattr(provider, "close", None)
            if not callable(close_fn):
                continue
            try:
                result = close_fn()
                if inspect.isawaitable(result):
                    await result
            except Exception:
                _logger.warning(
                    "Failed to close MCP provider %r during shutdown",
                    getattr(provider, "name", provider),
                    exc_info=True,
                )
        await self._subscription_manager.close_all()
        if self._task_store is not None:
            await self._task_store.close()
        tracked_handlers = [
            *self._registry.versioned_tools.values(),
            *self._registry.versioned_resources.values(),
            *(entry.handler for entry in self._registry.versioned_templates.values()),
            *(reg.handler for reg in self._registry.versioned_prompts.values() if reg.handler is not None),
        ]
        clear_handler_schema_caches(tracked_handlers)

    def _build_mcp_controller(self, router_opt: "dict[str, Any]") -> "type[MCPController]":
        """Build a per-app ``MCPController`` subclass carrying opt-in AsyncAPI SSE metadata."""
        if not self._config.include_in_schema or _typing.ASYNCAPI_OPT_KEY in router_opt:
            return MCPController
        asyncapi_by_handler: dict[str, Any] = {
            "mcp_jsonrpc": build_mcp_sse_metadata("subscription"),
        }
        if self._config.enable_get_sse:
            asyncapi_by_handler["mcp_get"] = build_mcp_sse_metadata("session")
        overrides: dict[str, Any] = {}
        for attr_name, member in vars(MCPController).items():
            if not isinstance(member, BaseRouteHandler):
                continue
            metadata = asyncapi_by_handler.get(member.name or "")
            if metadata is None:
                continue
            cloned = copy.copy(member)
            cloned_opt = dict(member.opt or {})
            cloned_opt.setdefault(_typing.ASYNCAPI_OPT_KEY, metadata)
            cloned.opt = cloned_opt
            overrides[attr_name] = cloned
        if not overrides:
            return MCPController
        return cast("type[MCPController]", type(MCPController.__name__, (MCPController,), overrides))

    def _ensure_task_store(self, task_config: "MCPTaskConfig") -> "MCPTaskStore":
        """Initialize the task store if it has not been created yet."""
        if self._task_store is None:
            self._task_store = MCPTaskStore(
                store=task_config.store,
                default_ttl_ms=task_config.default_ttl_ms,
                max_ttl_ms=task_config.max_ttl_ms,
                poll_interval_ms=task_config.poll_interval_ms,
                status_callback=task_config.status_callback,
                max_tasks_per_owner=task_config.max_tasks_per_owner,
            )
        return self._task_store

    def _configure_task_runtime(self, app_config: "AppConfig") -> "None":
        """Select compatible task execution and configure the task store."""
        queue_plugin = _find_queue_plugin(app_config) if self._config.tasks is not False else None
        if queue_plugin is not None:
            task_config = self._config.task_config
            auto_wire = task_config is None or (
                task_config.executor is None and not getattr(task_config, "_disable_auto_executor", False)
            )
            if queue_plugin.config.task_dependency_provider is not None and auto_wire:
                if self._config.tasks is None:
                    _logger.warning(
                        "MCP tasks are disabled because QueuePlugin uses task_dependency_provider. "
                        'Set tasks=MCPTaskConfig(executor="in_process") to enable process-local tasks.'
                    )
                    return
                msg = (
                    "QueueTaskExecutor requires a QueuePlugin without task_dependency_provider. "
                    'Set tasks=False to disable MCP tasks or tasks=MCPTaskConfig(executor="in_process") '
                    "to run them in process."
                )
                raise ImproperlyConfiguredException(msg)

            task_config = task_config or MCPTaskConfig()
            self._config.tasks = task_config
            self._ensure_task_store(task_config)
            if auto_wire:
                from litestar_mcp.queues.mcp_tasks import QueueTaskExecutor

                task_config.executor = QueueTaskExecutor()

        task_config = self._config.task_config
        if self._task_store is None or task_config is None:
            return

        if task_config.store is None:
            self._task_store.store = resolve_app_store(app_config, TASK_STORE_NAME)
        executor = task_config.executor
        if executor is not None and not isinstance(executor, (bool, str)):
            executor.configure(app_config)
        user_status_callback = self._task_store.status_callback

        async def publish_task_status(record: "TaskRecord") -> "None":
            if user_status_callback is not None:
                await user_status_callback(record)
            await self._registry.publish_notification(
                "notifications/tasks",
                record.to_dict(),
                owner_id=record.owner_id,
                strict_owner=True,
            )

        self._task_store.set_status_callback(publish_task_status)

    @staticmethod
    def _coerce_controller_class(
        entry: "Any",
        expected_base: "type[PromptController]" = PromptController,
    ) -> "type[PromptController]":
        """Validate ``entry`` against ``expected_base`` and return a mountable controller class."""
        if isinstance(entry, type) and issubclass(entry, expected_base):
            return entry
        if isinstance(entry, expected_base):
            cls = type(entry)
            instance_attrs = {key: value for key, value in entry.__dict__.items() if key != "owner"}
            if cls.__init__ is PromptController.__init__ and all(
                getattr(cls, key, object()) == value for key, value in instance_attrs.items()
            ):
                return cls
            namespace: dict[str, Any] = {
                **instance_attrs,
                "__module__": cls.__module__,
                "__qualname__": cls.__qualname__,
                "__init__": PromptController.__init__,
            }
            if hasattr(entry, "path"):
                namespace["path"] = entry.path
            return cast("type[PromptController]", type(cls.__name__, (cls,), namespace))
        msg = f"{entry!r} is not a PromptController subclass (expected {expected_base.__name__})"
        raise ImproperlyConfiguredException(msg)

    def _unwrap_prompt_callable(
        self,
        fn: "Callable[..., Any] | BaseRouteHandler",
    ) -> "tuple[Callable[..., Any], dict[str, Any]]":
        """Extract the underlying callable and prompt metadata from `fn`."""
        callable_fn = get_handler_function(fn) if isinstance(fn, BaseRouteHandler) else fn
        metadata = dict(get_mcp_metadata(fn, kind="prompt") or get_mcp_metadata(callable_fn, kind="prompt") or {})
        opt_keys = self._config.opt_keys
        if metadata.get("type") != "prompt" and isinstance(fn, BaseRouteHandler) and isinstance(fn.opt, dict):
            opt_prompt_name = self._opt_name(fn, opt_keys.prompt)
            if opt_prompt_name is not None:
                metadata = {
                    "type": "prompt",
                    "name": opt_prompt_name,
                    "title": fn.opt.get(opt_keys.prompt_title),
                    "description": fn.opt.get(opt_keys.prompt_description),
                    "arguments": fn.opt.get(opt_keys.prompt_arguments),
                    "icons": fn.opt.get(opt_keys.prompt_icons),
                    "meta": fn.opt.get(opt_keys.prompt_meta),
                    "version": _resolve_handler_version(fn, "prompt", opt_keys, metadata),
                }
        elif isinstance(fn, BaseRouteHandler) and isinstance(fn.opt, dict):
            if opt_keys.prompt_meta in fn.opt:
                merged_meta: dict[str, Any] = {}
                dec_meta = clean_meta(metadata.get("meta"))
                if dec_meta is not None:
                    merged_meta.update(dec_meta)
                opt_meta = clean_meta(fn.opt.get(opt_keys.prompt_meta))
                if opt_meta is not None:
                    merged_meta.update(opt_meta)
                if merged_meta:
                    metadata["meta"] = merged_meta
            resolved_version = _resolve_handler_version(fn, "prompt", opt_keys, metadata)
            if resolved_version is not None:
                metadata["version"] = resolved_version
        if metadata.get("type") != "prompt":
            msg = f"Function {fn!r} is not decorated with @mcp_prompt"
            raise ValueError(msg)
        return callable_fn, metadata

    def _prepare_controllers_for_init(self, route_handlers: "list[Any]") -> "None":
        """Replace controller classes needing elicitation or skill opt defaults with isolated subclasses."""
        for idx, entry in enumerate(route_handlers):
            prepared = self._prepare_entry_for_init(entry)
            if prepared is not entry:
                route_handlers[idx] = prepared

    def _prepare_entry_for_init(self, entry: "Any", seen: "set[int] | None" = None) -> "Any":
        """Clone controller subclasses and enclosing routers when elicitation or skill defaults are needed."""
        if isinstance(entry, type) and issubclass(entry, Controller):
            return self._clone_controller_for_init(entry)
        if isinstance(entry, Router):
            router_id = id(entry)
            active_seen = set() if seen is None else seen
            if router_id in active_seen:
                return entry
            child_handlers = getattr(entry, "route_handlers", None)
            if not isinstance(child_handlers, (tuple, list)):
                return entry
            active_seen.add(router_id)
            try:
                prepared_children: list[Any] = []
                changed = False
                for child in child_handlers:
                    prepared = self._prepare_entry_for_init(child, active_seen)
                    if prepared is not child:
                        changed = True
                    prepared_children.append(prepared)
            finally:
                active_seen.discard(router_id)
            if not changed:
                return entry
            cloned_router = copy.copy(entry)
            setattr(
                cloned_router,
                "route_handlers",
                tuple(prepared_children) if isinstance(child_handlers, tuple) else prepared_children,
            )
            return cloned_router
        return entry

    def _clone_controller_for_init(self, controller_cls: "type[Controller]") -> "type[Controller]":
        """Return a per-app controller subclass with copied tool handlers carrying elicitation/skill defaults."""
        overrides: dict[str, Any] = {}
        seen_names: set[str] = set()
        is_skill_controller = issubclass(controller_cls, SkillController)
        opt_keys = self._config.opt_keys
        for cls in controller_cls.__mro__:
            if cls in (Controller, object):
                continue
            for attr_name, member in vars(cls).items():
                if attr_name in seen_names or not isinstance(member, BaseRouteHandler):
                    continue
                seen_names.add(attr_name)
                if _is_options_only_handler(member):
                    continue
                fn = get_handler_function(member)
                metadata_entries = get_all_mcp_metadata(member) or get_all_mcp_metadata(fn)
                if not self._is_tool_handler(member, metadata_entries):
                    continue

                needs_elicitation = bool(extract_elicitation_specs(fn))
                tool_obj = (member.opt or {}).get("_mcp_tool_instance") if is_skill_controller else None
                skill_opt_updates: dict[str, Any] = {}
                if tool_obj is not None:
                    existing_opt = member.opt or {}
                    output_policy = tool_obj.output_schema_policy
                    if output_policy is not None and opt_keys.output_schema not in existing_opt:
                        skill_opt_updates[opt_keys.output_schema] = (
                            copy.deepcopy(dict(output_policy)) if isinstance(output_policy, dict) else output_policy
                        )
                    if tool_obj.title and opt_keys.tool_title not in existing_opt:
                        skill_opt_updates[opt_keys.tool_title] = tool_obj.title
                    if tool_obj.icons and opt_keys.tool_icons not in existing_opt:
                        skill_opt_updates[opt_keys.tool_icons] = [copy.deepcopy(dict(item)) for item in tool_obj.icons]
                    if tool_obj.meta and opt_keys.tool_meta not in existing_opt:
                        skill_opt_updates[opt_keys.tool_meta] = copy.deepcopy(dict(tool_obj.meta))

                if not needs_elicitation and not skill_opt_updates:
                    continue

                cloned = copy.copy(member)
                if skill_opt_updates:
                    cloned_opt = dict(member.opt or {})
                    cloned_opt.update(skill_opt_updates)
                    cloned.opt = cloned_opt
                if needs_elicitation:
                    _attach_elicitation_dependencies(cloned)
                overrides[attr_name] = cloned
        if not overrides:
            return controller_cls
        return cast("type[Controller]", type(controller_cls.__name__, (controller_cls,), overrides))

    def _discover_mcp_routes(
        self,
        route_handlers: "Sequence[Any]",
        *,
        register_primitives: "bool" = True,
        mutate_handlers: "bool" = False,
    ) -> "None":
        """Discover routes marked for MCP exposure via opt attribute or decorators."""
        for handler in route_handlers:
            if isinstance(handler, type) and issubclass(handler, PromptController):
                self._discover_mcp_routes(
                    handler().get_route_handlers(),
                    register_primitives=register_primitives,
                    mutate_handlers=mutate_handlers,
                )
                continue
            if isinstance(handler, PromptController):
                self._discover_mcp_routes(
                    handler.get_route_handlers(),
                    register_primitives=register_primitives,
                    mutate_handlers=mutate_handlers,
                )
                continue
            if isinstance(handler, BaseRouteHandler):
                if _is_options_only_handler(handler):
                    continue
                fn = get_handler_function(handler)
                metadata_entries = get_all_mcp_metadata(handler) or get_all_mcp_metadata(fn)
                if register_primitives and mutate_handlers:
                    self._propagate_skill_tool_descriptors(handler, metadata_entries)
                if mutate_handlers and self._is_tool_handler(handler, metadata_entries):
                    _attach_elicitation_dependencies(handler)
                if register_primitives:
                    for metadata in metadata_entries:
                        self._register_from_metadata(handler, metadata)
                    if handler.opt:
                        self._register_from_opt(handler)
                continue

            if isinstance(handler, Controller):
                continue
            if isinstance(handler, type) and issubclass(handler, Controller):
                continue

            children = [child for child in iter_child_handlers(handler) if child is not handler]
            if children:
                self._discover_mcp_routes(
                    children,
                    register_primitives=register_primitives,
                    mutate_handlers=mutate_handlers,
                )

    def _is_tool_handler(
        self,
        handler: "BaseRouteHandler",
        metadata_entries: "Sequence[Mapping[str, Any]]",
    ) -> "bool":
        """Return whether `handler` is exposed as an MCP tool via metadata or `handler.opt`."""
        if any(entry.get("type") == "tool" for entry in metadata_entries):
            return True
        return bool(handler.opt) and self._opt_name(handler, self._config.opt_keys.tool) is not None

    def _propagate_skill_tool_descriptors(
        self,
        handler: BaseRouteHandler,
        metadata_entries: list[dict[str, Any]],
    ) -> None:
        """Copy non-empty SkillController Tool descriptors onto a synthesized tool handler's opt."""
        fn = get_handler_function(handler)
        owner = (
            getattr(fn, "__self__", None) or getattr(handler.fn, "__self__", None) or getattr(handler, "owner", None)
        )
        if not isinstance(owner, SkillController):
            return
        handler_opt = handler.opt
        opt_keys = self._config.opt_keys
        tool_entries = [entry for entry in metadata_entries if entry.get("type") == "tool"]
        opt_tool_name = self._opt_name(handler, opt_keys.tool)
        is_tool = bool(handler_opt.get("_mcp_synthesized_tool")) or opt_tool_name is not None or bool(tool_entries)
        if not is_tool:
            return
        if opt_tool_name is not None:
            tool_name = opt_tool_name
        elif tool_entries and isinstance(tool_entries[0].get("name"), str) and tool_entries[0]["name"]:
            tool_name = str(tool_entries[0]["name"])
        else:
            raw_name = str(getattr(fn, "__name__", None) or getattr(handler, "name", "") or "")
            tool_name = raw_name.removeprefix("_tool_endpoint_")
        tools_by_name = {tool_obj.name: tool_obj for tool_obj in owner.get_tools()}
        tool_obj = tools_by_name.get(tool_name)
        if tool_obj is None:
            return
        output_policy = tool_obj.output_schema_policy
        if output_policy is not None:
            copied_policy: Any = (
                copy.deepcopy(dict(output_policy)) if isinstance(output_policy, dict) else output_policy
            )
            handler_opt.setdefault(opt_keys.output_schema, copied_policy)
        if tool_obj.title:
            handler_opt.setdefault(opt_keys.tool_title, tool_obj.title)
        if tool_obj.icons:
            handler_opt.setdefault(opt_keys.tool_icons, [copy.deepcopy(dict(item)) for item in tool_obj.icons])
        if tool_obj.meta:
            handler_opt.setdefault(opt_keys.tool_meta, copy.deepcopy(dict(tool_obj.meta)))

    def _register_from_metadata(self, handler: BaseRouteHandler, metadata: dict[str, Any]) -> None:
        """Register MCP handler from extracted metadata."""
        opt_keys = self._config.opt_keys
        if metadata["type"] == "tool":
            version = _resolve_handler_version(handler, "tool", opt_keys, metadata)
            self._registry.register_tool(metadata["name"], handler, version=version)
        elif metadata["type"] == "resource":
            handler_opt = handler.opt or {}
            uri_key = opt_keys.resource_uri
            template_key = opt_keys.resource_template
            dec_uri = metadata.get("resource_uri")
            dec_template = metadata.get("resource_template")
            opt_uri = handler_opt.get(uri_key)
            opt_template = handler_opt.get(template_key)
            effective_uri = opt_uri if isinstance(opt_uri, str) else (dec_uri if isinstance(dec_uri, str) else None)
            effective_template = (
                opt_template
                if isinstance(opt_template, str)
                else (dec_template if isinstance(dec_template, str) else None)
            )
            _, template_uri = classify_resource_uri(
                uri=effective_uri,
                uri_template=effective_template,
            )
            version = _resolve_handler_version(handler, "resource", opt_keys, metadata)
            if template_uri is not None:
                title, icons, meta = resolve_descriptor_fields(
                    handler,
                    kind="resource",
                    opt_keys=opt_keys,
                    metadata=metadata,
                )
                self._registry.register_resource_template(
                    metadata["name"],
                    handler,
                    template_uri,
                    title=title,
                    icons=icons,
                    meta=meta,
                    version=version,
                )
            else:
                self._registry.register_resource(metadata["name"], handler, version=version)
        elif metadata["type"] == "prompt":
            owner = (
                getattr(get_handler_function(handler), "__self__", None)
                or getattr(handler.fn, "__self__", None)
                or getattr(handler, "owner", None)
            )
            if isinstance(owner, PromptController):
                prompt_name = owner.qualify_prompt_name(metadata["name"])
                instructions = owner.instructions
            else:
                prompt_name = metadata["name"]
                instructions = None
            title, icons, meta = resolve_descriptor_fields(
                handler,
                kind="prompt",
                opt_keys=opt_keys,
                metadata=metadata,
            )
            version = _resolve_handler_version(handler, "prompt", opt_keys, metadata)
            self._registry.register_prompt_handler(
                prompt_name,
                handler,
                title=title,
                description=metadata.get("description"),
                arguments=metadata.get("arguments"),
                icons=icons,
                meta=meta,
                instructions=instructions,
                version=version,
            )

    def _register_from_opt(self, handler: BaseRouteHandler) -> None:
        """Register MCP handler from handler.opt keys."""
        opt_keys = self._config.opt_keys
        tool_name = self._opt_name(handler, opt_keys.tool)
        if tool_name is not None:
            tool_version = _resolve_handler_version(handler, "tool", opt_keys)
            self._registry.register_tool(tool_name, handler, version=tool_version)
        resource_name = self._opt_name(handler, opt_keys.resource)
        if resource_name is not None:
            uri_key = opt_keys.resource_uri
            template_key = opt_keys.resource_template
            fn = get_handler_function(handler)
            dec_meta = get_mcp_metadata(handler, kind="resource") or get_mcp_metadata(fn, kind="resource") or {}
            dec_uri = dec_meta.get("resource_uri") if dec_meta.get("name") == resource_name else None
            dec_template = dec_meta.get("resource_template") if dec_meta.get("name") == resource_name else None
            opt_uri = handler.opt.get(uri_key)
            opt_template = handler.opt.get(template_key)
            effective_uri = opt_uri if isinstance(opt_uri, str) else (dec_uri if isinstance(dec_uri, str) else None)
            effective_template = (
                opt_template
                if isinstance(opt_template, str)
                else (dec_template if isinstance(dec_template, str) else None)
            )
            if effective_uri is not None and effective_template is not None:
                msg = f"Resource '{resource_name}' cannot specify both '{uri_key}' and '{template_key}'"
                raise ValueError(msg)
            _, template_uri = classify_resource_uri(
                uri=effective_uri,
                uri_template=effective_template,
            )
            resource_version = _resolve_handler_version(handler, "resource", opt_keys, dec_meta)
            if template_uri is not None:
                title, icons, meta = resolve_descriptor_fields(handler, kind="resource", opt_keys=opt_keys)
                self._registry.register_resource_template(
                    resource_name,
                    handler,
                    template_uri,
                    title=title,
                    icons=icons,
                    meta=meta,
                    version=resource_version,
                )
            else:
                self._registry.register_resource(resource_name, handler, version=resource_version)
        raw_name = self._opt_name(handler, opt_keys.prompt)
        if raw_name is not None:
            owner = (
                getattr(get_handler_function(handler), "__self__", None)
                or getattr(handler.fn, "__self__", None)
                or getattr(handler, "owner", None)
            )
            if isinstance(owner, PromptController):
                prompt_name = owner.qualify_prompt_name(raw_name)
                instructions = owner.instructions
            else:
                prompt_name = raw_name
                instructions = None
            title, icons, meta = resolve_descriptor_fields(handler, kind="prompt", opt_keys=opt_keys)
            prompt_version = _resolve_handler_version(handler, "prompt", opt_keys)
            self._registry.register_prompt_handler(
                prompt_name,
                handler,
                title=title,
                description=handler.opt.get(opt_keys.prompt_description),
                arguments=handler.opt.get(opt_keys.prompt_arguments),
                icons=icons,
                meta=meta,
                instructions=instructions,
                version=prompt_version,
            )

    @staticmethod
    def _opt_name(handler: BaseRouteHandler, key: str) -> "str | None":
        """Return the primitive name stored under ``handler.opt[key]``, or ``None`` when opted out.

        ``True`` names the primitive after the handler function, while ``False``,
        ``None``, blank strings, or other non-string values disable opt-based registration.
        """
        value = handler.opt.get(key)
        if value is True:
            return str(get_handler_function(handler).__name__)
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return None


def _attach_elicitation_dependencies(handler: "BaseRouteHandler") -> "None":
    """Attach Litestar `Provide` wrappers for declarative `Elicit` and `Resolve` parameters."""
    handler_opt = getattr(handler, "opt", None) or {}
    if handler_opt.get("_mcp_synthesized_tool") or handler_opt.get("_mcp_typed_tool_parameters"):
        return
    specs = extract_elicitation_specs(get_handler_function(handler))
    if not specs:
        return
    deps: dict[str, Any] = dict(handler.dependencies or {})
    for spec in specs:
        deps.setdefault(
            spec.python_name,
            make_provider(
                make_elicitation_dependency(spec.python_name, default=spec.default),
                key=spec.python_name,
                scope="handler",
                sync_to_thread=False,
            ),
        )
    handler.dependencies = deps


def _resolve_handler_version(
    handler: "BaseRouteHandler",
    kind: "Literal['tool', 'resource', 'prompt']",
    opt_keys: "MCPOptKeys",
    metadata: "Mapping[str, Any] | None" = None,
) -> "str | None":
    """Resolve a primitive version string with role-opt, shared-opt, then metadata precedence."""
    raw_opt = getattr(handler, "opt", None)
    handler_opt: Mapping[str, Any] = raw_opt if isinstance(raw_opt, Mapping) else {}
    role_key = opt_keys.for_field("version", kind)
    if role_key in handler_opt and handler_opt[role_key] is not None:
        return cast("str", handler_opt[role_key])
    if opt_keys.version in handler_opt and handler_opt[opt_keys.version] is not None:
        return cast("str", handler_opt[opt_keys.version])
    effective_meta = metadata
    if effective_meta is None:
        fn = get_handler_function(handler)
        effective_meta = get_mcp_metadata(handler, kind=kind) or get_mcp_metadata(fn, kind=kind) or {}
    raw_meta_version = effective_meta.get("version")
    return cast("str", raw_meta_version) if raw_meta_version is not None else None


def _tool_header_validation_schema(handler: "BaseRouteHandler") -> "dict[str, Any]":
    """Return explicit `input_schema` metadata when declared, otherwise generate from `handler`."""
    fn = get_handler_function(handler)
    metadata = get_mcp_metadata(handler, kind="tool") or get_mcp_metadata(fn, kind="tool") or {}
    explicit_schema = metadata.get("input_schema")
    if isinstance(explicit_schema, dict):
        return explicit_schema
    return generate_schema_for_handler(handler)


def _is_options_only_handler(handler: "BaseRouteHandler") -> "bool":
    """Return whether `handler` is an auto-generated OPTIONS-only route handler."""
    raw_methods = getattr(handler, "http_methods", None)
    if not raw_methods:
        return False
    methods = {str(getattr(method, "value", method)).upper() for method in raw_methods}
    return methods == {"OPTIONS"}


def _is_handler_registered(dyn_handler: "Any", route_handlers: "Sequence[Any]") -> "bool":
    """Return whether ``dyn_handler`` is already present in ``route_handlers`` or nested routers."""
    is_ctrl_class = isinstance(dyn_handler, type) and issubclass(dyn_handler, PromptController)
    ctrl_path = getattr(dyn_handler, "path", None) if is_ctrl_class else None

    for item in route_handlers:
        if item is dyn_handler or item == dyn_handler:
            return True
        if is_ctrl_class:
            item_path = getattr(item, "path", None)
            if (
                isinstance(item_path, str)
                and isinstance(ctrl_path, str)
                and (item_path.endswith(ctrl_path) or f"{ctrl_path}/" in item_path)
            ):
                return True
            if isinstance(item, BaseRouteHandler):
                bound_self = getattr(get_handler_function(item), "__self__", None) or getattr(item.fn, "__self__", None)
                if isinstance(bound_self, dyn_handler) or isinstance(getattr(item, "owner", None), dyn_handler):
                    return True

        children = [child for child in iter_child_handlers(item) if child is not item]
        if children and _is_handler_registered(dyn_handler, children):
            return True

    return False


def _wrap_oauth_middleware(middleware: "Any") -> "Callable[[ASGIApp], ASGIApp]":
    """Wrap an ASGI middleware instance so Litestar router deepcopy skips unpicklable lock or client state."""

    def _apply(app: "ASGIApp") -> "ASGIApp":
        return cast("ASGIApp", middleware(app))

    return _apply


def _wrap_oauth_guard(guard: "Guard") -> "Guard":
    """Wrap an MCP route guard so `OPTIONS` preflight requests skip guard enforcement."""

    async def _guard(
        connection: "ASGIConnection[Any, Any, Any, Any]",
        route_handler: "BaseRouteHandler",
    ) -> "None":
        if getattr(connection, "method", None) == "OPTIONS":
            return
        result = guard(connection, route_handler)
        if inspect.isawaitable(result):
            await result

    return _guard


def _find_queue_plugin(app_config: "AppConfig") -> "QueuePlugin | None":
    """Find the queue plugin without loading MCP's optional queue integrations."""
    if any(
        cls.__name__ == "QueuePlugin" and cls.__module__.startswith("litestar_queues")
        for plugin in app_config.plugins
        for cls in type(plugin).__mro__
    ):
        from litestar_queues import QueuePlugin

        return next((plugin for plugin in app_config.plugins if isinstance(plugin, QueuePlugin)), None)
    return None
