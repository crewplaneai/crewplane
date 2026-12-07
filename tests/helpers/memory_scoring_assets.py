"""Deterministic fake local assets for boundary tests, never inference."""

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from crewplane.artifacts.memory.scoring_assets import AssetFile, AssetManifest
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.scoring import NumericalIdentity


def write_scoring_assets(root: Path) -> Path:
    contents = {
        "encoder/config.json": (b"{}", "encoder"),
        "encoder/model.onnx": (b"{}", "encoder"),
        "encoder/model.onnx_data": (b"1234", "encoder"),
        "encoder/tokenizer_config.json": (b"{}", "tokenizer"),
        "encoder/special_tokens_map.json": (b"{}", "tokenizer"),
        "encoder/tokenizer.json": (b"{}", "tokenizer"),
        "reranker/config.json": (b"{}", "reranker"),
        "reranker/model.onnx": (b"{}", "reranker"),
        "reranker/model.onnx_data": (b"1234", "reranker"),
        "reranker/tokenizer_config.json": (b"{}", "tokenizer"),
        "reranker/special_tokens_map.json": (b"{}", "tokenizer"),
        "reranker/tokenizer.json": (b"{}", "tokenizer"),
    }
    files = []
    for path, (payload, kind) in contents.items():
        destination = root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
        files.append(
            AssetFile.model_validate(
                {
                    "path": path,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                    "size": len(payload),
                    "kind": kind,
                }
            )
        )
    identity = NumericalIdentity(
        encoder_revision="fixture-encoder",
        reranker_revision="fixture-reranker",
        assets_digest=digest_payload([item.model_dump(mode="json") for item in files]),
        tokenizer_digest=digest_payload(
            [item.model_dump(mode="json") for item in files if item.kind == "tokenizer"]
        ),
        onnxruntime_version="fixture",
        numpy_version="fixture",
        tokenizers_version="fixture",
        onnx_version="fixture",
        admission_threshold=0.5,
    )
    manifest = AssetManifest(identity=identity, files=tuple(files))
    manifest_path = root / "manifest.json"
    manifest_path.write_bytes(manifest.model_dump_json().encode())
    return manifest_path


class GraphMessage:
    """Minimal public protobuf reflection boundary, with nested tensor support."""

    def __init__(self, payload):
        self.DESCRIPTOR = SimpleNamespace(full_name="onnx.GraphProto")
        self.children = [GraphMessage(item) for item in payload.get("children", [])]
        for tensor in payload.get("tensors", []):
            self.children.append(TensorMessage(tensor))

    def ListFields(self):
        field = SimpleNamespace(type=11, TYPE_MESSAGE=11, is_repeated=True)
        return [(field, self.children)]


class TensorMessage:
    def __init__(self, payload):
        self.DESCRIPTOR = SimpleNamespace(full_name="onnx.TensorProto")
        self.data_location = payload.get("data_location", 1)
        self.data_type = payload.get("data_type", 1)
        self.dims = payload.get("dims", [1])
        self.raw_data = payload.get("raw_data", "")
        entries = payload.get(
            "external_data",
            [["location", "model.onnx_data"], ["offset", "0"], ["length", "4"]],
        )
        self.external_data = [
            SimpleNamespace(key=key, value=value) for key, value in entries
        ]

    def ListFields(self):
        return []


def load_fixture_graph(payload):
    return GraphMessage(json.loads(payload))


class FixtureDecodeError(Exception):
    """Test-only protobuf decode failure at the lazy parser boundary."""


def install_onnx_fixture(monkeypatch):
    monkeypatch.setitem(
        sys.modules,
        "google.protobuf.message",
        SimpleNamespace(DecodeError=FixtureDecodeError),
    )
    monkeypatch.setitem(
        sys.modules, "onnx", SimpleNamespace(load_model_from_string=load_fixture_graph)
    )
