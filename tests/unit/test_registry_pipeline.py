"""Unit tests for versioned Registry storage, MCPOptKeys, decorators, and MCPConfig pipeline hooks."""

import copy
import logging
import sys
from typing import Any, cast, get_type_hints

import pytest
from litestar import Litestar
from litestar.di import NamedDependency  # noqa: TC002
from litestar.handlers import get
from litestar.testing import TestClient

from litestar_mcp import LitestarMCP, MCPConfig, MCPOptKeys
from litestar_mcp._compat import make_provider
from litestar_mcp.mcp.providers import LocalProvider
from litestar_mcp.mcp.registry import PromptRegistration, Registry, ResourceTemplate
from litestar_mcp.mcp.transforms import BaseTransform, Namespace
from litestar_mcp.utils import get_mcp_metadata, mcp_prompt, mcp_resource, mcp_tool


def _make_tool_handler(label: "str") -> "Any":
    @get(f"/tools/{label}", sync_to_thread=False)
    def _handler() -> "str":
        return label

    return _handler


def _make_resource_handler(label: "str") -> "Any":
    @get(f"/resources/{label}", sync_to_thread=False)
    def _handler() -> "str":
        return label

    return _handler


def _make_prompt_handler(label: "str") -> "Any":
    @get(f"/prompts/{label}", sync_to_thread=False)
    def _handler() -> "str":
        return label

    return _handler


@pytest.mark.parametrize(
    ("kind", "expected_default", "expected_custom"),
    [
        ("tool", "mcp_tool_version", "custom_tool_ver"),
        ("resource", "mcp_resource_version", "custom_res_ver"),
        ("prompt", "mcp_prompt_version", "custom_prompt_ver"),
    ],
)
def test_opt_keys_version_fields_and_for_field(
    kind: "Any",
    expected_default: "str",
    expected_custom: "str",
) -> "None":
    """Verify MCPOptKeys declares shared and role-scoped version keys and maps them in for_field."""
    default_keys = MCPOptKeys()
    assert default_keys.version == "mcp_version"
    assert default_keys.for_field("version", kind) == expected_default

    custom_keys = MCPOptKeys(
        version="custom_ver",
        tool_version="custom_tool_ver",
        resource_version="custom_res_ver",
        prompt_version="custom_prompt_ver",
    )
    assert custom_keys.version == "custom_ver"
    assert custom_keys.for_field("version", kind) == expected_custom


@pytest.mark.parametrize(
    ("decorator", "kind", "raw_version", "expected_version"),
    [
        (mcp_tool, "tool", "1.0.0", "1.0.0"),
        (mcp_tool, "tool", "  1.2.3-beta.1  ", "1.2.3-beta.1"),
        (mcp_resource, "resource", "2.0.0", "2.0.0"),
        (mcp_resource, "resource", " 2.1.0 ", "2.1.0"),
        (mcp_prompt, "prompt", "1.1.0", "1.1.0"),
        (mcp_prompt, "prompt", "\t3.0.0\n", "3.0.0"),
    ],
)
def test_decorators_store_trimmed_version_metadata(
    decorator: "Any",
    kind: "str",
    raw_version: "str",
    expected_version: "str",
) -> "None":
    """Verify @mcp_tool, @mcp_resource, and @mcp_prompt store trimmed version strings in metadata."""

    @decorator(f"sample_{kind}", version=raw_version)
    def sample() -> "str":
        return "ok"

    metadata = get_mcp_metadata(sample, kind=kind)
    assert metadata is not None
    assert metadata["version"] == expected_version


@pytest.mark.parametrize(
    ("decorator", "kind"),
    [
        (mcp_tool, "tool"),
        (mcp_resource, "resource"),
        (mcp_prompt, "prompt"),
    ],
)
def test_decorators_omit_version_when_none(decorator: "Any", kind: "str") -> "None":
    """Verify @mcp_tool, @mcp_resource, and @mcp_prompt omit version when not provided."""

    @decorator(f"plain_{kind}")
    def sample() -> "str":
        return "ok"

    metadata = get_mcp_metadata(sample, kind=kind)
    assert metadata is not None
    assert "version" not in metadata


@pytest.mark.parametrize("decorator", [mcp_tool, mcp_resource, mcp_prompt])
@pytest.mark.parametrize(
    ("bad_version", "exc_type"),
    [
        ("", ValueError),
        ("   ", ValueError),
        ("\t\n", ValueError),
        (123, TypeError),
        (True, TypeError),
    ],
)
def test_decorators_reject_invalid_version(
    decorator: "Any",
    bad_version: "Any",
    exc_type: "type[Exception]",
) -> "None":
    """Verify decorators reject blank, whitespace-only, and non-string version values."""
    with pytest.raises(exc_type, match="version must be a non-empty string"):
        decorator("bad", version=bad_version)


def test_stacked_decorators_isolate_version_by_role() -> "None":
    """Verify stacked tool, resource, and prompt decorators store distinct versions per role."""

    @mcp_prompt("combo_prompt", version="3.0.0")
    @mcp_resource("combo_resource", uri="app://combo", version="2.0.0")
    @mcp_tool("combo_tool", version="1.0.0")
    def combo() -> "str":
        return "ok"

    assert (get_mcp_metadata(combo, kind="tool") or {}).get("version") == "1.0.0"
    assert (get_mcp_metadata(combo, kind="resource") or {}).get("version") == "2.0.0"
    assert (get_mcp_metadata(combo, kind="prompt") or {}).get("version") == "3.0.0"


@pytest.mark.parametrize(
    ("first_ver", "second_ver", "expected_active"),
    [
        ("1.0.0", "2.0.0", "2.0.0"),
        ("2.0.0", "1.0.0", "2.0.0"),
        ("2.0.0", "10.0.0", "10.0.0"),
        ("10.0.0", "2.0.0", "10.0.0"),
        ("1.0.0-alpha.1", "1.0.0", "1.0.0"),
        ("1.0.0", "1.0.0-alpha.1", "1.0.0"),
        (None, "1.0.0", "1.0.0"),
        ("1.0.0", None, "1.0.0"),
        ("v1", "v2", "v2"),
        ("v2", "v1", "v2"),
    ],
)
def test_registry_tool_multi_version_semver_ordering(
    caplog: "pytest.LogCaptureFixture",
    first_ver: "str | None",
    second_ver: "str | None",
    expected_active: "str",
) -> "None":
    """Verify multi-version tool registrations keep both entries and point flat view at highest semver."""
    registry = Registry()
    h_first = _make_tool_handler(f"first_{first_ver}")
    h_second = _make_tool_handler(f"second_{second_ver}")

    with caplog.at_level(logging.WARNING, logger="litestar_mcp.mcp.registry"):
        registry.register_tool("search", h_first, version=first_ver)
        registry.register_tool("search", h_second, version=second_ver)

    assert "Overwriting existing" not in caplog.text
    assert registry.versioned_tools[("search", first_ver)] is h_first
    assert registry.versioned_tools[("search", second_ver)] is h_second
    expected_handler = h_first if first_ver == expected_active else h_second
    assert registry.tools["search"] is expected_handler
    assert registry.resolve_versioned_tool("search") is expected_handler
    assert registry.resolve_versioned_tool("search", version=first_ver, exact_version=True) is h_first
    assert registry.resolve_versioned_tool("search", version=second_ver, exact_version=True) is h_second
    assert registry.resolve_versioned_tool("search", version="9.9.9") is None


@pytest.mark.parametrize(
    ("first_ver", "second_ver"),
    [("1.0.0", "2.0.0"), ("2.0.0", "1.0.0")],
)
def test_registry_resource_template_and_prompt_multi_version(
    caplog: "pytest.LogCaptureFixture",
    first_ver: "str",
    second_ver: "str",
) -> "None":
    """Verify multi-version storage and highest-semver flat selection across resources, templates, and prompts."""
    registry = Registry()
    res_first = _make_resource_handler(f"r_{first_ver}")
    res_second = _make_resource_handler(f"r_{second_ver}")
    tpl_first = _make_resource_handler(f"t_{first_ver}")
    tpl_second = _make_resource_handler(f"t_{second_ver}")
    prompt_first = _make_prompt_handler(f"p_{first_ver}")
    prompt_second = _make_prompt_handler(f"p_{second_ver}")

    def fn_first() -> "str":
        return first_ver

    def fn_second() -> "str":
        return second_ver

    with caplog.at_level(logging.WARNING, logger="litestar_mcp.mcp.registry"):
        registry.register_resource("cfg", res_first, version=first_ver)
        registry.register_resource("cfg", res_second, version=second_ver)
        registry.register_resource_template("item", tpl_first, "app://v1/items/{id}", version=first_ver)
        registry.register_resource_template("item", tpl_second, "app://v2/items/{id}", version=second_ver)
        registry.register_prompt("greet", fn_first, version=first_ver)
        registry.register_prompt("greet", fn_second, version=second_ver)
        registry.register_prompt_handler("review", prompt_first, version=first_ver)
        registry.register_prompt_handler("review", prompt_second, version=second_ver)

    assert "Overwriting existing" not in caplog.text

    expected_res = res_first if first_ver == "2.0.0" else res_second
    assert registry.resources["cfg"] is expected_res
    assert registry.versioned_resources[("cfg", first_ver)] is res_first
    assert registry.versioned_resources[("cfg", second_ver)] is res_second
    assert registry.resolve_versioned_resource("cfg") is expected_res
    assert registry.resolve_versioned_resource("cfg", version="1.0.0") is (
        res_first if first_ver == "1.0.0" else res_second
    )
    assert registry.resolve_versioned_resource("cfg", version=None, exact_version=True) is None

    assert registry.templates["item"].version == "2.0.0"
    assert registry.versioned_templates[("item", first_ver)].version == first_ver
    assert registry.versioned_templates[("item", second_ver)].version == second_ver
    resolved_tpl = registry.resolve_versioned_template("item", version="1.0.0")
    assert resolved_tpl is not None
    assert resolved_tpl.version == "1.0.0"
    assert registry.resolve_versioned_template("item", version=None, exact_version=True) is None

    assert registry.prompts["greet"].version == "2.0.0"
    assert registry.versioned_prompts[("greet", first_ver)].version == first_ver
    assert registry.versioned_prompts[("greet", second_ver)].version == second_ver
    resolved_greet = registry.resolve_versioned_prompt("greet", version="1.0.0")
    assert resolved_greet is not None
    assert resolved_greet.version == "1.0.0"
    assert registry.resolve_versioned_prompt("greet", version=None, exact_version=True) is None

    assert registry.prompts["review"].version == "2.0.0"
    assert registry.versioned_prompts[("review", first_ver)].version == first_ver
    assert registry.versioned_prompts[("review", second_ver)].version == second_ver


def test_registry_prompt_handler_inherits_decorator_version() -> "None":
    """Verify register_prompt_handler falls back to @mcp_prompt version metadata when omitted."""

    @mcp_prompt("decorated_prompt", version="1.4.0")
    @get("/prompts/decorated", sync_to_thread=False)
    def prompt_handler() -> "str":
        return "hi"

    registry = Registry()
    registry.register_prompt_handler("decorated_prompt", prompt_handler)

    assert ("decorated_prompt", "1.4.0") in registry.versioned_prompts
    assert registry.prompts["decorated_prompt"].version == "1.4.0"
    assert registry.has_pipeline is True


def test_registry_idempotent_re_registration_vs_overwrite(caplog: "pytest.LogCaptureFixture") -> "None":
    """Verify same (name, version) + same handler is idempotent while a different handler warns and replaces."""
    registry = Registry()
    changes: list[int] = []
    registry.register_change_callback(lambda: changes.append(1))

    h_v2 = _make_tool_handler("v2")
    h_v1 = _make_tool_handler("v1")
    h_v1_replacement = _make_tool_handler("v1_replacement")
    h_v2_replacement = _make_tool_handler("v2_replacement")

    with caplog.at_level(logging.WARNING, logger="litestar_mcp.mcp.registry"):
        registry.register_tool("search", h_v2, version="2.0.0")
        registry.register_tool("search", h_v1, version="1.0.0")
        assert len(changes) == 2

        registry.register_tool("search", copy.copy(h_v1), version="1.0.0")
        assert len(changes) == 2
        assert "Overwriting existing" not in caplog.text

        registry.register_tool("search", h_v1_replacement, version="1.0.0")
        assert len(changes) == 3
        assert "Overwriting existing tool registration: search" in caplog.text
        assert registry.versioned_tools[("search", "1.0.0")] is h_v1_replacement
        assert registry.tools["search"] is h_v2

        caplog.clear()
        registry.register_tool("search", h_v2_replacement, version="2.0.0")
        assert len(changes) == 4
        assert "Overwriting existing tool registration: search" in caplog.text
        assert registry.tools["search"] is h_v2_replacement


@pytest.mark.parametrize("kind", ["tool", "resource", "template", "prompt", "prompt_handler"])
def test_registry_has_pipeline_activates_for_single_versioned_primitive(kind: "str") -> "None":
    """Verify has_pipeline transitions from False to True when any single primitive sets version."""
    registry = Registry()
    initial_pipeline = registry.has_pipeline
    assert initial_pipeline is False

    unversioned_handler = _make_tool_handler(f"unver_{kind}")
    registry.register_tool("plain_tool", unversioned_handler)
    still_no_pipeline = registry.has_pipeline
    assert still_no_pipeline is False

    if kind == "tool":
        registry.register_tool("ver_tool", _make_tool_handler("vt"), version="1.0.0")
    elif kind == "resource":
        registry.register_resource("ver_res", _make_resource_handler("vr"), version="1.0.0")
    elif kind == "template":
        registry.register_resource_template("ver_tpl", _make_resource_handler("vtpl"), "app://x/{id}", version="1.0.0")
    elif kind == "prompt":

        def prompt_fn() -> "str":
            return "hello"

        registry.register_prompt("ver_prompt", prompt_fn, version="1.0.0")
    else:
        registry.register_prompt_handler("ver_ph", _make_prompt_handler("vph"), version="1.0.0")

    after_pipeline = registry.has_pipeline
    assert after_pipeline is True


def test_registry_provider_and_transform_lifecycle() -> "None":
    """Verify add/remove provider and transform lifecycle, change callbacks, has_pipeline, and TypeError rejection."""
    registry = Registry()
    events: list[str] = []
    registry.register_change_callback(lambda: events.append("changed"))

    provider = LocalProvider(name="extra")
    transform = Namespace("math")

    has_initially = registry.has_pipeline
    initial_providers = registry.providers
    initial_transforms = registry.transforms
    assert has_initially is False
    assert initial_providers == ()
    assert initial_transforms == ()

    with pytest.raises(TypeError, match="Provider"):
        registry.add_provider(cast("Any", object()))
    with pytest.raises(TypeError, match="Transform"):
        registry.add_transform(cast("Any", object()))
    assert events == []

    registry.add_provider(provider)
    providers_after_add = registry.providers
    assert providers_after_add == (provider,)
    has_after_provider = registry.has_pipeline
    assert has_after_provider is True
    assert len(events) == 1

    registry.add_transform(transform)
    transforms_after_add = registry.transforms
    assert transforms_after_add == (transform,)
    assert len(events) == 2

    removed_provider = registry.remove_provider(provider)
    assert removed_provider is True
    providers_after_remove = registry.providers
    assert providers_after_remove == ()
    assert len(events) == 3
    still_active_with_transform = registry.has_pipeline
    assert still_active_with_transform is True

    removed_provider_again = registry.remove_provider(provider)
    assert removed_provider_again is False
    assert len(events) == 3

    removed_transform = registry.remove_transform(transform)
    assert removed_transform is True
    transforms_after_remove = registry.transforms
    assert transforms_after_remove == ()
    assert len(events) == 4
    has_after_cleanup = registry.has_pipeline
    assert has_after_cleanup is False

    removed_transform_again = registry.remove_transform(transform)
    assert removed_transform_again is False
    assert len(events) == 4


def test_dataclasses_reject_blank_version() -> "None":
    """Verify ResourceTemplate, PromptRegistration, and register_* reject blank version strings."""
    handler = _make_resource_handler("bad_ver")
    registry = Registry()

    def sample_prompt() -> "str":
        return "hi"

    with pytest.raises(ValueError, match="version must be a non-empty string"):
        ResourceTemplate(name="tpl", template="app://items/{id}", handler=handler, version="   ")

    with pytest.raises(ValueError, match="version must be a non-empty string"):
        PromptRegistration(name="p", handler=handler, version="")

    with pytest.raises(ValueError, match="version must be a non-empty string"):
        registry.register_tool("t", handler, version="  ")

    with pytest.raises(ValueError, match="version must be a non-empty string"):
        registry.register_resource("r", handler, version="")

    with pytest.raises(ValueError, match="version must be a non-empty string"):
        registry.register_resource_template("tpl", handler, "app://items/{id}", version=" ")

    with pytest.raises(ValueError, match="version must be a non-empty string"):
        registry.register_prompt("p", sample_prompt, version="")

    with pytest.raises(ValueError, match="version must be a non-empty string"):
        registry.register_prompt_handler("ph", handler, version="   ")

    assert registry.tools == {}
    assert registry.versioned_tools == {}
    assert registry.has_pipeline is False


def test_registry_idempotent_reregistration_across_templates_and_prompts(caplog: "pytest.LogCaptureFixture") -> "None":
    """Verify idempotent re-registration for templates, standalone prompts, and prompt handlers."""
    registry = Registry()
    changes: list[int] = []
    registry.register_change_callback(lambda: changes.append(1))

    tpl_handler = _make_resource_handler("tpl_idem")
    prompt_handler = _make_prompt_handler("ph_idem")

    def prompt_fn() -> "str":
        return "hello"

    with caplog.at_level(logging.WARNING, logger="litestar_mcp.mcp.registry"):
        registry.register_resource_template("tpl", tpl_handler, "app://x/{id}", version="1.0.0", meta={"a": 1})
        registry.register_resource_template(
            "tpl", copy.copy(tpl_handler), "app://x/{id}", version=" 1.0.0 ", meta={"b": 2}
        )
        registry.register_prompt("sp", prompt_fn, version="1.0.0", meta={"x": 1})
        registry.register_prompt("sp", prompt_fn, version="1.0.0", meta={"y": 2})
        registry.register_prompt_handler("ph", prompt_handler, version="1.0.0", meta={"k": 1})
        registry.register_prompt_handler("ph", copy.copy(prompt_handler), version="1.0.0", meta={"m": 2})

    assert "Overwriting existing" not in caplog.text
    assert len(changes) == 3
    assert registry.versioned_templates[("tpl", "1.0.0")].meta == {"a": 1, "b": 2}
    assert registry.versioned_prompts[("sp", "1.0.0")].meta == {"x": 1, "y": 2}
    assert registry.versioned_prompts[("ph", "1.0.0")].meta == {"k": 1, "m": 2}


def test_mcp_config_normalizes_providers_and_transforms() -> "None":
    """Verify MCPConfig normalizes provider and transform sequences to tuples and resolves runtime hints."""
    provider = LocalProvider(name="p1")
    transform = BaseTransform()
    config = MCPConfig(providers=[provider], transforms=[transform])

    assert config.providers == (provider,)
    assert isinstance(config.providers, tuple)
    assert config.transforms == (transform,)
    assert isinstance(config.transforms, tuple)

    hints = get_type_hints(MCPConfig)
    assert "providers" in hints
    assert "transforms" in hints


@pytest.mark.parametrize(
    ("kwargs", "expected_match"),
    [
        ({"providers": "not-a-sequence"}, "providers must be a sequence"),
        ({"providers": b"bytes"}, "providers must be a sequence"),
        ({"providers": 123}, "providers must be a sequence"),
        ({"providers": [object()]}, "Provider protocol"),
        ({"transforms": "not-a-sequence"}, "transforms must be a sequence"),
        ({"transforms": b"bytes"}, "transforms must be a sequence"),
        ({"transforms": 456}, "transforms must be a sequence"),
        ({"transforms": [object()]}, "Transform protocol"),
    ],
)
def test_mcp_config_rejects_invalid_providers_and_transforms(
    kwargs: "dict[str, Any]",
    expected_match: "str",
) -> "None":
    """Verify MCPConfig rejects bare strings/bytes, non-sequences, and non-protocol objects."""
    with pytest.raises(TypeError, match=expected_match):
        MCPConfig(**kwargs)


def test_mcp_config_with_providers_and_transforms_works_in_litestar_di() -> "None":
    """Verify MCPConfig passes Litestar SignatureModel inspection when injected through DI."""
    provider = LocalProvider(name="di_provider")
    transform = Namespace("di")
    config = MCPConfig(providers=[provider], transforms=[transform])

    def provide_mcp_config() -> "MCPConfig":
        return config

    @get("/inspect-config", sync_to_thread=False)
    def inspect_config(mcp_config: "NamedDependency[MCPConfig]") -> "dict[str, int]":
        return {
            "providers": len(mcp_config.providers),
            "transforms": len(mcp_config.transforms),
        }

    app = Litestar(
        route_handlers=[inspect_config],
        dependencies={
            "mcp_config": make_provider(provide_mcp_config, key="mcp_config", scope="handler", sync_to_thread=False)
        },
        plugins=[LitestarMCP(config)],
    )
    with TestClient(app=app) as client:
        response = client.get("/inspect-config")
        assert response.status_code == 200
        assert response.json() == {"providers": 1, "transforms": 1}


def test_lazy_import_hygiene_for_config_and_registry() -> "None":
    """Verify importing config/registry/utils and using unversioned defaults never loads providers or transforms."""
    target_prefixes = (
        "litestar_mcp.mcp.config",
        "litestar_mcp.mcp.registry",
        "litestar_mcp.mcp.providers",
        "litestar_mcp.mcp.transforms",
    )
    saved_modules = {
        name: sys.modules[name]
        for name in list(sys.modules.keys())
        if name == "litestar_mcp" or name.startswith(target_prefixes)
    }
    for name in saved_modules:
        sys.modules.pop(name, None)

    try:
        import litestar_mcp
        from litestar_mcp.mcp.config import MCPConfig as FreshMCPConfig
        from litestar_mcp.mcp.registry import Registry as FreshRegistry

        assert litestar_mcp is not None
        assert "litestar_mcp.mcp.providers" not in sys.modules
        assert "litestar_mcp.mcp.transforms" not in sys.modules

        cfg = FreshMCPConfig()
        assert cfg.providers == ()
        assert cfg.transforms == ()

        reg = FreshRegistry()
        reg.register_tool("ping", _make_tool_handler("lazy_ping"))
        assert reg.has_pipeline is False
        assert "litestar_mcp.mcp.providers" not in sys.modules
        assert "litestar_mcp.mcp.transforms" not in sys.modules
    finally:
        for name in list(sys.modules.keys()):
            if name == "litestar_mcp" or name.startswith(target_prefixes):
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)
