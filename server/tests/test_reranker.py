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
            def __init__(self) -> None:
                time.sleep(0.1)
                built.append(self)

        monkeypatch.setattr(reranker_module, "_reranker", None)
        monkeypatch.setattr(reranker_module, "OnnxCrossEncoder", SlowCrossEncoder)
        seen: list[object] = []
        errors = _run_in_threads(4, lambda: seen.append(reranker_module.get_reranker()))
        assert errors == []
        assert len(built) == 1
        assert all(r is built[0] for r in seen)
