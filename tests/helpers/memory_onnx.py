"""Minimal selected-runtime boundary doubles, never numerical quality evidence."""

import math
from types import SimpleNamespace
from unittest.mock import Mock


class Array:
    def __init__(self, values, dtype="float32"):
        self.values = values
        self.dtype = dtype
        self.shape = (len(values), len(values[0]) if values else 1024)

    def __iter__(self):
        return iter(self.values)

    def __matmul__(self, vector):
        return Values(
            [
                sum(a * b for a, b in zip(row, vector, strict=True))
                for row in self.values
            ]
        )

    def __getitem__(self, key):
        assert key == (slice(None), 0)
        return Values([row[0] for row in self.values])

    def __truediv__(self, other):
        return Array(
            [
                [value / norm[0] for value in row]
                for row, norm in zip(self.values, other.values, strict=True)
            ]
        )

    def __le__(self, value):
        return SimpleNamespace(
            any=lambda: any(item <= value for row in self.values for item in row)
        )


class Values:
    def __init__(self, values):
        self.values = values

    def tolist(self):
        return self.values


class Hidden:
    def __init__(self, count, width, model):
        self.shape = (count, width, model.dimensions)
        self.dtype = model.dtype
        self.tensor = Array(
            [
                [model.embedding_value] + [0.0] * (model.dimensions - 1)
                for _ in range(count)
            ]
        )

    def __getitem__(self, key):
        assert key == (slice(None), 0, slice(None))
        return self.tensor


class Tokenizer:
    def __init__(self):
        self.calls = []
        self.padding = False
        self.truncation = False

    def no_truncation(self):
        self.truncation = False

    def no_padding(self):
        self.padding = False

    def enable_padding(self, **kwargs):
        assert kwargs == {"direction": "right", "pad_id": 1, "pad_token": "<pad>"}
        self.padding = True

    def encode(self, text, pair=None, add_special_tokens=True):
        assert add_special_tokens and not self.truncation
        self.calls.append((text, pair, self.padding))
        count = len(text) + len(pair or "") + (4 if pair is not None else 2)
        return SimpleNamespace(ids=[2] * count, attention_mask=[1] * count)

    def encode_batch(self, texts, add_special_tokens):
        assert self.padding and add_special_tokens
        encodings = [
            self.encode(*text) if isinstance(text, tuple) else self.encode(text)
            for text in texts
        ]
        width = max(len(item.ids) for item in encodings)
        for item in encodings:
            padding = width - len(item.ids)
            item.ids += [1] * padding
            item.attention_mask += [0] * padding
        return encodings


class Model:
    def __init__(
        self,
        dimensions=1024,
        logit=1.25,
        logit_columns=1,
        embedding_value=1.0,
        dtype="float32",
        count_delta=0,
        output_count=1,
    ):
        self.dimensions = dimensions
        self.embedding_value = embedding_value
        self.logit = logit
        self.logit_columns = logit_columns
        self.dtype = dtype
        self.count_delta = count_delta
        self.output_count = output_count
        self.calls = []
        self.disable_fallback = Mock()

    def get_providers(self):
        return ["CPUExecutionProvider"]

    def run(self, outputs, tokens):
        self.calls.append((outputs, tokens))
        assert set(tokens) == {"input_ids", "attention_mask"}
        assert all(value.dtype == "int64" for value in tokens.values())
        count, width = tokens["input_ids"].shape
        count += self.count_delta
        output = (
            Hidden(count, width, self)
            if outputs == ["token_embeddings"]
            else Array(
                [[self.logit] * self.logit_columns for _ in range(count)], self.dtype
            )
        )
        return [output] * self.output_count


def norm(array, axis, keepdims):
    assert axis == 1 and keepdims
    return Array(
        [[math.sqrt(sum(value * value for value in row))] for row in array.values]
    )


def concatenate(batches, axis):
    assert axis == 0
    return Array([row for batch in batches for row in batch.values])


def empty(shape, dtype):
    assert shape == (0, 1024)
    return Array([], dtype)


def install_runtime(monkeypatch, model=None):
    from crewplane.cli.memory import scorer

    tokenizer = Tokenizer()
    model = model or Model()
    numpy = SimpleNamespace(
        float32="float32",
        int64="int64",
        asarray=Array,
        isfinite=lambda array: SimpleNamespace(
            all=lambda: all(
                math.isfinite(value) for row in array.values for value in row
            )
        ),
        linalg=SimpleNamespace(norm=norm),
        concatenate=concatenate,
        empty=empty,
    )
    ort = SimpleNamespace(
        disable_telemetry_events=Mock(),
        SessionOptions=SimpleNamespace,
        ExecutionMode=SimpleNamespace(ORT_SEQUENTIAL="sequential"),
        GraphOptimizationLevel=SimpleNamespace(ORT_ENABLE_ALL="all"),
        InferenceSession=Mock(return_value=model),
    )
    tokenizers = SimpleNamespace(
        Tokenizer=SimpleNamespace(from_file=Mock(return_value=tokenizer))
    )
    resource = SimpleNamespace(
        RLIMIT_AS=0,
        RLIM_INFINITY=-1,
        getrlimit=Mock(return_value=(-1, -1)),
        RUSAGE_SELF=0,
        setrlimit=Mock(),
        getrusage=Mock(return_value=SimpleNamespace(ru_maxrss=1234)),
    )
    modules = {
        "resource": resource,
        "numpy": numpy,
        "onnxruntime": ort,
        "tokenizers": tokenizers,
    }

    def graph_source(root, phase, options):
        del options
        return str(root / phase / "model.onnx")

    monkeypatch.setattr(scorer, "session_model_source", graph_source)
    monkeypatch.setattr(scorer.importlib, "import_module", modules.__getitem__)
    monkeypatch.setattr(
        scorer.importlib.metadata, "version", Mock(return_value="fixture")
    )
    return ort, tokenizers, tokenizer, resource
