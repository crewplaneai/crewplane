from collections.abc import Iterator
from pathlib import Path
from threading import Event

import pytest
from pydantic import ValidationError

from crewplane.architecture import safe_file_reads
from crewplane.artifacts.memory import scoring_assets
from crewplane.artifacts.memory.scoring_assets import (
    AssetFile,
    copy_prepared_assets,
    prepare_assets,
    validate_onnx_graphs,
)
from tests.helpers.memory_scoring_assets import (
    install_onnx_fixture,
    write_scoring_assets,
)
from tests.helpers.platforms import symlink_or_skip


def test_prepared_assets_pin_and_copy_only_verified_files(tmp_path: Path):
    manifest = write_scoring_assets(tmp_path / "source")
    prepared = prepare_assets(manifest)
    (manifest.parent / "extra.py").write_text("unverified", encoding="utf-8")
    target = tmp_path / "copy"
    copy_prepared_assets(prepared, target)
    assert not (target / "extra.py").exists()
    for asset in prepared.manifest.files:
        assert (target / asset.path).read_bytes() == (
            prepared.root / asset.path
        ).read_bytes()


def test_prepared_assets_reject_mutation_missing_and_symlink(tmp_path: Path):
    manifest = write_scoring_assets(tmp_path / "source")
    prepared = prepare_assets(manifest)
    file = prepared.root / "encoder/model.onnx_data"
    file.write_bytes(b"mutated encoder")
    with pytest.raises(ValueError, match="size changed|digest mismatch"):
        copy_prepared_assets(prepared, tmp_path / "copy")
    file.unlink()
    with pytest.raises((ValueError, OSError)):
        prepare_assets(manifest)
    symlink_or_skip(file, prepared.root / "reranker/model.onnx_data")
    with pytest.raises((ValueError, OSError)):
        prepare_assets(manifest)
    with pytest.raises((ValueError, OSError)):
        prepare_assets(tmp_path / "absent.json")


@pytest.mark.parametrize(
    "path",
    [
        "",
        "../bad.json",
        "/tmp/bad.json",
        "encoder/../bad.json",
        "encoder/code.py",
        "encoder/weights.bin",
    ],
)
def test_unsafe_manifest_paths_are_rejected(path):
    with pytest.raises(ValidationError):
        AssetFile(path=path, sha256="a" * 64, size=0, kind="encoder")


def test_asset_copy_observes_compilation_deadline(tmp_path: Path):
    prepared = prepare_assets(write_scoring_assets(tmp_path / "source"))
    with pytest.raises(TimeoutError, match="deadline"):
        copy_prepared_assets(prepared, tmp_path / "copy", 0)


@pytest.mark.race
def test_asset_copy_cancellation_keeps_only_chunks_written_before_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prepared = prepare_assets(write_scoring_assets(tmp_path / "source"))
    stop = Event()
    monkeypatch.setattr(safe_file_reads, "_MAX_READ_CHUNK_BYTES", 1)

    def cancel_after_first_chunk(descriptor: int) -> Iterator[bytes]:
        chunks = safe_file_reads.bounded_file_chunks(descriptor)
        yield next(chunks)
        stop.set()
        yield from chunks

    monkeypatch.setattr(scoring_assets, "bounded_file_chunks", cancel_after_first_chunk)
    target = tmp_path / "copy"
    with pytest.raises(InterruptedError, match="copy cancelled"):
        copy_prepared_assets(prepared, target, stop=stop)

    first, second, *_ = prepared.manifest.files
    assert (target / first.path).read_bytes() == b"{"
    assert not (target / second.path).exists()


def test_initial_preparation_observes_compilation_deadline(tmp_path):
    manifest = write_scoring_assets(tmp_path / "assets")
    with pytest.raises(TimeoutError, match="deadline"):
        prepare_assets(manifest, 0)


@pytest.mark.parametrize(
    "configuration",
    [
        {"tokenizer_file": "../../outside.json"},
        {"weight_map": {"weights": "/outside.safetensors"}},
        {"auto_map": {"AutoModel": "custom.Model"}},
        {"quantization_config": {"load_in_4bit": True}},
    ],
)
def test_configuration_cannot_load_unpinned_files_or_alternate_code(
    tmp_path, configuration
):
    import hashlib
    import json

    from crewplane.core.memory.models import digest_payload

    manifest = write_scoring_assets(tmp_path / "assets")
    payload = json.loads(manifest.read_bytes())
    config = json.dumps(configuration).encode()
    (manifest.parent / "encoder/config.json").write_bytes(config)
    for item in payload["files"]:
        if item["path"] == "encoder/config.json":
            item["size"] = len(config)
            item["sha256"] = hashlib.sha256(config).hexdigest()
    payload["identity"]["assets_digest"] = digest_payload(payload["files"])
    manifest.write_bytes(json.dumps(payload).encode())
    with pytest.raises(ValueError, match="unsupported|unpinned"):
        prepare_assets(manifest)


@pytest.fixture(autouse=True)
def onnx_boundary(monkeypatch):
    install_onnx_fixture(monkeypatch)


def rewrite_asset(manifest, path, content):
    import hashlib
    import json

    from crewplane.core.memory.models import digest_payload

    payload = json.loads(manifest.read_bytes())
    data = json.dumps(content).encode()
    (manifest.parent / path).write_bytes(data)
    for asset in payload["files"]:
        if asset["path"] == path:
            asset.update(size=len(data), sha256=hashlib.sha256(data).hexdigest())
    payload["identity"]["assets_digest"] = digest_payload(payload["files"])
    manifest.write_bytes(json.dumps(payload).encode())


def test_copy_accepts_all_forms_of_pinned_configuration_references(tmp_path: Path):
    manifest = write_scoring_assets(tmp_path / "source")
    path = "encoder/config.json"
    rewrite_asset(
        manifest,
        path,
        {
            "weight_map": {"weights": "model.onnx_data"},
            "tokenizer_file": "tokenizer.json",
            "merges_file": None,
            "configuration_files": ["special_tokens_map.json"],
        },
    )
    target = tmp_path / "copy"
    copy_prepared_assets(prepare_assets(manifest, verify_contents=False), target)
    assert (target / path).read_bytes() == (manifest.parent / path).read_bytes()


def test_configuration_checks_collection_shape_before_individual_references(
    tmp_path: Path,
):
    manifest = write_scoring_assets(tmp_path)
    rewrite_asset(
        manifest,
        "encoder/config.json",
        {"tokenizer_file": 7, "configuration_files": {}},
    )
    with pytest.raises(
        ValueError, match="Configuration file references must be a list"
    ):
        prepare_assets(manifest)


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize(
    "tensor",
    [
        {
            "external_data": [
                ["location", "../model.onnx_data"],
                ["offset", "0"],
                ["length", "4"],
            ]
        },
        {
            "external_data": [
                ["location", "model.onnx_data"],
                ["offset", "1"],
                ["length", "4"],
            ]
        },
        {
            "external_data": [
                ["location", "model.onnx_data"],
                ["offset", "00"],
                ["length", "4"],
            ]
        },
        {
            "external_data": [
                ["location", "model.onnx_data"],
                ["offset", "0"],
                ["length", "4"],
                ["length", "4"],
            ]
        },
        {"data_location": 0},
        {"raw_data": "conflicting"},
        {"dims": [2]},
        {"data_type": 10},
    ],
)
def test_external_tensor_reads_reject_unsafe_metadata(tmp_path, tensor, nested):
    manifest = write_scoring_assets(tmp_path)
    graph = {"tensors": [tensor]}
    rewrite_asset(
        manifest, "encoder/model.onnx", {"children": [graph]} if nested else graph
    )
    with pytest.raises(ValueError, match="ONNX"):
        validate_onnx_graphs(prepare_assets(manifest))


def test_nested_external_tensor_valid_range(tmp_path):
    manifest = write_scoring_assets(tmp_path)
    rewrite_asset(manifest, "encoder/model.onnx", {"children": [{"tensors": [{}]}]})
    validate_onnx_graphs(prepare_assets(manifest))


def test_prepared_assets_use_the_release_threshold(tmp_path):
    manifest = write_scoring_assets(tmp_path)
    prepared = prepare_assets(manifest)
    assert prepared.identity.admission_threshold == 0.5
    assert {entry.path.split("/")[0] for entry in prepared.manifest.files} == {
        "encoder",
        "reranker",
    }


@pytest.mark.parametrize(
    "name",
    [
        "model.onnx",
        "model.onnx_data",
        "tokenizer.json",
        "tokenizer_config.json",
        "special_tokens_map.json",
    ],
)
def test_manifest_requires_complete_model_inventory(tmp_path, name):
    import json

    from crewplane.core.memory.models import digest_payload

    manifest = write_scoring_assets(tmp_path)
    payload = json.loads(manifest.read_bytes())
    payload["files"] = [
        item for item in payload["files"] if item["path"] != f"encoder/{name}"
    ]
    payload["identity"]["assets_digest"] = digest_payload(payload["files"])
    payload["identity"]["tokenizer_digest"] = digest_payload(
        [item for item in payload["files"] if item["kind"] == "tokenizer"]
    )
    manifest.write_bytes(json.dumps(payload).encode())
    with pytest.raises(ValueError, match="Missing pinned encoder"):
        prepare_assets(manifest)


def test_missing_optional_parser_is_an_explicit_asset_error(tmp_path, monkeypatch):
    import sys

    manifest = write_scoring_assets(tmp_path)
    monkeypatch.setitem(sys.modules, "onnx", None)
    with pytest.raises(ValueError, match="optional memory dependencies"):
        validate_onnx_graphs(prepare_assets(manifest))


def test_malformed_pinned_graph_is_an_explicit_asset_error(tmp_path, monkeypatch):
    import sys
    from unittest.mock import Mock

    from tests.helpers.memory_scoring_assets import FixtureDecodeError

    manifest = write_scoring_assets(tmp_path)
    monkeypatch.setattr(
        sys.modules["onnx"],
        "load_model_from_string",
        Mock(side_effect=FixtureDecodeError),
    )
    with pytest.raises(
        ValueError, match="Invalid prepared ONNX graph: encoder/model.onnx"
    ):
        validate_onnx_graphs(prepare_assets(manifest))


def test_unlisted_model_shard_is_rejected(tmp_path):
    manifest = write_scoring_assets(tmp_path)
    (tmp_path / "encoder/model-2.onnx_data").write_bytes(b"unlisted")
    with pytest.raises(ValueError, match="unlisted"):
        prepare_assets(manifest)
