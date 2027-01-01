"""Tests for the schema builder module."""

import copy
import enum
import inspect
import time
import typing
import warnings
from dataclasses import dataclass
from typing import Annotated, Any, Literal, cast

import msgspec
import pytest
import typing_extensions
from litestar import Controller, Litestar, Response, Router, get, post
from litestar.datastructures import State  # noqa: TC002
from litestar.di import NamedDependency
from litestar.exceptions import LitestarDeprecationWarning, LitestarException
from litestar.params import (
    FromPath,
    FromQuery,
    HeaderParameter,
    JSONBody,
    ParameterKwarg,
    QueryParameter,
    SkipValidation,
)
from pydantic import BaseModel

from litestar_mcp import MCP, LitestarMCP, _compat, tool
from litestar_mcp.core.schema_builder import (
    _merge_meta_fields,
    basic_type_to_json_schema,
    cached_output_schema_for_handler,
    collection_type_to_json_schema,
    dataclass_to_json_schema,
    generate_output_schema_for_handler,
    generate_schema_for_handler,
    hoist_definitions,
    iter_mcp_header_fields,
    msgspec_to_json_schema,
    pydantic_to_json_schema,
    type_to_json_schema,
    type_to_output_schema,
    typed_dict_to_json_schema,
    union_type_to_json_schema,
    unwrap_root_object_schema,
    validate_mcp_header_schema,
)
from litestar_mcp.mcp.content import MCPBlobResource, MCPInputRequiredResult, MCPResourceLink, MCPToolResult
from litestar_mcp.mcp.service import MCPHandlerService
from litestar_mcp.utils.handler_signature import _unwrap_annotated, extract_advertised_handler_arguments
from tests.unit.conftest import create_app_with_handler, get_handler_from_app


class UserModel(BaseModel):
    name: "str"
    age: "int"
    email: "str | None" = None


class Color(enum.Enum):
    RED = "red"
    GREEN = "green"
    BLUE = "blue"


class Paint(msgspec.Struct):
    color: "Color"


class Inner(msgspec.Struct):
    x: "int"


class Outer(msgspec.Struct):
    inner: "Inner"


class Cat(msgspec.Struct, tag="cat"):
    name: "str"


class Dog(msgspec.Struct, tag="dog"):
    name: "str"


class Carrier(msgspec.Struct):
    pet: "Cat | Dog"


class HandlerPayload(msgspec.Struct):
    name: "str"
    count: "int" = 1


class CreatePayload(msgspec.Struct):
    title: "str"
    count: "int" = 1


@dataclass
class Filter:
    """Filter dataclass with a meaningful docstring."""

    name: "str"


@dataclass
class SchemaFilterModel:
    limit: "int"
    offset: "int"


def _make_std_typed_dict(name: str, field_types: dict[str, Any], *, total: bool = True) -> Any:
    ctor: Any = typing.TypedDict
    return ctor(name, field_types, total=total)


class ClassicStdTypedDict(typing.TypedDict):
    id: str
    note: Annotated[str, QueryParameter(description="field note")]


class InheritedStdTypedDict(ClassicStdTypedDict, total=False):
    count: int


StdOutputTypedDict: Any = _make_std_typed_dict(
    "StdOutputTypedDict",
    {
        "id": str,
        "count": typing_extensions.NotRequired[int],
        "version": typing_extensions.ReadOnly[int],
        "note": Annotated[str, QueryParameter(description="field note")],
    },
)
PartialStdTypedDict: Any = _make_std_typed_dict(
    "PartialStdTypedDict",
    {
        "id": typing_extensions.Required[str],
        "tag": str,
        "revision": typing_extensions.ReadOnly[int],
    },
    total=False,
)


class ExtOutputTypedDict(typing_extensions.TypedDict):
    id: str
    count: typing_extensions.NotRequired[Annotated[int, QueryParameter(description="optional count")]]
    version: typing_extensions.ReadOnly[int]
    note: Annotated[str, msgspec.Meta(description="meta note")]


class PartialExtTypedDict(typing_extensions.TypedDict, total=False):
    id: typing_extensions.Required[Annotated[str, QueryParameter(description="required id")]]
    tag: str


class CamelOutput(msgspec.Struct, rename="camel"):
    first_name: str
    item_count: int = 0


class RecursiveNode(msgspec.Struct):
    value: int
    next: "RecursiveNode | None" = None


class UnknownReturnObject:
    pass


class _SchemaDriver:
    pass


class _SchemaTaskService:
    pass


class TestSchemaBuilder:
    """Test suite for schema builder functionality."""

    def test_basic_type_mappings(self) -> "None":
        """Test mapping of basic Python types to JSON Schema."""
        assert type_to_json_schema(str) == {"type": "string"}
        assert type_to_json_schema(int) == {"type": "integer"}
        assert type_to_json_schema(float) == {"type": "number"}
        assert type_to_json_schema(bool) == {"type": "boolean"}

    def test_list_type_mappings(self) -> "None":
        """Test mapping of list types to JSON Schema."""
        # Basic list
        assert type_to_json_schema(list) == {"type": "array"}

        # Typed list
        list_str_schema = type_to_json_schema(list[str])
        assert list_str_schema == {"type": "array", "items": {"type": "string"}}

        # Nested list
        list_int_schema = type_to_json_schema(list[int])
        assert list_int_schema == {"type": "array", "items": {"type": "integer"}}

    def test_dict_type_mappings(self) -> "None":
        """Test mapping of dict types to JSON Schema."""
        assert type_to_json_schema(dict) == {"type": "object"}
        assert type_to_json_schema(dict[str, Any]) == {"type": "object"}

    def test_set_type_mappings(self) -> "None":
        """Test mapping of set types to JSON Schema."""
        # Basic set
        assert type_to_json_schema(set) == {"type": "array", "uniqueItems": True}

        # Typed set
        set_str_schema = type_to_json_schema(set[str])
        assert set_str_schema == {"type": "array", "items": {"type": "string"}, "uniqueItems": True}

    def test_complex_type_fallback(self) -> "None":
        """Test fallback for complex types we can't handle."""

        class CustomClass:
            pass

        schema = type_to_json_schema(CustomClass)
        assert schema["type"] == "object"
        assert "Parameter of type" in schema["description"]

    def test_generate_schema_for_simple_handler(self) -> "None":
        """Test schema generation for a handler with simple parameters."""

        def simple_handler(
            name: FromQuery[str], age: FromQuery[int], active: FromQuery[bool] = True
        ) -> "dict[str, Any]":
            return {"name": name, "age": age, "active": active}

        _, handler = create_app_with_handler(simple_handler)
        schema = generate_schema_for_handler(handler)

        assert schema["type"] == "object"
        assert "properties" in schema
        assert "required" in schema

        # Check properties
        properties = schema["properties"]
        assert properties["name"]["type"] == "string"
        assert properties["age"]["type"] == "integer"
        assert properties["active"]["type"] == "boolean"

        # Check required fields (active has default, so not required)
        assert set(schema["required"]) == {"name", "age"}

    def test_generate_schema_for_handler_with_optional_params(self) -> "None":
        """Test schema generation for handler with optional parameters."""

        def handler_with_optional(
            message: FromQuery[str], count: FromQuery[int] = 1, tags: FromQuery[list[str] | None] = None
        ) -> "dict[str, Any]":
            return {"message": message, "count": count, "tags": tags}

        _, handler = create_app_with_handler(handler_with_optional)
        schema = generate_schema_for_handler(handler)

        # Only 'message' should be required
        assert schema["required"] == ["message"]

        # All parameters should be in properties
        properties = schema["properties"]
        assert "message" in properties
        assert "count" in properties
        assert "tags" in properties

        # Check types
        assert properties["message"]["type"] == "string"
        assert properties["count"]["type"] == "integer"
        # Optional[list[str]] should produce anyOf with array and null
        assert "anyOf" in properties["tags"]
        tag_types = [s.get("type") for s in properties["tags"]["anyOf"]]
        assert "array" in tag_types
        assert "null" in tag_types

    def test_generate_schema_with_complex_types(self) -> "None":
        """Test schema generation with complex parameter types."""

        def complex_handler(
            config: FromQuery[dict[str, Any]], items: FromQuery[list[str]], metadata: FromQuery[dict[str, int]]
        ) -> "dict[str, Any]":
            return {"processed": True}

        _, handler = create_app_with_handler(complex_handler)
        schema = generate_schema_for_handler(handler)

        properties = schema["properties"]

        # Check complex types
        assert properties["config"]["type"] == "object"
        assert properties["items"]["type"] == "array"
        assert properties["items"]["items"]["type"] == "string"
        assert properties["metadata"]["type"] == "object"

        # All should be required
        assert set(schema["required"]) == {"config", "items", "metadata"}

    def test_generate_schema_excludes_di_parameters(self) -> "None":
        """Test that dependency injection parameters are excluded from schema."""

        def provide_config() -> "dict[str, str]":
            return {"setting": "value"}

        def handler_with_di(user_id: FromQuery[int], config: NamedDependency[dict[str, str]]) -> "dict[str, Any]":
            return {"user_id": user_id, "config": config}

        _, handler = create_app_with_handler(
            handler_with_di,
            dependencies={
                "config": _compat.make_provider(provide_config, key="config", scope="handler", sync_to_thread=False)
            },
        )

        schema = generate_schema_for_handler(handler)

        # Only user_id should be in the schema, not config
        assert "user_id" in schema["properties"]
        assert "config" not in schema["properties"]
        assert schema["required"] == ["user_id"]

    def test_generate_schema_no_parameters(self) -> "None":
        """Test schema generation for handler with no parameters."""

        def status_handler() -> "dict[str, str]":
            """Get system status."""
            return {"status": "ok"}

        _, handler = create_app_with_handler(status_handler, route_path="/status")
        schema = generate_schema_for_handler(handler)

        assert schema["type"] == "object"
        assert schema["properties"] == {}
        assert "required" not in schema or schema["required"] == []

    def test_generate_schema_with_docstring(self) -> "None":
        """Test that schema includes description from function docstring."""

        def documented_handler(value: FromQuery[str]) -> "str":
            """This is a test handler that processes a value.

            Args:
                value: Input string value to process.
                injected_service: Internal DI service that must not leak.
            """
            return f"Processed: {value}"

        _, handler = create_app_with_handler(documented_handler)
        schema = generate_schema_for_handler(handler)

        assert "description" in schema
        assert (
            schema["description"]
            == "Input parameters for documented_handler: This is a test handler that processes a value."
        )
        assert "injected_service" not in schema["description"]
        assert schema["properties"]["value"]["description"] == "Input string value to process."

    def test_generate_schema_without_docstring(self) -> "None":
        """Test schema generation for handler without docstring."""

        def undocumented_handler(value: FromQuery[str]) -> "str":
            return f"Processed: {value}"

        _, handler = create_app_with_handler(undocumented_handler)
        schema = generate_schema_for_handler(handler)

        assert "description" in schema
        assert "undocumented_handler" in schema["description"]

    def test_pydantic_model_integration(self) -> "None":
        """A POST body declared as a Pydantic model is advertised with Pydantic's schema."""

        def pydantic_handler(data: JSONBody[UserModel]) -> "dict[str, Any]":
            return {"user": data.model_dump()}

        _, handler = create_app_with_handler(pydantic_handler, route_path="/users", method="POST")
        schema = generate_schema_for_handler(handler)

        assert schema["required"] == ["data"]
        user_schema = schema["properties"]["data"]
        assert user_schema["type"] == "object"
        assert user_schema["properties"]["name"]["type"] == "string"
        assert user_schema["properties"]["age"]["type"] == "integer"
        assert "email" in user_schema["properties"]
        assert user_schema["required"] == ["name", "age"]

    def test_type_annotation_edge_cases(self) -> "None":
        """Test edge cases in type annotation handling."""

        def edge_case_handler(
            any_param: FromQuery[Any], union_param: FromQuery[str | None], raw_param: FromQuery[Any]
        ) -> "dict[str, Any]":
            return {"processed": True}

        _, handler = create_app_with_handler(edge_case_handler)
        schema = generate_schema_for_handler(handler)

        properties = schema["properties"]

        # Any should fallback to object
        assert properties["any_param"]["type"] == "object"

        # Optional[str] should be handled
        assert "union_param" in properties

        # Parameter without annotation should be handled gracefully
        assert "raw_param" in properties

    def test_nested_complex_types(self) -> "None":
        """Test schema generation with nested complex types."""

        def nested_handler(nested_data: FromQuery[dict[str, list[dict[str, str]]]]) -> "dict[str, Any]":
            return {"processed": True}

        _, handler = create_app_with_handler(nested_handler)
        schema = generate_schema_for_handler(handler)

        # Should handle nested complexity gracefully
        properties = schema["properties"]
        assert properties["nested_data"]["type"] == "object"


class TestBasicTypeToJsonSchema:
    """Test suite for basic_type_to_json_schema function."""

    def test_basic_type_to_json_schema_string(self) -> "None":
        """Test string type conversion."""
        assert basic_type_to_json_schema(str) == {"type": "string"}

    def test_basic_type_to_json_schema_integer(self) -> "None":
        """Test integer type conversion."""
        assert basic_type_to_json_schema(int) == {"type": "integer"}

    def test_basic_type_to_json_schema_float(self) -> "None":
        """Test float type conversion."""
        assert basic_type_to_json_schema(float) == {"type": "number"}

    def test_basic_type_to_json_schema_boolean(self) -> "None":
        """Test boolean type conversion."""
        assert basic_type_to_json_schema(bool) == {"type": "boolean"}

    def test_basic_type_to_json_schema_unsupported(self) -> "None":
        """Test unsupported type returns None."""
        assert basic_type_to_json_schema(list) is None
        assert basic_type_to_json_schema(dict) is None
        assert basic_type_to_json_schema(object) is None


class TestCollectionTypeToJsonSchema:
    """Test suite for collection_type_to_json_schema function."""

    def test_collection_type_list_basic(self) -> "None":
        """Test basic list type conversion."""
        assert collection_type_to_json_schema(list) == {"type": "array"}

    def test_collection_type_list_typed(self) -> "None":
        """Test typed list conversion."""
        result = collection_type_to_json_schema(list[str])
        expected = {"type": "array", "items": {"type": "string"}}
        assert result == expected

    def test_collection_type_dict_basic(self) -> "None":
        """Test basic dict type conversion."""
        assert collection_type_to_json_schema(dict) == {"type": "object"}

    def test_collection_type_dict_typed(self) -> "None":
        """Test typed dict conversion."""
        result = collection_type_to_json_schema(dict[str, int])
        assert result == {"type": "object"}

    def test_collection_type_set_basic(self) -> "None":
        """Test basic set type conversion."""
        result = collection_type_to_json_schema(set)
        expected = {"type": "array", "uniqueItems": True}
        assert result == expected

    def test_collection_type_set_typed(self) -> "None":
        """Test typed set conversion."""
        result = collection_type_to_json_schema(set[str])
        expected = {"type": "array", "items": {"type": "string"}, "uniqueItems": True}
        assert result == expected

    def test_collection_type_unsupported(self) -> "None":
        """Test unsupported collection type returns None."""
        assert collection_type_to_json_schema(str) is None
        assert collection_type_to_json_schema(int) is None


class TestDataclassToJsonSchema:
    """Test suite for dataclass_to_json_schema function."""

    def test_dataclass_to_json_schema_basic(self) -> "None":
        """Test basic dataclass conversion."""

        @dataclass
        class TestDataclass:
            name: "str"
            age: "int"

        result = dataclass_to_json_schema(TestDataclass)

        assert result["type"] == "object"
        assert "properties" in result
        assert "required" in result

        properties = result["properties"]
        assert properties["name"]["type"] == "string"
        assert properties["age"]["type"] == "integer"

        assert set(result["required"]) == {"name", "age"}

    def test_dataclass_to_json_schema_with_defaults(self) -> "None":
        """Test dataclass with default values."""

        @dataclass
        class TestDataclass:
            name: "str"
            age: "int" = 25
            active: "bool" = True

        result = dataclass_to_json_schema(TestDataclass)

        # Only required fields should be in required array
        assert result["required"] == ["name"]

        # All fields should be in properties
        properties = result["properties"]
        assert len(properties) == 3
        assert "name" in properties
        assert "age" in properties
        assert "active" in properties

    def test_dataclass_to_json_schema_optional_fields(self) -> "None":
        """Test dataclass with optional fields."""

        @dataclass
        class TestDataclass:
            name: "str"
            description: "str | None" = None

        result = dataclass_to_json_schema(TestDataclass)

        assert result["required"] == ["name"]
        assert len(result["properties"]) == 2


class TestMsgspecToJsonSchema:
    """Test suite for msgspec_to_json_schema function."""

    def test_msgspec_to_json_schema_imports(self) -> "None":
        """Test that msgspec import is handled correctly."""
        # This test verifies the import behavior inside the function
        try:
            import msgspec

            # If msgspec is available, test it
            if hasattr(msgspec, "Struct"):

                class TestStruct(msgspec.Struct):
                    name: "str"
                    age: "int" = 25

                result = msgspec_to_json_schema(TestStruct)
                # msgspec.json.schema emits a $ref + $defs envelope by default.
                assert "$defs" in result
                target = result["$defs"]["TestStruct"]
                assert target["type"] == "object"
                assert "name" in target["properties"]
                assert "age" in target["properties"]
        except ImportError:
            # If msgspec is not available, just pass
            pass

    def test_msgspec_struct_with_enum_field(self) -> "None":
        """Enum fields should serialize to JSON Schema enum constraints."""
        result = msgspec_to_json_schema(Paint)
        # msgspec emits Enums into $defs with an "enum" array.
        defs = result.get("$defs", {})
        assert any("enum" in value for value in defs.values())
        enum_values = next(value["enum"] for value in defs.values() if "enum" in value)
        assert set(enum_values) == {"red", "green", "blue"}

    def test_msgspec_struct_with_nested_struct(self) -> "None":
        """Nested Structs should produce $ref entries in $defs."""
        result = msgspec_to_json_schema(Outer)
        assert "$defs" in result
        assert "Inner" in result["$defs"]
        assert "Outer" in result["$defs"]
        # Outer.inner should reference the Inner definition.
        outer_schema = result["$defs"]["Outer"]
        assert outer_schema["properties"]["inner"] == {"$ref": "#/$defs/Inner"}

    def test_msgspec_struct_with_meta_constraints(self) -> "None":
        """msgspec.Meta constraints should translate to JSON Schema keywords."""

        import msgspec

        class Ranged(msgspec.Struct):
            score: "Annotated[int, msgspec.Meta(ge=0, le=100)]"

        result = msgspec_to_json_schema(Ranged)
        target = result["$defs"]["Ranged"]
        score_schema = target["properties"]["score"]
        assert score_schema["minimum"] == 0
        assert score_schema["maximum"] == 100

    def test_msgspec_struct_with_tagged_union(self) -> "None":
        """Tagged union Structs should produce oneOf/anyOf with discriminator."""
        result = msgspec_to_json_schema(Carrier)
        defs = result["$defs"]
        pet_schema = defs["Carrier"]["properties"]["pet"]
        # msgspec uses anyOf for tagged unions.
        assert "anyOf" in pet_schema or "oneOf" in pet_schema


class TestMsgspecAsHandlerParam:
    """Schema generation for handlers whose parameters are msgspec.Struct types."""

    def test_generate_schema_for_handler_with_msgspec_struct_param(self) -> "None":
        """A msgspec.Struct handler param should be expanded via msgspec.json.schema."""

        def struct_handler(payload: FromQuery[HandlerPayload]) -> "dict[str, Any]":
            return {"ok": True, "name": payload.name, "count": payload.count}

        _, handler = create_app_with_handler(struct_handler)
        schema = generate_schema_for_handler(handler)

        # msgspec.json.schema emits a $ref; its $defs move to the tool schema root.
        assert schema["properties"]["payload"] == {"$ref": "#/$defs/HandlerPayload"}
        target = schema["$defs"]["HandlerPayload"]
        assert target["type"] == "object"
        assert "name" in target["properties"]
        assert "count" in target["properties"]
        assert target["required"] == ["name"]

    def test_generate_schema_for_post_data_struct_param(self) -> "None":
        """A POST body declared as ``data: Struct`` is advertised to MCP clients."""

        def create_payload(data: JSONBody[CreatePayload]) -> "dict[str, Any]":
            return {"title": data.title, "count": data.count}

        _, handler = create_app_with_handler(create_payload, route_path="/payload", method="POST")
        schema = generate_schema_for_handler(handler)

        assert schema["required"] == ["data"]
        assert schema["properties"]["data"] == {"$ref": "#/$defs/CreatePayload"}
        payload_schema = schema["$defs"]["CreatePayload"]
        assert payload_schema["properties"]["title"]["type"] == "string"
        assert payload_schema["properties"]["count"]["type"] == "integer"
        assert payload_schema["required"] == ["title"]


class TestPydanticToJsonSchema:
    """Test suite for pydantic_to_json_schema function."""

    def test_pydantic_to_json_schema_mock(self) -> "None":
        """Test pydantic schema generation with mock model."""

        class MockPydanticModel:
            @classmethod
            def model_json_schema(cls) -> "dict[str, Any]":
                return {
                    "type": "object",
                    "properties": {"name": {"type": "string"}, "age": {"type": "integer"}},
                    "required": ["name", "age"],
                }

        result = pydantic_to_json_schema(MockPydanticModel)

        assert result["type"] == "object"
        assert "properties" in result
        assert "name" in result["properties"]
        assert "age" in result["properties"]


class TestTypeToJsonSchemaIntegration:
    """Integration tests for type_to_json_schema function."""

    def test_type_to_json_schema_recursive_lists(self) -> "None":
        """Test recursive type conversion with nested lists."""
        result = type_to_json_schema(list[list[str]])

        expected = {"type": "array", "items": {"type": "array", "items": {"type": "string"}}}
        assert result == expected

    def test_type_to_json_schema_complex_nested(self) -> "None":
        """Test complex nested type conversion."""
        result = type_to_json_schema(dict[str, list[int]])

        # Should handle the dict but may not fully parse the value type
        assert result["type"] == "object"

    def test_type_to_json_schema_unknown_type(self) -> "None":
        """Test handling of unknown/custom types."""

        class CustomType:
            pass

        result = type_to_json_schema(CustomType)

        assert result["type"] == "object"
        assert "description" in result
        assert "CustomType" in result["description"]


class TestEdgeCasesAndErrorHandling:
    """Test edge cases and error handling in schema builder."""

    def test_generate_schema_handler_with_no_function(self) -> "None":
        """Test error handling when handler has no function."""

        # Create a mock handler without fn attribute
        class MockHandler:
            pass

        handler = MockHandler()

        # Should handle gracefully and not crash
        import contextlib

        with contextlib.suppress(AttributeError):
            generate_schema_for_handler(handler)  # type: ignore[arg-type]

    def test_type_to_json_schema_with_none(self) -> "None":
        """Test type_to_json_schema with None input."""
        result = type_to_json_schema(None)

        # Should handle gracefully
        assert result is not None
        assert result["type"] == "object"

    def test_dataclass_to_json_schema_empty_dataclass(self) -> "None":
        """Test dataclass with no fields."""

        @dataclass
        class EmptyDataclass:
            pass

        result = dataclass_to_json_schema(EmptyDataclass)

        assert result["type"] == "object"
        assert result["properties"] == {}
        assert "required" not in result or result["required"] == []

    def test_generate_schema_with_complex_defaults(self) -> "None":
        """Test schema generation with complex default values."""

        def handler_with_complex_defaults(
            name: FromQuery[str],
            config: FromQuery[dict[str, Any] | None] = None,
            items: FromQuery[list[str] | None] = None,
        ) -> "dict[str, Any]":
            return {"name": name, "config": config or {}, "items": items or []}

        _, handler = create_app_with_handler(handler_with_complex_defaults)
        schema = generate_schema_for_handler(handler)

        # Should only require name parameter
        assert schema["required"] == ["name"]

        # Should include all parameters in properties
        properties = schema["properties"]
        assert "name" in properties
        assert "config" in properties
        assert "items" in properties


class TestOptionalNullability:
    """Tests for Optional[T] producing anyOf with null type."""

    def test_optional_str_includes_null(self) -> "None":
        result = type_to_json_schema(str | None)
        assert "anyOf" in result
        types = [s.get("type") for s in result["anyOf"]]
        assert "string" in types
        assert "null" in types

    def test_optional_int_includes_null(self) -> "None":
        result = type_to_json_schema(int | None)
        assert "anyOf" in result
        types = [s.get("type") for s in result["anyOf"]]
        assert "integer" in types
        assert "null" in types

    def test_optional_list_str_includes_null(self) -> "None":
        result = type_to_json_schema(list[str] | None)
        assert "anyOf" in result
        types = [s.get("type") for s in result["anyOf"]]
        assert "array" in types
        assert "null" in types

    def test_plain_str_no_null(self) -> "None":
        result = type_to_json_schema(str)
        assert result == {"type": "string"}
        assert "anyOf" not in result


class TestUnionHandling:
    """Tests for Union[A, B] producing anyOf."""

    def test_union_str_int(self) -> "None":
        result = type_to_json_schema(str | int)
        assert "anyOf" in result
        types = [s.get("type") for s in result["anyOf"]]
        assert "string" in types
        assert "integer" in types

    def test_union_str_int_none(self) -> "None":
        result = type_to_json_schema(str | int | None)
        assert "anyOf" in result
        types = [s.get("type") for s in result["anyOf"]]
        assert "string" in types
        assert "integer" in types
        assert "null" in types

    def test_union_single_type(self) -> "None":
        # Union[str] collapses to str in Python
        result = union_type_to_json_schema(str)
        # Python collapses Union[str, str] to just str, which isn't a Union
        # So union_type_to_json_schema returns None, and type_to_json_schema handles it
        # Just verify the full pipeline works
        result = type_to_json_schema(str)
        assert result == {"type": "string"}


class TestUnwrapAnnotated:
    def test_non_annotated_returns_input_and_empty_list(self) -> "None":
        inner, metas = _unwrap_annotated(int)
        assert inner is int
        assert metas == []

    def test_annotated_with_parameter_kwarg_returns_inner_and_meta(self) -> "None":
        annotation = Annotated[bool, QueryParameter(description="paid")]
        inner, metas = _unwrap_annotated(annotation)
        assert inner is bool
        assert len(metas) == 1
        assert isinstance(metas[0], ParameterKwarg)
        assert metas[0].description == "paid"

    def test_annotated_filters_foreign_metadata(self) -> "None":
        annotation = Annotated[int, "doc string", QueryParameter(ge=1)]
        inner, metas = _unwrap_annotated(annotation)
        assert inner is int
        assert len(metas) == 1
        assert metas[0].ge == 1


class TestMergeParameterMeta:
    def test_description_merges(self) -> "None":
        schema: dict[str, Any] = {"type": "boolean"}
        _merge_meta_fields(schema, QueryParameter(description="paid"), "schema_extra")
        assert schema == {"type": "boolean", "description": "paid"}

    def test_numeric_constraints_map_to_json_schema_keywords(self) -> "None":
        schema: dict[str, Any] = {"type": "integer"}
        _merge_meta_fields(schema, QueryParameter(ge=1, le=100, gt=0, lt=200, multiple_of=5), "schema_extra")
        assert schema == {
            "type": "integer",
            "minimum": 1,
            "maximum": 100,
            "exclusiveMinimum": 0,
            "exclusiveMaximum": 200,
            "multipleOf": 5,
        }

    def test_string_constraints_map_to_json_schema_keywords(self) -> "None":
        schema: dict[str, Any] = {"type": "string"}
        _merge_meta_fields(schema, QueryParameter(min_length=3, max_length=50, pattern="^[a-z]+$"), "schema_extra")
        assert schema == {
            "type": "string",
            "minLength": 3,
            "maxLength": 50,
            "pattern": "^[a-z]+$",
        }

    def test_title_and_examples_merge(self) -> "None":
        schema: dict[str, Any] = {"type": "string"}
        _merge_meta_fields(schema, QueryParameter(title="Email", examples=["a@b.com"]), "schema_extra")  # type: ignore[list-item]
        assert schema["title"] == "Email"
        assert schema["examples"] == ["a@b.com"]

    def test_none_fields_skipped(self) -> "None":
        schema: dict[str, Any] = {"type": "string"}
        _merge_meta_fields(schema, QueryParameter(), "schema_extra")
        assert schema == {"type": "string"}

    def test_examples_scalar_value_is_wrapped_in_list(self) -> "None":
        schema: dict[str, Any] = {"type": "string"}
        _merge_meta_fields(schema, QueryParameter(examples="one@example.com"), "schema_extra")  # type: ignore[arg-type]
        assert schema["examples"] == ["one@example.com"]


class TestTypeToJsonSchemaAnnotated:
    def test_annotated_bool_optional_yields_any_of_with_description(self) -> "None":
        annotation = Annotated[
            bool | None,
            QueryParameter(name="isPaid", description="Whether the order is paid"),
        ]
        schema = type_to_json_schema(annotation)
        assert "anyOf" in schema
        types_seen = {member.get("type") for member in schema["anyOf"]}
        assert types_seen == {"boolean", "null"}
        assert schema["description"] == "Whether the order is paid"

    def test_annotated_int_with_constraints(self) -> "None":
        annotation = Annotated[int, QueryParameter(ge=1, le=100, description="qty")]
        schema = type_to_json_schema(annotation)
        assert schema == {
            "type": "integer",
            "minimum": 1,
            "maximum": 100,
            "description": "qty",
        }

    def test_annotated_str_pattern_and_length(self) -> "None":
        annotation = Annotated[str, QueryParameter(min_length=3, max_length=50, pattern="^[a-z]+$")]
        schema = type_to_json_schema(annotation)
        assert schema == {
            "type": "string",
            "minLength": 3,
            "maxLength": 50,
            "pattern": "^[a-z]+$",
        }

    def test_annotated_without_parameter_metadata_still_unwraps(self) -> "None":
        annotation = Annotated[int, "doc string"]
        assert type_to_json_schema(annotation) == {"type": "integer"}


class TestGenerateSchemaWireNamesAndDocClobber:
    def test_query_alias_used_as_property_key(self) -> "None":
        def handler(
            is_paid: "Annotated[bool | None, QueryParameter(name='isPaid', description='paid?')]" = None,
        ) -> "dict[str, Any]":
            return {"is_paid": is_paid}

        _, h = create_app_with_handler(handler)
        schema = generate_schema_for_handler(h)
        assert "isPaid" in schema["properties"]
        assert "is_paid" not in schema["properties"]
        assert schema["properties"]["isPaid"]["description"] == "paid?"

    def test_required_uses_wire_names(self) -> "None":
        def handler(
            user_id: "Annotated[str, QueryParameter(name='userId')]",
        ) -> "dict[str, Any]":
            return {"user_id": user_id}

        _, h = create_app_with_handler(handler)
        schema = generate_schema_for_handler(h)
        assert schema["required"] == ["userId"]

    def test_no_doc_clobber_on_annotated_parameter(self) -> "None":
        def handler(
            is_paid: "Annotated[bool | None, QueryParameter(name='isPaid')]" = None,
        ) -> "dict[str, Any]":
            return {"is_paid": is_paid}

        _, h = create_app_with_handler(handler)
        schema = generate_schema_for_handler(h)
        prop = schema["properties"]["isPaid"]
        description = prop.get("description", "")
        assert "Runtime representation of an annotated type" not in description

    def test_no_doc_clobber_on_dataclass_parameter(self) -> "None":
        def handler(filter: "FromQuery[Filter]") -> "dict[str, Any]":  # noqa: A002
            return {"filter": filter}

        _, h = create_app_with_handler(handler)
        schema = generate_schema_for_handler(h)
        prop = schema["properties"]["filter"]
        assert "Filter dataclass with a meaningful docstring" not in prop.get("description", "")

    def test_wire_name_collision_raises(self) -> "None":
        def handler(
            a: "Annotated[str, QueryParameter(name='same')]" = "",
            b: "Annotated[str, QueryParameter(name='same')]" = "",
        ) -> "dict[str, Any]":
            return {"a": a, "b": b}

        _, h = create_app_with_handler(handler)
        with pytest.raises(ValueError, match="Wire-name collision"):
            generate_schema_for_handler(h)

    def test_bare_types_regression(self) -> "None":
        def handler(is_paid: "FromQuery[bool | None]" = None, name: "FromQuery[str | None]" = None) -> "dict[str, Any]":
            return {"is_paid": is_paid, "name": name}

        _, h = create_app_with_handler(handler)
        schema = generate_schema_for_handler(h)
        assert set(schema["properties"]) == {"is_paid", "name"}
        assert "anyOf" in schema["properties"]["is_paid"]
        assert "anyOf" in schema["properties"]["name"]


class TestDependencyProviderParameters:
    """Provider params (e.g. limit/offset on a Provide(...) factory) must surface."""

    @staticmethod
    def _build_handler(handler_func: "Any", dependencies: "dict[str, Any]") -> "Any":
        kwargs: dict[str, Any] = {} if inspect.iscoroutinefunction(handler_func) else {"sync_to_thread": False}
        decorated = get("/x", **kwargs)(handler_func)
        app = Litestar(route_handlers=[decorated], dependencies=dependencies)
        return get_handler_from_app(app, "/x")

    def test_direct_provider_params_appear_in_schema(self) -> "None":

        async def provide_pagination(limit: "FromQuery[int]" = 20, offset: "FromQuery[int]" = 0) -> "dict[str, int]":
            return {"limit": limit, "offset": offset}

        async def handler(
            pagination: "NamedDependency[SkipValidation[dict[str, int]]]",
        ) -> "dict[str, int]":
            return pagination

        h = self._build_handler(
            handler,
            {"pagination": _compat.make_provider(provide_pagination, key="pagination", scope="handler")},
        )
        schema = generate_schema_for_handler(h)
        assert set(schema["properties"]) == {"limit", "offset"}
        assert schema["properties"]["limit"] == {"type": "integer"}
        assert schema["properties"]["offset"] == {"type": "integer"}
        assert "required" not in schema  # both have defaults

    @pytest.mark.parametrize("provider_package", ["advanced_alchemy", "sqlspec"])
    def test_supported_filter_providers_preserve_wire_aliases(self, provider_package: "str") -> "None":
        try:
            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", category=LitestarDeprecationWarning)
                if provider_package == "advanced_alchemy":
                    from advanced_alchemy.extensions.litestar.providers import (
                        create_filter_dependencies as create_aa_filters,
                    )

                    dependencies: dict[str, Any] = create_aa_filters(
                        {"created_at": True, "updated_at": True, "pagination_type": "limit_offset"}
                    )
                else:
                    pytest.importorskip("sqlspec")
                    from sqlspec.extensions.litestar.providers import (
                        create_filter_dependencies as create_sqlspec_filters,
                    )

                    dependencies = create_sqlspec_filters(
                        cast("Any", {"created_at": True, "updated_at": True, "pagination_type": "limit_offset"})
                    )

            async def handler(
                filters: "NamedDependency[SkipValidation[list[Any]]]",
            ) -> "list[Any]":
                return filters

            with warnings.catch_warnings():
                warnings.filterwarnings("ignore", category=LitestarDeprecationWarning)
                h = self._build_handler(handler, dependencies)
        except (AttributeError, LitestarException):
            if _compat.HAS_PROVIDER:
                pytest.skip(f"{provider_package} filter providers are not yet updated for Litestar 3")
            raise
        schema = generate_schema_for_handler(h)

        assert set(schema["properties"]) == {
            "createdBefore",
            "createdAfter",
            "updatedBefore",
            "updatedAfter",
            "currentPage",
            "pageSize",
        }

    def test_transitive_provider_params_appear_in_schema(self) -> "None":

        async def provide_base(
            filter_q: "Annotated[str | None, QueryParameter(name='q')]" = None,
        ) -> "dict[str, Any]":
            return {"q": filter_q}

        async def provide_pagination(
            base: "NamedDependency[dict[str, Any]]",
            limit: "FromQuery[int]" = 20,
            offset: "FromQuery[int]" = 0,
        ) -> "dict[str, Any]":
            return {"limit": limit, "offset": offset, **base}

        async def handler(
            pagination: "NamedDependency[SkipValidation[dict[str, Any]]]",
        ) -> "dict[str, Any]":
            return pagination

        h = self._build_handler(
            handler,
            {
                "pagination": _compat.make_provider(provide_pagination, key="pagination", scope="handler"),
                "base": _compat.make_provider(provide_base, key="base", scope="handler"),
            },
        )
        schema = generate_schema_for_handler(h)
        assert set(schema["properties"]) == {"limit", "offset", "q"}

    def test_provider_framework_kwargs_are_skipped(self) -> "None":
        """Providers that take state/request etc. must not leak those as user input."""
        from litestar import Request

        async def provide_context(
            state: "State", request: "Request[Any, Any, Any]", limit: "FromQuery[int]" = 10
        ) -> "dict[str, Any]":
            return {"limit": limit}

        async def handler(
            ctx: "NamedDependency[SkipValidation[dict[str, Any]]]",
        ) -> "dict[str, Any]":
            return ctx

        h = self._build_handler(
            handler,
            {"ctx": _compat.make_provider(provide_context, key="ctx", scope="handler")},
        )
        schema = generate_schema_for_handler(h)
        assert set(schema["properties"]) == {"limit"}

    def test_provider_with_no_params_does_not_break(self) -> "None":

        async def provide_thing() -> "dict[str, Any]":
            return {}

        async def handler(
            thing: "NamedDependency[SkipValidation[dict[str, Any]]]",
        ) -> "dict[str, Any]":
            return thing

        h = self._build_handler(
            handler,
            {"thing": _compat.make_provider(provide_thing, key="thing", scope="handler")},
        )
        schema = generate_schema_for_handler(h)
        assert schema["properties"] == {}

    def test_path_param_collision_dedupes_to_single_emission(self) -> "None":
        """If a provider declares the same name as a path param, the handler's
        own sig walk emits it first; the provider walk must be a no-op for
        that name rather than raising a wire-name collision.
        """

        async def provide_audit(user_id: "FromPath[str]") -> "dict[str, str]":
            return {"user_id": user_id}

        async def handler(
            user_id: "FromPath[str]",
            audit: "NamedDependency[SkipValidation[dict[str, str]]]",
        ) -> "dict[str, str]":
            return {"user_id": user_id, **audit}

        decorated = get("/items/{user_id:str}")(handler)
        app = Litestar(
            route_handlers=[decorated],
            dependencies={"audit": _compat.make_provider(provide_audit, key="audit", scope="handler")},
        )
        h = next(
            rh
            for route in app.routes
            for rh in getattr(route, "route_handlers", [getattr(route, "route_handler", None)])
            if rh is not None and "user_id" in getattr(route, "path", "")
        )
        schema = generate_schema_for_handler(h)
        assert set(schema["properties"]) == {"user_id"}

    def test_provider_param_wire_alias_round_trips(self) -> "None":

        from litestar_mcp.utils.handler_signature import parameter_aliases

        async def provide_filter(
            user_id: "Annotated[str | None, QueryParameter(name='userId')]" = None,
        ) -> "dict[str, Any]":
            return {"user_id": user_id}

        async def handler(
            flt: "NamedDependency[SkipValidation[dict[str, Any]]]",
        ) -> "dict[str, Any]":
            return flt

        h = self._build_handler(
            handler,
            {"flt": _compat.make_provider(provide_filter, key="flt", scope="handler")},
        )
        schema = generate_schema_for_handler(h)
        assert "userId" in schema["properties"]
        assert "user_id" not in schema["properties"]
        assert parameter_aliases(h) == {"userId": "user_id"}

    def test_provider_query_parameter_name_alias_round_trips(self) -> "None":

        from litestar_mcp.utils.handler_signature import parameter_aliases

        async def provide_filter(
            category_name_in: "Annotated[list[str] | None, QueryParameter(name='categoryNameIn')]" = None,
        ) -> "dict[str, Any]":
            return {"category_name_in": category_name_in}

        async def handler(
            flt: "NamedDependency[SkipValidation[dict[str, Any]]]",
        ) -> "dict[str, Any]":
            return flt

        h = self._build_handler(
            handler,
            {"flt": _compat.make_provider(provide_filter, key="flt", scope="handler")},
        )
        schema = generate_schema_for_handler(h)
        assert "categoryNameIn" in schema["properties"]
        assert "category_name_in" not in schema["properties"]
        assert parameter_aliases(h) == {"categoryNameIn": "category_name_in"}

    def test_shared_callable_across_providers_is_walked_once(self) -> "None":
        """Cycle protection keys on the provider function, not the Provide wrapper.

        Two ``Provide`` entries that wrap the same callable have identical
        signatures; the BFS visited set keyed on ``id(provider_fn)`` should
        keep the walk O(unique providers) and emit each param once.
        """

        async def shared(limit: "FromQuery[int]" = 20) -> "int":
            return limit

        async def handler(
            a: "NamedDependency[SkipValidation[int]]",
            b: "NamedDependency[SkipValidation[int]]",
        ) -> "dict[str, int]":
            return {"a": a, "b": b}

        # Litestar rejects two equal ``Provide`` instances under different
        # keys; differentiate via ``use_cache`` so the wrappers are unequal
        # while the underlying callable is shared.
        h = self._build_handler(
            handler,
            {
                "a": _compat.make_provider(shared, key="a", scope="handler"),
                "b": _compat.make_provider(shared, key="b", scope="handler", use_cache=True),
            },
        )
        schema = generate_schema_for_handler(h)
        assert set(schema["properties"]) == {"limit"}

    def test_sync_provider_params_appear_in_schema(self) -> "None":
        """The BFS uses ``inspect.signature`` which handles sync providers identically."""

        def provide_pagination(limit: "FromQuery[int]" = 20, offset: "FromQuery[int]" = 0) -> "dict[str, int]":
            return {"limit": limit, "offset": offset}

        async def handler(
            pagination: "NamedDependency[SkipValidation[dict[str, int]]]",
        ) -> "dict[str, int]":
            return pagination

        h = self._build_handler(
            handler,
            {
                "pagination": _compat.make_provider(
                    provide_pagination, key="pagination", scope="handler", sync_to_thread=False
                )
            },
        )
        schema = generate_schema_for_handler(h)
        assert set(schema["properties"]) == {"limit", "offset"}

    def test_provider_return_type_does_not_leak_into_schema(self) -> "None":
        """Only the provider's *inputs* matter; the model it returns must not surface its own fields."""

        async def provide_filter(q: "FromQuery[str | None]" = None) -> "SchemaFilterModel":
            return SchemaFilterModel(limit=20, offset=0)

        async def handler(
            flt: "NamedDependency[SkipValidation[SchemaFilterModel]]",
        ) -> "dict[str, Any]":
            return {"q": flt}

        h = self._build_handler(
            handler,
            {"flt": _compat.make_provider(provide_filter, key="flt", scope="handler")},
        )
        schema = generate_schema_for_handler(h)
        assert set(schema["properties"]) == {"q"}

    def test_non_dishka_provider_params_do_not_use_dishka_key_lookup(self, monkeypatch: "pytest.MonkeyPatch") -> "None":
        """Plain Litestar DI must not touch Dishka internals."""

        async def provide_task_service(driver: "FromQuery[str]") -> "dict[str, str]":
            return {"driver": driver}

        def handler(
            task_service: "NamedDependency[SkipValidation[dict[str, str]]]",
        ) -> "dict[str, str]":
            return task_service

        def fail_dishka_key_lookup(_annotation: "Any") -> "Any":
            pytest.fail("Dishka dependency-key lookup should not run without a Dishka container")

        monkeypatch.setattr("litestar_mcp.utils.handler_signature._dishka_dependency_key", fail_dishka_key_lookup)

        h = self._build_handler(
            handler,
            {"task_service": _compat.make_provider(provide_task_service, key="task_service", scope="handler")},
        )
        schema = generate_schema_for_handler(h)
        assert set(schema["properties"]) == {"driver"}

    def test_handler_provider_query_collision_raises(self) -> "None":
        """Two distinct python names aliased to the same wire name -> ValueError."""

        async def provide_filter(
            other_id: "Annotated[str | None, QueryParameter(name='id')]" = None,
        ) -> "dict[str, Any]":
            return {"id": other_id}

        async def handler(
            user_id: "Annotated[str | None, QueryParameter(name='id')]" = None,
            flt: "NamedDependency[SkipValidation[dict[str, Any] | None]]" = None,
        ) -> "dict[str, Any]":
            return {"user_id": user_id, **(flt or {})}

        h = self._build_handler(
            handler,
            {"flt": _compat.make_provider(provide_filter, key="flt", scope="handler")},
        )
        with pytest.raises(ValueError, match="Wire-name collision"):
            generate_schema_for_handler(h)

    def test_handler_provider_same_python_name_dedupes(self) -> "None":
        """Same python name appearing on both handler and provider is a no-op dedupe, not a collision."""

        async def provide_audit(limit: "FromQuery[int]" = 20) -> "dict[str, int]":
            return {"limit": limit}

        async def handler(
            limit: "FromQuery[int]" = 20,
            audit: "NamedDependency[SkipValidation[dict[str, int] | None]]" = None,
        ) -> "dict[str, int]":
            return {"limit": limit, **(audit or {})}

        h = self._build_handler(
            handler,
            {"audit": _compat.make_provider(provide_audit, key="audit", scope="handler")},
        )
        schema = generate_schema_for_handler(h)
        assert set(schema["properties"]) == {"limit"}

    def test_provider_header_param_does_not_become_query_alias(self) -> "None":
        """Header-sourced provider params surface under their python name, not as wire aliases."""

        async def provide_ctx(
            tenant: "Annotated[str | None, HeaderParameter(name='X-Tenant')]" = None,
        ) -> "dict[str, Any]":
            return {"tenant": tenant}

        async def handler(
            ctx: "NamedDependency[SkipValidation[dict[str, Any]]]",
        ) -> "dict[str, Any]":
            return ctx

        h = self._build_handler(
            handler,
            {"ctx": _compat.make_provider(provide_ctx, key="ctx", scope="handler")},
        )
        schema = generate_schema_for_handler(h)
        # Header param falls back to python name -- not aliased to the header name.
        from litestar_mcp.utils.handler_signature import parameter_aliases as _pa

        assert "tenant" in schema["properties"]
        assert "X-Tenant" not in schema["properties"]
        assert _pa(h) == {}

    def test_dishka_resolved_provider_param_does_not_appear_in_schema(self) -> "None":
        if not _compat.HAS_OWNERSHIP_LAYERS:
            pytest.skip("Litestar 3 Provider requires explicit Litestar DI markers on provider parameters")
        from dishka import Provider, Scope, make_async_container, provide
        from dishka.integrations.litestar import LitestarProvider, setup_dishka

        class DishkaProvider(Provider):
            scope = Scope.REQUEST

            @provide
            def driver(self) -> "_SchemaDriver":
                return _SchemaDriver()

        async def provide_task_service(driver: "_SchemaDriver") -> "_SchemaTaskService":
            return _SchemaTaskService()

        @get("/hello", opt={"mcp_tool": "hello"}, sync_to_thread=False)
        def hello(
            name: "FromQuery[str]",
            task_service: "NamedDependency[SkipValidation[_SchemaTaskService]]",
        ) -> "dict[str, str]":
            return {"hello": name}

        app = Litestar(
            route_handlers=[hello],
            dependencies={
                "task_service": _compat.make_provider(provide_task_service, key="task_service", scope="handler")
            },
        )
        container = make_async_container(LitestarProvider(), DishkaProvider())
        setup_dishka(container=container, app=app)
        h = get_handler_from_app(app, "/hello")

        schema = generate_schema_for_handler(h)
        assert set(schema["properties"]) == {"name"}
        assert schema["required"] == ["name"]

    def test_unreferenced_inherited_dependencies_do_not_leak_into_schemas_or_prompts(self) -> "None":
        """App, router, and controller providers are walked only when declared by the handler."""

        def provide_settings(dotenv_filename: "FromQuery[str]" = ".env") -> "dict[str, str]":
            return {"dotenv_filename": dotenv_filename}

        def provide_tenant_scope(tenant_region: "FromQuery[str]" = "us") -> "dict[str, str]":
            return {"tenant_region": tenant_region}

        def provide_pagination(
            current_page: "FromQuery[int]" = 1, page_size: "FromQuery[int]" = 25
        ) -> "dict[str, int]":
            return {"current_page": current_page, "page_size": page_size}

        class ItemController(Controller):
            path = "/items"
            dependencies = {
                "pagination": _compat.make_provider(
                    provide_pagination, key="pagination", scope="handler", sync_to_thread=False
                )
            }

            @get("/", opt={"mcp_tool": "list_items"}, sync_to_thread=False)
            def list_items(
                self,
                pagination: "NamedDependency[SkipValidation[dict[str, int]]]",
            ) -> "dict[str, int]":
                return pagination

            @get("/{item_id:str}", opt={"mcp_tool": "get_item", "mcp_prompt": "item_prompt"}, sync_to_thread=False)
            def get_item(self, item_id: "FromPath[str]") -> "dict[str, str]":
                return {"item_id": item_id}

        router = Router(
            path="/api",
            route_handlers=[ItemController],
            dependencies={
                "tenant_scope": _compat.make_provider(
                    provide_tenant_scope, key="tenant_scope", scope="handler", sync_to_thread=False
                )
            },
        )

        @tool("plain_tool", description="Tool without settings")
        def plain_tool(label: "str") -> "dict[str, str]":
            return {"label": label}

        plugin = LitestarMCP()
        plugin.register_tool(plain_tool)
        app = Litestar(
            route_handlers=[router],
            dependencies={
                "settings": _compat.make_provider(
                    provide_settings, key="settings", scope="handler", sync_to_thread=False
                )
            },
            plugins=[plugin],
        )

        service = MCPHandlerService(
            config=plugin.config,
            discovered_tools=plugin.discovered_tools,
            discovered_resources=plugin.discovered_resources,
            discovered_prompts=plugin.discovered_prompts,
            app_ref=app,
            registry=plugin.registry,
        )
        by_name = {
            entry["name"]: set(entry["inputSchema"].get("properties", {})) for entry in service.build_tool_entries()
        }
        assert by_name["list_items"] == {"current_page", "page_size"}
        assert by_name["get_item"] == {"item_id"}
        assert by_name["plain_tool"] == {"label"}

        prompt_handler = get_handler_from_app(app, "/api/items/{item_id:str}")
        assert extract_advertised_handler_arguments(prompt_handler, path_parameters=("item_id",)) == []

    def test_standalone_mcp_tool_walks_only_referenced_app_dependencies(self) -> "None":
        """Standalone @mcp.tool exposes parameters only for dependencies it actually declares."""

        def provide_settings(dotenv_filename: "FromQuery[str]" = ".env") -> "dict[str, str]":
            return {"dotenv_filename": dotenv_filename}

        def provide_paging(limit: "FromQuery[int]" = 10) -> "dict[str, int]":
            return {"limit": limit}

        mcp = MCP(
            "demo",
            dependencies={
                "settings": _compat.make_provider(
                    provide_settings, key="settings", scope="handler", sync_to_thread=False
                ),
                "paging": _compat.make_provider(provide_paging, key="paging", scope="handler", sync_to_thread=False),
            },
        )

        @mcp.tool()
        def plain(query: "str") -> "dict[str, str]":
            return {"query": query}

        @mcp.tool()
        def paged(query: "str", paging: "NamedDependency[SkipValidation[dict[str, int]]]") -> "dict[str, Any]":
            return {"query": query, **paging}

        app = mcp.app
        assert app is not None
        service = MCPHandlerService(
            config=mcp.plugin.config,
            discovered_tools=mcp.plugin.discovered_tools,
            discovered_resources=mcp.plugin.discovered_resources,
            discovered_prompts=mcp.plugin.discovered_prompts,
            app_ref=app,
            registry=mcp.plugin.registry,
        )
        by_name = {
            entry["name"]: set(entry["inputSchema"].get("properties", {})) for entry in service.build_tool_entries()
        }
        assert by_name["plain"] == {"query"}
        assert by_name["paged"] == {"query", "limit"}

    def test_variadic_handler_parameters_do_not_match_inherited_dependencies(self) -> "None":
        """Annotated *args and **kwargs do not trigger inherited dependencies of the same name."""
        if not _compat.HAS_OWNERSHIP_LAYERS:
            pytest.skip("Litestar 3 forbids variadic *args/**kwargs on HTTP route handlers")

        def provide_args(leaked_pos: "FromQuery[str]" = "a") -> "tuple[str, ...]":
            return (leaked_pos,)

        def provide_kwargs(leaked_kw: "FromQuery[str]" = "b") -> "dict[str, str]":
            return {"leaked_kw": leaked_kw}

        def provide_real(limit: "FromQuery[int]" = 10) -> "dict[str, int]":
            return {"limit": limit}

        def handler(
            real: "NamedDependency[SkipValidation[dict[str, int]]]",
            *args: "Any",
            **kwargs: "Any",
        ) -> "dict[str, Any]":
            return {"real": real, "args": args, "kwargs": kwargs}

        h = self._build_handler(
            handler,
            {
                "args": _compat.make_provider(provide_args, key="args", scope="handler", sync_to_thread=False),
                "kwargs": _compat.make_provider(provide_kwargs, key="kwargs", scope="handler", sync_to_thread=False),
                "real": _compat.make_provider(provide_real, key="real", scope="handler", sync_to_thread=False),
            },
        )
        schema = generate_schema_for_handler(h)
        props = set(schema.get("properties", {}))
        assert "limit" in props
        assert "leaked_pos" not in props
        assert "leaked_kw" not in props


class _DefsInner(msgspec.Struct):
    x: "int"


class _DefsOuter(msgspec.Struct):
    inner: "_DefsInner"


class _DefsPydanticInner(BaseModel):
    y: "str"


class _DefsPydanticOuter(BaseModel):
    inner: "_DefsPydanticInner"


def test_nested_model_definitions_are_hoisted_to_the_tool_schema_root() -> "None":
    """``$ref``s inside nested model schemas resolve against the tool schema's root ``$defs``."""
    from litestar import post

    @post("/defs", opt={"mcp_tool": "defs"})
    async def defs(data: "JSONBody[_DefsOuter]", items: "FromQuery[list[_DefsPydanticOuter]]") -> "None": ...

    schema = generate_schema_for_handler(defs)

    assert schema["properties"]["data"] == {"$ref": "#/$defs/_DefsOuter"}
    assert set(schema["$defs"]) == {"_DefsOuter", "_DefsInner", "_DefsPydanticInner"}
    assert schema["$defs"]["_DefsOuter"]["properties"]["inner"] == {"$ref": "#/$defs/_DefsInner"}
    assert "$defs" not in schema["properties"]["data"]
    assert schema["properties"]["items"]["items"]["properties"]["inner"] == {"$ref": "#/$defs/_DefsPydanticInner"}


def test_conflicting_nested_definition_names_are_renamed() -> "None":
    """Two different models sharing a name keep separate, correctly referenced definitions."""
    from litestar import post

    first = msgspec.defstruct("Shared", [("a", int)])
    second = msgspec.defstruct("Shared", [("b", str)])

    @post("/clash", opt={"mcp_tool": "clash"})
    async def clash(one: "first", two: "second") -> "None":  # type: ignore[valid-type]
        ...

    clash.fn.__annotations__.update({"one": first, "two": second})
    schema = generate_schema_for_handler(clash)

    one_ref = schema["properties"]["one"]["$ref"].removeprefix("#/$defs/")
    two_ref = schema["properties"]["two"]["$ref"].removeprefix("#/$defs/")
    assert one_ref != two_ref
    assert set(schema["$defs"][one_ref]["properties"]) == {"a"}
    assert set(schema["$defs"][two_ref]["properties"]) == {"b"}


def test_attrs_class_parameter_is_described_with_required_fields() -> "None":
    """An attrs class maps to its fields, and a field without a default is required."""
    import attrs

    @attrs.define
    class Settings:
        name: "str"
        retries: "int" = 3

    schema = type_to_json_schema(Settings)

    assert schema["properties"] == {"name": {"type": "string"}, "retries": {"type": "integer"}}
    assert schema["required"] == ["name"]


def test_iter_mcp_header_fields_resolves_hoisted_defs_and_optional_refs() -> "None":
    """iter_mcp_header_fields resolves $ref into $defs and anyOf branches."""
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "body": {"$ref": "#/$defs/BodyPayload"},
            "optional_filter": {
                "anyOf": [
                    {"$ref": "#/$defs/FilterPayload"},
                    {"type": "null"},
                ]
            },
            "dangling": {"$ref": "#/$defs/Missing"},
        },
        "$defs": {
            "BodyPayload": {
                "type": "object",
                "properties": {
                    "workspace_id": {"type": "string", "x-mcp-header": "X-Workspace-Id"},
                    "self_ref": {"$ref": "#/$defs/BodyPayload"},
                },
            },
            "FilterPayload": {
                "type": "object",
                "properties": {
                    "region": {"type": "string", "x-mcp-header": "X-Region"},
                },
            },
        },
    }
    extracted = [(path, header) for path, header, _ in iter_mcp_header_fields(schema)]
    assert extracted == [
        (("body", "workspace_id"), "X-Workspace-Id"),
        (("optional_filter", "region"), "X-Region"),
    ]
    assert list(iter_mcp_header_fields(schema)) == [
        (("body", "workspace_id"), "X-Workspace-Id", {"type": "string", "x-mcp-header": "X-Workspace-Id"}),
        (("optional_filter", "region"), "X-Region", {"type": "string", "x-mcp-header": "X-Region"}),
    ]


@pytest.mark.parametrize(
    "converter",
    [typed_dict_to_json_schema, type_to_json_schema, type_to_output_schema],
    ids=["typed_dict_converter", "type_to_json_schema", "type_to_output_schema"],
)
@pytest.mark.parametrize(
    ("td_type", "expected_props", "expected_required"),
    [
        (
            InheritedStdTypedDict,
            {
                "id": {"type": "string"},
                "note": {"type": "string", "description": "field note"},
                "count": {"type": "integer"},
            },
            {"id", "note"},
        ),
        (
            StdOutputTypedDict,
            {
                "id": {"type": "string"},
                "count": {"type": "integer"},
                "version": {"type": "integer"},
                "note": {"type": "string", "description": "field note"},
            },
            {"id", "version", "note"},
        ),
        (
            ExtOutputTypedDict,
            {
                "id": {"type": "string"},
                "count": {"type": "integer", "description": "optional count"},
                "version": {"type": "integer"},
                "note": {"type": "string", "description": "meta note"},
            },
            {"id", "version", "note"},
        ),
        (
            PartialStdTypedDict,
            {
                "id": {"type": "string"},
                "tag": {"type": "string"},
                "revision": {"type": "integer"},
            },
            {"id"},
        ),
        (
            PartialExtTypedDict,
            {
                "id": {"type": "string", "description": "required id"},
                "tag": {"type": "string"},
            },
            {"id"},
        ),
    ],
    ids=[
        "typing_class_inheritance",
        "typing_total",
        "typing_ext_total",
        "typing_partial",
        "typing_ext_partial",
    ],
)
def test_typed_dict_required_and_optional_schema_generation(
    converter: Any,
    td_type: Any,
    expected_props: dict[str, Any],
    expected_required: set[str],
) -> None:
    schema = converter(td_type)
    assert schema is not None
    assert schema["type"] == "object"
    assert schema["properties"] == expected_props
    assert set(schema.get("required", [])) == expected_required


def test_typed_dict_converter_returns_empty_for_non_typed_dict() -> None:
    assert typed_dict_to_json_schema(dict) == {}
    assert typed_dict_to_json_schema(Outer) == {}
    assert typed_dict_to_json_schema(int) == {}


def test_none_and_none_type_schema_handling() -> None:
    assert union_type_to_json_schema(type(None)) == {"type": "null"}
    assert type_to_json_schema(type(None)) == {"type": "null"}
    legacy_none_schema = type_to_json_schema(None)
    assert legacy_none_schema["type"] == "object"
    assert type_to_output_schema(None) is None
    assert type_to_output_schema(type(None)) is None


@pytest.mark.parametrize(
    ("model_type", "expected_props", "expected_required", "expected_defs"),
    [
        (
            CamelOutput,
            {"firstName": {"type": "string"}, "itemCount": {"type": "integer", "default": 0}},
            ["firstName"],
            set(),
        ),
        (
            Outer,
            {"inner": {"$ref": "#/$defs/Inner"}},
            ["inner"],
            {"Inner"},
        ),
        (
            RecursiveNode,
            {
                "value": {"type": "integer"},
                "next": {"anyOf": [{"$ref": "#/$defs/RecursiveNode"}, {"type": "null"}], "default": None},
            },
            ["value"],
            {"RecursiveNode"},
        ),
    ],
    ids=["camel_rename", "nested_struct_prunes_root", "self_recursive_keeps_root"],
)
def test_msgspec_struct_root_ref_unwrapping(
    model_type: Any,
    expected_props: dict[str, Any],
    expected_required: list[str],
    expected_defs: set[str],
) -> None:
    schema = type_to_output_schema(model_type)
    assert schema is not None
    assert schema["type"] == "object"
    assert "$ref" not in schema
    assert schema["properties"] == expected_props
    assert schema["required"] == expected_required
    if expected_defs:
        assert set(schema["$defs"]) == expected_defs
    else:
        assert "$defs" not in schema


@pytest.mark.parametrize(
    ("raw_schema", "expected_type_present"),
    [
        ({"$ref": "#/$defs/Missing", "$defs": {}}, False),
        ({"$ref": "#/$defs/A", "$defs": {"A": {"$ref": "#/$defs/B"}, "B": {"$ref": "#/$defs/A"}}}, False),
        ({"$ref": "#/$defs/NotMap", "$defs": {"NotMap": "invalid"}}, False),
        (
            {
                "$ref": "#/$defs/Root",
                "title": "ExplicitTitle",
                "$defs": {
                    "Root": {"type": "object", "title": "InnerTitle", "properties": {"c": {"$ref": "#/$defs/Child"}}},
                    "Child": {"type": "object", "properties": {"id": {"type": "integer"}}},
                    "Unused": {"type": "object", "properties": {"z": {"type": "string"}}},
                },
            },
            True,
        ),
    ],
    ids=["dangling_ref", "cyclic_ref", "non_mapping_target", "outer_title_and_unused_pruned"],
)
def test_unwrap_root_object_schema_edge_cases(
    raw_schema: dict[str, Any],
    expected_type_present: bool,
) -> None:
    unwrapped = unwrap_root_object_schema(raw_schema)
    if expected_type_present:
        assert unwrapped["type"] == "object"
        assert unwrapped["title"] == "ExplicitTitle"
        assert set(unwrapped["$defs"]) == {"Child"}
    else:
        assert unwrapped.get("type") != "object"


def test_unwrap_and_cached_output_schema_do_not_mutate_shared_defs() -> None:
    original: dict[str, Any] = {
        "$ref": "#/$defs/OuterBox",
        "$defs": {
            "OuterBox": {"type": "object", "properties": {"item": {"$ref": "#/$defs/InnerBox"}}},
            "InnerBox": {"type": "object", "properties": {"n": {"type": "integer"}}},
        },
    }
    snapshot = copy.deepcopy(original)

    unwrapped = unwrap_root_object_schema(original)
    unwrapped["properties"]["extra"] = {"type": "string"}
    unwrapped["$defs"]["InnerBox"]["properties"]["mutated"] = {"type": "boolean"}
    assert original == snapshot

    @get("/cached-out", sync_to_thread=False)
    def cached_out() -> Outer:
        return Outer(inner=Inner(x=1))

    _, mounted = create_app_with_handler(cached_out.fn, "/cached-out")
    first = copy.deepcopy(cached_output_schema_for_handler(mounted))
    assert first is not None
    first["$defs"]["Inner"]["properties"]["tampered"] = {"type": "string"}
    second = cached_output_schema_for_handler(mounted)
    assert second is not None
    assert "tampered" not in second["$defs"]["Inner"]["properties"]


def test_generate_output_schema_preserves_annotated_metadata_and_signature_namespace() -> None:
    class LocalStruct(msgspec.Struct, rename="camel"):
        local_id: str

    def param_annotated() -> Annotated[Outer, QueryParameter(description="outer desc", title="ParamTitle")]:
        return Outer(inner=Inner(x=1))

    def meta_annotated() -> Annotated[
        Outer,
        msgspec.Meta(title="CustomOuter", description="meta desc", extra_json_schema={"x-domain": "billing"}),
    ]:
        return Outer(inner=Inner(x=2))

    def forward_ref_fn() -> "LocalStruct":
        return LocalStruct(local_id="x")

    _, mounted_param = create_app_with_handler(param_annotated, "/out-param")
    _, mounted_meta = create_app_with_handler(meta_annotated, "/out-meta")
    _, mounted_fwd = create_app_with_handler(
        forward_ref_fn,
        "/out-fwd",
        signature_namespace={"LocalStruct": LocalStruct},
    )
    unmounted_fwd = post("/out-fwd-raw", signature_namespace={"LocalStruct": LocalStruct}, sync_to_thread=False)(
        forward_ref_fn
    )

    param_schema = generate_output_schema_for_handler(mounted_param)
    assert param_schema is not None
    assert param_schema["type"] == "object"
    assert param_schema["description"] == "outer desc"
    assert param_schema["title"] == "ParamTitle"
    assert set(param_schema["$defs"]) == {"Inner"}

    meta_schema = generate_output_schema_for_handler(mounted_meta)
    assert meta_schema is not None
    assert meta_schema["type"] == "object"
    assert meta_schema["title"] == "CustomOuter"
    assert meta_schema["description"] == "meta desc"
    assert meta_schema["x-domain"] == "billing"
    assert set(meta_schema["$defs"]) == {"Inner"}

    mounted_fwd_schema = generate_output_schema_for_handler(mounted_fwd)
    unmounted_fwd_schema = generate_output_schema_for_handler(unmounted_fwd)
    assert mounted_fwd_schema is not None
    assert mounted_fwd_schema["type"] == "object"
    assert mounted_fwd_schema["properties"] == {"localId": {"type": "string"}}
    assert unmounted_fwd_schema == mounted_fwd_schema


@pytest.mark.parametrize(
    "annotation",
    [
        str,
        int,
        bool,
        bytes,
        list[str],
        set[int],
        tuple[int, str],
        Color,
        Literal["alpha", "beta"],
        Any,
        object,
        UnknownReturnObject,
        Response,
        Response[dict[str, Any]],
        MCPToolResult,
        MCPBlobResource,
        MCPResourceLink,
        MCPInputRequiredResult,
        Outer | None,
        cast("Any", Annotated[Outer, QueryParameter(description="x")]) | None,
        Annotated[Outer | None, QueryParameter(description="y")],
        Outer | Inner,
    ],
    ids=[
        "str",
        "int",
        "bool",
        "bytes",
        "list",
        "set",
        "tuple",
        "enum",
        "literal",
        "any",
        "object",
        "custom_class",
        "bare_response",
        "typed_response",
        "mcp_tool_result",
        "mcp_blob_resource",
        "mcp_resource_link",
        "mcp_input_required",
        "optional_struct",
        "optional_annotated_struct",
        "annotated_optional_struct",
        "multi_object_union",
    ],
)
def test_type_to_output_schema_rejects_non_object_and_wrapper_returns(annotation: Any) -> None:
    assert type_to_output_schema(annotation) is None


@pytest.mark.parametrize(
    ("annotation", "expected_type", "expected_desc"),
    [
        (dict, "object", None),
        (dict[str, int], "object", None),
        (UserModel, "object", None),
        (Filter, "object", "Filter dataclass with a meaningful docstring."),
        (MCPInputRequiredResult | Outer, "object", None),
        (Annotated[MCPInputRequiredResult | Outer, QueryParameter(description="mrtr desc")], "object", "mrtr desc"),
    ],
    ids=["bare_dict", "typed_dict_generic", "pydantic_model", "dataclass", "mrtr_union", "annotated_mrtr_union"],
)
def test_type_to_output_schema_accepts_objects_and_mrtr_unions(
    annotation: Any,
    expected_type: str,
    expected_desc: str | None,
) -> None:
    schema = type_to_output_schema(annotation)
    assert schema is not None
    assert schema["type"] == expected_type
    if expected_desc is not None:
        assert schema["description"] == expected_desc


@dataclass
class _RecursiveTree:
    label: str
    children: "list[_RecursiveTree]"


@dataclass
class _MutualLeft:
    name: str
    right: "_MutualRight | None" = None


@dataclass
class _MutualRight:
    score: int
    left: "_MutualLeft | None" = None


class _RecursiveTypedNode(typing_extensions.TypedDict):
    key: str
    next_node: "typing_extensions.NotRequired[_RecursiveTypedNode]"


@pytest.mark.parametrize(
    ("target_type", "expected_def_name", "expected_prop"),
    [
        (_RecursiveTree, "RecursiveTree", "label"),
        (_MutualLeft, "MutualLeft", "name"),
        (_RecursiveTypedNode, "RecursiveTypedNode", "key"),
    ],
    ids=["self_dataclass", "mutual_dataclass", "self_typeddict"],
)
def test_recursive_structured_types_emit_ref_and_defs_without_recursion_error(
    target_type: Any,
    expected_def_name: str,
    expected_prop: str,
) -> None:
    """Verify recursive dataclasses and TypedDicts synthesize cycle-safe `$defs` schemas."""
    schema = type_to_json_schema(target_type)
    assert schema["type"] == "object"
    assert expected_prop in schema["properties"]
    assert expected_def_name in schema["$defs"]

    out_schema = type_to_output_schema(target_type)
    assert out_schema is not None
    assert out_schema["type"] == "object"
    assert expected_def_name in out_schema["$defs"]

    def _tree_handler(node: Any) -> Any:
        return node

    _tree_handler.__annotations__ = {"node": cast("Any", FromQuery)[target_type], "return": target_type}
    _, route_handler = create_app_with_handler(_tree_handler, method="POST")
    handler_schema = generate_schema_for_handler(route_handler)
    assert "node" in handler_schema["properties"]
    assert expected_def_name in handler_schema["$defs"]


def test_iter_mcp_header_fields_diamond_defs_and_scalar_ref() -> None:
    """Diamond $defs graphs terminate fast via memoization and scalar $ref headers are detected."""
    defs: dict[str, Any] = {"D0": {"type": "string"}}
    for level in range(1, 26):
        prev = f"#/$defs/D{level - 1}"
        defs[f"D{level}"] = {"type": "object", "properties": {"a": {"$ref": prev}, "b": {"$ref": prev}}}
    diamond = {"type": "object", "properties": {"root": {"$ref": "#/$defs/D25"}}, "$defs": defs}
    started = time.monotonic()
    assert iter_mcp_header_fields(diamond) == []
    assert time.monotonic() - started < 1.0

    scalar_ref_schema: dict[str, Any] = {
        "$defs": {"TenantHdr": {"type": ["string", "null"], "x-mcp-header": "X-Tenant"}},
        "properties": {"tenant": {"$ref": "#/$defs/TenantHdr"}},
    }
    found = [(p, h) for p, h, _ in iter_mcp_header_fields(scalar_ref_schema)]
    assert found == [(("tenant",), "X-Tenant")]
    validate_mcp_header_schema(scalar_ref_schema)

    existing_defs: dict[str, Any] = {"A": {"type": "string"}}
    node: dict[str, Any] = {
        "$defs": {"A": {"type": "integer"}, "A2": {"type": "boolean"}},
        "properties": {"x": {"$ref": "#/$defs/A"}, "y": {"$ref": "#/$defs/A2"}},
    }
    hoist_definitions(node, existing_defs)
    assert node["properties"]["x"]["$ref"] != node["properties"]["y"]["$ref"]
    assert len(existing_defs) == 3

    class EmptyEnum(enum.Enum):
        pass

    assert type_to_json_schema(EmptyEnum) == {"enum": []}
