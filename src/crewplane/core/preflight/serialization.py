from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from itertools import chain
from pathlib import Path

from pydantic import BaseModel

from crewplane.architecture.contracts import JsonValue
from crewplane.core.memory.sections import MarkdownSection

_PRETTY_JSON = json.JSONEncoder(
    allow_nan=False, ensure_ascii=False, indent=2, sort_keys=True
)


def to_json_safe(value: object) -> JsonValue:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=True)
    if isinstance(value, Path):
        return value.as_posix()
    if isinstance(value, tuple):
        return [to_json_safe(item) for item in value]
    if isinstance(value, list):
        return [to_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): to_json_safe(item) for key, item in value.items()}
    if value is None or isinstance(value, str | int | float | bool):
        return value
    raise TypeError(f"Value of type {type(value).__name__} is not JSON serializable.")


def canonical_json(value: object) -> str:
    """Return deterministic JSON for signing and persisted preflight artifacts."""

    return json.dumps(
        to_json_safe(value),
        allow_nan=False,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def canonical_json_bytes(value: object) -> bytes:
    """Return deterministic UTF-8 JSON bytes for signing or persistence."""

    return canonical_json(value).encode("utf-8")


def pretty_sorted_json_bytes(value: object) -> bytes:
    return (pretty_sorted_json(value) + "\n").encode("utf-8")


def pretty_sorted_json(value: object) -> str:
    return _PRETTY_JSON.encode(to_json_safe(value))


class JsonSizeLimitExceeded(ValueError):
    """The encoded JSON exceeds its byte budget."""


def pretty_sorted_json_chunks(value: BaseModel, max_bytes: int) -> Iterator[bytes]:
    """Stream a plan model with plain fields and JSON-compatible values."""
    remaining = max_bytes

    def encode(value: object, depth: int) -> Iterator[bytes]:
        # Pydantic's model_dump recursively constructs the entire JSON tree.
        if isinstance(value, BaseModel):
            model = value
            value = {
                name: item
                for name, field in type(model).model_fields.items()
                if not field.exclude and (item := getattr(model, name)) is not None
            }
            if isinstance(model, MarkdownSection):
                value = model.omit_empty_fields(value)

        entries: Iterable[tuple[str | None, object]]
        if isinstance(value, dict):
            if len(value) > remaining:
                raise JsonSizeLimitExceeded
            opening, closing = b"{", b"}"
            entries = ((key, value[key]) for key in sorted(value))
        elif isinstance(value, list | tuple):
            opening, closing = b"[", b"]"
            entries = ((None, item) for item in value)
        else:
            if isinstance(value, str):
                if len(value) + 2 > remaining:
                    raise JsonSizeLimitExceeded
                yield from _json_string_chunks(value)
            else:
                yield _PRETTY_JSON.encode(value).encode("utf-8")
            return

        yield opening
        indent = b"  " * depth
        for index, (key, item) in enumerate(entries):
            if index:
                yield b","
            yield b"\n" + indent + b"  "
            if key is not None:
                yield from encode(key, depth + 1)
                yield b": "
            yield from encode(item, depth + 1)
        if value:
            yield b"\n" + indent
        yield closing

    for chunk in chain(encode(value, 0), (b"\n",)):
        remaining -= len(chunk)
        if remaining < 0:
            raise JsonSizeLimitExceeded
        yield chunk


def _json_string_chunks(value: str) -> Iterator[bytes]:
    # Escape bounded slices so heavy escaping cannot allocate the entire string.
    slice_chars = 4096
    if len(value) <= slice_chars:
        yield _PRETTY_JSON.encode(value).encode("utf-8")
        return
    yield b'"'
    for start in range(0, len(value), slice_chars):
        yield _PRETTY_JSON.encode(value[start : start + slice_chars])[1:-1].encode(
            "utf-8"
        )
    yield b'"'
