"""Protected local numerical asset preparation, with no network or eager numerical imports."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from threading import Event
from typing import Literal, Self

from pydantic import Field, model_validator

from crewplane.architecture.safe_file_operations import safe_file_operations
from crewplane.architecture.safe_file_reads import (
    bounded_file_chunks,
    read_contained_bytes,
    stable_file_signature,
)
from crewplane.artifacts.memory.scoring_onnx import validate_external_tensors
from crewplane.core.memory.models import Digest, FrozenModel, digest_payload
from crewplane.core.memory.scoring import NumericalIdentity

MANIFEST_LIMIT = 1024 * 1024
ASSET_LIMIT = 16 * 1024**3
MODEL_FILES = {"config.json", "model.onnx", "model.onnx_data"}
TOKENIZER_FILES = {"tokenizer.json", "tokenizer_config.json", "special_tokens_map.json"}


class AssetFile(FrozenModel):
    path: str
    sha256: Digest
    size: int = Field(strict=True, ge=0, le=ASSET_LIMIT)
    kind: Literal["encoder", "reranker", "tokenizer"]

    @model_validator(mode="after")
    def validate_path(self) -> Self:
        path = PurePosixPath(self.path)
        if (
            not path.parts
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in self.path
            or str(path) != self.path
        ):
            raise ValueError("Asset paths must be canonical relative POSIX paths.")
        if len(path.parts) != 2 or path.parts[0] not in {"encoder", "reranker"}:
            raise ValueError("Unsupported numerical asset path.")
        expected_kind = "tokenizer" if path.name in TOKENIZER_FILES else path.parts[0]
        if path.name not in MODEL_FILES | TOKENIZER_FILES or self.kind != expected_kind:
            raise ValueError("Unsupported numerical asset filename or kind.")
        return self


class AssetManifest(FrozenModel):
    identity: NumericalIdentity
    encoder: Literal["BAAI/bge-m3"] = "BAAI/bge-m3"
    reranker: Literal["BAAI/bge-reranker-v2-m3"] = "BAAI/bge-reranker-v2-m3"
    files: tuple[AssetFile, ...] = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def validate_inventory(self) -> Self:
        paths = {item.path for item in self.files}
        if (
            len(paths) != len(self.files)
            or sum(item.size for item in self.files) > ASSET_LIMIT
        ):
            raise ValueError("Duplicate or oversized numerical asset inventory.")
        if self.identity.assets_digest != digest_payload(
            [item.model_dump(mode="json") for item in self.files]
        ):
            raise ValueError("Asset inventory digest mismatch.")
        tokenizers = [
            item.model_dump(mode="json")
            for item in self.files
            if item.kind == "tokenizer"
        ]
        if not tokenizers or self.identity.tokenizer_digest != digest_payload(
            tokenizers
        ):
            raise ValueError("Tokenizer inventory digest mismatch.")
        for model in ("encoder", "reranker"):
            required = {f"{model}/{name}" for name in MODEL_FILES | TOKENIZER_FILES}
            if not required.issubset(paths):
                raise ValueError(
                    f"Missing pinned {model} graph, weights or tokenizer assets."
                )
        return self


@dataclass(frozen=True)
class PreparedAssets:
    identity: NumericalIdentity
    root: Path
    manifest: AssetManifest
    interpreter: Path | None = None


def prepare_assets(
    path: Path, deadline: float | None = None, verify_contents: bool = True
) -> PreparedAssets:
    """Check the manifest and inventory, optionally deferring hashing to a copy."""
    if not path.is_absolute():
        path = path.absolute()
    manifest = AssetManifest.model_validate_json(
        read_contained_bytes(path.parent, path.name, MANIFEST_LIMIT, deadline)
    )
    prepared = PreparedAssets(manifest.identity, path.parent, manifest)
    _validate_asset_inventory(prepared, deadline)
    if verify_contents:
        for asset in manifest.files:
            _read_asset(prepared.root, asset, deadline=deadline)
        _validate_model_configuration(prepared, deadline)
    return prepared


def _validate_asset_inventory(prepared: PreparedAssets, deadline: float | None) -> None:
    expected = {asset.path for asset in prepared.manifest.files}
    actual = set()
    for directory in ("encoder", "reranker"):
        _check_active(deadline)
        root = prepared.root / directory
        if root.is_symlink():
            raise ValueError("Numerical asset directories must not be symlinks.")
        for path in root.rglob("*"):
            _check_active(deadline)
            if path.is_symlink() or not path.is_file():
                raise ValueError(
                    "Numerical asset inventory contains links or unexpected directories."
                )
            actual.add(path.relative_to(prepared.root).as_posix())
    if actual != expected:
        raise ValueError("Numerical asset inventory has missing or unlisted files.")


def validate_onnx_graphs(
    prepared: PreparedAssets, deadline: float | None = None
) -> None:
    try:
        onnx = importlib.import_module("onnx")
        decode_error = importlib.import_module("google.protobuf.message").DecodeError
    except ImportError as error:
        raise ValueError(
            "Memory scoring requires the optional memory dependencies, including ONNX."
        ) from error

    inventory = {item.path: item for item in prepared.manifest.files}
    for model in ("encoder", "reranker"):
        _check_active(deadline)
        path = f"{model}/model.onnx"
        payload = read_contained_bytes(prepared.root, path, 32 * 1024**2, deadline)
        if hashlib.sha256(payload).hexdigest() != inventory[path].sha256:
            raise ValueError("Prepared ONNX graph changed during validation.")
        try:
            graph = onnx.load_model_from_string(payload)
        except decode_error as error:
            raise ValueError(f"Invalid prepared ONNX graph: {path}") from error
        validate_external_tensors(graph, inventory[f"{model}/model.onnx_data"].size)
        _check_active(deadline)


def _validate_model_configuration(
    prepared: PreparedAssets, deadline: float | None
) -> None:
    paths = {item.path for item in prepared.manifest.files}
    for asset in prepared.manifest.files:
        _check_active(deadline)
        if not asset.path.endswith(".json"):
            continue
        payload = json.loads(
            read_contained_bytes(prepared.root, asset.path, 32 * 1024**2, deadline)
        )
        if not isinstance(payload, dict):
            raise ValueError("Model JSON asset must be an object.")
        if payload.get("auto_map") or payload.get("quantization_config"):
            raise ValueError(
                "Remote model code and alternate numerical policies are unsupported."
            )
        references: list[object] = []
        weight_map = payload.get("weight_map", {})
        if not isinstance(weight_map, dict):
            raise ValueError("Model weight map must be an object.")
        references.extend(weight_map.values())
        for key in (
            "tokenizer_file",
            "vocab_file",
            "merges_file",
            "sentencepiece_model_file",
        ):
            if payload.get(key) is not None:
                references.append(payload[key])
        configuration_files = payload.get("configuration_files", [])
        if not isinstance(configuration_files, list):
            raise ValueError("Configuration file references must be a list.")
        references.extend(configuration_files)
        parent = PurePosixPath(asset.path).parent
        for reference in references:
            if (
                not isinstance(reference, str)
                or PurePosixPath(reference).name != reference
                or str(parent / reference) not in paths
            ):
                raise ValueError(
                    "Model configuration references an unpinned or unsafe local asset."
                )


def copy_prepared_assets(
    prepared: PreparedAssets,
    destination: Path,
    deadline: float | None = None,
    stop: Event | None = None,
) -> None:
    """Copy only pinned files; protected hashing detects mutation before inference."""
    destination.mkdir(parents=True, exist_ok=False)
    for asset in prepared.manifest.files:
        _check_active(deadline, stop)
        target = destination / asset.path
        target.parent.mkdir(parents=True, exist_ok=True)
        _read_asset(prepared.root, asset, target, deadline, stop)
    _check_active(deadline, stop)
    _validate_model_configuration(replace(prepared, root=destination), deadline)


def _read_asset(
    root: Path,
    asset: AssetFile,
    destination: Path | None = None,
    deadline: float | None = None,
    stop: Event | None = None,
) -> None:
    _check_active(deadline, stop)
    with safe_file_operations().open_contained_file(root, asset.path) as descriptor:
        initial = os.fstat(descriptor)
        if initial.st_nlink != 1:
            raise ValueError(f"Prepared asset must not be hardlinked: {asset.path}")
        if initial.st_size != asset.size:
            raise ValueError(f"Prepared asset size changed: {asset.path}")
        signature = stable_file_signature(initial)
        digest = hashlib.sha256()
        if destination is None:
            for chunk in bounded_file_chunks(descriptor):
                _check_active(deadline, stop)
                digest.update(chunk)
        else:
            with destination.open("xb") as output:
                for chunk in bounded_file_chunks(descriptor):
                    _check_active(deadline, stop)
                    digest.update(chunk)
                    output.write(chunk)
        if signature != stable_file_signature(
            os.fstat(descriptor)
        ) or signature != stable_file_signature((root / asset.path).lstat()):
            raise ValueError(f"Prepared asset changed during read: {asset.path}")
        if digest.hexdigest() != asset.sha256:
            raise ValueError(f"Prepared asset digest mismatch: {asset.path}")


def _check_active(deadline: float | None, stop: Event | None = None) -> None:
    if stop is not None and stop.is_set():
        raise InterruptedError("Memory scoring asset copy cancelled.")
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("Memory scoring deadline expired while preparing assets.")
