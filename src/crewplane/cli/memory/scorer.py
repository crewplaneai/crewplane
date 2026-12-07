"""Concrete offline BGE numerical worker, launched only by CLI preflight."""

from __future__ import annotations

import base64
import importlib
import importlib.metadata
import json
import platform
import re
import sys
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from crewplane.architecture.safe_file_reads import read_contained_bytes
from crewplane.artifacts.memory.asset_profile import RuntimeLock
from crewplane.artifacts.memory.scoring_assets import (
    AssetManifest,
    PreparedAssets,
    validate_onnx_graphs,
)
from crewplane.cli.memory.scorer_attention import bounded_attention_model
from crewplane.core.memory.policy import SCORING_BATCH_SIZE
from crewplane.core.memory.scoring import (
    DenseRanking,
    DenseRequest,
    DenseResult,
    NumericalDiagnostics,
    NumericalEnvironment,
    PairScore,
    RerankPair,
    RerankRequest,
    RerankResult,
    ScoredCandidate,
    ScoringText,
    TokenOmission,
)

TOKEN_LIMIT = 8192


def limit_address_space(memory_bytes: int) -> None:
    resource = importlib.import_module("resource")
    limit = memory_bytes
    for inherited in resource.getrlimit(resource.RLIMIT_AS):
        if inherited != resource.RLIM_INFINITY:
            limit = min(limit, inherited)
    resource.setrlimit(resource.RLIMIT_AS, (limit, limit))


def load_numerical_runtime(
    request: DenseRequest | RerankRequest, memory_bytes: int
) -> tuple[Any, Any, Any, NumericalEnvironment]:
    limit_address_space(memory_bytes)
    versions: dict[str, str] = {}
    for package in ("onnxruntime", "numpy", "tokenizers", "onnx"):
        expected = getattr(request.identity, f"{package}_version")
        try:
            installed = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError as exc:
            raise ValueError(
                f"Required local numerical dependency is not installed: {package}"
            ) from exc
        if installed != expected:
            raise ValueError(
                f"Prepared runtime mismatch for {package}: expected {expected}, found {installed}"
            )
        versions[package] = installed
    ort = importlib.import_module("onnxruntime")
    ort.disable_telemetry_events()
    numpy = importlib.import_module("numpy")
    tokenizers = importlib.import_module("tokenizers")
    environment = NumericalEnvironment(
        python=platform.python_version(),
        onnxruntime=versions["onnxruntime"],
        numpy=versions["numpy"],
        tokenizers=versions["tokenizers"],
        onnx=versions["onnx"],
        machine=platform.machine(),
        processor=platform.processor(),
    )
    return ort, numpy, tokenizers, environment


def load_scoring_session(
    root: Path, phase: str, ort: Any, tokenizers: Any
) -> tuple[Any, Any]:
    tokenizer = tokenizers.Tokenizer.from_file(str(root / phase / "tokenizer.json"))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    options.optimized_model_filepath = ""
    options.enable_mem_pattern = False
    options.enable_cpu_mem_arena = False
    session = ort.InferenceSession(
        session_model_source(root, phase, options),
        sess_options=options,
        providers=["CPUExecutionProvider"],
    )
    session.disable_fallback()
    if session.get_providers() != ["CPUExecutionProvider"]:
        raise ValueError("Numerical worker requires the CPU execution provider only.")
    return tokenizer, session


def session_model_source(root: Path, phase: str, options: Any) -> str | bytes:
    path = f"{phase}/model.onnx"
    source = bounded_attention_model(read_contained_bytes(root, path, 32 * 1024**2))
    if source is None:
        return str(root / path)
    options.intra_op_num_threads = 4
    options.add_session_config_entry(
        "session.model_external_initializers_file_folder_path",
        str((root / phase).resolve()),
    )
    return source


def _token_batches[T](
    items: Iterable[tuple[T, int]], batch_size: int
) -> Iterator[list[T]]:
    batch: list[T] = []
    width = 0
    for item, count in items:
        padded_width = max(width, count)
        # Bound linear activations as well as the tiled attention workspace.
        if len(batch) == batch_size or (len(batch) + 1) * padded_width > TOKEN_LIMIT:
            yield batch
            batch, padded_width = [], count
        batch.append(item)
        width = padded_width
    if batch:
        yield batch


def tokenize_batch(
    texts: list[str] | list[tuple[str, str]], tokenizer: Any, numpy: Any
) -> dict[str, Any]:
    tokenizer.enable_padding(direction="right", pad_id=1, pad_token="<pad>")
    try:
        encodings = tokenizer.encode_batch(texts, add_special_tokens=True)
    finally:
        tokenizer.no_padding()
    if len(encodings) != len(texts):
        raise ValueError("Tokenizer returned an incorrect batch count.")
    ids = numpy.asarray([encoding.ids for encoding in encodings], dtype=numpy.int64)
    masks = numpy.asarray(
        [encoding.attention_mask for encoding in encodings], dtype=numpy.int64
    )
    if (
        len(ids.shape) != 2
        or ids.shape != masks.shape
        or not 0 < ids.shape[1] <= TOKEN_LIMIT
    ):
        raise ValueError("Tokenizer returned invalid padded dimensions.")
    return {"input_ids": ids, "attention_mask": masks}


def _diagnostics(
    start: float, startup: float, corpus: float = 0, query: float = 0, rerank: float = 0
) -> NumericalDiagnostics:
    resource = importlib.import_module("resource")
    peak = int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)
    if sys.platform != "darwin":
        peak *= 1024
    return NumericalDiagnostics(
        startup_seconds=startup,
        corpus_seconds=corpus,
        query_seconds=query,
        rerank_seconds=rerank,
        elapsed_seconds=time.monotonic() - start,
        peak_memory_bytes=peak,
    )


def _encode(
    items: tuple[ScoringText, ...],
    tokenizer: Any,
    model: Any,
    numpy: Any,
    batch_size: int,
) -> tuple[tuple[str, ...], Any, tuple[TokenOmission, ...]]:
    accepted: list[tuple[ScoringText, int]] = []
    omissions: list[TokenOmission] = []
    tokenizer.no_padding()
    for item in items:
        count = len(tokenizer.encode(item.text, add_special_tokens=True).ids)
        if count > TOKEN_LIMIT:
            omissions.append(
                TokenOmission(input_id=item.input_id, observed_tokens=count)
            )
        else:
            accepted.append((item, count))
    batches = []
    for batch in _token_batches(accepted, batch_size):
        tokens = tokenize_batch([item.text for item in batch], tokenizer, numpy)
        outputs = model.run(["token_embeddings"], tokens)
        if len(outputs) != 1:
            raise ValueError("Encoder returned an incorrect output count.")
        hidden = outputs[0]
        if (
            hidden.shape != (len(batch), tokens["input_ids"].shape[1], 1024)
            or hidden.dtype != numpy.float32
        ):
            raise ValueError("Encoder returned invalid dimensions or precision.")
        embedding = hidden[:, 0, :]
        norms = numpy.linalg.norm(embedding, axis=1, keepdims=True)
        if (
            not bool(numpy.isfinite(embedding).all())
            or not bool(numpy.isfinite(norms).all())
            or bool((norms <= 0).any())
        ):
            raise ValueError("Encoder returned non-finite embeddings or zero norms.")
        batches.append(embedding / norms)
        # Retain only normalized CLS rows, not the full previous hidden-state batch.
        del outputs, hidden, embedding, norms, tokens
    matrix = (
        numpy.concatenate(batches, axis=0)
        if batches
        else numpy.empty((0, 1024), dtype=numpy.float32)
    )
    return tuple(item.input_id for item, _ in accepted), matrix, tuple(omissions)


def dense(
    request: DenseRequest, root: Path, batch_size: int, memory_bytes: int
) -> DenseResult:
    start = time.monotonic()
    if (len(request.windows) + len(request.facets)) * 1024 * 4 * 3 > memory_bytes // 4:
        raise ValueError("Dense embedding inventory exceeds bounded working memory.")
    ort, numpy, tokenizers, environment = load_numerical_runtime(request, memory_bytes)
    tokenizer, model = load_scoring_session(root, "encoder", ort, tokenizers)
    startup = time.monotonic() - start
    before = time.monotonic()
    window_ids, windows, window_omissions = _encode(
        request.windows, tokenizer, model, numpy, batch_size
    )
    from crewplane.core.memory.models import digest_payload
    from crewplane.core.memory.scoring import SectionVector

    model_id = digest_payload(request.identity.model_dump())
    encoded = (
        tuple(
            SectionVector(
                input_id=key,
                model=model_id,
                data=base64.b64encode(row.astype("<f4", copy=False).tobytes()).decode(
                    "ascii"
                ),
            )
            for key, row in zip(window_ids, windows, strict=True)
        )
        if request.return_vectors
        else ()
    )
    if request.reuse:
        windows = numpy.concatenate(
            (
                windows,
                numpy.stack(
                    [
                        numpy.frombuffer(item.bytes_value(), dtype="<f4")
                        for item in request.reuse
                    ]
                ),
            )
        )
        window_ids += tuple(item.input_id for item in request.reuse)
    corpus_time = time.monotonic() - before
    before = time.monotonic()
    facet_ids, facets, facet_omissions = _encode(
        request.facets, tokenizer, model, numpy, batch_size
    )
    rankings = []
    for facet_id, vector in zip(facet_ids, facets, strict=True):
        scores = (windows @ vector).tolist()
        candidates = sorted(
            (
                ScoredCandidate(window_id=window_id, score=score)
                for window_id, score in zip(window_ids, scores, strict=True)
            ),
            key=lambda item: (-item.score, item.window_id),
        )
        rankings.append(
            DenseRanking(facet_id=facet_id, candidates=tuple(candidates[:64]))
        )
    return DenseResult(
        input_digest=request.input_digest,
        identity=request.identity,
        environment=environment,
        prepared_windows=window_ids,
        encoded=encoded,
        rankings=tuple(rankings),
        window_omissions=window_omissions,
        facet_omissions=facet_omissions,
        diagnostics=_diagnostics(
            start, startup, corpus_time, time.monotonic() - before
        ),
    )


def rerank(
    request: RerankRequest, root: Path, batch_size: int, memory_bytes: int
) -> RerankResult:
    start = time.monotonic()
    ort, numpy, tokenizers, environment = load_numerical_runtime(request, memory_bytes)
    tokenizer, model = load_scoring_session(root, "reranker", ort, tokenizers)
    startup = time.monotonic() - start
    before = time.monotonic()
    scores: list[PairScore] = []
    omissions: list[TokenOmission] = []
    accepted: list[tuple[RerankPair, int]] = []
    for pair in request.pairs:
        count = len(
            tokenizer.encode(pair.query, pair.passage, add_special_tokens=True).ids
        )
        if count > TOKEN_LIMIT:
            omissions.append(
                TokenOmission(input_id=pair.pair_id, observed_tokens=count)
            )
        else:
            accepted.append((pair, count))
    for batch in _token_batches(accepted, batch_size):
        tokens = tokenize_batch(
            [(pair.query, pair.passage) for pair in batch], tokenizer, numpy
        )
        outputs = model.run(["logits"], tokens)
        if len(outputs) != 1:
            raise ValueError("Reranker returned an incorrect output count.")
        logits = outputs[0]
        if logits.shape != (len(batch), 1) or logits.dtype != numpy.float32:
            raise ValueError("Reranker must return exactly one float32 logit per pair.")
        if not bool(numpy.isfinite(logits).all()):
            raise ValueError("Reranker returned non-finite logits.")
        scores.extend(
            PairScore(pair_id=pair.pair_id, score=float(score))
            for pair, score in zip(batch, logits[:, 0].tolist(), strict=True)
        )
    return RerankResult(
        input_digest=request.input_digest,
        identity=request.identity,
        environment=environment,
        scores=tuple(scores),
        omissions=tuple(omissions),
        diagnostics=_diagnostics(start, startup, rerank=time.monotonic() - before),
    )


def _verify_runtime_lock(runtime: RuntimeLock) -> None:
    actual_platform = (
        platform.system(),
        platform.machine(),
        f"{sys.version_info.major}.{sys.version_info.minor}",
    )
    if actual_platform != (runtime.system, runtime.machine, runtime.python_version):
        raise ValueError("Managed runtime platform or Python version mismatch.")
    versions = {
        re.sub(
            r"[-_.]+", "-", distribution.metadata["Name"].lower()
        ): distribution.version
        for distribution in importlib.metadata.distributions()
    }
    expected = {
        re.sub(r"[-_.]+", "-", package.name): package.version
        for package in runtime.packages
    }
    if versions != expected:
        raise ValueError(
            "Managed runtime installed package closure differs from the trusted lock."
        )
    requirements = importlib.import_module("packaging.requirements")
    for package in runtime.packages:
        for text in importlib.metadata.requires(package.name) or ():
            requirement = requirements.Requirement(text)
            if requirement.marker is not None and not requirement.marker.evaluate(
                {"extra": ""}
            ):
                continue
            name = re.sub(r"[-_.]+", "-", requirement.name.lower())
            if (
                requirement.url
                or name not in versions
                or versions[name] not in requirement.specifier
            ):
                raise ValueError(
                    f"Managed runtime has an unsatisfied dependency: {text}"
                )


def verify(assets: PreparedAssets, runtime: RuntimeLock, memory_bytes: int) -> None:
    """Exercise the exact local tokenizer, graph, and output policies before publication."""
    limit_address_space(memory_bytes)
    _verify_runtime_lock(runtime)
    validate_onnx_graphs(assets, None)
    request = DenseRequest(
        identity=assets.identity,
        windows=(ScoringText(input_id="setup-window", text="local integrity check"),),
        facets=(ScoringText(input_id="setup-query", text="local integrity check"),),
    )
    result = dense(request, assets.root, 1, memory_bytes)
    result.validate_request(request)
    if result.window_omissions or result.facet_omissions:
        raise ValueError("Managed encoder failed its synthetic input policy check.")
    pairs = RerankRequest(
        identity=assets.identity,
        pairs=(
            RerankPair(
                pair_id="setup-pair",
                role_id="setup",
                facet_id="setup-query",
                window_id="setup-window",
                query="local integrity check",
                passage="local integrity check",
            ),
        ),
    )
    ranked = rerank(pairs, assets.root, 1, memory_bytes)
    ranked.validate_request(pairs)
    if ranked.omissions:
        raise ValueError("Managed reranker failed its synthetic input policy check.")


def main() -> int:
    if len(sys.argv) != 4:
        raise ValueError(
            "The local numerical worker requires its memory limit, request and prepared asset directory."
        )
    memory_bytes = int(sys.argv[1])
    if memory_bytes <= 0:
        raise ValueError("Invalid numerical worker memory limit.")
    limit_address_space(memory_bytes)
    path, root = Path(sys.argv[2]), Path(sys.argv[3])
    payload = json.loads(read_contained_bytes(path.parent, path.name, 256 * 1024**2))
    batch_size = payload["batch_size"]
    if type(batch_size) is not int or not 1 <= batch_size <= SCORING_BATCH_SIZE:
        raise ValueError("Invalid numerical worker resource policy.")
    manifest = AssetManifest.model_validate(payload["manifest"])
    assets = PreparedAssets(manifest.identity, root, manifest)
    if payload.get("operation") == "verify":
        verify(assets, RuntimeLock.model_validate(payload["runtime"]), memory_bytes)
        print(json.dumps({"verified": ["runtime", "graphs", "encoder", "reranker"]}))
        return 0
    validate_onnx_graphs(assets, None)
    if payload["request"].get("identity") != manifest.identity.model_dump(mode="json"):
        raise ValueError("Numerical request identity disagrees with prepared assets.")
    result: DenseResult | RerankResult
    if payload["request"].get("phase") == "dense":
        result = dense(
            DenseRequest.model_validate(payload["request"]),
            root,
            batch_size,
            memory_bytes,
        )
    else:
        result = rerank(
            RerankRequest.model_validate(payload["request"]),
            root,
            batch_size,
            memory_bytes,
        )
    print(result.model_dump_json())
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError, ImportError, RuntimeError, MemoryError) as exc:
        print(f"Local memory scoring failed: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
