import base64
import importlib.metadata
import json
import struct
from functools import partial
from types import SimpleNamespace
from unittest.mock import Mock
from weakref import ref

import pytest

from crewplane.artifacts.memory.scoring_assets import prepare_assets
from crewplane.cli.memory import scorer
from crewplane.core.memory.models import digest_payload
from crewplane.core.memory.scoring import (
    DenseRequest,
    RerankPair,
    RerankRequest,
    ScoringText,
    SectionVector,
)
from packaging import requirements
from tests.helpers.hybrid_memory import IDENTITY, dense_result, rerank_result
from tests.helpers.memory_onnx import Array, Model, install_runtime
from tests.helpers.memory_scoring_assets import (
    install_onnx_fixture,
    write_scoring_assets,
)


def encoder_request(text="passage"):
    return DenseRequest(
        identity=IDENTITY,
        windows=(
            ScoringText(input_id="b", text=text),
            ScoringText(input_id="a", text=text),
        ),
        facets=(ScoringText(input_id="f", text="query"),),
    )


def pair_request():
    return RerankRequest(
        identity=IDENTITY,
        pairs=tuple(
            RerankPair(
                pair_id=str(index),
                role_id="r",
                facet_id="f",
                window_id=str(index),
                query="query",
                passage=text,
            )
            for index, text in enumerate(("complete conditions", "x" * 8192))
        ),
    )


def test_encoder_counts_special_tokens_and_omits_whole_source(monkeypatch, tmp_path):
    install_runtime(monkeypatch)
    request = encoder_request("x" * 8191)
    result = scorer.dense(request, tmp_path, 8, 8 * 1024**3)
    result.validate_request(request)
    assert result.prepared_windows == ()
    assert [item.input_id for item in result.window_omissions] == ["b", "a"]
    assert all(item.observed_tokens == 8193 for item in result.window_omissions)
    assert result.rankings[0].candidates == ()


def test_missing_numerical_dependency_is_explicit_without_model_import(
    monkeypatch, tmp_path
):
    ort, tokenizers, tokenizer, resource = install_runtime(monkeypatch)
    del tokenizer, resource
    monkeypatch.setattr(
        scorer.importlib.metadata,
        "version",
        Mock(side_effect=importlib.metadata.PackageNotFoundError("torch")),
    )
    with pytest.raises(ValueError, match="not installed"):
        scorer.dense(encoder_request(), tmp_path, 8, 8 * 1024**3)
    ort.InferenceSession.assert_not_called()


def test_dense_worker_batches_and_binds_local_only_inputs(monkeypatch, tmp_path):
    ort, tokenizers, tokenizer, resource = install_runtime(monkeypatch)
    del resource
    request = encoder_request()
    result = scorer.dense(request, tmp_path, 1, 8 * 1024**3)
    result.validate_request(request)
    assert [item.window_id for item in result.rankings[0].candidates] == ["a", "b"]
    assert result.diagnostics.peak_memory_bytes > 0
    tokenizers.Tokenizer.from_file.assert_called_once_with(
        str(tmp_path / "encoder" / "tokenizer.json")
    )
    assert ort.InferenceSession.call_count == 1
    call = ort.InferenceSession.call_args
    assert call.args == (str(tmp_path / "encoder" / "model.onnx"),)
    assert call.kwargs["providers"] == ["CPUExecutionProvider"]
    options = call.kwargs["sess_options"]
    assert options.intra_op_num_threads == options.inter_op_num_threads == 1
    assert options.execution_mode == "sequential"
    assert options.enable_mem_pattern is options.enable_cpu_mem_arena is False
    assert len(ort.InferenceSession.return_value.calls) == 3
    ort.InferenceSession.return_value.disable_fallback.assert_called_once()
    ort.disable_telemetry_events.assert_called_once()
    with pytest.raises(ValueError, match="working memory"):
        scorer.dense(request, tmp_path, 1, 10)


def test_dense_releases_batch_scratch_before_next_inference(monkeypatch, tmp_path):
    model = Model()
    run_model = model.run
    seen = []

    def track_batches(output_names, tokens):
        if seen:
            assert all(reference() is None for reference in seen[-1])
        outputs = run_model(output_names, tokens)
        model.calls.clear()  # Do not let the test double retain the inputs.
        seen.append((ref(tokens["input_ids"]), ref(outputs[0])))
        return outputs

    monkeypatch.setattr(model, "run", track_batches)
    install_runtime(monkeypatch, model)

    request = encoder_request()
    scorer.dense(request, tmp_path, 1, 8 * 1024**3).validate_request(request)

    assert len(seen) == 3
    assert all(reference() is None for reference in seen[-1])


@pytest.mark.parametrize(
    "dimensions,value",
    [(3, 1.0), (1024, float("nan")), (1024, float("inf")), (1024, 0.0)],
)
def test_invalid_encoder_outputs_fail(monkeypatch, tmp_path, dimensions, value):
    install_runtime(monkeypatch, Model(dimensions=dimensions, embedding_value=value))
    with pytest.raises(ValueError, match="invalid dimensions|non-finite|zero norms"):
        scorer.dense(encoder_request(), tmp_path, 8, 8 * 1024**3)


def test_reranker_counts_complete_pairs_and_preserves_omissions(monkeypatch, tmp_path):
    ort, tokenizers, tokenizer, resource = install_runtime(monkeypatch)
    del resource
    request = pair_request()
    result = scorer.rerank(request, tmp_path, 1, 8 * 1024**3)
    result.validate_request(request)
    assert [(score.pair_id, score.score) for score in result.scores] == [("0", 1.25)]
    assert result.omissions[0].input_id == "1"
    assert result.omissions[0].observed_tokens == 8201
    assert tokenizer.calls[0][:2] == ("query", "complete conditions")
    tokenizers.Tokenizer.from_file.assert_called_once_with(
        str(tmp_path / "reranker" / "tokenizer.json")
    )
    assert ort.InferenceSession.call_count == 1


def test_reranker_pairs_distinct_logits_in_request_order(monkeypatch, tmp_path):
    first, second = pair_request().pairs
    request = RerankRequest(
        identity=IDENTITY,
        pairs=(second.model_copy(update={"passage": "short"}), first),
    )
    model = Model()

    def distinct_logits(output_names, tokens):
        assert output_names == ["logits"]
        assert tokens["input_ids"].shape[0] == 2
        return [Array([[-2.5], [1.25]])]

    monkeypatch.setattr(model, "run", distinct_logits)
    install_runtime(monkeypatch, model)

    result = scorer.rerank(request, tmp_path, 8, 8 * 1024**3)

    result.validate_request(request)
    assert [(item.pair_id, item.score) for item in result.scores] == [
        ("1", -2.5),
        ("0", 1.25),
    ]


@pytest.mark.parametrize("columns,score", [(2, 0.0), (1, float("nan"))])
def test_invalid_reranker_output_fails(monkeypatch, tmp_path, columns, score):
    install_runtime(monkeypatch, Model(logit=score, logit_columns=columns))
    with pytest.raises(ValueError, match="one float32 logit|finite"):
        scorer.rerank(pair_request(), tmp_path, 8, 8 * 1024**3)


def test_runtime_versions_are_checked_before_loading_models(monkeypatch, tmp_path):
    ort, tokenizers, tokenizer, resource = install_runtime(monkeypatch)
    del tokenizer
    monkeypatch.setattr(
        scorer.importlib.metadata, "version", Mock(return_value="wrong")
    )
    with pytest.raises(ValueError, match="runtime mismatch"):
        scorer.rerank(pair_request(), tmp_path, 8, 8192)
    ort.InferenceSession.assert_not_called()
    monkeypatch.setattr(
        scorer.importlib.metadata, "version", Mock(return_value="fixture")
    )
    scorer.rerank(pair_request(), tmp_path, 8, 8192)
    ort.disable_telemetry_events.assert_called_once()
    resource.setrlimit.assert_called_with(0, (8192, 8192))


@pytest.mark.parametrize(
    ("inherited", "requested", "expected"),
    [((-1, -1), 8, 8), ((1, 4), 2, 1), ((1, 4), 8, 1), ((4, -1), 8, 4)],
)
def test_scorer_respects_inherited_address_space_limits(
    tmp_path, monkeypatch, inherited, requested, expected
):
    _, _, _, resource = install_runtime(monkeypatch)
    resource.getrlimit.return_value = inherited
    scorer.rerank(pair_request(), tmp_path, 1, requested)
    resource.setrlimit.assert_called_once_with(resource.RLIMIT_AS, (expected, expected))


def test_worker_applies_memory_limit_before_reading_request(monkeypatch, tmp_path):
    _, _, _, resource = install_runtime(monkeypatch)
    request = tmp_path / "missing.json"
    monkeypatch.setattr(
        scorer.sys, "argv", ["scorer", "8192", str(request), str(tmp_path)]
    )
    with pytest.raises(FileNotFoundError):
        scorer.main()
    resource.setrlimit.assert_called_once_with(resource.RLIMIT_AS, (8192, 8192))


def test_worker_entry_validates_resource_policy_and_phase(
    monkeypatch, tmp_path, capsys
):
    path = tmp_path / "request.json"
    install_runtime(monkeypatch)
    monkeypatch.setattr(scorer.sys, "argv", ["scorer"])
    with pytest.raises(ValueError, match="requires"):
        scorer.main()
    monkeypatch.setattr(scorer.sys, "argv", ["scorer", "0", str(path), str(tmp_path)])
    with pytest.raises(ValueError, match="memory limit"):
        scorer.main()
    monkeypatch.setattr(
        scorer.sys, "argv", ["scorer", "8192", str(path), str(tmp_path)]
    )
    assets = prepare_assets(write_scoring_assets(tmp_path / "assets"))
    install_onnx_fixture(monkeypatch)
    monkeypatch.setattr(scorer, "validate_onnx_graphs", Mock())
    dense_request = encoder_request().model_copy(update={"identity": assets.identity})
    for request, result, phase in (
        (dense_request, dense_result(dense_request), "dense"),
        (
            pair_request().model_copy(update={"identity": assets.identity}),
            rerank_result(
                pair_request().model_copy(update={"identity": assets.identity})
            ),
            "rerank",
        ),
    ):
        monkeypatch.setattr(scorer, phase, Mock(return_value=result))
        payload = {
            "request": request.model_dump(mode="json"),
            "manifest": assets.manifest.model_dump(mode="json"),
            "batch_size": 8,
        }
        path.write_text(json.dumps(payload), encoding="utf-8", newline="\n")
        assert scorer.main() == 0
        assert (
            json.loads(capsys.readouterr().out)["input_digest"] == request.input_digest
        )
        payload["batch_size"] = True
        path.write_text(json.dumps(payload), encoding="utf-8", newline="\n")
        with pytest.raises(ValueError, match="resource policy"):
            scorer.main()


def test_macos_peak_memory_is_already_in_bytes(monkeypatch, tmp_path):
    install_runtime(monkeypatch)
    monkeypatch.setattr(scorer.sys, "platform", "darwin")
    assert (
        scorer.dense(
            encoder_request(), tmp_path, 8, 8 * 1024**3
        ).diagnostics.peak_memory_bytes
        == 1234
    )


@pytest.mark.parametrize("count", [8191, 8192, 8193])
def test_exact_single_token_boundaries(monkeypatch, tmp_path, count):
    install_runtime(monkeypatch)
    request = encoder_request("x" * (count - 2))
    result = scorer.dense(request, tmp_path, 8, 8 * 1024**3)
    assert bool(result.prepared_windows) == (count <= 8192)
    assert bool(result.window_omissions) == (count > 8192)


@pytest.mark.parametrize("count", [8191, 8192, 8193])
def test_exact_pair_token_boundaries(monkeypatch, tmp_path, count):
    install_runtime(monkeypatch)
    pair = pair_request().pairs[0].model_copy(update={"passage": "x" * (count - 9)})
    request = RerankRequest(identity=IDENTITY, pairs=(pair,))
    result = scorer.rerank(request, tmp_path, 8, 8 * 1024**3)
    assert bool(result.scores) == (count <= 8192)
    assert bool(result.omissions) == (count > 8192)


@pytest.mark.parametrize("phase", ["dense", "rerank"])
def test_boundary_inputs_do_not_share_padded_worker_batch(monkeypatch, tmp_path, phase):
    ort, _, _, _ = install_runtime(monkeypatch)
    if phase == "dense":
        request = encoder_request("x" * 8190)
        result = scorer.dense(request, tmp_path, 8, 8 * 1024**3)
        assert result.prepared_windows == ("b", "a")
        expected_shapes = [(1, 8192), (1, 8192), (1, 7)]
    else:
        request = pair_request()
        first, second = request.pairs
        request = RerankRequest(
            identity=request.identity,
            pairs=(
                first.model_copy(update={"query": "x", "passage": "x" * 8187}),
                second.model_copy(update={"passage": "short"}),
            ),
        )
        result = scorer.rerank(request, tmp_path, 8, 8 * 1024**3)
        assert tuple(score.pair_id for score in result.scores) == ("0", "1")
        expected_shapes = [(1, 8192), (1, 14)]
    result.validate_request(request)
    assert [
        tokens["input_ids"].shape
        for _, tokens in ort.InferenceSession.return_value.calls
    ] == expected_shapes


@pytest.mark.parametrize("phase", ["dense", "rerank"])
@pytest.mark.parametrize(
    "kwargs",
    [
        {"dtype": "float64"},
        {"count_delta": 1},
        {"output_count": 0},
        {"output_count": 2},
    ],
)
def test_wrong_runtime_shapes_precision_and_counts(
    monkeypatch, tmp_path, phase, kwargs
):
    install_runtime(monkeypatch, Model(**kwargs))
    request = encoder_request() if phase == "dense" else pair_request()
    with pytest.raises(ValueError):
        getattr(scorer, phase)(request, tmp_path, 8, 8 * 1024**3)


def test_dense_normalizes_cls_and_caps_stable_ties(monkeypatch, tmp_path):
    install_runtime(monkeypatch, Model(embedding_value=3.0))
    request = DenseRequest(
        identity=IDENTITY,
        windows=tuple(
            ScoringText(input_id=f"w{index:02}", text="x")
            for index in reversed(range(70))
        ),
        facets=(ScoringText(input_id="f", text="query"),),
    )
    result = scorer.dense(request, tmp_path, 8, 8 * 1024**3)
    assert [item.window_id for item in result.rankings[0].candidates] == [
        f"w{index:02}" for index in range(64)
    ]
    assert all(item.score == 1.0 for item in result.rankings[0].candidates)


def test_dense_appends_reused_rows_without_changing_rank_tie_order(
    monkeypatch, tmp_path
):
    install_runtime(monkeypatch)
    numpy = scorer.importlib.import_module("numpy")
    monkeypatch.setattr(
        numpy,
        "frombuffer",
        lambda raw, dtype: struct.unpack(f"{dtype[0]}1024f", raw),
        raising=False,
    )
    monkeypatch.setattr(numpy, "stack", Array, raising=False)
    monkeypatch.setattr(numpy, "concatenate", partial(numpy.concatenate, axis=0))
    reused = SectionVector(
        input_id="0" * 64,
        model=digest_payload(IDENTITY.model_dump()),
        data=base64.b64encode(struct.pack("<1024f", 1, *([0] * 1023))).decode("ascii"),
    )
    request = DenseRequest(
        identity=IDENTITY,
        windows=(ScoringText(input_id="fresh", text="passage"),),
        facets=(ScoringText(input_id="f", text="query"),),
        reuse=(reused,),
    )

    result = scorer.dense(request, tmp_path, 8, 8 * 1024**3)

    result.validate_request(request)
    assert result.prepared_windows == ("fresh", reused.input_id)
    assert result.encoded == ()
    assert [(item.window_id, item.score) for item in result.rankings[0].candidates] == [
        (reused.input_id, 1.0),
        ("fresh", 1.0),
    ]


@pytest.mark.parametrize("package", ["onnxruntime", "numpy", "tokenizers", "onnx"])
def test_every_runtime_version_checked_before_session(monkeypatch, tmp_path, package):
    ort, _, _, _ = install_runtime(monkeypatch)
    monkeypatch.setattr(
        scorer.importlib.metadata,
        "version",
        lambda name: "wrong" if name == package else "fixture",
    )
    with pytest.raises(ValueError, match=f"mismatch for {package}"):
        scorer.rerank(pair_request(), tmp_path, 8, 8 * 1024**3)
    ort.InferenceSession.assert_not_called()


def test_provider_fallback_rejected(monkeypatch, tmp_path):
    model = Model()
    model.get_providers = lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"]
    install_runtime(monkeypatch, model)
    with pytest.raises(ValueError, match="CPU execution provider only"):
        scorer.dense(encoder_request(), tmp_path, 8, 8 * 1024**3)
    assert model.calls == []


@pytest.mark.parametrize("malformation", ["missing", "empty", "oversize", "mask"])
def test_tokenizer_batch_errors_fail_closed(monkeypatch, tmp_path, malformation):
    ort, _, tokenizer, _ = install_runtime(monkeypatch)
    original = tokenizer.encode_batch

    def corrupt(texts, add_special_tokens):
        encodings = original(texts, add_special_tokens)
        if malformation == "missing":
            return []
        for encoding in encodings:
            if malformation == "mask":
                encoding.attention_mask = []
            else:
                encoding.ids = [1] * (8193 if malformation == "oversize" else 0)
                encoding.attention_mask = encoding.ids
        return encodings

    monkeypatch.setattr(tokenizer, "encode_batch", corrupt)
    with pytest.raises(ValueError, match="Tokenizer returned"):
        scorer.dense(encoder_request(), tmp_path, 8, 8 * 1024**3)
    assert not tokenizer.padding
    assert ort.InferenceSession.return_value.calls == []


def install_locked_runtime(monkeypatch, runtime):
    ort, _, _, _ = install_runtime(monkeypatch)
    monkeypatch.setattr(scorer.platform, "system", Mock(return_value=runtime.system))
    monkeypatch.setattr(scorer.platform, "machine", Mock(return_value=runtime.machine))
    major, minor = map(int, runtime.python_version.split("."))
    monkeypatch.setattr(
        scorer,
        "sys",
        SimpleNamespace(
            version_info=SimpleNamespace(major=major, minor=minor),
            platform=scorer.sys.platform,
        ),
    )
    import_module = scorer.importlib.import_module
    versions = {package.name: package.version for package in runtime.packages}

    def import_dependency(name):
        return requirements if name == "packaging.requirements" else import_module(name)

    monkeypatch.setattr(scorer.importlib, "import_module", import_dependency)
    monkeypatch.setattr(scorer.importlib.metadata, "version", versions.__getitem__)
    monkeypatch.setattr(
        scorer.importlib.metadata,
        "distributions",
        Mock(
            return_value=[
                SimpleNamespace(metadata={"Name": name}, version=version)
                for name, version in versions.items()
            ]
        ),
    )
    monkeypatch.setattr(scorer.importlib.metadata, "requires", Mock(return_value=[]))
    return ort


def test_setup_verification_runs_both_graphs_and_numerical_phases(
    monkeypatch, tmp_path
):
    from tests.helpers.memory_asset_profile import write_release_bundle

    profile = write_release_bundle(tmp_path / "profile")
    assets = prepare_assets(tmp_path / "profile/manifest.json")
    ort = install_locked_runtime(monkeypatch, profile.runtimes[0])
    graph_check = Mock()
    monkeypatch.setattr(scorer, "validate_onnx_graphs", graph_check)
    scorer.verify(assets, profile.runtimes[0], 8 * 1024**3)
    graph_check.assert_called_once_with(assets, None)
    assert [call.args[0] for call in ort.InferenceSession.call_args_list] == [
        str(assets.root / "encoder/model.onnx"),
        str(assets.root / "reranker/model.onnx"),
    ]
    assert all(
        call.kwargs["sess_options"].optimized_model_filepath == ""
        for call in ort.InferenceSession.call_args_list
    )


@pytest.mark.parametrize(
    "failure", ["extra", "missing", "version", "dependency", "platform"]
)
def test_setup_verification_rejects_wrong_package_closure(
    monkeypatch, tmp_path, failure
):
    from tests.helpers.memory_asset_profile import write_release_bundle

    runtime = write_release_bundle(tmp_path / "profile").runtimes[0]
    assets = prepare_assets(tmp_path / "profile/manifest.json")
    ort = install_locked_runtime(monkeypatch, runtime)
    graph_check = Mock()
    monkeypatch.setattr(scorer, "validate_onnx_graphs", graph_check)
    versions = {package.name: package.version for package in runtime.packages}
    if failure == "extra":
        versions["untrusted"] = "1.0"
    elif failure == "missing":
        versions.pop("numpy")
    elif failure == "version":
        versions["numpy"] = "0.0"
    elif failure == "platform":
        runtime = runtime.model_copy(update={"machine": "incompatible"})
    monkeypatch.setattr(
        scorer.importlib.metadata,
        "distributions",
        lambda: [
            SimpleNamespace(metadata={"Name": name}, version=version)
            for name, version in versions.items()
        ],
    )
    monkeypatch.setattr(
        scorer.importlib.metadata,
        "requires",
        lambda name: (
            ["absent-package==1.0"]
            if failure == "dependency" and name == "numpy"
            else []
        ),
    )
    with pytest.raises(ValueError, match="closure|dependency|platform"):
        scorer.verify(assets, runtime, 8 * 1024**3)
    graph_check.assert_not_called()
    ort.InferenceSession.assert_not_called()


def test_graph_verification_is_inside_memory_limit(monkeypatch, tmp_path):
    from tests.helpers.memory_asset_profile import write_release_bundle

    profile = write_release_bundle(tmp_path / "profile")
    assets = prepare_assets(tmp_path / "profile/manifest.json")
    install_locked_runtime(monkeypatch, profile.runtimes[0])
    resource = scorer.importlib.import_module("resource")

    def graph(prepared, deadline):
        assert prepared == assets and deadline is None
        resource.setrlimit.assert_called_with(resource.RLIMIT_AS, (8192, 8192))
        raise ValueError("graph validation inside resource boundary")

    monkeypatch.setattr(scorer, "validate_onnx_graphs", graph)
    with pytest.raises(ValueError, match="inside resource boundary"):
        scorer.verify(assets, profile.runtimes[0], 8192)
