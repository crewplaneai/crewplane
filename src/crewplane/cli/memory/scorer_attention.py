"""Bound the attention workspace of the two pinned XLM-R ONNX exports."""

import hashlib
import importlib
from typing import Any

_ENCODER_GRAPH = "f84251230831afb359ab26d9fd37d5936d4d9bb5d1d5410e66442f630f24435b"
_RERANKER_GRAPH = "faae32b124a9d54afb7e89b5e9896e03c18a9552d56d1d6b273a709a83012486"
_QUERY_TILE_ROWS = 128
_PREFIX = "crewplane_attention_"


def bounded_attention_model(payload: bytes) -> bytes | None:
    """Build a session graph in memory, leaving the verified export intact."""
    digest = hashlib.sha256(payload).hexdigest()
    if digest not in (_ENCODER_GRAPH, _RERANKER_GRAPH):
        return None

    onnx = importlib.import_module("onnx")
    model = onnx.load_model_from_string(payload)
    graph = model.graph
    helper = onnx.helper
    inputs = {output: node for node in graph.node for output in node.output}
    consumers = {value: node for node in graph.node for value in node.input}

    if digest == _RERANKER_GRAPH:
        expanded_mask = inputs["/roberta/Expand_1_output_0"]
        # Its key-only mask broadcasts over query rows and needs no square tensor.
        expanded_mask.CopyFrom(
            helper.make_node(
                "Identity", [expanded_mask.input[0]], list(expanded_mask.output)
            )
        )

    replacements = {}
    removed: set[str] = set()
    for softmax in (node for node in graph.node if node.op_type == "Softmax"):
        mask_add = inputs[softmax.input[0]]
        scaled_scores = inputs[mask_add.input[0]]
        scores = (
            inputs[scaled_scores.input[0]]
            if scaled_scores.op_type == "Div"
            else scaled_scores
        )
        value_product = consumers[softmax.output[0]]
        attention = [scores, mask_add, softmax, value_product]
        if scaled_scores is not scores:
            attention.insert(1, scaled_scores)
        replacements[value_product.name] = _scan_attention(onnx, attention)
        removed.update(node.name for node in attention)

    revised = _tile_dimensions(onnx, graph)
    for node in graph.node:
        if node.name in replacements:
            revised.extend(replacements[node.name])
        elif node.name not in removed:
            revised.append(node)
    del graph.node[:]
    graph.node.extend(revised)
    return bytes(model.SerializeToString())


def _tile_dimensions(onnx: Any, graph: Any) -> list[Any]:
    constants = {
        "length_axis": [1],
        "row_limit": [_QUERY_TILE_ROWS],
        "one": [1],
        "zero": [0],
        "zero_pads": [0] * 6,
        "batch_heads": [0, 0],
        "infer": [-1],
        "merge_shape": [0, 0, -1, 64],
        "query_axis": [2],
    }
    for name, values in constants.items():
        graph.initializer.append(
            onnx.helper.make_tensor(
                _PREFIX + name, onnx.TensorProto.INT64, [len(values)], values
            )
        )
    return [
        onnx.helper.make_node("Shape", ["input_ids"], [_PREFIX + "input_shape"]),
        _dimension(onnx, "Gather", "length", "input_shape", "length_axis"),
        _dimension(onnx, "Less", "short", "length", "row_limit"),
        _dimension(onnx, "Where", "rows", "short", "length", "row_limit"),
        _dimension(onnx, "Sub", "last_row", "length", "one"),
        _dimension(onnx, "Div", "last_tile", "last_row", "rows"),
        _dimension(onnx, "Add", "tiles", "last_tile", "one"),
        _dimension(onnx, "Mul", "padded_length", "tiles", "rows"),
        _dimension(onnx, "Sub", "padding", "padded_length", "length"),
        _dimension(onnx, "Concat", "pads", "zero_pads", "padding", "zero", axis=0),
        _dimension(
            onnx,
            "Concat",
            "scan_shape",
            "batch_heads",
            "tiles",
            "rows",
            "infer",
            axis=0,
        ),
    ]


def _dimension(
    onnx: Any, operator: str, output: str, *inputs: str, **attrs: Any
) -> Any:
    return onnx.helper.make_node(
        operator, [_PREFIX + name for name in inputs], [_PREFIX + output], **attrs
    )


def _scan_attention(onnx: Any, attention: list[Any]) -> list[Any]:
    helper = onnx.helper
    scores, *remaining = attention
    query, keys = scores.input
    value_product = attention[-1]
    output = value_product.output[0]
    prefix = output + "/crewplane/"
    query_tile = prefix + "query_tile"
    padded, tiles, scanned, merged = (
        prefix + name for name in ("padded", "tiles", "scanned", "merged")
    )
    # Each Softmax still sees every key. Only independent query rows are tiled.
    body = helper.make_graph(
        [
            helper.make_node("MatMul", [query_tile, keys], list(scores.output)),
            *remaining,
        ],
        prefix + "body",
        [
            helper.make_tensor_value_info(
                query_tile, onnx.TensorProto.FLOAT, [None, 16, None, 64]
            )
        ],
        [
            helper.make_tensor_value_info(
                output, onnx.TensorProto.FLOAT, [None, 16, None, 64]
            )
        ],
    )
    return [
        helper.make_node("Pad", [query, _PREFIX + "pads"], [padded]),
        helper.make_node("Reshape", [padded, _PREFIX + "scan_shape"], [tiles]),
        helper.make_node(
            "Scan",
            [tiles],
            [scanned],
            body=body,
            num_scan_inputs=1,
            scan_input_axes=[2],
            scan_output_axes=[2],
        ),
        helper.make_node("Reshape", [scanned, _PREFIX + "merge_shape"], [merged]),
        helper.make_node(
            "Slice",
            [merged, _PREFIX + "zero", _PREFIX + "length", _PREFIX + "query_axis"],
            [output],
        ),
    ]
