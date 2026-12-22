"""Memory-saving ways to run the local ONNX embedding model (engine/onnx_memory.py)."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

from evolving_profile_api.engine import onnx_memory
from evolving_profile_api.engine.embeddings import OnnxEmbeddings


def test_length_groups_cover_every_text_once_and_stay_small():
    texts = ["短"] * 70 + ["长" * 500] * 9 + ["超长" * 5000]
    groups = onnx_memory.length_groups(texts)
    assert sorted(i for g in groups for i in g) == list(range(len(texts)))
    for g in groups:
        assert len(g) <= onnx_memory.GROUP_ROWS
        assert len(g) == 1 or len(g) * min(max(len(texts[i]) for i in g), 512) <= onnx_memory.GROUP_CHARS


def test_encode_returns_vectors_in_the_order_of_the_texts():
    class Tokenizer:
        def __call__(self, texts, **_):
            n = max(map(len, texts))
            return {
                "input_ids": np.array([[len(t)] * n for t in texts]),
                "attention_mask": np.ones((len(texts), n), dtype=np.int64),
            }

    class Session:
        def get_inputs(self):
            return [SimpleNamespace(name="input_ids")]

        def run(self, _names, inputs):
            return [inputs["input_ids"][..., None].astype(np.float32)]

    emb = OnnxEmbeddings(model_id="m", dimensions=1, normalize=False)
    emb._tokenizer, emb._session = Tokenizer(), Session()
    texts = ["a" * n for n in (900, 3, 400, 1, 600, 2)]
    assert [v[0] for v in emb.encode(texts)] == [900, 3, 400, 1, 600, 2]
    assert emb.encode([]) == []


def test_mapped_model_falls_back_to_the_original_path(monkeypatch, tmp_path):
    monkeypatch.setenv(onnx_memory.ENV_CACHE_DIR, str(tmp_path / "cache"))
    assert onnx_memory.mapped_model("/no/such/model.onnx") == "/no/such/model.onnx"
    broken = tmp_path / "model.onnx"
    broken.write_bytes(b"not a model")
    assert onnx_memory.mapped_model(str(broken)) == str(broken)
    assert list((tmp_path / "cache").iterdir()) == []  # nothing half-built stays behind
    monkeypatch.setenv(onnx_memory.ENV_SWITCH, "false")
    assert onnx_memory.mapped_model(str(broken)) == str(broken)


def test_mapped_model_is_built_once(monkeypatch, tmp_path):
    pytest.importorskip("onnxruntime")
    source = tmp_path / "model.onnx"
    source.write_bytes(b"x")
    monkeypatch.setenv(onnx_memory.ENV_CACHE_DIR, str(tmp_path / "cache"))
    runs = []

    def convert(cmd, **_):
        runs.append(cmd)
        for name in (cmd[-1], cmd[-1] + "_data"):
            open(name, "wb").close()

    monkeypatch.setattr(onnx_memory.subprocess, "run", convert)
    first = onnx_memory.mapped_model(str(source))
    assert first != str(source) and onnx_memory.mapped_model(str(source)) == first
    assert len(runs) == 1


def test_only_checked_tokenizers_skip_transformers(tmp_path):
    (tmp_path / "tokenizer.json").write_text("{}")
    assert not onnx_memory._is_xlm_roberta(str(tmp_path / "tokenizer.json"))
    (tmp_path / "tokenizer_config.json").write_text(json.dumps({"tokenizer_class": "BertTokenizer"}))
    assert not onnx_memory._is_xlm_roberta(str(tmp_path / "tokenizer.json"))
    (tmp_path / "tokenizer_config.json").write_text(json.dumps({"tokenizer_class": "XLMRobertaTokenizer"}))
    assert onnx_memory._is_xlm_roberta(str(tmp_path / "tokenizer.json"))
