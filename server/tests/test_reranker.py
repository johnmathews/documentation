"""Tests for the ONNX cross-encoder reranker (L2 of the hybrid search pipeline)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import numpy as np
import pytest

from docserver.reranker import OnnxCrossEncoder, get_reranker, rerank
from tests.test_embedding import _Concurrency, _fake_embedding_fn, _FakeOrt, _run_in_threads

if TYPE_CHECKING:
    from pathlib import Path

    from docserver.knowledge_base import SearchResult


@pytest.fixture(scope="module")
def reranker_model() -> OnnxCrossEncoder:
    """Module-scoped to avoid re-downloading/loading the model per test."""
    r = get_reranker()
    r._ensure_model()
    return r


def _candidate(doc_id: str, content: str, score: float = 0.0) -> SearchResult:
    return cast(
        "SearchResult",
        {"doc_id": doc_id, "content": content, "metadata": {}, "score": score},
    )


class TestRerank:
    def test_reorders_when_l1_top_is_wrong(self, reranker_model: OnnxCrossEncoder) -> None:
        """Cross-encoder bumps the true match above a misleading L1-top."""
        candidates = [
            _candidate("a", "Python packaging tutorial about wheels and sdists."),
            _candidate("b", "How Docker containers handle networking and DNS resolution."),
            _candidate("c", "Setting up a SQL database with stored procedures."),
        ]
        result = rerank("docker compose network", candidates, top_k=3)
        assert result[0]["doc_id"] == "b", (
            f"Cross-encoder should put the docker chunk first, got {result[0]['doc_id']}"
        )

    def test_top_k_truncation(self, reranker_model: OnnxCrossEncoder) -> None:
        candidates = [_candidate(f"doc{i}", f"content {i}") for i in range(10)]
        result = rerank("query", candidates, top_k=3)
        assert len(result) == 3

    def test_score_field_replaced_with_logit(
        self,
        reranker_model: OnnxCrossEncoder,
    ) -> None:
        """Each returned candidate's score is a cross-encoder logit (float)."""
        candidates = [
            _candidate("a", "irrelevant content", score=0.123),
            _candidate("b", "different content", score=0.456),
        ]
        result = rerank("query", candidates, top_k=2)
        for c in result:
            assert isinstance(c["score"], float)
            # Must be the logit, not the placeholder L1 score.
            assert c["score"] not in (0.123, 0.456)

    def test_empty_candidates(self, reranker_model: OnnxCrossEncoder) -> None:
        assert rerank("anything", [], top_k=10) == []

    def test_failure_returns_l1_unchanged(self) -> None:
        """If the reranker raises, rerank() falls back to L1[:top_k]."""
        candidates = [_candidate("a", "x"), _candidate("b", "y"), _candidate("c", "z")]
        with patch(
            "docserver.reranker.OnnxCrossEncoder._rerank", side_effect=RuntimeError("boom")
        ):
            result = rerank("query", candidates, top_k=2)
        assert [c["doc_id"] for c in result] == ["a", "b"]

    def test_singleton_loaded_once(self) -> None:
        """get_reranker() returns the same instance across calls."""
        a = get_reranker()
        b = get_reranker()
        assert a is b


class TestIsLoaded:
    def test_is_loaded(self, tmp_path) -> None:
        """is_loaded is False until a score loads the ONNX session, then True."""
        r = get_reranker()
        r.unload()
        assert r.is_loaded is False

        rerank("docker", [_candidate("a", "docker networking")], top_k=1)
        assert r.is_loaded is True

        r.unload()
        assert r.is_loaded is False

    def test_is_loaded_false_for_new_instance(self, tmp_path) -> None:
        assert OnnxCrossEncoder(model_dir=tmp_path).is_loaded is False

    def test_reranker_is_loaded_does_not_construct(self, monkeypatch) -> None:
        import docserver.reranker as reranker_module

        monkeypatch.setattr(reranker_module, "_reranker", None)
        assert reranker_module.reranker_is_loaded() is False
        assert reranker_module._reranker is None


# ---------------------------------------------------------------------------
# Thread safety (fakes for onnxruntime and tokenizers live in test_embedding).
# ---------------------------------------------------------------------------


class _FakeRerankSession:
    def __init__(self, gate: _Concurrency) -> None:
        self._gate = gate

    def get_inputs(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name="input_ids"), SimpleNamespace(name="attention_mask")]

    def run(self, _outputs: None, feed: dict[str, np.ndarray]) -> list[np.ndarray]:
        with self._gate:
            return [np.zeros((feed["input_ids"].shape[0], 1), dtype=np.float32)]


class _FakeRerankTokenizer:
    @classmethod
    def from_file(cls, _path: str) -> _FakeRerankTokenizer:
        return cls()

    def enable_truncation(self, **_kwargs: object) -> None:
        pass

    def enable_padding(self, **_kwargs: object) -> None:
        pass

    def encode_batch(self, pairs: list[tuple[str, str]]) -> list[SimpleNamespace]:
        return [SimpleNamespace(ids=[1, 2], attention_mask=[1, 1], type_ids=[0, 1]) for _ in pairs]


def _fake_reranker(tmp_path: Path, gate: _Concurrency) -> tuple[OnnxCrossEncoder, _FakeOrt]:
    model_dir = tmp_path / "reranker"
    model_dir.mkdir()
    (model_dir / "model.onnx").write_bytes(b"")
    (model_dir / "tokenizer.json").write_text("{}")
    model = OnnxCrossEncoder(model_dir=model_dir)
    fake_ort = _FakeOrt(lambda: _FakeRerankSession(gate))
    model._ort = fake_ort
    model._Tokenizer = _FakeRerankTokenizer
    return model, fake_ort


class TestThreadSafety:
    def test_concurrent_cold_load_builds_one_session(self, tmp_path: Path) -> None:
        model, fake_ort = _fake_reranker(tmp_path, _Concurrency(hold_s=0.0))
        errors = _run_in_threads(4, lambda: model._rerank("q", [_candidate("a", "text")], 1))
        assert errors == []
        assert fake_ort.sessions_built == 1

    def test_concurrent_load_builds_one_session(self, tmp_path: Path) -> None:
        """_load() alone, outside the inference slot: the load lock must hold."""
        model, fake_ort = _fake_reranker(tmp_path, _Concurrency(hold_s=0.0))
        errors = _run_in_threads(4, model._load)
        assert errors == []
        assert fake_ort.sessions_built == 1

    def test_inference_runs_one_at_a_time_across_models(self, tmp_path: Path) -> None:
        """Embedding and rerank inference share one slot: at most one ONNX
        forward pass at a time in the process, to protect the memory limit."""
        gate = _Concurrency()
        model, _ = _fake_reranker(tmp_path, gate)
        fn, _ = _fake_embedding_fn(tmp_path / "embed", gate)
        model._rerank("q", [_candidate("a", "text")], 1)  # load both first
        fn(["warm"])
        calls = [
            lambda: model._rerank("q", [_candidate("a", "text")], 1),
            lambda: fn(["hello"]),
        ]
        counter = iter(range(4))
        errors = _run_in_threads(4, lambda: calls[next(counter) % 2]())
        assert errors == []
        assert gate.max_inside == 1

    def test_concurrent_get_reranker_builds_one_instance(self, monkeypatch) -> None:
        import time

        import docserver.reranker as reranker_module

        built: list[object] = []

        class SlowCrossEncoder:
            def __init__(self, **_settings: object) -> None:
                time.sleep(0.1)
                built.append(self)

        monkeypatch.setattr(reranker_module, "_reranker", None)
        monkeypatch.setattr(reranker_module, "OnnxCrossEncoder", SlowCrossEncoder)
        seen: list[object] = []
        errors = _run_in_threads(4, lambda: seen.append(reranker_module.get_reranker()))
        assert errors == []
        assert len(built) == 1
        assert all(r is built[0] for r in seen)


# ---------------------------------------------------------------------------
# Length-sorted batches (issue 23): fewer pad tokens, scores in candidate order.
# ---------------------------------------------------------------------------


class _LengthTokenizer:
    """One token per word plus three specials; ``type_ids`` mark the passage side."""

    @classmethod
    def from_file(cls, _path: str) -> _LengthTokenizer:
        return cls()

    def enable_truncation(self, **_kwargs: object) -> None:
        pass

    def encode_batch(self, pairs: list[tuple[str, str]]) -> list[SimpleNamespace]:
        out = []
        for _query, passage in pairs:
            n = len(passage.split()) + 3
            out.append(SimpleNamespace(ids=[7] * n, attention_mask=[1] * n, type_ids=[1] * n))
        return out


class _LengthSession:
    """Scores each row with its unpadded length and records each batch's shape."""

    def __init__(self) -> None:
        self.shapes: list[tuple[int, int]] = []
        self.pad_tokens = 0

    def get_inputs(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name="input_ids"), SimpleNamespace(name="attention_mask")]

    def run(self, _outputs: None, feed: dict[str, np.ndarray]) -> list[np.ndarray]:
        mask = feed["attention_mask"]
        self.shapes.append(mask.shape)
        self.pad_tokens += int((mask == 0).sum())
        return [mask.sum(axis=1, keepdims=True).astype(np.float32)]


def _length_reranker(tmp_path: Path) -> tuple[OnnxCrossEncoder, _LengthSession]:
    model = OnnxCrossEncoder(model_dir=tmp_path)
    model._Tokenizer = _LengthTokenizer
    session = _LengthSession()
    model.__dict__["_session"] = session
    return model, session


# Word counts out of order, more than one batch of 8.
_WORD_COUNTS = [40, 3, 25, 1, 60, 7, 7, 33, 2, 18, 50, 5]


class TestSortedBatches:
    def test_scores_come_back_in_candidate_order(self, tmp_path: Path) -> None:
        model, _ = _length_reranker(tmp_path)
        passages = [" ".join(["w"] * n) for n in _WORD_COUNTS]
        scores = model._score_pairs("q", passages)
        assert scores.tolist() == [float(n + 3) for n in _WORD_COUNTS]

    def test_rerank_keeps_each_score_with_its_candidate(self, tmp_path: Path) -> None:
        model, _ = _length_reranker(tmp_path)
        candidates = [_candidate(f"d{n}", " ".join(["w"] * n)) for n in _WORD_COUNTS]
        ranked = model._rerank("q", candidates, top_k=len(candidates))
        assert [(c["doc_id"], c["score"]) for c in ranked] == [
            (f"d{n}", float(n + 3)) for n in sorted(_WORD_COUNTS, reverse=True)
        ]

    def test_batches_are_padded_to_their_own_longest_pair(self, tmp_path: Path) -> None:
        model, session = _length_reranker(tmp_path)
        model._score_pairs("q", [" ".join(["w"] * n) for n in _WORD_COUNTS])
        lengths = sorted(n + 3 for n in _WORD_COUNTS)
        assert session.shapes == [(8, lengths[7]), (4, lengths[-1])]
        sorted_pad = sum(lengths[7] - n for n in lengths[:8]) + sum(
            lengths[-1] - n for n in lengths[8:]
        )
        assert session.pad_tokens == sorted_pad
        # Batches in candidate order would pad each pair to 63 and 53 tokens.
        unsorted = [n + 3 for n in _WORD_COUNTS]
        unsorted_pad = sum(max(unsorted[:8]) - n for n in unsorted[:8]) + sum(
            max(unsorted[8:]) - n for n in unsorted[8:]
        )
        assert sorted_pad < unsorted_pad

    def test_pairs_are_cut_to_max_tokens(self, reranker_model: OnnxCrossEncoder) -> None:
        model = OnnxCrossEncoder(model_dir=reranker_model._model_dir, max_tokens=256)
        long_passage = "docker networking " * 400
        encoded = model._tokenizer.encode_batch([("docker compose network", long_passage)])
        assert len(encoded[0].ids) == 256
        assert OnnxCrossEncoder(model_dir=reranker_model._model_dir).max_tokens == 256

    def test_ort_threads_set_on_the_session(self, tmp_path: Path) -> None:
        model, fake_ort = _fake_reranker(tmp_path, _Concurrency(hold_s=0.0))
        built: list[object] = []
        real_build = fake_ort.InferenceSession

        def build(*args: object, **kwargs: object) -> object:
            built.append(kwargs["sess_options"])
            return real_build(*args, **kwargs)

        fake_ort.InferenceSession = build  # type: ignore[method-assign]
        model.ort_threads = 3
        _ = model._session
        assert built[0].intra_op_num_threads == 3

    def test_default_threads_leave_ort_alone(self, tmp_path: Path) -> None:
        model, fake_ort = _fake_reranker(tmp_path, _Concurrency(hold_s=0.0))
        built: list[object] = []
        real_build = fake_ort.InferenceSession

        def build(*args: object, **kwargs: object) -> object:
            built.append(kwargs["sess_options"])
            return real_build(*args, **kwargs)

        fake_ort.InferenceSession = build  # type: ignore[method-assign]
        _ = model._session
        assert not hasattr(built[0], "intra_op_num_threads")


class TestConfigureReranker:
    def test_other_settings_rebuild_the_singleton(self, monkeypatch) -> None:
        import docserver.reranker as reranker_module

        monkeypatch.setattr(reranker_module, "_reranker", None)
        monkeypatch.setattr(reranker_module, "_settings", (256, None))
        first = reranker_module.get_reranker()
        reranker_module.configure_reranker(max_tokens=256, ort_threads=None)
        assert reranker_module.get_reranker() is first

        reranker_module.configure_reranker(max_tokens=384, ort_threads=2)
        second = reranker_module.get_reranker()
        assert second is not first
        assert (second.max_tokens, second.ort_threads) == (384, 2)
