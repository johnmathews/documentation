"""Tests for the configuration module."""

import os
import tempfile

import pytest
import yaml

from docserver.config import (
    Config,
    RepoSource,
    _expand_env_vars,
    _github_base_url,
    _looks_like_git_url,
    load_config,
)


def test_load_config_defaults_when_no_file():
    config = load_config("/nonexistent/path.yaml")
    assert isinstance(config, Config)
    assert config.sources == []
    assert config.data_dir == "/data"
    assert config.poll_interval_seconds == 1800
    assert config.server_host == "0.0.0.0"
    assert config.server_port == 8080
    # chroma_host defaults to None — KnowledgeBase falls back to PersistentClient.
    assert config.chroma_host is None
    assert config.chroma_port == 8000


def test_chroma_env_vars(monkeypatch):
    """DOCSERVER_CHROMA_HOST/PORT should be picked up by load_config."""
    monkeypatch.setenv("DOCSERVER_CHROMA_HOST", "chroma-sidecar")
    monkeypatch.setenv("DOCSERVER_CHROMA_PORT", "9000")
    config = load_config("/nonexistent/path.yaml")
    assert config.chroma_host == "chroma-sidecar"
    assert config.chroma_port == 9000


def test_chroma_host_empty_string_treated_as_none(monkeypatch):
    """An explicitly-empty DOCSERVER_CHROMA_HOST should fall back to None
    so the KnowledgeBase still uses PersistentClient. This matters in tests
    or local dev where the env var might be set to "" by mistake."""
    monkeypatch.setenv("DOCSERVER_CHROMA_HOST", "")
    config = load_config("/nonexistent/path.yaml")
    assert config.chroma_host is None


def test_load_config_from_yaml():
    data = {
        "sources": [
            {
                "name": "test-repo",
                "path": "/repos/test",
                "branch": "develop",
                "patterns": ["docs/**/*.md"],
            }
        ],
        "poll_interval": 60,
        "data_dir": "/tmp/test-data",
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml.dump(data, f)
        f.flush()

        config = load_config(f.name)

    os.unlink(f.name)

    assert len(config.sources) == 1
    assert config.sources[0].name == "test-repo"
    assert config.sources[0].branch == "develop"
    assert config.sources[0].glob_patterns == ["docs/**/*.md"]
    assert config.poll_interval_seconds == 60
    assert config.data_dir == "/tmp/test-data"


def test_env_vars_override_yaml(monkeypatch):
    data = {
        "sources": [],
        "poll_interval": 60,
        "data_dir": "/yaml-data",
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml.dump(data, f)
        f.flush()

        monkeypatch.setenv("DOCSERVER_DATA_DIR", "/env-data")
        monkeypatch.setenv("DOCSERVER_POLL_INTERVAL", "120")
        monkeypatch.setenv("DOCSERVER_PORT", "9090")

        config = load_config(f.name)

    os.unlink(f.name)

    assert config.data_dir == "/env-data"
    assert config.poll_interval_seconds == 120
    assert config.server_port == 9090


def test_ingest_on_start_defaults_true():
    """Production/default: backend ingests on startup."""
    config = load_config("/nonexistent/path.yaml")
    assert config.ingest_on_start is True


@pytest.mark.parametrize("falsey", ["0", "false", "False", "no", "off", ""])
def test_ingest_on_start_env_false(monkeypatch, falsey):
    """DOCSERVER_INGEST_ON_START falsey values disable the startup cycle."""
    monkeypatch.setenv("DOCSERVER_INGEST_ON_START", falsey)
    config = load_config("/nonexistent/path.yaml")
    assert config.ingest_on_start is False


@pytest.mark.parametrize("truthy", ["1", "true", "TRUE", "yes", "on"])
def test_ingest_on_start_env_true(monkeypatch, truthy):
    monkeypatch.setenv("DOCSERVER_INGEST_ON_START", truthy)
    config = load_config("/nonexistent/path.yaml")
    assert config.ingest_on_start is True


def test_ingest_on_start_from_yaml():
    data = {"sources": [], "ingest_on_start": False}
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml.dump(data, f)
        f.flush()
        config = load_config(f.name)
    os.unlink(f.name)
    assert config.ingest_on_start is False


def test_ingest_on_start_env_overrides_yaml(monkeypatch):
    data = {"sources": [], "ingest_on_start": True}
    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml.dump(data, f)
        f.flush()
        monkeypatch.setenv("DOCSERVER_INGEST_ON_START", "0")
        config = load_config(f.name)
    os.unlink(f.name)
    assert config.ingest_on_start is False


def test_repo_source_defaults():
    src = RepoSource(name="test", path="/test")
    assert src.branch == "main"
    assert src.glob_patterns == ["**/*.md"]
    assert src.exclude_patterns == []
    assert src.is_remote is False


def test_load_config_with_exclude_patterns():
    data = {
        "sources": [
            {
                "name": "blog",
                "path": "/repos/blog",
                "exclude_patterns": ["data/**", "drafts/**"],
            }
        ],
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml.dump(data, f)
        f.flush()

        config = load_config(f.name)

    os.unlink(f.name)

    assert config.sources[0].exclude_patterns == ["data/**", "drafts/**"]


def test_load_config_exclude_patterns_defaults_to_empty():
    data = {
        "sources": [
            {"name": "repo", "path": "/repos/repo"},
        ],
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml.dump(data, f)
        f.flush()

        config = load_config(f.name)

    os.unlink(f.name)

    assert config.sources[0].exclude_patterns == []


def test_duplicate_source_names_raises():
    data = {
        "sources": [
            {"name": "my-repo", "path": "/repos/first"},
            {"name": "my-repo", "path": "/repos/second"},
        ],
    }

    with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
        yaml.dump(data, f)
        f.flush()

        with pytest.raises(ValueError, match="Duplicate source name 'my-repo'"):
            load_config(f.name)

    os.unlink(f.name)


class TestGitUrlDetection:
    """Auto-detection of remote sources from git URLs."""

    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com/user/repo.git",
            "https://token@github.com/user/repo.git",
            "http://example.com/repo.git",
            "ssh://git@github.com/user/repo.git",
            "git://github.com/user/repo.git",
            "git@github.com:user/repo.git",
        ],
    )
    def test_git_urls_detected(self, url: str) -> None:
        assert _looks_like_git_url(url) is True

    @pytest.mark.parametrize(
        "path",
        [
            "/repos/home-server-docs",
            "/data/clones/my-repo",
            "./relative/path",
            "../sibling/repo",
        ],
    )
    def test_local_paths_not_detected(self, path: str) -> None:
        assert _looks_like_git_url(path) is False

    def test_git_url_detected_as_remote_in_config(self) -> None:
        """A git URL in sources.yaml should automatically become a remote source."""
        data = {
            "sources": [
                {
                    "name": "auto-remote",
                    "path": "https://github.com/user/repo.git",
                    "branch": "main",
                }
            ],
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(data, f)
            f.flush()
            config = load_config(f.name)
        os.unlink(f.name)
        assert config.sources[0].is_remote is True

    def test_is_remote_yaml_field_ignored(self) -> None:
        """The is_remote YAML field should be ignored — detection is automatic."""
        data = {
            "sources": [
                {
                    "name": "local-with-flag",
                    "path": "/repos/my-docs",
                    "is_remote": True,  # should be ignored — path is local
                }
            ],
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(data, f)
            f.flush()
            config = load_config(f.name)
        os.unlink(f.name)
        assert config.sources[0].is_remote is False

    def test_local_path_stays_local(self) -> None:
        """A plain local path must not be promoted to remote."""
        data = {
            "sources": [
                {
                    "name": "local-docs",
                    "path": "/repos/my-docs",
                }
            ],
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(data, f)
            f.flush()
            config = load_config(f.name)
        os.unlink(f.name)
        assert config.sources[0].is_remote is False


class TestGithubBaseUrl:
    """Normalisation of a source path to a browseable github base URL."""

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            (
                "https://github.com/johnmathews/relay.git",
                "https://github.com/johnmathews/relay",
            ),
            (
                "https://github.com/johnmathews/relay",
                "https://github.com/johnmathews/relay",
            ),
            (
                "https://token@github.com/johnmathews/relay.git",
                "https://github.com/johnmathews/relay",
            ),
            (
                "git@github.com:johnmathews/relay.git",
                "https://github.com/johnmathews/relay",
            ),
            (
                "ssh://git@github.com/johnmathews/relay.git",
                "https://github.com/johnmathews/relay",
            ),
            (
                "git://github.com/johnmathews/relay.git",
                "https://github.com/johnmathews/relay",
            ),
        ],
    )
    def test_github_urls_normalised(self, path: str, expected: str) -> None:
        assert _github_base_url(path) == expected
        assert RepoSource(name="s", path=path).github_url == expected

    @pytest.mark.parametrize(
        "path",
        [
            "/repos/home-server-docs",
            "./relative/path",
            "../sibling/repo",
            "https://gitlab.com/owner/repo.git",
            "git@bitbucket.org:owner/repo.git",
        ],
    )
    def test_non_github_or_local_returns_none(self, path: str) -> None:
        assert _github_base_url(path) is None
        assert RepoSource(name="s", path=path).github_url is None


class TestExpandEnvVars:
    def test_expands_single_var(self, monkeypatch):
        monkeypatch.setenv("MY_TOKEN", "secret123")
        assert _expand_env_vars("https://${MY_TOKEN}@github.com/repo.git") == (
            "https://secret123@github.com/repo.git"
        )

    def test_no_placeholders_unchanged(self):
        assert _expand_env_vars("/plain/path") == "/plain/path"

    def test_missing_var_raises(self, monkeypatch):
        monkeypatch.delenv("MISSING_VAR", raising=False)
        with pytest.raises(ValueError, match="MISSING_VAR"):
            _expand_env_vars("https://${MISSING_VAR}@example.com")

    def test_multiple_vars_in_one_string(self, monkeypatch):
        monkeypatch.setenv("USER", "john")
        monkeypatch.setenv("TOKEN", "secret")
        result = _expand_env_vars("https://${USER}:${TOKEN}@github.com")
        assert result == "https://john:secret@github.com"

    def test_partial_expansion_fails_on_missing(self, monkeypatch):
        """If one var exists but another doesn't, should still raise."""
        monkeypatch.setenv("GOOD_VAR", "ok")
        monkeypatch.delenv("BAD_VAR", raising=False)
        with pytest.raises(ValueError, match="BAD_VAR"):
            _expand_env_vars("${GOOD_VAR}:${BAD_VAR}")

    def test_dollar_without_braces_not_expanded(self):
        """$VAR (without braces) should not be expanded."""
        assert _expand_env_vars("$NOT_A_VAR") == "$NOT_A_VAR"

    def test_empty_string_unchanged(self):
        assert _expand_env_vars("") == ""

    def test_source_path_expanded_in_load_config(self, monkeypatch):
        monkeypatch.setenv("GH_TOKEN", "tok_abc")
        data = {
            "sources": [
                {
                    "name": "private-repo",
                    "path": "https://${GH_TOKEN}@github.com/user/repo.git",
                }
            ],
        }
        with tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False) as f:
            yaml.dump(data, f)
            f.flush()
            config = load_config(f.name)
        os.unlink(f.name)
        assert config.sources[0].path == "https://tok_abc@github.com/user/repo.git"


# ---------------------------------------------------------------------------
# Ingestion limits (F13): total timeout and stall timeout for the worker.
# ---------------------------------------------------------------------------


def test_ingest_timeouts_defaults(monkeypatch):
    monkeypatch.delenv("DOCSERVER_INGEST_TIMEOUT", raising=False)
    monkeypatch.delenv("DOCSERVER_INGEST_STALL_TIMEOUT", raising=False)
    config = load_config("/nonexistent/path.yaml")
    assert config.ingest_timeout_seconds == 3600
    assert config.ingest_stall_seconds == 300
    assert Config(sources=[]).ingest_timeout_seconds == 3600
    assert Config(sources=[]).ingest_stall_seconds == 300


def test_ingest_timeouts_env_and_yaml(monkeypatch):
    monkeypatch.delenv("DOCSERVER_INGEST_TIMEOUT", raising=False)
    monkeypatch.delenv("DOCSERVER_INGEST_STALL_TIMEOUT", raising=False)
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as fh:
        yaml.safe_dump({"ingest_timeout": 1200, "ingest_stall_timeout": 90}, fh)
        path = fh.name
    try:
        from_yaml = load_config(path)
        assert from_yaml.ingest_timeout_seconds == 1200
        assert from_yaml.ingest_stall_seconds == 90

        monkeypatch.setenv("DOCSERVER_INGEST_TIMEOUT", "7200")
        monkeypatch.setenv("DOCSERVER_INGEST_STALL_TIMEOUT", "0")
        from_env = load_config(path)
        assert from_env.ingest_timeout_seconds == 7200
        assert from_env.ingest_stall_seconds == 0
    finally:
        os.unlink(path)


@pytest.mark.parametrize(
    ("var", "value"),
    [
        ("DOCSERVER_INGEST_TIMEOUT", "-1"),
        ("DOCSERVER_INGEST_STALL_TIMEOUT", "-5"),
        ("DOCSERVER_INGEST_TIMEOUT", "ten minutes"),
    ],
)
def test_ingest_timeouts_reject_negative(monkeypatch, var, value):
    monkeypatch.delenv("DOCSERVER_INGEST_TIMEOUT", raising=False)
    monkeypatch.delenv("DOCSERVER_INGEST_STALL_TIMEOUT", raising=False)
    monkeypatch.setenv(var, value)
    with pytest.raises(ValueError, match=var):
        load_config("/nonexistent/path.yaml")


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "/srv", "a\\b", "../data"])
def test_source_name_rejects_path_like_names(name):
    """A source name becomes a directory under <data_dir>/clones, so it must be
    a single plain path segment."""
    from docserver.config import _parse_sources

    with pytest.raises(ValueError, match="source name"):
        _parse_sources([{"name": name, "path": "/tmp/somewhere"}])


def test_source_name_accepts_ordinary_names():
    from docserver.config import _parse_sources

    sources = _parse_sources(
        [
            {"name": "document-stream-(k8s)", "path": "/tmp/a"},
            {"name": "unified.documentation_server", "path": "/tmp/b"},
        ]
    )
    assert [s.name for s in sources] == ["document-stream-(k8s)", "unified.documentation_server"]


@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_ingest_timeouts_reject_non_finite(monkeypatch, value):
    monkeypatch.setenv("DOCSERVER_INGEST_TIMEOUT", value)
    with pytest.raises(ValueError, match="DOCSERVER_INGEST_TIMEOUT"):
        load_config("/nonexistent/path.yaml")


def test_ingest_timeouts_empty_env_means_unset(monkeypatch):
    """Compose's ${VAR:-} passes an empty string; that must mean "not set"."""
    monkeypatch.setenv("DOCSERVER_INGEST_TIMEOUT", "")
    monkeypatch.setenv("DOCSERVER_INGEST_STALL_TIMEOUT", "  ")
    config = load_config("/nonexistent/path.yaml")
    assert config.ingest_timeout_seconds == 3600
    assert config.ingest_stall_seconds == 300


# ---------------------------------------------------------------------------
# Search speed settings (issue 23)
# ---------------------------------------------------------------------------

_SEARCH_VARS = (
    "DOCSERVER_RERANK_CANDIDATES",
    "DOCSERVER_CHAT_RERANK_CANDIDATES",
    "DOCSERVER_RERANK_MAX_TOKENS",
    "DOCSERVER_QUERY_PAD_TOKENS",
    "DOCSERVER_ORT_THREADS",
)


@pytest.fixture
def no_search_env(monkeypatch):
    for var in _SEARCH_VARS:
        monkeypatch.delenv(var, raising=False)


def test_search_settings_defaults(no_search_env):
    config = load_config("/nonexistent/path.yaml")
    assert (config.rerank_candidates, config.rerank_max_tokens, config.query_pad_tokens) == (
        40,
        256,
        128,
    )
    assert config.ort_threads is None
    bare = Config(sources=[])
    assert (bare.rerank_candidates, bare.rerank_max_tokens, bare.query_pad_tokens) == (
        40,
        256,
        128,
    )
    assert bare.ort_threads is None


def test_search_settings_env_and_yaml(no_search_env, monkeypatch, tmp_path):
    path = tmp_path / "sources.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "rerank_candidates": 30,
                "rerank_max_tokens": 384,
                "query_pad_tokens": 256,
                "ort_threads": 2,
            }
        )
    )
    from_yaml = load_config(str(path))
    assert (
        from_yaml.rerank_candidates,
        from_yaml.rerank_max_tokens,
        from_yaml.query_pad_tokens,
        from_yaml.ort_threads,
    ) == (30, 384, 256, 2)

    monkeypatch.setenv("DOCSERVER_RERANK_CANDIDATES", "50")
    monkeypatch.setenv("DOCSERVER_RERANK_MAX_TOKENS", "512")
    monkeypatch.setenv("DOCSERVER_QUERY_PAD_TOKENS", "384")
    monkeypatch.setenv("DOCSERVER_ORT_THREADS", "4")
    from_env = load_config(str(path))
    assert (
        from_env.rerank_candidates,
        from_env.rerank_max_tokens,
        from_env.query_pad_tokens,
        from_env.ort_threads,
    ) == (50, 512, 384, 4)


def test_chat_rerank_candidates_default_yaml_and_env(no_search_env, monkeypatch, tmp_path):
    """W2 (#48): the chat's own rerank count, 30 unless set."""
    assert load_config("/nonexistent/path.yaml").chat_rerank_candidates == 30
    assert Config(sources=[]).chat_rerank_candidates == 30
    path = tmp_path / "sources.yaml"
    path.write_text(yaml.safe_dump({"chat_rerank_candidates": 25}))
    assert load_config(str(path)).chat_rerank_candidates == 25
    monkeypatch.setenv("DOCSERVER_CHAT_RERANK_CANDIDATES", "40")
    assert load_config(str(path)).chat_rerank_candidates == 40
    monkeypatch.setenv("DOCSERVER_CHAT_RERANK_CANDIDATES", "")
    assert load_config(str(path)).chat_rerank_candidates == 25


def test_empty_ort_threads_means_unset(no_search_env, monkeypatch):
    monkeypatch.setenv("DOCSERVER_ORT_THREADS", "")
    assert load_config("/nonexistent/path.yaml").ort_threads is None


@pytest.mark.parametrize(
    ("var", "value", "message"),
    [
        ("DOCSERVER_RERANK_CANDIDATES", "0", "1 or more"),
        ("DOCSERVER_RERANK_CANDIDATES", "forty", "whole number"),
        ("DOCSERVER_CHAT_RERANK_CANDIDATES", "0", "1 or more"),
        ("DOCSERVER_CHAT_RERANK_CANDIDATES", "thirty", "whole number"),
        ("DOCSERVER_RERANK_MAX_TOKENS", "-1", "1 or more"),
        ("DOCSERVER_RERANK_MAX_TOKENS", "513", "at most 512"),
        ("DOCSERVER_QUERY_PAD_TOKENS", "385", "at most 384"),
        ("DOCSERVER_QUERY_PAD_TOKENS", "0", "1 or more"),
        ("DOCSERVER_ORT_THREADS", "0", "1 or more"),
        ("DOCSERVER_ORT_THREADS", "two", "whole number"),
    ],
)
def test_search_settings_reject_bad_values(no_search_env, monkeypatch, var, value, message):
    monkeypatch.setenv(var, value)
    with pytest.raises(ValueError, match=f"{var}.*{message}"):
        load_config("/nonexistent/path.yaml")
