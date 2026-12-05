"""Cached schema serializer delegating to Litestar's native encoder pipeline.

Type-keyed pipeline: the first ``schema_dump`` call for a given
``(type, exclude_unset, type_encoders)`` triple builds a dispatch function
once and caches it. Subsequent calls reuse the cached
`SchemaSerializer` instead of rebuilding per value.

Each dumper routes through `litestar.serialization.get_serializer` +
`msgspec.json.Encoder` — the same pipeline Litestar's ASGI response
path uses. That means:

- ``msgspec.Struct`` with ``rename="camel"`` emits ``{"fooBar": ...}`` (the
  wire-correct keys msgspec's native encoder produces).
- ``@dataclass``, ``pydantic.BaseModel``, ``@attrs.define``, ``datetime``,
  ``UUID``, ``Decimal``, ``Path``, and anything else Litestar's default
  serializer knows, just works.
- Custom types register once via ``type_encoders={MyType: fn}`` on the route
  decorator; the map is threaded through `schema_dump` via the
  ``type_encoders=`` kwarg and picked up by ``get_serializer``. Exactly the
  same registration path HTTP dispatch honors.

msgspec's encoder unconditionally filters ``UNSET`` values at the wire level.
``exclude_unset=False`` is accepted for back-compat but is effectively a
no-op for ``Struct`` types — the wire bytes never carry ``UNSET``. Pydantic's
``model_dump(exclude_unset=...)`` semantics ARE honored before encoding.

Encoder maps are cached by their contents, so a map whose keys or values are
unhashable builds a fresh, uncached pipeline on each call.
"""

from threading import RLock
from typing import TYPE_CHECKING, Any, Literal, TypeAlias, TypeVar, cast, overload

import msgspec
from litestar.serialization import (
    decode_json as _litestar_decode_json,
)
from litestar.serialization import (
    encode_json as _litestar_encode_json,
)
from litestar.serialization import (
    get_serializer,
)
from litestar.serialization.msgspec_hooks import DEFAULT_TYPE_ENCODERS
from litestar.types import Empty, EmptyType, TypeDecodersSequence, TypeEncodersMap

from litestar_mcp.core._typing import PYDANTIC_INSTALLED, BaseModel

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

__all__ = (
    "DEFAULT_TYPE_ENCODERS",
    "SchemaSerializer",
    "TypeEncodersMap",
    "decode_json",
    "encode_json",
    "format_json",
    "from_json",
    "get_collection_serializer",
    "reset_serializer_cache",
    "schema_dump",
    "serialize_collection",
    "to_json",
)


_T = TypeVar("_T")
_SerializerKey: TypeAlias = "tuple[type[Any] | None, bool, frozenset[tuple[Any, Any]] | None]"
_PRIMITIVE_TYPES: "tuple[type[Any], ...]" = (str, bytes, int, float, bool)
_SERIALIZER_LOCK: "RLock" = RLock()
_MAX_SERIALIZER_CACHE_SIZE = 1024
_SCHEMA_SERIALIZERS: "dict[_SerializerKey, SchemaSerializer]" = {}


def encode_json(
    value: "Any",
    serializer: "Callable[[Any], Any] | None" = None,
) -> "bytes":
    """Encode a Python value into UTF-8 JSON bytes using Litestar's native serializer.

    Args:
        value: Value to encode.
        serializer: Optional encoder hook override.

    Returns:
        UTF-8 encoded JSON bytes.
    """
    return _litestar_encode_json(value, serializer=serializer)


@overload
def decode_json(
    value: "str | bytes",
    target_type: "EmptyType" = ...,
    type_decoders: "TypeDecodersSequence | None" = ...,
    strict: "bool" = ...,
) -> "Any": ...


@overload
def decode_json(
    value: "str | bytes",
    target_type: "type[_T]",
    type_decoders: "TypeDecodersSequence | None" = ...,
    strict: "bool" = ...,
) -> "_T": ...


def decode_json(
    value: "str | bytes",
    target_type: "type[_T] | EmptyType" = Empty,
    type_decoders: "TypeDecodersSequence | None" = None,
    strict: "bool" = True,
) -> "Any":
    """Decode a JSON string or bytes payload using Litestar's native decoder.

    Args:
        value: JSON string or bytes to decode.
        target_type: Optional target type for structured decoding.
        type_decoders: Optional sequence of custom type decoder pairs.
        strict: Whether to enforce strict type coercion during decoding.

    Returns:
        Decoded Python value or typed instance.
    """
    if target_type is Empty:
        return _litestar_decode_json(
            value,
            type_decoders=type_decoders,
            strict=strict,
        )
    return _litestar_decode_json(
        value,
        target_type=cast("type[Any]", target_type),
        type_decoders=type_decoders,
        strict=strict,
    )


@overload
def from_json(
    value: "str | bytes",
    target_type: "EmptyType" = ...,
    type_decoders: "TypeDecodersSequence | None" = ...,
    strict: "bool" = ...,
) -> "Any": ...


@overload
def from_json(
    value: "str | bytes",
    target_type: "type[_T]",
    type_decoders: "TypeDecodersSequence | None" = ...,
    strict: "bool" = ...,
) -> "_T": ...


def from_json(
    value: "str | bytes",
    target_type: "type[_T] | EmptyType" = Empty,
    type_decoders: "TypeDecodersSequence | None" = None,
    strict: "bool" = True,
) -> "Any":
    """Decode a JSON string or bytes payload using Litestar's native decoder.

    Args:
        value: JSON string or bytes to decode.
        target_type: Optional target type for structured decoding.
        type_decoders: Optional sequence of custom type decoder pairs.
        strict: Whether to enforce strict type coercion during decoding.

    Returns:
        Decoded Python value or typed instance.
    """
    return decode_json(
        value,
        target_type=cast("Any", target_type),
        type_decoders=type_decoders,
        strict=strict,
    )


@overload
def to_json(
    data: "Any",
    *,
    as_bytes: "Literal[False]" = ...,
    type_encoders: "TypeEncodersMap | None" = ...,
) -> "str": ...


@overload
def to_json(
    data: "Any",
    *,
    as_bytes: "Literal[True]",
    type_encoders: "TypeEncodersMap | None" = ...,
) -> "bytes": ...


def to_json(
    data: "Any",
    *,
    as_bytes: "bool" = False,
    type_encoders: "TypeEncodersMap | None" = None,
) -> "str | bytes":
    """Encode data using Litestar's native JSON serializer with optional type encoders.

    Args:
        data: Value to encode.
        as_bytes: Return bytes instead of UTF-8 text.
        type_encoders: Optional custom type encoders map from route handler or app.

    Returns:
        JSON bytes or text.

    Raises:
        SerializationException: If data cannot be encoded.
    """
    serializer = get_serializer(type_encoders) if type_encoders else None
    encoded = encode_json(data, serializer=serializer)
    return encoded if as_bytes else encoded.decode("utf-8")


def format_json(
    data: "Any",
    *,
    indent: "int" = 2,
    type_encoders: "TypeEncodersMap | None" = None,
) -> "str":
    """Format data as pretty-printed JSON using Litestar's native serializer and msgspec."""
    serializer = get_serializer(type_encoders) if type_encoders else None
    encoded = encode_json(data, serializer=serializer)
    return msgspec.json.format(encoded, indent=indent).decode("utf-8")


def schema_dump(
    data: "Any",
    *,
    exclude_unset: "bool" = True,
    type_encoders: "Mapping[Any, Callable[[Any], Any]] | None" = None,
) -> "Any":
    """Dump ``data`` to a JSON-friendly form via the cached native-encoder pipeline.

    - Primitives and ``None`` pass through unchanged.
    - Dicts pass through unchanged.
    - Every schema model (msgspec, dataclass, pydantic, attrs, anything
      Litestar's default serializer knows) routes through
      `litestar.serialization.get_serializer` + `msgspec.json.Encoder`.
    - Custom types: register once via ``type_encoders={MyType: fn}`` on the
      route and pass the same map here (or let the executor do it for you on
      the tool-call hot path, which already uses ``handler.to_response``).

    Args:
        data: Value to dump.
        exclude_unset: Whether to strip unset sentinels. msgspec's encoder
            filters ``UNSET`` unconditionally at the wire level; the flag is
            honored explicitly for pydantic via ``model_dump(exclude_unset=...)``.
        type_encoders: Optional custom-type encoder map.

    Returns:
        A ``dict`` / ``list`` / primitive, whatever the native encoder emits.
    """
    if data is None or isinstance(data, dict):
        return data
    if isinstance(data, _PRIMITIVE_TYPES):
        return data
    return get_collection_serializer(
        data,
        exclude_unset=exclude_unset,
        type_encoders=type_encoders,
    ).dump_one(data)


def serialize_collection(
    items: "Iterable[Any]",
    *,
    exclude_unset: "bool" = True,
    type_encoders: "Mapping[Any, Callable[[Any], Any]] | None" = None,
) -> "list[Any]":
    """Serialize an iterable of heterogeneous items.

    Primitives and ``None`` pass through unchanged. Other items dispatch via
    `get_collection_serializer`; a local cache reuses pipelines across
    items within the iteration to avoid repeated global-lock acquisitions.

    Args:
        items: Heterogeneous iterable.
        exclude_unset: Forwarded to each per-type pipeline.
        type_encoders: Forwarded to each per-type pipeline.

    Returns:
        A list where each non-primitive item has been dumped.
    """
    serialized: list[Any] = []
    local_cache: dict[type[Any], SchemaSerializer] = {}
    encoders_key = _hash_type_encoders(type_encoders)
    for item in items:
        if isinstance(item, _PRIMITIVE_TYPES) or item is None or isinstance(item, dict):
            serialized.append(item)
            continue
        item_type = type(item)
        if encoders_key is _UNHASHABLE_ENCODERS:
            pipeline = SchemaSerializer(None, _build_dump_function(item, exclude_unset, type_encoders))
        else:
            cached_pipeline = local_cache.get(item_type)
            if cached_pipeline is None:
                cached_pipeline = _get_or_create_serializer(
                    item,
                    (item_type, exclude_unset, cast("frozenset[tuple[Any, Any]] | None", encoders_key)),
                    exclude_unset,
                    type_encoders,
                )
                local_cache[item_type] = cached_pipeline
            pipeline = cached_pipeline
        serialized.append(pipeline.dump_one(item))
    return serialized


def get_collection_serializer(
    sample: "Any",
    *,
    exclude_unset: "bool" = True,
    type_encoders: "Mapping[Any, Callable[[Any], Any]] | None" = None,
) -> "SchemaSerializer":
    """Return (and cache) a `SchemaSerializer` for ``sample``'s type.

    The cache key is ``(type(sample), exclude_unset, type_encoders items)`` —
    ``dict`` and ``None`` share a ``(None, ...)`` type component so pass-through
    inputs don't bloat the cache. Distinct encoder maps cache separately.

    Args:
        sample: Representative value used to pick the dispatch function.
        exclude_unset: Whether to strip ``UNSET``/unset values. msgspec's
            encoder always filters ``UNSET`` at the wire level; honored
            explicitly for pydantic models via ``model_dump(exclude_unset=...)``.
        type_encoders: Optional custom-type encoder map (``{MyType: fn}``).
            Threaded through `litestar.serialization.get_serializer` so
            the dumper honors the same custom types an HTTP route would.

    Returns:
        A cached pipeline that emits JSON-friendly data for each item.
    """
    key = _make_serializer_key(sample, exclude_unset, type_encoders)
    if key is None:
        return SchemaSerializer(None, _build_dump_function(sample, exclude_unset, type_encoders))
    return _get_or_create_serializer(sample, key, exclude_unset, type_encoders)


class SchemaSerializer:
    """Dispatch wrapper cached per ``(type, exclude_unset, encoder map)``."""

    __slots__ = ("_dump", "_key")

    def __init__(
        self,
        key: "_SerializerKey | None",
        dump: "Callable[[Any], Any]",
    ) -> "None":
        """Initialize the wrapper.

        Args:
            key: ``(type, exclude_unset, encoder map)`` cache key, or ``None``
                for an uncached pipeline.
            dump: Pre-built dumper closure for items of that type.
        """
        self._key = key
        self._dump = dump

    @property
    def key(self) -> "_SerializerKey | None":
        """The cache key this pipeline was built for, or ``None`` if uncached."""
        return self._key

    def dump_one(self, item: "Any") -> "Any":
        """Serialize a single item using the cached dispatcher."""
        return self._dump(item)

    def dump_many(self, items: "Iterable[Any]") -> "list[Any]":
        """Serialize each item in ``items`` using the cached dispatcher."""
        return [self._dump(item) for item in items]


def reset_serializer_cache() -> "None":
    """Clear the global serializer cache.

    Useful in tests that mutate type metadata or long-running processes
    reloading modules at runtime.
    """
    with _SERIALIZER_LOCK:
        _SCHEMA_SERIALIZERS.clear()


def _dump_identity_dict(value: "Any") -> "dict[str, Any]":
    """Pass-through for ``dict``/``None`` inputs."""
    return cast("dict[str, Any]", value)


_UNHASHABLE_ENCODERS: "object" = object()


def _hash_type_encoders(
    type_encoders: "Mapping[Any, Callable[[Any], Any]] | None",
) -> "frozenset[tuple[Any, Any]] | object | None":
    if not type_encoders:
        return None
    try:
        return frozenset(type_encoders.items())
    except TypeError:
        return _UNHASHABLE_ENCODERS


def _get_or_create_serializer(
    sample: "Any",
    key: "_SerializerKey",
    exclude_unset: "bool",
    type_encoders: "Mapping[Any, Callable[[Any], Any]] | None",
) -> "SchemaSerializer":
    with _SERIALIZER_LOCK:
        pipeline = _SCHEMA_SERIALIZERS.get(key)
        if pipeline is not None:
            _SCHEMA_SERIALIZERS[key] = _SCHEMA_SERIALIZERS.pop(key)
            return pipeline
        dump = _build_dump_function(sample, exclude_unset, type_encoders)
        pipeline = SchemaSerializer(key, dump)
        if len(_SCHEMA_SERIALIZERS) >= _MAX_SERIALIZER_CACHE_SIZE:
            _SCHEMA_SERIALIZERS.pop(next(iter(_SCHEMA_SERIALIZERS)))
        _SCHEMA_SERIALIZERS[key] = pipeline
        return pipeline


def _make_serializer_key(
    sample: "Any",
    exclude_unset: "bool",
    type_encoders: "Mapping[Any, Callable[[Any], Any]] | None",
) -> "_SerializerKey | None":
    """Return the cache key, or ``None`` when the encoder map is not hashable."""
    encoders_key = _hash_type_encoders(type_encoders)
    if encoders_key is _UNHASHABLE_ENCODERS:
        return None
    sample_type = None if sample is None or isinstance(sample, dict) else type(sample)
    return (sample_type, exclude_unset, cast("frozenset[tuple[Any, Any]] | None", encoders_key))


def _build_dump_function(
    sample: "Any",
    exclude_unset: "bool",
    type_encoders: "Mapping[Any, Callable[[Any], Any]] | None",
) -> "Callable[[Any], Any]":
    """Pick the dumper for ``sample``'s type, frozen at cache time."""
    if sample is None or isinstance(sample, dict):
        return _dump_identity_dict

    encoders = dict(type_encoders) if type_encoders else None
    serializer = get_serializer(encoders) if encoders else get_serializer()
    encoder = msgspec.json.Encoder(enc_hook=serializer)

    if PYDANTIC_INSTALLED and isinstance(sample, BaseModel):

        def _dump_pydantic(value: "Any") -> "Any":
            """Dump Pydantic model with exclude_unset semantics preserved.

            Pydantic's exclude_unset semantics are user-facing and worth
            preserving — pre-filter via model_dump before JSON roundtrip so
            the encoder sees a plain dict.
            """
            return msgspec.json.decode(encoder.encode(value.model_dump(exclude_unset=exclude_unset)))

        return _dump_pydantic

    def _dump_native(value: "Any") -> "Any":
        return msgspec.json.decode(encoder.encode(value))

    return _dump_native
