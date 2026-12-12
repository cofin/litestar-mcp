# ruff: noqa: RUF100, PLR0913, A002, DOC201, PLR6301, PLR0917, ARG004, ARG002, ARG001
"""Wrapper around library classes for compatibility when libraries are installed."""

import importlib
from enum import Enum
from typing import Any, ClassVar, Literal, Protocol, runtime_checkable

from typing_extensions import TypeVar, dataclass_transform


@runtime_checkable
class DataclassProtocol(Protocol):
    """Protocol for instance checking dataclasses."""

    __dataclass_fields__: "ClassVar[dict[str, Any]]"


T = TypeVar("T")
T_co = TypeVar("T_co", covariant=True)


class BaseModelStub:
    """Placeholder implementation for Pydantic BaseModel."""

    model_fields: "ClassVar[dict[str, Any]]" = {}
    __slots__ = ("__dict__", "__pydantic_extra__", "__pydantic_fields_set__", "__pydantic_private__")

    def __init__(self, **data: "Any") -> "None":
        self.__dict__.update(data)

    def model_dump(  # noqa: PLR0913
        self,
        /,
        *,
        include: "Any | None" = None,  # noqa: ARG002
        exclude: "Any | None" = None,  # noqa: ARG002
        context: "Any | None" = None,  # noqa: ARG002
        by_alias: "bool" = False,  # noqa: ARG002
        exclude_unset: "bool" = False,  # noqa: ARG002
        exclude_defaults: "bool" = False,  # noqa: ARG002
        exclude_none: "bool" = False,  # noqa: ARG002
        round_trip: "bool" = False,  # noqa: ARG002
        warnings: "bool | Literal['none', 'warn', 'error']" = True,  # noqa: ARG002
        serialize_as_any: "bool" = False,  # noqa: ARG002
    ) -> "dict[str, Any]":
        """Placeholder implementation."""
        return {k: v for k, v in self.__dict__.items() if not k.startswith("_")}

    def model_json_schema(  # noqa: PLR0913
        self,
        by_alias: "bool" = True,  # noqa: ARG002
        ref_template: "str" = "#/$defs/{model}",  # noqa: ARG002
        schema_generator: "Any | None" = None,  # noqa: ARG002
        mode: "str" = "validation",  # noqa: ARG002
    ) -> "dict[str, Any]":
        """Placeholder implementation for JSON schema generation."""
        return {"type": "object", "properties": {}, "description": "Pydantic model not available"}


try:
    from pydantic import BaseModel as _RealBaseModel

    BaseModel = _RealBaseModel
    PYDANTIC_INSTALLED = True  # pyright: ignore[reportConstantRedefinition]
except ImportError:
    BaseModel = BaseModelStub  # type: ignore[assignment,misc]
    PYDANTIC_INSTALLED = False  # pyright: ignore[reportConstantRedefinition]


@dataclass_transform()
class StructStub:
    """Placeholder implementation for msgspec Struct."""

    __struct_fields__: "ClassVar[tuple[str, ...]]" = ()
    __slots__ = ("__dict__",)

    def __init__(self, **kwargs: "Any") -> "None":
        self.__dict__.update(kwargs)


def convert_stub(  # noqa: PLR0913
    obj: "Any",  # noqa: ARG001
    type: "Any",  # noqa: A002,ARG001
    *,
    strict: "bool" = True,  # noqa: ARG001
    from_attributes: "bool" = False,  # noqa: ARG001
    dec_hook: "Any | None" = None,  # noqa: ARG001
    builtin_types: "Any | None" = None,  # noqa: ARG001
    str_keys: "bool" = False,  # noqa: ARG001
) -> "Any":
    """Placeholder implementation."""
    return {}


class UnsetTypeStub(Enum):
    """Placeholder enum for msgspec UnsetType."""

    UNSET = "UNSET"


UNSET_STUB = UnsetTypeStub.UNSET

try:
    from msgspec import UNSET as _REAL_UNSET
    from msgspec import Struct as _RealStruct
    from msgspec import UnsetType as _RealUnsetType
    from msgspec import convert as _real_convert

    Struct = _RealStruct
    UnsetType = _RealUnsetType
    UNSET = _REAL_UNSET
    convert = _real_convert
    MSGSPEC_INSTALLED = True  # pyright: ignore[reportConstantRedefinition]
except ImportError:
    Struct = StructStub  # type: ignore[assignment,misc]
    UnsetType = UnsetTypeStub  # type: ignore[assignment,misc]
    UNSET = UNSET_STUB  # type: ignore[assignment] # pyright: ignore[reportConstantRedefinition]
    convert = convert_stub
    MSGSPEC_INSTALLED = False  # pyright: ignore[reportConstantRedefinition]


@dataclass_transform()
class AttrsInstanceStub:
    """Placeholder Implementation for attrs classes"""

    __attrs_attrs__: "ClassVar[tuple[Any, ...]]" = ()
    __slots__ = ("__dict__",)

    def __init__(self, **kwargs: "Any") -> "None":
        self.__dict__.update(kwargs)

    def __repr__(self) -> "str":
        return f"{self.__class__.__name__}()"


def attrs_asdict_stub(*args: "Any", **kwargs: "Any") -> "dict[str, Any]":  # noqa: ARG001
    """Placeholder implementation"""
    return {}


def attrs_define_stub(*args: "Any", **kwargs: "Any") -> "Any":  # noqa: ARG001
    """Placeholder implementation"""
    return lambda cls: cls  # pyright: ignore[reportUnknownVariableType,reportUnknownLambdaType]


def attrs_field_stub(*args: "Any", **kwargs: "Any") -> "Any":  # noqa: ARG001
    """Placeholder implementation"""
    return None


def attrs_fields_stub(*args: "Any", **kwargs: "Any") -> "tuple[Any, ...]":  # noqa: ARG001
    """Placeholder implementation"""
    return ()


def attrs_has_stub(*args: "Any", **kwargs: "Any") -> "bool":  # noqa: ARG001
    """Placeholder implementation"""
    return False


try:
    from attrs import NOTHING as _REAL_ATTRS_NOTHING
    from attrs import AttrsInstance as _RealAttrsInstance  # pyright: ignore
    from attrs import asdict as _real_attrs_asdict
    from attrs import define as _real_attrs_define
    from attrs import field as _real_attrs_field
    from attrs import fields as _real_attrs_fields
    from attrs import has as _real_attrs_has

    AttrsInstance = _RealAttrsInstance
    attrs_asdict = _real_attrs_asdict
    attrs_define = _real_attrs_define
    attrs_field = _real_attrs_field
    attrs_fields = _real_attrs_fields
    attrs_has = _real_attrs_has
    attrs_nothing: Any = _REAL_ATTRS_NOTHING
    ATTRS_INSTALLED = True  # pyright: ignore[reportConstantRedefinition]
except ImportError:
    AttrsInstance = AttrsInstanceStub  # type: ignore[misc]
    attrs_asdict = attrs_asdict_stub
    attrs_define = attrs_define_stub
    attrs_field = attrs_field_stub
    attrs_fields = attrs_fields_stub
    attrs_has = attrs_has_stub  # type: ignore[assignment]
    attrs_nothing = object()
    ATTRS_INSTALLED = False  # pyright: ignore[reportConstantRedefinition]


class DishkaDependencyKeyStub:
    """Placeholder implementation for Dishka DependencyKey."""

    def __init__(self, *args: "Any", **kwargs: "Any") -> "None":
        pass


def dishka_inject_stub(fn: "T") -> "T":
    """Placeholder implementation for dishka.integrations.litestar.inject."""
    return fn


try:
    from dishka.entities.key import DependencyKey as DishkaDependencyKey
    from dishka.integrations.litestar import inject as _real_dishka_inject

    dishka_inject: Any = _real_dishka_inject
    DISHKA_INSTALLED = True
except ImportError:
    DishkaDependencyKey = DishkaDependencyKeyStub  # type: ignore[assignment,misc]
    dishka_inject = dishka_inject_stub
    DISHKA_INSTALLED = False


ASYNCAPI_OPT_KEY_STUB = "asyncapi"


class AsyncAPIMessageDefinitionStub:
    """Placeholder implementation for `litestar_asyncapi.MessageDefinition`."""

    __slots__ = ("content_type", "description", "name", "payload", "summary", "title")

    def __init__(
        self,
        *,
        payload: "Any | None" = None,
        name: "str | None" = None,
        title: "str | None" = None,
        summary: "str | None" = None,
        description: "str | None" = None,
        content_type: "str | None" = None,
    ) -> "None":
        self.payload = payload
        self.name = name
        self.title = title
        self.summary = summary
        self.description = description
        self.content_type = content_type


class AsyncAPIOperationDefinitionStub:
    """Placeholder implementation for `litestar_asyncapi.OperationDefinition`."""

    __slots__ = ("action", "description", "messages", "operation_id", "summary", "title")

    def __init__(
        self,
        *,
        action: "str",
        messages: "list[Any] | None" = None,
        operation_id: "str | None" = None,
        title: "str | None" = None,
        summary: "str | None" = None,
        description: "str | None" = None,
    ) -> "None":
        self.action = action
        self.messages = messages
        self.operation_id = operation_id
        self.title = title
        self.summary = summary
        self.description = description


class AsyncAPIMetadataStub:
    """Placeholder implementation for `litestar_asyncapi.decorators.AsyncAPIMetadata`."""

    __slots__ = ("operations",)

    def __init__(self, *, operations: "dict[Any, Any] | None" = None) -> "None":
        self.operations = dict(operations) if operations is not None else {}


def _load_asyncapi_symbols() -> "tuple[bool, str, Any, Any, Any]":
    """Load optional `litestar_asyncapi` symbols dynamically with stub fallbacks."""
    try:
        root_module: Any = importlib.import_module("litestar_asyncapi")
        decorators_module: Any = importlib.import_module("litestar_asyncapi.decorators")
        opt_key = decorators_module.ASYNCAPI_OPT_KEY
        metadata = decorators_module.AsyncAPIMetadata
        message_def = root_module.MessageDefinition
        operation_def = root_module.OperationDefinition
    except (ImportError, AttributeError):
        return (
            False,
            ASYNCAPI_OPT_KEY_STUB,
            AsyncAPIMetadataStub,
            AsyncAPIMessageDefinitionStub,
            AsyncAPIOperationDefinitionStub,
        )
    if not isinstance(opt_key, str):
        opt_key = ASYNCAPI_OPT_KEY_STUB
    return (True, opt_key, metadata, message_def, operation_def)


(
    ASYNCAPI_INSTALLED,
    ASYNCAPI_OPT_KEY,
    AsyncAPIMetadata,
    AsyncAPIMessageDefinition,
    AsyncAPIOperationDefinition,
) = _load_asyncapi_symbols()


class EmptyEnum(Enum):
    """A sentinel enum used as placeholder."""

    EMPTY = 0


EmptyType = Literal[EmptyEnum.EMPTY] | UnsetType
Empty = EmptyEnum.EMPTY


__all__ = (
    "ASYNCAPI_INSTALLED",
    "ASYNCAPI_OPT_KEY",
    "ASYNCAPI_OPT_KEY_STUB",
    "ATTRS_INSTALLED",
    "DISHKA_INSTALLED",
    "MSGSPEC_INSTALLED",
    "PYDANTIC_INSTALLED",
    "UNSET",
    "UNSET_STUB",
    "AsyncAPIMessageDefinition",
    "AsyncAPIMessageDefinitionStub",
    "AsyncAPIMetadata",
    "AsyncAPIMetadataStub",
    "AsyncAPIOperationDefinition",
    "AsyncAPIOperationDefinitionStub",
    "AttrsInstance",
    "AttrsInstanceStub",
    "BaseModel",
    "BaseModelStub",
    "DataclassProtocol",
    "DishkaDependencyKey",
    "DishkaDependencyKeyStub",
    "Empty",
    "EmptyEnum",
    "EmptyType",
    "Struct",
    "StructStub",
    "T",
    "T_co",
    "UnsetType",
    "UnsetTypeStub",
    "attrs_asdict",
    "attrs_asdict_stub",
    "attrs_define",
    "attrs_define_stub",
    "attrs_field",
    "attrs_field_stub",
    "attrs_fields",
    "attrs_fields_stub",
    "attrs_has",
    "attrs_has_stub",
    "attrs_nothing",
    "convert",
    "convert_stub",
    "dishka_inject",
    "dishka_inject_stub",
)
