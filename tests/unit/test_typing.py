"""Tests for litestar_mcp.core.typing module - simplified version."""

import importlib
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from litestar_mcp.core import _asyncapi, _typing
from litestar_mcp.core import typing as core_typing
from litestar_mcp.core._typing import (
    ASYNCAPI_OPT_KEY_STUB,
    AsyncAPIMessageDefinitionStub,
    AsyncAPIMetadataStub,
    AsyncAPIOperationDefinitionStub,
    BaseModelStub,
    DataclassProtocol,
)
from litestar_mcp.core.typing import (
    ASYNCAPI_INSTALLED,
    ASYNCAPI_OPT_KEY,
    is_attrs_instance,
    is_dataclass,
    is_dict,
    is_msgspec_struct,
    is_pydantic_model,
    is_schema_model,
    schema_dump,
)


@dataclass
class SampleDataclass:
    """Sample dataclass for testing."""

    name: "str"
    age: "int"
    optional_field: "str | None" = None


class TestBasicTypeGuards:
    """Test basic type guard functions."""

    def test_is_dataclass_with_instance(self) -> "None":
        """Test is_dataclass with dataclass instance."""
        instance = SampleDataclass(name="test", age=25)
        assert is_dataclass(instance) is True

    def test_is_dataclass_with_class(self) -> "None":
        """Test is_dataclass with dataclass class."""
        assert is_dataclass(SampleDataclass) is True

    def test_is_dataclass_with_non_dataclass(self) -> "None":
        """Test is_dataclass with non-dataclass objects."""
        assert is_dataclass("not a dataclass") is False
        assert is_dataclass(42) is False
        assert is_dataclass({}) is False

    def test_is_dict_with_dict(self) -> "None":
        """Test is_dict with dictionary."""
        assert is_dict({}) is True
        assert is_dict({"key": "value"}) is True

    def test_is_dict_with_non_dict(self) -> "None":
        """Test is_dict with non-dictionary."""
        assert is_dict("not a dict") is False
        assert is_dict([]) is False
        assert is_dict(42) is False

    def test_is_schema_model_with_dataclass(self) -> "None":
        """Test is_schema_model with dataclass."""
        instance = SampleDataclass(name="test", age=25)
        assert is_schema_model(instance) is True

    def test_is_schema_model_with_non_schema(self) -> "None":
        """Test is_schema_model with non-schema objects."""
        assert is_schema_model("not a schema") is False
        assert is_schema_model(42) is False

    def test_pydantic_not_available(self) -> "None":
        """Test pydantic type guard when not available."""
        assert is_pydantic_model("not a model") is False
        assert is_pydantic_model({}) is False

    def test_msgspec_not_available(self) -> "None":
        """Test msgspec type guard when not available."""
        assert is_msgspec_struct("not a struct") is False
        assert is_msgspec_struct({}) is False

    def test_attrs_not_available(self) -> "None":
        """Test attrs type guard when not available."""
        assert is_attrs_instance("not attrs") is False
        assert is_attrs_instance({}) is False


class TestSchemaDump:
    """Test schema_dump function."""

    def test_schema_dump_with_dict(self) -> "None":
        """Test schema_dump with dict input."""
        data = {"name": "test", "age": 25}
        result = schema_dump(data)
        assert result is data

    def test_schema_dump_with_dataclass(self) -> "None":
        """Test schema_dump with dataclass input."""
        instance = SampleDataclass(name="test", age=25)
        result = schema_dump(instance)

        expected = {"name": "test", "age": 25, "optional_field": None}
        assert result == expected

    def test_schema_dump_with_none(self) -> "None":
        """Test schema_dump with None input."""
        result = schema_dump(None)
        assert result is None


class TestBaseModelStub:
    """Test BaseModelStub functionality."""

    def test_basemodel_stub_init(self) -> "None":
        """Test BaseModelStub initialization."""
        model = BaseModelStub(name="test", age=25)
        assert model.name == "test"  # type: ignore[attr-defined]
        assert model.age == 25  # type: ignore[attr-defined]

    def test_basemodel_stub_model_dump(self) -> "None":
        """Test BaseModelStub model_dump."""
        model = BaseModelStub(name="test", age=25)
        result = model.model_dump()
        assert result == {"name": "test", "age": 25}

    def test_basemodel_stub_model_fields(self) -> "None":
        """Test BaseModelStub has model_fields."""
        assert hasattr(BaseModelStub, "model_fields")
        assert BaseModelStub.model_fields == {}


class TestDataclassProtocol:
    """Test DataclassProtocol."""

    def test_dataclass_protocol(self) -> "None":
        """Test DataclassProtocol with dataclass."""
        instance = SampleDataclass(name="test", age=25)
        assert isinstance(instance, DataclassProtocol)
        assert hasattr(instance, "__dataclass_fields__")


class TestEdgeCases:
    """Test edge cases."""

    def test_type_guards_with_none(self) -> "None":
        """Test type guards with None."""
        assert is_dict(None) is False
        assert is_dataclass(None) is False
        assert is_schema_model(None) is False
        assert is_pydantic_model(None) is False
        assert is_msgspec_struct(None) is False
        assert is_attrs_instance(None) is False

    def test_type_guards_with_empty_containers(self) -> "None":
        """Test type guards with empty containers."""
        assert is_dict({}) is True
        assert is_dataclass([]) is False
        assert is_schema_model([]) is False


@pytest.mark.parametrize(
    ("guard_func", "test_obj", "expected"),
    [
        (is_dict, {}, True),
        (is_dict, [], False),
        (is_dataclass, SampleDataclass("test", 25), True),  # type: ignore[list-item]
        (is_dataclass, {}, False),  # type: ignore[list-item]
        (is_schema_model, SampleDataclass("test", 25), True),
        (is_schema_model, {}, False),
    ],
    ids=["dict_true", "dict_false", "dataclass_true", "dataclass_false", "schema_true", "schema_false"],
)
def test_type_guard_performance(guard_func: "Any", test_obj: "Any", expected: "bool") -> "None":
    """Test type guard performance."""
    for _ in range(10):
        result = guard_func(test_obj)
        assert result == expected


def test_asyncapi_typing_facade_exports() -> "None":
    """Verify litestar_mcp.core.typing exports the optional AsyncAPI facade symbols."""
    expected_exports = {
        "ASYNCAPI_INSTALLED",
        "ASYNCAPI_OPT_KEY",
        "AsyncAPIMessageDefinition",
        "AsyncAPIMetadata",
        "AsyncAPIOperationDefinition",
    }
    assert expected_exports <= set(core_typing.__all__)
    assert isinstance(ASYNCAPI_INSTALLED, bool)
    assert ASYNCAPI_OPT_KEY == "asyncapi"


@pytest.mark.parametrize(
    ("opt_key_value", "expected_installed", "expected_opt_key", "missing_attr", "raise_import_error"),
    [
        ("custom_asyncapi", True, "custom_asyncapi", False, False),
        (123, True, ASYNCAPI_OPT_KEY_STUB, False, False),
        ("asyncapi", False, ASYNCAPI_OPT_KEY_STUB, True, False),
        ("asyncapi", False, ASYNCAPI_OPT_KEY_STUB, False, True),
    ],
)
def test_load_asyncapi_symbols_handles_present_malformed_and_absent_packages(
    monkeypatch: "pytest.MonkeyPatch",
    opt_key_value: "Any",
    expected_installed: "bool",
    expected_opt_key: "str",
    missing_attr: "bool",
    raise_import_error: "bool",
) -> "None":
    """Verify _load_asyncapi_symbols resolves litestar_asyncapi modules or falls back to stubs."""
    fake_message = type("FakeMessage", (), {})
    fake_operation = type("FakeOperation", (), {})
    fake_metadata = type("FakeMetadata", (), {})

    def fake_import_module(name: "str") -> "Any":
        if raise_import_error:
            raise ImportError(name)
        if name == "litestar_asyncapi":
            if missing_attr:
                return SimpleNamespace(MessageDefinition=fake_message)
            return SimpleNamespace(
                MessageDefinition=fake_message,
                OperationDefinition=fake_operation,
            )
        if name == "litestar_asyncapi.decorators":
            return SimpleNamespace(ASYNCAPI_OPT_KEY=opt_key_value, AsyncAPIMetadata=fake_metadata)
        raise ImportError(name)

    monkeypatch.setattr(importlib, "import_module", fake_import_module)
    installed, opt_key, metadata, message_def, operation_def = _typing._load_asyncapi_symbols()

    assert installed is expected_installed
    assert opt_key == expected_opt_key
    if expected_installed:
        assert metadata is fake_metadata
        assert message_def is fake_message
        assert operation_def is fake_operation
    else:
        assert metadata is AsyncAPIMetadataStub
        assert message_def is AsyncAPIMessageDefinitionStub
        assert operation_def is AsyncAPIOperationDefinitionStub


@pytest.mark.parametrize(
    ("builder", "kind", "expected_message_names"),
    [
        (_asyncapi.build_mcp_sse_metadata, "session", ["mcp_notification"]),
        (
            _asyncapi.build_mcp_sse_metadata,
            "subscription",
            ["mcp_subscription_acknowledged", "mcp_notification", "mcp_subscription_complete"],
        ),
        (
            _asyncapi.build_a2a_sse_metadata,
            "jsonrpc",
            ["a2a_jsonrpc_stream_response", "a2a_jsonrpc_stream_error"],
        ),
        (
            _asyncapi.build_a2a_sse_metadata,
            "message_stream",
            ["a2a_rest_stream_response", "a2a_rest_stream_error"],
        ),
        (
            _asyncapi.build_a2a_sse_metadata,
            "task_subscribe",
            ["a2a_task_stream_response", "a2a_task_stream_error"],
        ),
    ],
)
def test_asyncapi_sse_builders_respect_install_flag(
    monkeypatch: "pytest.MonkeyPatch",
    builder: "Any",
    kind: "str",
    expected_message_names: "list[str]",
) -> "None":
    """Verify MCP and A2A AsyncAPI metadata builders return None when absent and typed metadata when installed."""
    monkeypatch.setattr(_typing, "ASYNCAPI_INSTALLED", False)
    assert builder(kind) is None

    monkeypatch.setattr(_typing, "ASYNCAPI_INSTALLED", True)
    monkeypatch.setattr(_typing, "AsyncAPIMetadata", AsyncAPIMetadataStub)
    monkeypatch.setattr(_typing, "AsyncAPIOperationDefinition", AsyncAPIOperationDefinitionStub)
    monkeypatch.setattr(_typing, "AsyncAPIMessageDefinition", AsyncAPIMessageDefinitionStub)

    metadata = builder(kind)
    assert metadata is not None
    assert "send" in metadata.operations
    operation = metadata.operations["send"]
    assert operation.action == "send"
    assert operation.operation_id is None
    assert operation.title
    assert operation.summary
    assert operation.description
    assert [msg.name for msg in operation.messages] == expected_message_names
    assert all(msg.content_type == "text/event-stream" for msg in operation.messages)
    assert all(msg.payload is not None for msg in operation.messages)


@pytest.mark.parametrize("installed", [False, True])
@pytest.mark.parametrize("builder", [_asyncapi.build_mcp_sse_metadata, _asyncapi.build_a2a_sse_metadata])
def test_asyncapi_sse_builders_reject_unknown_kind(
    monkeypatch: "pytest.MonkeyPatch",
    builder: "Any",
    installed: "bool",
) -> "None":
    """Verify MCP and A2A AsyncAPI builders reject unknown kinds regardless of install state."""
    monkeypatch.setattr(_typing, "ASYNCAPI_INSTALLED", installed)
    with pytest.raises(ValueError, match="Unsupported"):
        builder("invalid")
