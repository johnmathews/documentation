"""Tests for the ONNX embedding function."""

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from docserver.embedding import (
    _DEFAULT_EMBEDDING_BATCH_SIZE,
    OnnxEmbeddingFunction,
    _default_model_dir,
)


@pytest.fixture(scope="module")
def ef() -> OnnxEmbeddingFunction:
    """Module-scoped to avoid re-downloading/loading the model for each test."""
    return OnnxEmbeddingFunction()


class TestOnnxEmbeddingFunction:
    def test_returns_768_dimensions(self, ef: OnnxEmbeddingFunction) -> None:
        result = ef(["hello world"])
        assert len(result) == 1
        assert len(result[0]) == 768

    def test_batch_input(self, ef: OnnxEmbeddingFunction) -> None:
        docs = ["first document", "second document", "third document"]
        result = ef(docs)
        assert len(result) == 3
        for emb in result:
            assert len(emb) == 768

    def test_embeddings_are_normalized(self, ef: OnnxEmbeddingFunction) -> None:
        result = ef(["test normalization"])
        norm = np.linalg.norm(result[0])
        assert abs(norm - 1.0) < 1e-5

    def test_similar_texts_closer_than_dissimilar(self, ef: OnnxEmbeddingFunction) -> None:
        embeddings = ef(
            [
                "the cat sat on the mat",
                "a kitten rested on the rug",
                "quantum mechanics explains particle behavior",
            ]
        )
        cat1 = np.array(embeddings[0])
        cat2 = np.array(embeddings[1])
        quantum = np.array(embeddings[2])

        sim_similar = np.dot(cat1, cat2)
        sim_dissimilar = np.dot(cat1, quantum)
        assert sim_similar > sim_dissimilar

    def test_empty_string(self, ef: OnnxEmbeddingFunction) -> None:
        result = ef([""])
        assert len(result) == 1
        assert len(result[0]) == 768


class TestChromaDBInterface:
    """Test ChromaDB EmbeddingFunction interface methods."""

    def test_name(self) -> None:
        assert OnnxEmbeddingFunction.name() == "onnx_mpnet_base_v2"

    def test_default_space(self, ef: OnnxEmbeddingFunction) -> None:
        assert ef.default_space() == "cosine"

    def test_supported_spaces(self, ef: OnnxEmbeddingFunction) -> None:
        spaces = ef.supported_spaces()
        assert "cosine" in spaces
        assert "l2" in spaces
        assert "ip" in spaces

    def test_get_config(self, ef: OnnxEmbeddingFunction) -> None:
        config = ef.get_config()
        assert "model_dir" in config
        assert isinstance(config["model_dir"], str)

    def test_build_from_config(self, ef: OnnxEmbeddingFunction) -> None:
        config = ef.get_config()
        rebuilt = OnnxEmbeddingFunction.build_from_config(config)
        assert isinstance(rebuilt, OnnxEmbeddingFunction)

    def test_validate_config(self) -> None:
        OnnxEmbeddingFunction.validate_config({"model_dir": "/tmp/test"})

    def test_validate_config_update(self, ef: OnnxEmbeddingFunction) -> None:
        ef.validate_config_update({}, {"model_dir": "/tmp/new"})


class TestUnload:
    """Test lazy unloading and transparent reload of the embedding model."""

    def test_unload_returns_true_when_loaded(self, ef: OnnxEmbeddingFunction) -> None:
        """unload() should return True when session/tokenizer were cached."""
        # Ensure model is loaded by running an embedding
        ef(["trigger load"])
        assert "_session" in ef.__dict__
        assert "_tokenizer" in ef.__dict__
        assert ef.unload() is True

    def test_unload_returns_false_when_not_loaded(self) -> None:
        """unload() should return False on a fresh instance (nothing cached)."""
        func = OnnxEmbeddingFunction()
        assert func.unload() is False

    def test_unload_evicts_cached_properties(self, ef: OnnxEmbeddingFunction) -> None:
        """After unload, _session and _tokenizer should not be in __dict__."""
        ef(["trigger load"])
        ef.unload()
        assert "_session" not in ef.__dict__
        assert "_tokenizer" not in ef.__dict__

    def test_reload_after_unload_produces_correct_embeddings(
        self, ef: OnnxEmbeddingFunction
    ) -> None:
        """After unload, the next __call__ should transparently reload and work."""
        before = ef(["hello world"])
        ef.unload()
        after = ef(["hello world"])
        # Embeddings should be identical (deterministic model)
        np.testing.assert_allclose(before[0], after[0], atol=1e-6)

    def test_unload_is_idempotent(self, ef: OnnxEmbeddingFunction) -> None:
        """Calling unload() twice should be safe — second call returns False."""
        ef(["trigger load"])
        assert ef.unload() is True
        assert ef.unload() is False

    def test_unload_logs_event(
        self, ef: OnnxEmbeddingFunction, caplog: pytest.LogCaptureFixture
    ) -> None:
        """unload() should log when it actually unloads."""
        ef(["trigger load"])
        with caplog.at_level("INFO", logger="docserver.embedding"):
            ef.unload()
        assert any(
            "model_unloaded" in r.message or "unloaded" in r.message for r in caplog.records
        )


class TestModelDownload:
    """Test model download and initialization logic."""

    def test_ensure_model_skips_when_files_exist(self, ef: OnnxEmbeddingFunction) -> None:
        """_ensure_model should not download when files already exist."""
        with patch("docserver.embedding._download_model_files") as mock_dl:
            ef._ensure_model()
            mock_dl.assert_not_called()

    def test_ensure_model_downloads_when_missing(self, tmp_path: Path) -> None:
        """_ensure_model should trigger download when model files are missing."""
        func = OnnxEmbeddingFunction(model_dir=tmp_path / "nonexistent")
        with patch("docserver.embedding._download_model_files") as mock_dl:
            func._ensure_model()
            mock_dl.assert_called_once()

    def test_custom_model_dir(self, tmp_path: Path) -> None:
        """Should accept a custom model directory."""
        func = OnnxEmbeddingFunction(model_dir=tmp_path)
        assert func._model_dir == tmp_path


class TestDefaultModelDir:
    """Test _default_model_dir resolution."""

    def test_uses_env_var_when_set(self) -> None:
        with patch.dict("os.environ", {"DOCSERVER_MODEL_DIR": "/custom/models"}):
            result = _default_model_dir()
            assert result == Path("/custom/models")

    def test_uses_data_volume_when_available(self) -> None:
        import os

        env = os.environ.copy()
        env.pop("DOCSERVER_MODEL_DIR", None)
        with (
            patch.dict("os.environ", env, clear=True),
            patch("docserver.embedding.Path") as MockPath,
        ):
            # Simulate /data existing (container environment)
            mock_parent = MagicMock()
            mock_parent.parent.exists.return_value = True
            MockPath.return_value = mock_parent
            MockPath.home.return_value = Path.home()
            result = _default_model_dir()
            assert result == mock_parent

    def test_uses_home_cache_when_no_data_volume(self) -> None:
        import os

        env = os.environ.copy()
        env.pop("DOCSERVER_MODEL_DIR", None)
        with (
            patch.dict("os.environ", env, clear=True),
            patch("docserver.embedding.Path") as MockPath,
        ):
            # Simulate /data not existing (local dev)
            mock_container = MagicMock()
            mock_container.parent.parent.exists.return_value = False
            MockPath.return_value = mock_container
            MockPath.home.return_value = Path.home()
            result = _default_model_dir()
            assert ".cache" in str(result)
            assert "all-mpnet-base-v2" in str(result)


class TestImportErrors:
    """Test helpful error messages when dependencies are missing."""

    def test_missing_onnxruntime(self) -> None:
        import builtins

        real_import = builtins.__import__

        def mock_import(name: str, *args: object, **kwargs: object) -> object:
            if name == "onnxruntime":
                raise ImportError("No module named 'onnxruntime'")
            return real_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=mock_import),
            pytest.raises(ImportError, match="onnxruntime is required"),
        ):
            OnnxEmbeddingFunction.__init__(MagicMock(), model_dir="/tmp")

    def test_missing_tokenizers(self) -> None:
        import builtins

        real_import = builtins.__import__

        def mock_import(name: str, *args: object, **kwargs: object) -> object:
            if name == "tokenizers":
                raise ImportError("No module named 'tokenizers'")
            return real_import(name, *args, **kwargs)

        with (
            patch("builtins.__import__", side_effect=mock_import),
            pytest.raises(ImportError, match="tokenizers is required"),
        ):
            OnnxEmbeddingFunction.__init__(MagicMock(), model_dir="/tmp")


class TestBatchSize:
    """The embedding function batches chunks into ONNX inference calls;
    batch size controls the per-call transient activation tensor and
    therefore the worker's peak RSS. Default 8 keeps the worker comfortably
    under the 768 MB cgroup limit on the infra VM; raisable via env var
    for hosts with more headroom."""

    def test_default_batch_size_is_safe_for_768m_cgroup(self):
        """If this changes, the journal entry on infra OOM mitigation also
        needs updating — 8 was profiled against the 768m cgroup limit."""
        assert _DEFAULT_EMBEDDING_BATCH_SIZE == 8

    def test_default_when_env_unset(self, monkeypatch):
        monkeypatch.delenv("DOCSERVER_EMBEDDING_BATCH_SIZE", raising=False)
        ef = OnnxEmbeddingFunction()
        assert ef._batch_size == _DEFAULT_EMBEDDING_BATCH_SIZE

    def test_env_var_override(self, monkeypatch):
        monkeypatch.setenv("DOCSERVER_EMBEDDING_BATCH_SIZE", "16")
        ef = OnnxEmbeddingFunction()
        assert ef._batch_size == 16

    def test_explicit_arg_wins_over_env(self, monkeypatch):
        monkeypatch.setenv("DOCSERVER_EMBEDDING_BATCH_SIZE", "32")
        ef = OnnxEmbeddingFunction(batch_size=4)
        assert ef._batch_size == 4

    def test_invalid_env_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("DOCSERVER_EMBEDDING_BATCH_SIZE", "not-a-number")
        ef = OnnxEmbeddingFunction()
        assert ef._batch_size == _DEFAULT_EMBEDDING_BATCH_SIZE

    def test_zero_env_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("DOCSERVER_EMBEDDING_BATCH_SIZE", "0")
        ef = OnnxEmbeddingFunction()
        assert ef._batch_size == _DEFAULT_EMBEDDING_BATCH_SIZE

    def test_negative_env_falls_back_to_default(self, monkeypatch):
        monkeypatch.setenv("DOCSERVER_EMBEDDING_BATCH_SIZE", "-5")
        ef = OnnxEmbeddingFunction()
        assert ef._batch_size == _DEFAULT_EMBEDDING_BATCH_SIZE

    def test_explicit_zero_clamped_to_one(self):
        """Constructor arg of 0 (or negative) clamps to 1 — explicit caller
        intent wins, but we won't crash."""
        ef = OnnxEmbeddingFunction(batch_size=0)
        assert ef._batch_size == 1
        ef = OnnxEmbeddingFunction(batch_size=-3)
        assert ef._batch_size == 1

    def test_call_uses_configured_batch_size(self, ef):
        """The configured batch size is what _forward iterates with."""
        # Use the module-scoped fixture, override its batch size for the test.
        original = ef._batch_size
        try:
            ef._batch_size = 3
            captured: list[int] = []
            real_forward = ef._forward

            def spy(documents, batch_size=None):
                if batch_size is None:
                    batch_size = ef._batch_size
                captured.append(batch_size)
                return real_forward(documents, batch_size)

            ef._forward = spy  # type: ignore[method-assign]
            try:
                _ = ef(["doc"] * 7)
            finally:
                ef._forward = real_forward  # type: ignore[method-assign]
            assert captured == [3]
        finally:
            ef._batch_size = original


class TestIsLoaded:
    def test_is_loaded(self, ef: OnnxEmbeddingFunction) -> None:
        """is_loaded is False until an embed loads the ONNX session, then True."""
        ef.unload()
        assert ef.is_loaded is False

        ef(["warm up"])
        assert ef.is_loaded is True

        ef.unload()
        assert ef.is_loaded is False

    def test_is_loaded_false_for_new_instance(self, tmp_path: Path) -> None:
        assert OnnxEmbeddingFunction(model_dir=tmp_path).is_loaded is False


# ---------------------------------------------------------------------------
# Thread safety. Fakes stand in for onnxruntime and tokenizers so the tests
# can slow a session build or an inference down and count what happens.
# ---------------------------------------------------------------------------


class _FakeEmbedSession:
    def __init__(self, gate: "_Concurrency") -> None:
        self._gate = gate

    def get_inputs(self) -> list[SimpleNamespace]:
        return [SimpleNamespace(name="input_ids"), SimpleNamespace(name="attention_mask")]

    def run(self, _outputs: None, feed: dict[str, np.ndarray]) -> list[np.ndarray]:
        with self._gate:
            n, length = feed["input_ids"].shape
            return [np.ones((n, length, 768), dtype=np.float32)]


class _Concurrency:
    """Context manager that records how many threads are inside it at once."""

    def __init__(self, hold_s: float = 0.05) -> None:
        self._lock = threading.Lock()
        self._inside = 0
        self.max_inside = 0
        self._hold_s = hold_s

    def __enter__(self) -> None:
        with self._lock:
            self._inside += 1
            self.max_inside = max(self.max_inside, self._inside)
        time.sleep(self._hold_s)

    def __exit__(self, *_exc: object) -> None:
        with self._lock:
            self._inside -= 1


class _FakeOrt:
    """Minimal onnxruntime stand-in whose session build is slow and counted."""

    class GraphOptimizationLevel:
        ORT_ENABLE_ALL = 99

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory
        self._lock = threading.Lock()
        self.sessions_built = 0

    def SessionOptions(self) -> SimpleNamespace:
        return SimpleNamespace()

    def get_available_providers(self) -> list[str]:
        return ["CPUExecutionProvider"]

    def InferenceSession(self, *_args: object, **_kwargs: object) -> object:
        with self._lock:
            self.sessions_built += 1
        time.sleep(0.2)
        return self._session_factory()


class _FakeEmbedTokenizer:
    @classmethod
    def from_file(cls, _path: str) -> "_FakeEmbedTokenizer":
        return cls()

    def enable_truncation(self, **_kwargs: object) -> None:
        pass

    def enable_padding(self, **_kwargs: object) -> None:
        pass

    def encode(self, _text: str) -> SimpleNamespace:
        return SimpleNamespace(ids=[1, 2, 3], attention_mask=[1, 1, 1])


def _fake_embedding_fn(
    tmp_path: Path, gate: _Concurrency
) -> tuple[OnnxEmbeddingFunction, _FakeOrt]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "model.onnx").write_bytes(b"")
    (tmp_path / "tokenizer.json").write_text("{}")
    fn = OnnxEmbeddingFunction(model_dir=tmp_path)
    fake_ort = _FakeOrt(lambda: _FakeEmbedSession(gate))
    fn._ort = fake_ort
    fn._Tokenizer = _FakeEmbedTokenizer
    return fn, fake_ort


def _run_in_threads(n: int, target) -> list[BaseException]:
    """Start ``n`` threads together on ``target``; return what they raised."""
    barrier = threading.Barrier(n)
    errors: list[BaseException] = []

    def run() -> None:
        barrier.wait()
        try:
            target()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    return errors


class TestThreadSafety:
    def test_concurrent_cold_load_builds_one_session(self, tmp_path: Path) -> None:
        fn, fake_ort = _fake_embedding_fn(tmp_path, _Concurrency(hold_s=0.0))
        errors = _run_in_threads(4, lambda: fn(["hello"]))
        assert errors == []
        assert fake_ort.sessions_built == 1

    def test_concurrent_load_builds_one_session(self, tmp_path: Path) -> None:
        """_load() alone, outside the inference slot: the load lock must hold."""
        fn, fake_ort = _fake_embedding_fn(tmp_path, _Concurrency(hold_s=0.0))
        errors = _run_in_threads(4, fn._load)
        assert errors == []
        assert fake_ort.sessions_built == 1

    def test_inference_runs_one_at_a_time(self, tmp_path: Path) -> None:
        gate = _Concurrency()
        fn, _ = _fake_embedding_fn(tmp_path, gate)
        fn(["warm"])  # load first: this test is about inference only
        errors = _run_in_threads(4, lambda: fn(["hello"]))
        assert errors == []
        assert gate.max_inside == 1


# ---------------------------------------------------------------------------
# Query padding (issue 23): a query pads to query_pad_tokens, chunks to 384.
# ---------------------------------------------------------------------------

# Real search queries, short and long, from the production logs and the local set
# the latency harness used.
_QUERIES = [
    "docker",
    "how does the docserver ingest a git repository",
    "Prometheus alert rules for disk usage on the TrueNAS pool",
    "what ports are used on the infra VM and which services listen on them",
    "strava",
    "cloudflare access service token for the MCP server, and how NanoClaw sends it "
    "through OneCLI when it calls the docs server from the home LAN",
]


class TestQueryPadding:
    def test_pad_128_matches_pad_384(self, ef: OnnxEmbeddingFunction) -> None:
        """With the int8 model, padding a query to 128 gives the 384-token vector."""
        pad_128 = OnnxEmbeddingFunction(model_dir=ef._model_dir, query_pad_tokens=128)
        pad_384 = OnnxEmbeddingFunction(model_dir=ef._model_dir, query_pad_tokens=384)
        for query in _QUERIES:
            a = np.asarray(pad_128.embed_query(query)[0])
            b = np.asarray(pad_384.embed_query(query)[0])
            assert np.max(np.abs(a - b)) < 1e-4, query

    def test_pad_384_query_is_the_chunk_path(self, ef: OnnxEmbeddingFunction) -> None:
        """384 is the old behaviour: the query embeds exactly as a chunk does."""
        pad_384 = OnnxEmbeddingFunction(model_dir=ef._model_dir, query_pad_tokens=384)
        for query in _QUERIES[:3]:
            np.testing.assert_array_equal(pad_384.embed_query(query)[0], ef([query])[0])

    def test_query_pads_to_the_setting_and_chunks_to_384(self, ef: OnnxEmbeddingFunction) -> None:
        fn = OnnxEmbeddingFunction(model_dir=ef._model_dir, query_pad_tokens=128)
        fn._load()
        assert len(fn._query_tokenizer.encode("docker").ids) == 128
        assert len(fn._tokenizer.encode("docker").ids) == 384

    def test_long_query_keeps_its_length(self, ef: OnnxEmbeddingFunction) -> None:
        fn = OnnxEmbeddingFunction(model_dir=ef._model_dir, query_pad_tokens=128)
        fn._load()
        # Truncated at 384 like a chunk; between 128 and 384 a query keeps its length.
        assert len(fn._query_tokenizer.encode("docker networking " * 200).ids) == 384
        assert len(fn._query_tokenizer.encode("docker networking " * 100).ids) == 302

    def test_embed_query_shape(self, ef: OnnxEmbeddingFunction) -> None:
        result = ef.embed_query("docker compose")
        assert len(result) == 1
        assert len(result[0]) == 768
        assert abs(float(np.linalg.norm(result[0])) - 1.0) < 1e-5

    def test_unload_drops_the_query_tokenizer(self, ef: OnnxEmbeddingFunction) -> None:
        ef.embed_query("trigger load")
        assert "_query_tokenizer" in ef.__dict__
        ef.unload()
        assert "_query_tokenizer" not in ef.__dict__

    def test_ort_threads_set_on_the_session(self, tmp_path: Path) -> None:
        fn, fake_ort = _fake_embedding_fn(tmp_path, _Concurrency(hold_s=0.0))
        built: list[object] = []
        real_build = fake_ort.InferenceSession

        def build(*args: object, **kwargs: object) -> object:
            built.append(kwargs["sess_options"])
            return real_build(*args, **kwargs)

        fake_ort.InferenceSession = build  # type: ignore[method-assign]
        fn._ort_threads = 2
        _ = fn._session
        assert built[0].intra_op_num_threads == 2
