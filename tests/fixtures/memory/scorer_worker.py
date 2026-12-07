"""Deterministic machine-output/cleanup fixture invoked through the real supervisor."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from crewplane.core.memory.scoring import (
    DenseRanking,
    DenseRequest,
    DenseResult,
    NumericalDiagnostics,
    NumericalEnvironment,
    PairScore,
    RerankRequest,
    RerankResult,
    ScoredCandidate,
)

mode, request_path = sys.argv[1:3]
path = Path(request_path)
raw_request = json.loads(path.read_bytes())["request"]
request = (
    DenseRequest.model_validate(raw_request)
    if raw_request["phase"] == "dense"
    else RerankRequest.model_validate(raw_request)
)
if mode == "descendant":
    (path.parent / "descendant").write_text(str(os.getpid()), encoding="utf-8")
    while True:
        time.sleep(1)
if mode in {"descendant-wait", "descendant-exit"}:
    child = subprocess.Popen(
        [sys.executable, __file__, "descendant", str(path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 5
    while not (path.parent / "descendant").exists():
        if time.monotonic() >= deadline:
            raise TimeoutError("Fixture descendant never became ready.")
        time.sleep(0.01)
if mode in {"wait", "descendant-wait"}:
    (path.parent / "ready").write_text(str(os.getpid()), encoding="utf-8")
    while True:
        time.sleep(1)
if mode == "nonzero":
    print("fixture failure", file=sys.stderr)
    raise SystemExit(7)
if mode == "malformed":
    print("not json")
    raise SystemExit(0)
result: DenseResult | RerankResult
if isinstance(request, DenseRequest):
    result = DenseResult(
        input_digest=request.input_digest,
        identity=request.identity,
        environment=NumericalEnvironment(
            python="fixture",
            onnxruntime="fixture",
            numpy="fixture",
            tokenizers="fixture",
            onnx="fixture",
            machine="fixture",
            processor="fixture",
        ),
        prepared_windows=tuple(item.input_id for item in request.windows),
        rankings=tuple(
            DenseRanking(
                facet_id=facet.input_id,
                candidates=tuple(
                    ScoredCandidate(window_id=item.input_id, score=0.0)
                    for item in sorted(request.windows, key=lambda item: item.input_id)[
                        :64
                    ]
                ),
            )
            for facet in request.facets
        ),
        diagnostics=NumericalDiagnostics(
            startup_seconds=0,
            corpus_seconds=0,
            query_seconds=0,
            rerank_seconds=0,
            elapsed_seconds=0,
            peak_memory_bytes=0,
        ),
    )
else:
    result = RerankResult(
        input_digest=request.input_digest,
        identity=request.identity,
        environment=NumericalEnvironment(
            python="fixture",
            onnxruntime="fixture",
            numpy="fixture",
            tokenizers="fixture",
            onnx="fixture",
            machine="fixture",
            processor="fixture",
        ),
        scores=tuple(
            PairScore(pair_id=pair.pair_id, score=0.75) for pair in request.pairs
        ),
        diagnostics=NumericalDiagnostics(
            startup_seconds=0,
            corpus_seconds=0,
            query_seconds=0,
            rerank_seconds=0,
            elapsed_seconds=0,
            peak_memory_bytes=0,
        ),
    )
payload = result.model_dump(mode="json")
if mode == "mismatch":
    payload["input_digest"] = "0" * 64
if mode == "nan":
    payload["rankings"][0]["candidates"][0]["score"] = float("nan")
print(json.dumps(payload))
