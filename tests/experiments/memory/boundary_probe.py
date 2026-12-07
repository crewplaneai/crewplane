"""Check real scorer token boundaries and mixed-length batches using local assets."""

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

from crewplane.cli.memory import scorer
from crewplane.core.memory.policy import SCORING_BATCH_SIZE, SCORING_MEMORY_BYTES
from crewplane.core.memory.scoring import (
    DenseRequest,
    NumericalIdentity,
    RerankPair,
    RerankRequest,
    ScoringText,
)


def _identity(root: Path, inventory: dict[str, Any]) -> NumericalIdentity:
    assets = inventory["inventory"]
    for asset in assets:
        path = root / asset["path"]
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != asset["sha256"]:
            raise ValueError(f"Publisher digest mismatch: {path}")
    return NumericalIdentity(
        encoder_revision="5617a9f61b028005a4858fdac845db406aefb181",
        reranker_revision="6f5ff65298512715a1e669753bc754d2bc8f367b",
        assets_digest=_digest(assets),
        tokenizer_digest=_digest(
            [x for x in assets if x["path"].endswith("/tokenizer.json")]
        ),
        # This direct worker probe never performs calibrated admission.
        admission_threshold=0.0,
        **inventory["numerical_policy"],
    )


def _digest(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _run(root: Path, phase: str, identity: NumericalIdentity) -> dict[str, Any]:
    scorer.limit_address_space(SCORING_MEMORY_BYTES)
    import numpy as np
    from tokenizers import Tokenizer

    # Repeating this exact fragment contributes one token in each pinned tokenizer.
    tokenizer = Tokenizer.from_file(str(root / phase / "tokenizer.json"))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    lengths = (8191, 8192, 8193)
    short = "local integrity check"
    texts = [short, *(" x" * (length - 2) for length in lengths)]
    pairs = [(short, short), *((" x", " x" * (length - 5)) for length in lengths)]
    encodings = (
        [tokenizer.encode(text).ids for text in texts]
        if phase == "encoder"
        else [tokenizer.encode(query, passage).ids for query, passage in pairs]
    )
    assert tuple(map(len, encodings[1:])) == lengths
    expected_calls = encodings[:-1]
    if phase == "encoder":
        expected_calls = [*expected_calls, encodings[0]]
    observed: list[int] = []
    outputs: list[list[float]] = []
    load = scorer.load_scoring_session

    class RecordedSession:
        def __init__(self, session: Any) -> None:
            self.session = session

        def run(self, names: list[str], inputs: dict[str, Any]) -> list[Any]:
            tokens = expected_calls[len(observed)]
            assert inputs["input_ids"].tolist() == [tokens]
            assert inputs["attention_mask"].tolist() == [[1] * len(tokens)]
            result = self.session.run(names, inputs)
            first = result[0][0]
            if phase == "encoder":
                first = first[0] / np.linalg.norm(first[0])
            assert np.isfinite(first).all()
            observed.append(len(tokens))
            outputs.append(first.tolist())
            return result

    def record_session(
        root: Path, phase: str, ort: Any, tokenizers: Any
    ) -> tuple[Any, Any]:
        worker_tokenizer, session = load(root, phase, ort, tokenizers)
        assert worker_tokenizer.truncation is None
        return worker_tokenizer, RecordedSession(session)

    input_ids = ("short", *(str(length) for length in lengths))
    with patch.object(scorer, "load_scoring_session", new=record_session):
        if phase == "encoder":
            request = DenseRequest(
                identity=identity,
                windows=tuple(
                    ScoringText(input_id=name, text=text)
                    for name, text in zip(input_ids, texts, strict=True)
                ),
                facets=(ScoringText(input_id="query", text=short),),
            )
            dense = scorer.dense(
                request, root, SCORING_BATCH_SIZE, SCORING_MEMORY_BYTES
            )
            assert dense.prepared_windows == input_ids[:-1]
            assert {c.window_id for c in dense.rankings[0].candidates} == set(
                input_ids[:-1]
            )
            dense.validate_request(request)
            omissions = dense.window_omissions
            diagnostics = dense.diagnostics
        else:
            request = RerankRequest(
                identity=identity,
                pairs=tuple(
                    RerankPair(
                        pair_id=name,
                        role_id="executor",
                        facet_id="query",
                        window_id=name,
                        query=query,
                        passage=passage,
                    )
                    for name, (query, passage) in zip(input_ids, pairs, strict=True)
                ),
            )
            ranked = scorer.rerank(
                request, root, SCORING_BATCH_SIZE, SCORING_MEMORY_BYTES
            )
            assert tuple(score.pair_id for score in ranked.scores) == input_ids[:-1]
            ranked.validate_request(request)
            omissions = ranked.omissions
            diagnostics = ranked.diagnostics
    assert observed == list(map(len, expected_calls))
    assert [(x.input_id, x.observed_tokens) for x in omissions] == [("8193", 8193)]
    return {
        "phase": phase,
        "identity": identity.model_dump(mode="json"),
        "graph_input_lengths": observed,
        "outputs": dict(zip(input_ids[:-1], outputs[:3], strict=True)),
        "omissions": [x.model_dump() for x in omissions],
        "diagnostics": diagnostics.model_dump(),
    }


def _publisher_session_source(root: Path, phase: str, options: Any) -> str:
    options.intra_op_num_threads = 4
    return str(root / phase / "model.onnx")


def _masked_tokens(
    phase: str, width: int, tokenizer: Any, numpy: Any
) -> dict[str, Any]:
    short = "local integrity check"
    texts: list[str] | list[tuple[str, str]]
    if phase == "encoder":
        texts = [short, " x" * (width - 2)]
        short_length = len(tokenizer.encode(short).ids)
    else:
        texts = [(short, short), (" x", " x" * (width - 5))]
        short_length = len(tokenizer.encode(short, short).ids)
    assert 0 < short_length < width
    tokens = scorer.tokenize_batch(texts, tokenizer, numpy)
    expected_mask = numpy.arange(width) < numpy.array([short_length, width])[:, None]
    numpy.testing.assert_array_equal(tokens["attention_mask"], expected_mask)
    assert (tokens["input_ids"][0, short_length:] == 1).all()
    return tokens


def _compare_masked_outputs(
    phase: str, tokens: dict[str, Any], publisher: Any, rewritten: Any, numpy: Any
) -> dict[str, Any]:
    output_name = "token_embeddings" if phase == "encoder" else "logits"
    (expected,) = publisher.run([output_name], tokens)
    (actual,) = rewritten.run([output_name], tokens)
    width = tokens["input_ids"].shape[1]
    shape = (2, width, 1024) if phase == "encoder" else (2, 1)
    assert expected.shape == actual.shape == shape
    assert expected.dtype == actual.dtype == numpy.float32
    assert numpy.isfinite(expected).all() and numpy.isfinite(actual).all()
    # This threshold detects regressions against the publisher graphs on these
    # inputs. Production admission uses the producer's authenticated criteria.
    tolerance = 1e-5
    numpy.testing.assert_allclose(
        actual, expected, rtol=0, atol=tolerance, err_msg=f"{phase}, width {width}"
    )
    row_errors = numpy.abs(actual - expected).reshape(2, -1).max(axis=1)
    result = {
        "padded_width": width,
        "unpadded_lengths": tokens["attention_mask"].sum(axis=1).tolist(),
        "absolute_tolerance": tolerance,
        "max_abs_by_row": row_errors.tolist(),
    }
    if phase == "encoder":
        expected_cls = expected[:, 0, :]
        actual_cls = actual[:, 0, :]
        expected_cls = expected_cls / numpy.linalg.norm(
            expected_cls, axis=1, keepdims=True
        )
        actual_cls = actual_cls / numpy.linalg.norm(actual_cls, axis=1, keepdims=True)
        numpy.testing.assert_allclose(actual_cls, expected_cls, rtol=0, atol=tolerance)
        result["max_abs_normalized_cls_by_row"] = (
            numpy.abs(actual_cls - expected_cls).max(axis=1).tolist()
        )
    else:
        result["publisher_logits"] = expected[:, 0].tolist()
        result["rewritten_logits"] = actual[:, 0].tolist()
    return result


def _run_masked_batch(
    root: Path, phase: str, identity: NumericalIdentity
) -> dict[str, Any]:
    request = DenseRequest(identity=identity, windows=(), facets=())
    ort, numpy, tokenizers, environment = scorer.load_numerical_runtime(
        request, SCORING_MEMORY_BYTES
    )
    tokenizer, rewritten = scorer.load_scoring_session(root, phase, ort, tokenizers)
    with patch.object(scorer, "session_model_source", new=_publisher_session_source):
        _, publisher = scorer.load_scoring_session(root, phase, ort, tokenizers)
    return {
        "phase": phase,
        "identity": identity.model_dump(mode="json"),
        "environment": environment.model_dump(),
        "comparisons": [
            _compare_masked_outputs(
                phase,
                _masked_tokens(phase, width, tokenizer, numpy),
                publisher,
                rewritten,
                numpy,
            )
            for width in (128, 129)
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model_root", type=Path)
    parser.add_argument("publisher_inventory", type=Path)
    parser.add_argument("phase", choices=("encoder", "reranker"))
    parser.add_argument(
        "--masked-batch",
        action="store_true",
        help="Compare mixed-length batches with the unmodified publisher graph.",
    )
    args = parser.parse_args()
    inventory = json.loads(args.publisher_inventory.read_bytes())
    identity = _identity(args.model_root, inventory)
    if args.masked_batch:
        # Match the managed worker's thread limits while both sessions are loaded.
        with patch.dict(
            os.environ,
            {
                "OPENBLAS_NUM_THREADS": "1",
                "OMP_NUM_THREADS": "1",
                "MKL_NUM_THREADS": "1",
                "TOKENIZERS_PARALLELISM": "false",
            },
        ):
            result = _run_masked_batch(args.model_root, args.phase, identity)
    else:
        result = _run(args.model_root, args.phase, identity)
    print(json.dumps(result))


if __name__ == "__main__":
    main()
