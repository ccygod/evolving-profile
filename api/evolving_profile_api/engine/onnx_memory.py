"""Run a local ONNX embedding model in a fraction of the memory, with bit-identical output.

Loaded the plain way, multilingual-e5-small (a 470 MB file) held about 2.2 GB per process, and both the API
and the worker load it (measured 2026-12-21, onnxruntime 1.29, macOS arm64):

* parsing the single-file model leaves its 470 MB buffer and a second copy in the heap. ``mapped_model``
  has onnxruntime write the optimized graph once with the weights in a side file; loading that maps the
  weights from disk, so they are shared between processes and never go to swap (1180 MB -> 84 MB);
* a batch of 32 long texts grows the scratch arena by several hundred MB and keeps it.
  ``length_groups`` runs few long texts at a time, ``shrinking_run_options`` hands the scratch back;
* ``transformers`` pulls in torch only to read a ``tokenizer.json`` (~200 MB). ``load_tokenizer`` reads it
  with the ``tokenizers`` library directly.

Everything falls back to the plain way when a step is not possible.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

ENV_SWITCH = "EVOLVING_PROFILE_API_EMBEDDINGS_ONNX_MAPPED"
ENV_CACHE_DIR = "EVOLVING_PROFILE_API_EMBEDDINGS_ONNX_MAPPED_DIR"
#: false = the ``tokenizers`` library.
ENV_SPM = "EVOLVING_PROFILE_API_EMBEDDINGS_ONNX_SENTENCEPIECE"
DEFAULT_CACHE_DIR = "~/.evolving-profile/cache/onnx-mapped"
CONVERT_TIMEOUT_SECONDS = 180
#: Upper bound on rows x longest text (characters) per run; a character is at most about one token here.
GROUP_CHARS = 2048
GROUP_ROWS = 32

_CONVERT = """
import sys, onnxruntime as ort
source, target = sys.argv[1:3]
options = ort.SessionOptions()
options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_EXTENDED
options.optimized_model_filepath = target
options.add_session_config_entry("session.optimized_model_external_initializers_file_name", "model.onnx_data")
options.add_session_config_entry("session.optimized_model_external_initializers_min_size_in_bytes", "1024")
# Also store the weights in the layout the kernels want: otherwise every process builds its own 73 MB copy.
options.add_session_config_entry("session.save_external_prepacked_constant_initializers", "1")
ort.InferenceSession(source, options, providers=["CPUExecutionProvider"])
"""


def mapped_model(model_path: str) -> str:
    """Path of the copy whose weights can be mapped from disk; ``model_path`` itself when there is none."""
    if os.getenv(ENV_SWITCH, "true").strip().lower() in ("0", "false", "no", "off"):
        return model_path
    work = None
    try:
        import onnxruntime as ort

        source = Path(model_path).resolve(strict=True)
        stat = source.stat()
        key = hashlib.sha256(f"{source}|{stat.st_size}|{stat.st_mtime_ns}|{ort.__version__}|prepacked".encode()).hexdigest()
        root = Path(os.getenv(ENV_CACHE_DIR, "").strip() or DEFAULT_CACHE_DIR).expanduser()
        target = root / key[:16]
        if not (target / "model.onnx").exists():
            root.mkdir(parents=True, exist_ok=True)
            work = tempfile.mkdtemp(prefix="building-", dir=root)
            # In a child process: converting needs the very memory this is meant to save.
            subprocess.run(
                [sys.executable, "-c", _CONVERT, str(source), os.path.join(work, "model.onnx")],
                check=True, capture_output=True, timeout=CONVERT_TIMEOUT_SECONDS,
            )
            if not os.path.exists(os.path.join(work, "model.onnx_data")):
                raise RuntimeError("no external weights were written")
            try:
                os.rename(work, target)
                work = None
            except OSError:
                if not (target / "model.onnx").exists():  # otherwise another process finished first
                    raise
        return str(target / "model.onnx")
    except Exception as exc:  # noqa: BLE001 - only a memory saving, never a reason not to start
        logger.info("Embeddings: weights loaded into memory, no mapped copy (%s)", exc)
        return model_path
    finally:
        if work:
            shutil.rmtree(work, ignore_errors=True)


def shrinking_run_options() -> Any:
    try:
        import onnxruntime as ort

        options = ort.RunOptions()
        options.add_run_config_entry("memory.enable_memory_arena_shrinkage", "cpu:0")
        return options
    except Exception:  # noqa: BLE001
        return None


def length_groups(texts: list[str]) -> list[list[int]]:
    """Indexes of ``texts`` in runs of similar length, each small enough to stay cheap."""
    groups: list[list[int]] = []
    current: list[int] = []
    for i in sorted(range(len(texts)), key=lambda i: len(texts[i])):
        # Ascending, so this text is the longest of its group.
        if current and (len(current) >= GROUP_ROWS or (len(current) + 1) * min(len(texts[i]), 512) > GROUP_CHARS):
            groups.append(current)
            current = []
        current.append(i)
    if current:
        groups.append(current)
    return groups


class _FastTokenizer:
    """The one call ``OnnxEmbeddings`` makes on a transformers tokenizer, on the ``tokenizers`` library."""

    def __init__(self, path: str, max_tokens: int) -> None:
        from tokenizers import Tokenizer, pre_tokenizers

        self._tokenizer = Tokenizer.from_file(path)
        # What transformers does for this tokenizer class. The file alone also emits a token for trailing
        # whitespace, which shifts the vector away from the stored ones (cosine 0.998).
        self._tokenizer.pre_tokenizer = pre_tokenizers.Sequence(
            [pre_tokenizers.WhitespaceSplit(), pre_tokenizers.Metaspace(replacement="▁", prepend_scheme="always")]
        )
        self._tokenizer.enable_truncation(max_tokens)
        pad = self._tokenizer.token_to_id("<pad>")
        if pad is None:
            raise ValueError("tokenizer has no <pad> token")
        self._tokenizer.enable_padding(pad_id=pad, pad_token="<pad>")

    def __call__(self, texts: list[str], **_: Any) -> dict[str, Any]:
        import numpy as np

        rows = self._tokenizer.encode_batch(list(texts))
        return {
            "input_ids": np.array([r.ids for r in rows], dtype=np.int64),
            "attention_mask": np.array([r.attention_mask for r in rows], dtype=np.int64),
        }


class SpmTokenizer:
    """The XLM-RoBERTa tokenizer on sentencepiece: 58 MB where ``tokenizers`` takes 305 MB for the 250k pieces.

    33975 stored texts: the ids differ for 2, both in where a run of box-drawing characters is split."""

    _SPECIAL = {"<s>": 0, "<pad>": 1, "</s>": 2, "<unk>": 3, "<mask>": 250001}
    _split = re.compile(r"(<s>|<pad>|</s>|<unk>|\s*<mask>)")

    def __init__(self, path: str, max_tokens: int) -> None:
        self._processor = _spm_processor(path)
        self._max_tokens = max_tokens

    def ids(self, text: str) -> list[int]:
        """Token ids without the surrounding ``<s> ... </s>``."""
        out: list[int] = []
        for part in self._split.split(text) if "<" in text else (text,):
            special = self._SPECIAL.get(part.strip())
            if special is not None:
                out.append(special)
            elif part:  # the model's own ids, shifted by fairseq's extra <pad>; 0 is its <unk>
                out.extend(i + 1 if i else 3 for i in self._processor.encode(part))
        return out

    def __call__(self, texts: list[str], **_: Any) -> dict[str, Any]:
        import numpy as np

        rows = [[0, *self.ids(t)[: self._max_tokens - 2], 2] for t in texts]
        ids = np.full((len(rows), max(map(len, rows))), 1, dtype=np.int64)
        mask = np.zeros_like(ids)
        for i, row in enumerate(rows):
            ids[i, : len(row)] = row
            mask[i, : len(row)] = 1
        return {"input_ids": ids, "attention_mask": mask}


_processors: dict[str, Any] = {}


def _spm_processor(path: str) -> Any:
    """One processor per file content: E5 and bge-reranker-v2-m3 ship the same vocabulary."""
    key = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    if key not in _processors:
        import sentencepiece

        _processors[key] = sentencepiece.SentencePieceProcessor(model_file=path)
    return _processors[key]


def _tokenizer_file(name_or_path: str) -> str | None:
    local = Path(name_or_path).expanduser() / "tokenizer.json"
    if local.is_file():
        return str(local)
    try:
        from huggingface_hub import try_to_load_from_cache

        found = try_to_load_from_cache(name_or_path, "tokenizer.json")
        return found if isinstance(found, str) else None
    except Exception:  # noqa: BLE001
        return None


def _is_xlm_roberta(tokenizer_file: str) -> bool:
    """Only the E5 / BGE-M3 family has been checked to tokenize identically without transformers."""
    try:
        config = json.loads(Path(tokenizer_file).with_name("tokenizer_config.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return str(config.get("tokenizer_class", "")).startswith("XLMRoberta")


def load_tokenizer(name_or_path: str, max_tokens: int) -> Any:
    path = _tokenizer_file(name_or_path)
    if path and _is_xlm_roberta(path):
        spm = Path(path).with_name("sentencepiece.bpe.model")
        if spm.is_file() and os.getenv(ENV_SPM, "true").strip().lower() not in ("0", "false", "no", "off"):
            try:
                return SpmTokenizer(str(spm), max_tokens)
            except Exception as exc:  # noqa: BLE001
                logger.info("Embeddings: sentencepiece not usable, using tokenizers (%s)", exc)
        try:
            return _FastTokenizer(path, max_tokens)
        except Exception as exc:  # noqa: BLE001
            logger.info("Embeddings: tokenizer.json not usable directly, using transformers (%s)", exc)
    from transformers import AutoTokenizer

    return AutoTokenizer.from_pretrained(name_or_path)
