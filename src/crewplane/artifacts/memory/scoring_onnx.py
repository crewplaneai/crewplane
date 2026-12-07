"""Validate every indirect ONNX tensor read without loading external weights."""

from math import prod
from typing import Any


def validate_external_tensors(graph: Any, weights_size: int) -> None:
    pending = [graph]
    while pending:
        message = pending.pop()
        if message.DESCRIPTOR.full_name == "onnx.TensorProto":
            _validate_tensor(message, weights_size)
        for field, value in message.ListFields():
            if field.type == field.TYPE_MESSAGE:
                pending.extend(value if field.is_repeated else [value])


def _validate_tensor(tensor: Any, weights_size: int) -> None:
    if tensor.data_location != 1:
        if tensor.external_data:
            raise ValueError("ONNX tensor has inconsistent external data metadata.")
        return
    entries = {item.key: item.value for item in tensor.external_data}
    if len(entries) != len(tensor.external_data) or set(entries) != {
        "location",
        "offset",
        "length",
    }:
        raise ValueError(
            "ONNX external data requires unique location, offset and length."
        )
    if entries["location"] != "model.onnx_data":
        raise ValueError("ONNX external data references an unsafe or unpinned asset.")
    for name in ("offset", "length"):
        value = entries[name]
        if not value.isascii() or not value.isdecimal() or str(int(value)) != value:
            raise ValueError("ONNX external data range must use canonical integers.")
    offset, length = int(entries["offset"]), int(entries["length"])
    width = {1: 4, 7: 8}.get(tensor.data_type)
    if (
        tensor.raw_data
        or width is None
        or any(dimension <= 0 for dimension in tensor.dims)
        or length <= 0
        or offset + length > weights_size
        or prod(tensor.dims) * width != length
    ):
        raise ValueError("ONNX external tensor has invalid data type, shape or range.")
