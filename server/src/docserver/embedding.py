"""ONNX Runtime embedding function for all-mpnet-base-v2, compatible with ChromaDB.

Chunks (``__call__``, the ingestion path) are padded to 384 tokens. A search
query (:meth:`OnnxEmbeddingFunction.embed_query`) is padded to
``query_pad_tokens`` (default 128, ``DOCSERVER_QUERY_PAD_TOKENS``) instead: the
model is int8 with dynamic quantization, whose scale comes from the whole input
tensor, pad positions included. From 128 tokens on the vector matched the
384-token one (cosine 1.0000 on 51 queries); below 128 it moves. 128 costs
about a third of the 384-token forward pass (ADR 0004).

A search passes a :class:`SlotWait` to its model calls (:meth:`OnnxEmbeddingFunction.embed_query`
and the reranker). Through :func:`inference_slot` it collects the time those calls waited for
:data:`INFERENCE_SLOT`, and it stops a search whose caller has gone once the slot is free.
Ingestion embeds without one.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import numpy as np
import numpy.typing as npt
from chromadb.api.types import Documents, EmbeddingFunction, Embeddings, Space

from docserver.config import DEFAULT_QUERY_PAD_TOKENS

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)

_MODEL_REPO = "sentence-transformers/all-mpnet-base-v2"
_MODEL_REVISION = "e8c3b32edf5434bc2275fc9bab85f82640a19130"
_MAX_SEQ_LENGTH = 384
_EMBEDDING_DIM = 768

# Default chunks per ONNX inference call. The transient activation tensor
# during a forward pass is roughly proportional to (batch_size * seq_len *
# hidden_dim * num_layers * bytes_per_value). Empirically on the infra VM
# (Linux x86-64, int8 quantised AVX2 model):
#   batch=4   peak ~430 MB    batch=16  peak ~750 MB
#   batch=8   peak ~580 MB    batch=32  peak ~810 MB
# 8 keeps the worker comfortably under the 768 MB cgroup limit set on the
# docserver container while preserving throughput (per-chunk inference time
# is roughly equal across batch=4..16; batch=32 was actually slower under
# memory pressure). Override via DOCSERVER_EMBEDDING_BATCH_SIZE on hosts
# with more headroom.
_DEFAULT_EMBEDDING_BATCH_SIZE = 8

# Files needed from HuggingFace Hub.
# Using int8-quantized AVX2 variant (~110MB vs ~436MB unoptimized) for x86-64 AMD/Intel.
_HF_FILES = {
    "model.onnx": "onnx/model_quint8_avx2.onnx",
    "tokenizer.json": "tokenizer.json",
}


_IMAGE_CACHE = Path("/app/models-cache")

# One ONNX forward pass at a time in this process, across the embedding model
# and the reranker. Their activation tensors are the transient peak of a
# search (see the batch-size notes above and in reranker.py); two at once can
# push the 1 GiB docserver container into OOM. Each model also loads its
# session while holding this slot, so a cold load never overlaps inference.
INFERENCE_SLOT = threading.BoundedSemaphore(1)


class SearchAbandoned(Exception):
    """A search's caller has gone, so the search stops before more model work.

    Raised at a stage check; *stage* names the check (``embed_slot``, ``rerank``, ...).
    The search entry point catches it and returns no results.
    """

    def __init__(self, stage: str) -> None:
        super().__init__(f"search abandoned at {stage}")
        self.stage = stage


@dataclass
class SlotWait:
    """One search's use of :data:`INFERENCE_SLOT`.

    ``ms`` sums the time the search's model calls waited to get the slot; the work done
    while holding it is not counted. ``abandoned``, when given, is the event the
    search's caller sets when it has gone: :meth:`check` raises :class:`SearchAbandoned`
    once it is set, and :func:`inference_slot` checks it each time the slot is acquired.
    """

    abandoned: threading.Event | None = None
    ms: float = 0.0

    def check(self, stage: str) -> None:
        """Raise :class:`SearchAbandoned` at *stage* if the caller has gone."""
        if self.abandoned is not None and self.abandoned.is_set():
            raise SearchAbandoned(stage)


@contextlib.contextmanager
def inference_slot(wait: SlotWait | None = None, *, stage: str = "") -> Iterator[None]:
    """Hold :data:`INFERENCE_SLOT` for one model call.

    With *wait*, the time spent getting the slot is added to ``wait.ms``, and if the
    caller has gone by then the slot is given straight back and
    :class:`SearchAbandoned` is raised at *stage*, before any model work.
    """
    started = time.perf_counter()
    with INFERENCE_SLOT:
        if wait is not None:
            wait.ms += (time.perf_counter() - started) * 1000
            wait.check(stage)
        yield


def _default_model_dir() -> Path:
    """Resolve the default model cache directory.

    Precedence:
      1. DOCSERVER_MODEL_DIR env var
      2. /data/models (persistent volume in Docker) — seeded from image cache if empty
      3. ~/.cache/docserver/onnx_models/all-mpnet-base-v2 (local dev fallback)
    """
    env_dir = os.environ.get("DOCSERVER_MODEL_DIR")
    if env_dir:
        return Path(env_dir)

    container_path = Path("/data/models/all-mpnet-base-v2")
    if container_path.parent.parent.exists():
        # Seed from Docker image cache if persistent volume is empty
        if not container_path.exists() and _IMAGE_CACHE.exists():
            import shutil

            logger.info(
                "Seeding model cache from image layer %s -> %s",
                _IMAGE_CACHE,
                container_path,
            )
            shutil.copytree(_IMAGE_CACHE, container_path)
        return container_path

    return Path.home() / ".cache" / "docserver" / "onnx_models" / "all-mpnet-base-v2"


def _download_model_files(target_dir: Path) -> None:
    """Download ONNX model and tokenizer from HuggingFace Hub."""
    from huggingface_hub import hf_hub_download

    target_dir.mkdir(parents=True, exist_ok=True)

    for local_name, repo_path in _HF_FILES.items():
        dest = target_dir / local_name
        if dest.exists():
            continue
        logger.info("Downloading %s from %s", repo_path, _MODEL_REPO)
        downloaded = hf_hub_download(
            repo_id=_MODEL_REPO,
            filename=repo_path,
            revision=_MODEL_REVISION,
            local_dir=str(target_dir),
        )
        # hf_hub_download may place the file in a subdirectory matching repo_path.
        # Move it to the expected flat location if needed.
        downloaded_path = Path(downloaded)
        if downloaded_path != dest:
            downloaded_path.rename(dest)


class OnnxEmbeddingFunction(EmbeddingFunction[Documents]):
    """ChromaDB-compatible embedding function using ONNX Runtime for all-mpnet-base-v2.

    *query_pad_tokens* is the length :meth:`embed_query` pads a query to;
    *ort_threads* sets the session's intra-op threads (None keeps ONNX
    Runtime's default).
    """

    def __init__(
        self,
        model_dir: str | Path | None = None,
        *,
        batch_size: int | None = None,
        query_pad_tokens: int = DEFAULT_QUERY_PAD_TOKENS,
        ort_threads: int | None = None,
    ) -> None:
        self._model_dir = Path(model_dir) if model_dir else _default_model_dir()
        self._model_ready = False
        self._batch_size = self._resolve_batch_size(batch_size)
        self._query_pad_tokens = query_pad_tokens
        self._ort_threads = ort_threads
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

    @staticmethod
    def _resolve_batch_size(explicit: int | None) -> int:
        """Resolve the embedding batch size, in priority order:

        1. ``batch_size`` constructor arg, if given.
        2. ``DOCSERVER_EMBEDDING_BATCH_SIZE`` env var, if a positive integer.
        3. :data:`_DEFAULT_EMBEDDING_BATCH_SIZE`.

        Invalid values (non-integer, zero, negative) log a warning and fall
        back to the default rather than crashing the worker on startup.
        """
        if explicit is not None:
            return max(1, explicit)
        env_val = os.environ.get("DOCSERVER_EMBEDDING_BATCH_SIZE")
        if env_val is None or env_val == "":
            return _DEFAULT_EMBEDDING_BATCH_SIZE
        try:
            parsed = int(env_val)
        except ValueError:
            logger.warning(
                "Invalid DOCSERVER_EMBEDDING_BATCH_SIZE=%r; using default %d.",
                env_val,
                _DEFAULT_EMBEDDING_BATCH_SIZE,
                extra={"event": "embedding_batch_size_invalid"},
            )
            return _DEFAULT_EMBEDDING_BATCH_SIZE
        if parsed < 1:
            logger.warning(
                "DOCSERVER_EMBEDDING_BATCH_SIZE=%d is < 1; using default %d.",
                parsed,
                _DEFAULT_EMBEDDING_BATCH_SIZE,
                extra={"event": "embedding_batch_size_invalid"},
            )
            return _DEFAULT_EMBEDDING_BATCH_SIZE
        return parsed

    def _ensure_model(self) -> None:
        """Download model files if they don't exist locally."""
        if self._model_ready:
            return

        model_path = self._model_dir / "model.onnx"
        tokenizer_path = self._model_dir / "tokenizer.json"
        if model_path.exists() and tokenizer_path.exists():
            logger.info(
                "Embedding model loaded from cache at %s",
                self._model_dir,
                extra={"event": "model_cached"},
            )
            self._model_ready = True
            return
        logger.info(
            "Embedding model not found at %s, downloading...",
            self._model_dir,
            extra={"event": "model_download_start"},
        )
        _download_model_files(self._model_dir)
        logger.info(
            "Embedding model download complete",
            extra={"event": "model_download_done"},
        )
        self._model_ready = True

    @property
    def is_loaded(self) -> bool:
        """True once the ONNX session is in memory, so the next call is warm.

        Search telemetry reads this before a call to report a cold start.
        """
        return "_session" in self.__dict__

    def unload(self) -> bool:
        """Evict the ONNX session and tokenizer from memory.

        Because ``_session`` and ``_tokenizer`` are :func:`functools.cached_property`
        descriptors, deleting them from ``__dict__`` is sufficient — they will be
        transparently recreated on the next ``__call__``.

        Returns ``True`` if anything was actually unloaded, ``False`` if the model
        was not loaded.
        """
        unloaded = False
        with INFERENCE_SLOT, self._load_lock:
            for attr in ("_session", "_tokenizer", "_query_tokenizer"):
                if attr in self.__dict__:
                    del self.__dict__[attr]
                    unloaded = True
        if unloaded:
            logger.info(
                "Embedding model unloaded from memory",
                extra={"event": "model_unloaded"},
            )
        return unloaded

    @cached_property
    def _tokenizer(self) -> Any:
        tokenizer = self._Tokenizer.from_file(str(self._model_dir / "tokenizer.json"))
        tokenizer.enable_truncation(max_length=_MAX_SEQ_LENGTH)
        tokenizer.enable_padding(pad_id=1, pad_token="<pad>", length=_MAX_SEQ_LENGTH)
        return tokenizer

    @cached_property
    def _query_tokenizer(self) -> Any:
        # A query longer than query_pad_tokens keeps its own length (up to
        # the 384-token truncation); padding only lengthens.
        tokenizer = self._Tokenizer.from_file(str(self._model_dir / "tokenizer.json"))
        tokenizer.enable_truncation(max_length=_MAX_SEQ_LENGTH)
        tokenizer.enable_padding(pad_id=1, pad_token="<pad>", length=self._query_pad_tokens)
        return tokenizer

    @cached_property
    def _session(self) -> Any:
        so = self._ort.SessionOptions()
        so.log_severity_level = 3
        so.graph_optimization_level = self._ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        if self._ort_threads is not None:
            so.intra_op_num_threads = self._ort_threads

        providers = self._ort.get_available_providers()
        # CoreML is slower than CPU for this workload.
        providers = [p for p in providers if p != "CoreMLExecutionProvider"]

        return self._ort.InferenceSession(
            str(self._model_dir / "model.onnx"),
            providers=providers,
            sess_options=so,
        )

    @staticmethod
    def _normalize(v: npt.NDArray[np.float32]) -> npt.NDArray[np.float32]:
        norm = np.linalg.norm(v, axis=1)
        norm[norm == 0] = 1e-12
        return cast("npt.NDArray[np.float32]", v / norm[:, np.newaxis])

    def _forward(
        self, documents: list[str], batch_size: int | None = None, tokenizer: Any = None
    ) -> npt.NDArray[np.float32]:
        if batch_size is None:
            batch_size = self._batch_size
        if tokenizer is None:
            tokenizer = self._tokenizer
        all_embeddings = []
        for i in range(0, len(documents), batch_size):
            batch = documents[i : i + batch_size]
            encoded = [tokenizer.encode(d) for d in batch]

            input_ids = np.array([e.ids for e in encoded], dtype=np.int64)
            attention_mask = np.array([e.attention_mask for e in encoded], dtype=np.int64)

            onnx_input = {
                "input_ids": input_ids,
                "attention_mask": attention_mask,
            }

            # Some ONNX exports include token_type_ids, others don't.
            expected_inputs = {i.name for i in self._session.get_inputs()}
            if "token_type_ids" in expected_inputs:
                onnx_input["token_type_ids"] = np.zeros_like(input_ids, dtype=np.int64)

            model_output = self._session.run(None, onnx_input)
            last_hidden_state = model_output[0]

            # Mean pooling with attention mask weighting.
            input_mask_expanded = np.broadcast_to(
                np.expand_dims(attention_mask, -1), last_hidden_state.shape
            )
            embeddings = np.sum(last_hidden_state * input_mask_expanded, 1) / np.clip(
                input_mask_expanded.sum(1), a_min=1e-9, a_max=None
            )

            embeddings = self._normalize(embeddings).astype(np.float32)
            all_embeddings.append(embeddings)

        return np.concatenate(all_embeddings)

    def _load(self) -> None:
        """Make sure the model files, tokenizer and ONNX session are ready.

        Idempotent and cheap once loaded. The lock means concurrent first
        calls build exactly one session.
        """
        with self._load_lock:
            self._ensure_model()
            _ = self._tokenizer
            _ = self._session

    def __call__(self, input: Documents) -> Embeddings:
        with INFERENCE_SLOT:
            self._load()
            embeddings = self._forward(input)
        return cast(
            "Embeddings",
            [np.array(e, dtype=np.float32) for e in embeddings],
        )

    def embed_query(self, query: str, *, slot: SlotWait | None = None) -> Embeddings:
        """Embed one search query, padded to ``query_pad_tokens`` (module docstring).

        Returns a one-element list, the shape Chroma's ``query_embeddings`` takes.
        *slot* collects the wait for :data:`INFERENCE_SLOT` and may stop the call
        (:func:`inference_slot`, stage ``embed_slot``).
        """
        with inference_slot(slot, stage="embed_slot"):
            self._load()
            with self._load_lock:
                tokenizer = self._query_tokenizer
            embeddings = self._forward([query], batch_size=1, tokenizer=tokenizer)
        return cast("Embeddings", [np.array(embeddings[0], dtype=np.float32)])

    @staticmethod
    def name() -> str:
        return "onnx_mpnet_base_v2"

    def default_space(self) -> Space:
        return "cosine"

    def supported_spaces(self) -> list[Space]:
        return ["cosine", "l2", "ip"]

    @staticmethod
    def build_from_config(config: dict[str, Any]) -> EmbeddingFunction[Documents]:
        return OnnxEmbeddingFunction(model_dir=config.get("model_dir"))

    def get_config(self) -> dict[str, Any]:
        return {"model_dir": str(self._model_dir)}

    def validate_config_update(
        self, old_config: dict[str, Any], new_config: dict[str, Any]
    ) -> None:
        pass

    @staticmethod
    def validate_config(config: dict[str, Any]) -> None:
        pass
