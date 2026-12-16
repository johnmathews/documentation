"""ONNX Runtime cross-encoder reranker for L2 of the hybrid search pipeline.

Mirrors the patterns in :mod:`docserver.embedding`: lazy download from HF Hub
with a pinned revision, ``functools.cached_property`` for the ONNX session and
tokenizer (built once under a lock), inference inside the shared
:data:`~docserver.embedding.INFERENCE_SLOT`, and a singleton accessed via
:func:`get_reranker`. The Dockerfile
pre-bakes the model into ``/app/reranker-cache`` so production never has to
hit the network on cold start.

Speed (issue 23, ADR 0004): pairs are cut to ``max_tokens`` (default 256,
``DOCSERVER_RERANK_MAX_TOKENS``) and scored in batches of similar length, so a
short pair is never padded to the longest pair of the whole candidate list. The
scores come back in candidate order. ``DOCSERVER_ORT_THREADS`` sets the
session's intra-op threads. :func:`configure_reranker` applies both settings.

Failure mode: if the model fails to load or score (network down on cold
cache, corrupt file, unexpected ONNX output shape), :func:`rerank` logs at
ERROR and returns the input candidates unchanged. Search must never 500
because the reranker is sick.
"""

from __future__ import annotations

import logging
import os
import threading
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import numpy as np
import numpy.typing as npt

from docserver.config import DEFAULT_RERANK_MAX_TOKENS
from docserver.embedding import INFERENCE_SLOT, SearchAbandoned, SlotWait, inference_slot

if TYPE_CHECKING:
    from docserver.knowledge_base import SearchResult

logger = logging.getLogger(__name__)

_MODEL_REPO = "cross-encoder/ms-marco-MiniLM-L6-v2"
# Pinned to the commit that exposes onnx/model_quint8_avx2.onnx with the
# tokenizer.json schema we expect. Bump this only after verifying the new
# revision still ships the int8 ONNX variant and the tokenizer is compatible.
_MODEL_REVISION = "c5ee24cb16019beea0893ab7796b1df96625c6b8"

# Activation memory is roughly batch * seq_len * hidden * layers * bytes. At
# batch=50 and seq_len=512 the transient tensors tip the docserver container
# (1024 MB cgroup) into OOM during the first search after the embedding model
# loads. Batch=8 matches the embedding model's _DEFAULT_EMBEDDING_BATCH_SIZE
# and keeps peak activation comfortably under 100 MB. Trades ~5-10 ms of
# throughput at 50 candidates for crash-free serving on the infra VM.
_RERANK_BATCH_SIZE = 8
# The tokenizer's [PAD] id; the attention mask and token type ids pad with 0.
_PAD_ID = 0

_HF_FILES = {
    "model.onnx": "onnx/model_quint8_avx2.onnx",
    "tokenizer.json": "tokenizer.json",
}

_IMAGE_CACHE = Path("/app/reranker-cache")


def _default_reranker_dir() -> Path:
    """Resolve the reranker model cache directory.

    Precedence (mirrors :func:`docserver.embedding._default_model_dir`):

    1. ``DOCSERVER_RERANKER_MODEL_DIR`` env var.
    2. ``/data/models/ms-marco-MiniLM-L6-v2`` — the persistent volume in
       Docker, seeded from ``/app/reranker-cache`` when empty.
    3. ``~/.cache/docserver/onnx_models/ms-marco-MiniLM-L6-v2`` for local dev.
    """
    env_dir = os.environ.get("DOCSERVER_RERANKER_MODEL_DIR")
    if env_dir:
        return Path(env_dir)

    container_path = Path("/data/models/ms-marco-MiniLM-L6-v2")
    if container_path.parent.parent.exists():
        if not container_path.exists() and _IMAGE_CACHE.exists():
            import shutil

            logger.info(
                "Seeding reranker cache from image layer %s -> %s",
                _IMAGE_CACHE,
                container_path,
                extra={"event": "reranker_seed"},
            )
            shutil.copytree(_IMAGE_CACHE, container_path)
        return container_path

    return Path.home() / ".cache" / "docserver" / "onnx_models" / "ms-marco-MiniLM-L6-v2"


def _download_model_files(target_dir: Path) -> None:
    """Download ONNX model and tokenizer from HuggingFace Hub."""
    from huggingface_hub import hf_hub_download

    target_dir.mkdir(parents=True, exist_ok=True)

    for local_name, repo_path in _HF_FILES.items():
        dest = target_dir / local_name
        if dest.exists():
            continue
        logger.info(
            "Downloading reranker file %s from %s",
            repo_path,
            _MODEL_REPO,
            extra={"event": "reranker_download_file"},
        )
        downloaded = hf_hub_download(
            repo_id=_MODEL_REPO,
            filename=repo_path,
            revision=_MODEL_REVISION,
            local_dir=str(target_dir),
        )
        downloaded_path = Path(downloaded)
        if downloaded_path != dest:
            downloaded_path.rename(dest)


class OnnxCrossEncoder:
    """ONNX-backed cross-encoder reranker for ms-marco-MiniLM-L6-v2.

    *max_tokens* cuts each ``[CLS] query [SEP] passage [SEP]`` pair (the
    passage side only); *ort_threads* sets the session's intra-op threads
    (None keeps ONNX Runtime's default).
    """

    def __init__(
        self,
        model_dir: str | Path | None = None,
        *,
        max_tokens: int = DEFAULT_RERANK_MAX_TOKENS,
        ort_threads: int | None = None,
    ) -> None:
        self._model_dir = Path(model_dir) if model_dir else _default_reranker_dir()
        self._model_ready = False
        self.max_tokens = max_tokens
        self.ort_threads = ort_threads
        # Guards the lazy load: functools.cached_property has no lock, so
        # concurrent first calls would each build an ONNX session.
        self._load_lock = threading.Lock()

        try:
            import onnxruntime

            self._ort = onnxruntime
        except ImportError as err:
            raise ImportError("onnxruntime is required: pip install onnxruntime") from err
        try:
            import tokenizers

            self._Tokenizer = tokenizers.Tokenizer
        except ImportError as err:
            raise ImportError("tokenizers is required: pip install tokenizers") from err

    def _ensure_model(self) -> None:
        if self._model_ready:
            return

        model_path = self._model_dir / "model.onnx"
        tokenizer_path = self._model_dir / "tokenizer.json"
        if model_path.exists() and tokenizer_path.exists():
            logger.info(
                "Reranker model loaded from cache at %s",
                self._model_dir,
                extra={"event": "reranker_cached"},
            )
            self._model_ready = True
            return

        logger.info(
            "Reranker model not found at %s, downloading...",
            self._model_dir,
            extra={"event": "reranker_download_start"},
        )
        _download_model_files(self._model_dir)
        logger.info(
            "Reranker model download complete",
            extra={"event": "reranker_download_done"},
        )
        self._model_ready = True

    @property
    def is_loaded(self) -> bool:
        """True once the ONNX session is in memory, so the next call is warm.

        Search telemetry reads this before a call to report a cold start.
        """
        return "_session" in self.__dict__

    def _load(self) -> None:
        """Make sure the model files, tokenizer and ONNX session are ready.

        Idempotent and cheap once loaded. The lock means concurrent first
        calls build exactly one session.
        """
        with self._load_lock:
            self._ensure_model()
            _ = self._tokenizer
            _ = self._session

    def unload(self) -> bool:
        unloaded = False
        with INFERENCE_SLOT, self._load_lock:
            for attr in ("_session", "_tokenizer"):
                if attr in self.__dict__:
                    del self.__dict__[attr]
                    unloaded = True
        if unloaded:
            logger.info(
                "Reranker model unloaded from memory",
                extra={"event": "reranker_unloaded"},
            )
        return unloaded

    @cached_property
    def _tokenizer(self) -> Any:
        # Cross-encoders see ``[CLS] query [SEP] passage [SEP]``. Truncate
        # only the second sequence so the query is never lost. No padding
        # here: _score_pairs pads each length-sorted batch to its own longest
        # pair.
        tokenizer = self._Tokenizer.from_file(str(self._model_dir / "tokenizer.json"))
        tokenizer.enable_truncation(max_length=self.max_tokens, strategy="only_second")
        return tokenizer

    @cached_property
    def _session(self) -> Any:
        so = self._ort.SessionOptions()
        so.log_severity_level = 3
        so.graph_optimization_level = self._ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        if self.ort_threads is not None:
            so.intra_op_num_threads = self.ort_threads

        providers = self._ort.get_available_providers()
        # CoreML is slower than CPU for this workload (mirrors embedding.py).
        providers = [p for p in providers if p != "CoreMLExecutionProvider"]

        return self._ort.InferenceSession(
            str(self._model_dir / "model.onnx"),
            providers=providers,
            sess_options=so,
        )

    def _score_pairs(self, query: str, passages: list[str]) -> npt.NDArray[np.float32]:
        """Run the cross-encoder over (query, passage) pairs in batches.

        Returns a 1-D array of logits, one per passage and in *passages*'
        order; higher = more relevant. Empty input returns an empty array
        without invoking the session.

        All pairs are tokenized at once, then batched shortest first, and each
        batch is padded only to its own longest pair. Batching in candidate
        order instead padded most pairs far past their length: sorting cut
        rerank time by about 40% (ADR 0004). The int8 model's scores depend a
        little on a pair's batch neighbours, so the order changes logits in
        the third decimal place, not the model.
        """
        if not passages:
            return np.zeros(0, dtype=np.float32)

        expected_inputs = {i.name for i in self._session.get_inputs()}
        encoded = self._tokenizer.encode_batch([(query, p) for p in passages])
        # Stable sort: equal lengths keep candidate order.
        order = sorted(range(len(encoded)), key=lambda i: len(encoded[i].ids))

        scores = np.empty(len(passages), dtype=np.float32)
        for start in range(0, len(order), _RERANK_BATCH_SIZE):
            idx = order[start : start + _RERANK_BATCH_SIZE]
            batch = [encoded[i] for i in idx]
            width = max(len(e.ids) for e in batch)

            input_ids = np.full((len(batch), width), _PAD_ID, dtype=np.int64)
            attention_mask = np.zeros((len(batch), width), dtype=np.int64)
            type_ids = np.zeros((len(batch), width), dtype=np.int64)
            for row, e in enumerate(batch):
                n = len(e.ids)
                input_ids[row, :n] = e.ids
                attention_mask[row, :n] = e.attention_mask
                type_ids[row, :n] = e.type_ids

            onnx_input: dict[str, npt.NDArray[np.int64]] = {
                "input_ids": input_ids,
                "attention_mask": attention_mask,
            }
            if "token_type_ids" in expected_inputs:
                onnx_input["token_type_ids"] = type_ids

            logits = self._session.run(None, onnx_input)[0]
            # ms-marco-MiniLM-L6-v2 outputs shape (batch, 1); squeeze the
            # singleton dim. Defensive against (batch,) too.
            # Put each score back at its candidate's position.
            scores[idx] = np.asarray(logits, dtype=np.float32).reshape(-1)

        return scores

    def _rerank(
        self,
        query: str,
        candidates: list[SearchResult],
        top_k: int,
        slot: SlotWait | None = None,
    ) -> list[SearchResult]:
        if not candidates:
            return []
        passages = [c["content"] for c in candidates]
        with inference_slot(slot, stage="rerank_slot"):
            self._load()
            scores = self._score_pairs(query, passages)

        # Build a parallel list of reranked candidates with the rerank score
        # added; preserve the original L1 ``score`` field for debugging.
        scored: list[tuple[float, SearchResult]] = []
        for cand, rerank_score in zip(candidates, scores, strict=True):
            new_cand = cast("SearchResult", dict(cand))
            new_cand["score"] = float(rerank_score)
            scored.append((float(rerank_score), new_cand))

        scored.sort(key=lambda x: x[0], reverse=True)
        return [c for _, c in scored[:top_k]]


_reranker: OnnxCrossEncoder | None = None
_reranker_lock = threading.Lock()
# (max_tokens, ort_threads) for the singleton; set by configure_reranker.
_settings: tuple[int, int | None] = (DEFAULT_RERANK_MAX_TOKENS, None)


def configure_reranker(*, max_tokens: int, ort_threads: int | None) -> None:
    """Set the singleton's pair length and ONNX threads (``init_app`` calls this).

    A reranker already built with other settings is dropped, so the next
    search builds one with these; the same settings keep the loaded one.
    """
    global _reranker, _settings
    with _reranker_lock:
        _settings = (max_tokens, ort_threads)
        if _reranker is not None and (_reranker.max_tokens, _reranker.ort_threads) != _settings:
            _reranker = None


def get_reranker() -> OnnxCrossEncoder:
    """Return the process-global reranker singleton (lazily constructed).

    Locked so concurrent first searches share one instance, and so one
    ONNX session.
    """
    global _reranker
    with _reranker_lock:
        if _reranker is None:
            max_tokens, ort_threads = _settings
            _reranker = OnnxCrossEncoder(max_tokens=max_tokens, ort_threads=ort_threads)
        return _reranker


def reranker_is_loaded() -> bool:
    """True when the reranker exists and its ONNX session is in memory.

    Reads the singleton without constructing it, so asking never fails:
    building the reranker can raise (unwritable model cache, missing
    onnxruntime), and that must happen inside :func:`rerank_detailed`'s
    fallback.
    """
    return _reranker is not None and _reranker.is_loaded


def rerank_detailed(
    query: str,
    candidates: list[SearchResult],
    top_k: int = 10,
    *,
    slot: SlotWait | None = None,
) -> tuple[list[SearchResult], str | None]:
    """Rerank L1 candidates; return ``(top_k results, error)``.

    Replaces the candidates' ``score`` field with the cross-encoder logit
    (higher = more relevant); ``error`` is None. On any failure (model load
    error, ONNX inference error, tokenizer error), logs at ERROR and returns
    ``(candidates[:top_k], "<ExceptionType>: <message>")`` so the caller
    still gets a usable list and can report the stage as degraded.

    *slot* collects the wait for ``INFERENCE_SLOT``; a search whose caller has
    gone raises :class:`~docserver.embedding.SearchAbandoned` (stage
    ``rerank_slot``), which is a stop, not a failure, and is not caught here.
    """
    try:
        return get_reranker()._rerank(query, candidates, top_k, slot=slot), None
    except SearchAbandoned:
        raise
    except Exception as exc:
        logger.exception(
            "Reranker failed; returning L1 results unchanged.",
            extra={"event": "reranker_failed"},
        )
        return candidates[:top_k], f"{type(exc).__name__}: {exc}"[:300]


def rerank(
    query: str,
    candidates: list[SearchResult],
    top_k: int = 10,
) -> list[SearchResult]:
    """Rerank L1 candidates with the cross-encoder; return top ``top_k``.

    See :func:`rerank_detailed`; this drops the error.
    """
    return rerank_detailed(query, candidates, top_k)[0]
