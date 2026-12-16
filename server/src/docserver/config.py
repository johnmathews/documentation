"""Configuration module for the documentation MCP server."""

from __future__ import annotations

import fnmatch
import logging
import math
import os
import re
from dataclasses import dataclass, field
from typing import Literal, cast

import yaml

logger = logging.getLogger(__name__)

_ENV_VAR_RE = re.compile(r"\$\{(\w+)\}")

# Patterns that indicate a git URL rather than a local filesystem path.
_GIT_URL_RE = re.compile(
    r"^(?:https?://|ssh://|git://|git@)",
    re.IGNORECASE,
)


def _looks_like_git_url(path: str) -> bool:
    """Return True if *path* looks like a remote git URL rather than a local path."""
    if _GIT_URL_RE.match(path):
        return True
    # Bare ".git" suffix on something that isn't an existing local directory
    return path.endswith(".git") and not os.path.isdir(path)


_GITHUB_HOST_RE = re.compile(
    r"""
    ^(?:
        (?:https?|ssh|git)://(?:[^@/]+@)?github\.com/  # https:// | ssh:// | git://[user@]github.com/
        |
        git@github\.com:                                # git@github.com:owner/repo
    )
    (?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$
    """,
    re.IGNORECASE | re.VERBOSE,
)


def _github_base_url(path: str) -> str | None:
    """Return ``https://github.com/<owner>/<repo>`` for a github-hosted source.

    Accepts the git URL forms a ``sources.yaml`` ``path`` may use (https,
    ssh, ``git@github.com:``, with or without ``.git``). Returns ``None`` for
    local filesystem paths and any non-github host — those get no "View on
    GitHub" link rather than a broken one.
    """
    m = _GITHUB_HOST_RE.match(path.strip())
    if not m:
        return None
    return f"https://github.com/{m.group('owner')}/{m.group('repo')}"


def _expand_env_vars(value: str) -> str:
    """Replace ``${VAR}`` placeholders in *value* with environment variables."""

    def _replace(match: re.Match[str]) -> str:
        var_name = match.group(1)
        env_val = os.environ.get(var_name)
        if env_val is None:
            raise ValueError(f"Environment variable '{var_name}' is not set")
        return env_val

    return _ENV_VAR_RE.sub(_replace, value)


@dataclass
class RepoSource:
    name: str
    path: str
    branch: str = "main"
    glob_patterns: list[str] = field(default_factory=lambda: ["**/*.md"])
    exclude_patterns: list[str] = field(default_factory=list)
    is_remote: bool = False
    # Served to anonymous (public-scope) requests too. Missing means private.
    public: bool = False

    @property
    def github_url(self) -> str | None:
        """Browseable ``https://github.com/owner/repo`` base, or None.

        None for local-path sources and non-github hosts — the webapp uses
        this to decide whether to show a "View on GitHub" link.
        """
        return _github_base_url(self.path)


type AccessMode = Literal["off", "log", "enforce"]

# Search speed defaults (issue 23; the measurements are in ADR 0004). Setting
# 50 / 512 / 384 restores the pipeline as it was before 2026-12-11.
DEFAULT_RERANK_CANDIDATES = 40
# The chat agent's own searches return 3 to 10 chunks and rerank fewer candidates
# (issue 48; ADR 0004's note of 2026-12-16). 40 restores the old behaviour.
DEFAULT_CHAT_RERANK_CANDIDATES = 30
DEFAULT_RERANK_MAX_TOKENS = 256
DEFAULT_QUERY_PAD_TOKENS = 128
# The models' own limits: ms-marco-MiniLM-L6-v2 has 512 positions, and the
# embedder truncates every input to 384 tokens (embedding._MAX_SEQ_LENGTH).
RERANK_MAX_TOKENS_LIMIT = 512
QUERY_PAD_TOKENS_LIMIT = 384


@dataclass
class Config:
    sources: list[RepoSource]
    data_dir: str = "/data"
    poll_interval_seconds: int = 1800
    # When False, the ingestion supervisor skips the immediate startup cycle.
    # Combined with poll_interval_seconds <= 0 this gives a "serve the
    # already-built corpus, never auto-ingest" mode for fast local dev.
    ingest_on_start: bool = True
    server_host: str = "0.0.0.0"
    server_port: int = 8080
    # When chroma_host is set, KnowledgeBase uses chromadb.HttpClient against
    # the sidecar service. When None, it falls back to chromadb.PersistentClient
    # against ``{data_dir}/chroma``. Tests use the latter; production sets the
    # former via DOCSERVER_CHROMA_HOST so the docserver and the ingestion
    # worker can share the database safely.
    chroma_host: str | None = None
    chroma_port: int = 8000
    # Limits on one ingestion worker run, enforced by IngesterSupervisor.
    # ``ingest_timeout_seconds`` caps total run time; ``ingest_stall_seconds``
    # kills a worker that prints no output line for that long. 0 disables a
    # limit. The total is 3600 s because a first load on CPU embedding can
    # take far longer than 600 s; reindex and /rescan return at once, so a long
    # cycle holds no caller. The stall limit catches a wedged worker early.
    ingest_timeout_seconds: float = 3600
    ingest_stall_seconds: float = 300
    # Who gets private scope (``docserver.access``). The default is
    # ``enforce``, so a Config built without thought is locked down; ``log``
    # and ``enforce`` need the team domain and at least one AUD
    # (``check_access_settings``). ``service_tokens`` maps a caller's name to
    # the SHA-256 hex of its bearer token. ``proxy_secret`` is shared with the
    # webapp: only a request carrying it has ``X-Docs-Client-IP`` trusted.
    access_mode: AccessMode = "enforce"
    access_team_domain: str = ""
    access_auds: list[str] = field(default_factory=list)
    service_tokens: dict[str, str] = field(default_factory=dict)
    proxy_secret: str = field(default="", repr=False)
    # The public demo's chat (``docserver.public_limits``): each visitor may send
    # ``public_chat_per_hour`` chats in any rolling hour and all visitors together
    # ``public_chat_per_day`` per UTC day, on ``public_chat_model``. Private chat is
    # unlimited and uses ``DOCSERVER_CHAT_MODEL``.
    public_chat_per_hour: int = 10
    public_chat_per_day: int = 200
    public_chat_model: str = "claude-haiku-5-5"
    # Search speed (issue 23, ADR 0004): how many RRF candidates the cross-encoder
    # reranks, how many tokens of each (query, chunk) pair it reads, how far a query
    # is padded before it is embedded, and ONNX Runtime's intra-op threads for the
    # server's two models (None keeps ONNX Runtime's default). init_app hands them to
    # the knowledge base and the reranker.
    rerank_candidates: int = DEFAULT_RERANK_CANDIDATES
    # The chat agent's search_docs reranks this many instead (never fewer than it
    # returns, never more than rerank_candidates); MCP and /api/search do not.
    chat_rerank_candidates: int = DEFAULT_CHAT_RERANK_CANDIDATES
    rerank_max_tokens: int = DEFAULT_RERANK_MAX_TOKENS
    query_pad_tokens: int = DEFAULT_QUERY_PAD_TOKENS
    ort_threads: int | None = None


# ---------------------------------------------------------------------------
# Access settings
# ---------------------------------------------------------------------------

ACCESS_MODES: tuple[AccessMode, ...] = ("off", "log", "enforce")

# A bare host name (lowercase labels; no scheme, port, path or userinfo) under
# cloudflareaccess.com, which is where every Access team domain lives.
_TEAM_DOMAIN_RE = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+cloudflareaccess\.com")
# A service token's name is a log label: keep it short and plain.
_SERVICE_TOKEN_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_SHA256_HEX_RE = re.compile(r"[0-9a-fA-F]{64}")
_HASH_HINT = 'Hash a token with: printf %s "$TOKEN" | sha256sum'


def team_domain_problem(team: str, setting: str = "DOCSERVER_ACCESS_TEAM_DOMAIN") -> str | None:
    """Why *team* cannot be the Access team domain, or None when it can."""
    if len(team) > 253 or not _TEAM_DOMAIN_RE.fullmatch(team):
        return (
            f"{setting} must be a bare host name ending in .cloudflareaccess.com, like "
            f"myteam.cloudflareaccess.com (no https:// and no path), got {team!r}. The team "
            "domain is shown in Cloudflare Zero Trust under Settings."
        )
    return None


def check_access_settings(mode: str, team_domain: str, auds: list[str]) -> None:
    """Raise ``ValueError`` when the access settings cannot work.

    ``log`` and ``enforce`` verify Cloudflare Access JWTs, so they need the
    team domain (where the signing keys live) and at least one AUD tag (which
    applications' tokens to accept). ``load_config`` and ``build_app`` both
    call this, so a Config built in code is checked the same way.
    """
    if mode not in ACCESS_MODES:
        raise ValueError(
            f"DOCSERVER_ACCESS_MODE must be one of off, log or enforce, got {mode!r}."
        )
    if mode == "off":
        return
    missing = [
        name
        for name, present in (
            ("DOCSERVER_ACCESS_TEAM_DOMAIN", bool(team_domain)),
            ("DOCSERVER_ACCESS_AUDS", bool(auds)),
        )
        if not present
    ]
    if missing:
        names = " and ".join(missing)
        verb = "is" if len(missing) == 1 else "are"
        default_note = " (the default)" if mode == "enforce" else ""
        raise ValueError(
            f"DOCSERVER_ACCESS_MODE={mode}{default_note} checks Cloudflare Access logins, but "
            f"{names} {verb} not set, so no login could be verified. Set "
            "DOCSERVER_ACCESS_TEAM_DOMAIN to the Access team domain (like "
            "myteam.cloudflareaccess.com) and DOCSERVER_ACCESS_AUDS to the comma-separated AUD "
            "tags of the Access applications in front of this server (or access_team_domain "
            "and access_auds in the config file). For local development without Cloudflare "
            "Access, set DOCSERVER_ACCESS_MODE=off."
        )
    problem = team_domain_problem(team_domain)
    if problem:
        raise ValueError(problem)


def _access_setting(env_var: str, yaml_key: str, raw: dict[str, object]) -> tuple[str, object]:
    """Return (where it came from, value): the env var when set and non-empty, else the
    YAML key (None when absent). An empty env value (compose's ``${VAR:-}``) means "not set"."""
    env_value = os.environ.get(env_var)
    if env_value is not None and env_value.strip():
        return env_var, env_value
    return f"{env_var} (YAML {yaml_key})", raw.get(yaml_key)


def _parse_access_mode(raw: dict[str, object]) -> AccessMode:
    source, value = _access_setting("DOCSERVER_ACCESS_MODE", "access_mode", raw)
    if value is None:
        return "enforce"
    # YAML 1.1 reads a bare ``off`` as the boolean false.
    text = "off" if value is False else str(value).strip().lower()
    for mode in ACCESS_MODES:
        if text == mode:
            return mode
    raise ValueError(f"{source} must be one of off, log or enforce, got {value!r}.")


def _parse_team_domain(raw: dict[str, object]) -> str:
    source, value = _access_setting("DOCSERVER_ACCESS_TEAM_DOMAIN", "access_team_domain", raw)
    team = str(value).strip().lower() if value is not None else ""
    if team:
        problem = team_domain_problem(team, source)
        if problem:
            raise ValueError(problem)
    return team


def _parse_auds(raw: dict[str, object]) -> list[str]:
    _source, value = _access_setting("DOCSERVER_ACCESS_AUDS", "access_auds", raw)
    if value is None:
        return []
    items = (
        [str(v) for v in cast("list[object]", value)]
        if isinstance(value, list)
        else str(value).split(",")
    )
    auds: list[str] = []
    for item in items:
        aud = item.strip()
        if aud and aud not in auds:
            auds.append(aud)
    return auds


def _parse_service_tokens(raw: dict[str, object]) -> dict[str, str]:
    """``name:sha256hex,...`` from the env var, or a name → hash mapping from YAML.

    Error messages never quote an entry's hash part: an operator who pasted the
    raw token instead of its hash would otherwise find it in the log.
    """
    source, value = _access_setting("DOCSERVER_SERVICE_TOKENS", "service_tokens", raw)
    if value is None:
        return {}
    pairs: list[tuple[str, str] | None] = []
    if isinstance(value, dict):
        pairs = [(str(k), str(v)) for k, v in cast("dict[object, object]", value).items()]
    else:
        for entry in str(value).split(","):
            stripped = entry.strip()
            if not stripped:
                continue
            name, sep, digest = stripped.partition(":")
            pairs.append((name.strip(), digest.strip()) if sep else None)

    tokens: dict[str, str] = {}
    for index, pair in enumerate(pairs, start=1):
        if pair is None:
            raise ValueError(
                f"{source}: entry {index} is not name:sha256hex. Each entry is the caller's "
                "name, a colon, and the SHA-256 of its token as 64 hex characters, like "
                f"sre-agent:<hash>. {_HASH_HINT}"
            )
        name, digest = pair
        if not _SERVICE_TOKEN_NAME_RE.fullmatch(name):
            raise ValueError(
                f"{source}: entry {index} has an invalid name. A name is 1 to 64 letters, "
                "digits, '.', '_' or '-', starting with a letter or digit; it labels the "
                "caller in logs."
            )
        if not _SHA256_HEX_RE.fullmatch(digest):
            raise ValueError(
                f"{source}: the entry for '{name}' is not a SHA-256 digest of 64 hex "
                f"characters. Store the token's hash, not the token. {_HASH_HINT}"
            )
        if name in tokens:
            raise ValueError(
                f"{source}: the name '{name}' appears twice. Give each caller its own name."
            )
        tokens[name] = digest.lower()
    return tokens


def _parse_proxy_secret(raw: dict[str, object]) -> str:
    _source, value = _access_setting("DOCSERVER_PROXY_SECRET", "proxy_secret", raw)
    return str(value).strip() if value is not None else ""


def _ingest_limit(env_var: str, yaml_key: str, raw: dict[str, object], default: float) -> float:
    """Read a non-negative ingestion limit in seconds: env var, then YAML, then default."""
    env_value = os.environ.get(env_var)
    # An empty value (compose's ``${VAR:-}``) means "not set".
    if env_value is not None and env_value.strip():
        source, value = env_var, env_value
    else:
        source, value = f"{yaml_key} (YAML)", str(raw.get(yaml_key, default))
    try:
        seconds = float(value)
    except ValueError:
        raise ValueError(f"{source} must be a number of seconds, got {value!r}") from None
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(
            f"{source} must be a finite number >= 0 (0 disables the limit), got {value!r}"
        )
    return seconds


def _positive_int(env_var: str, yaml_key: str, raw: dict[str, object], default: int) -> int:
    """Read a positive whole number: env var, then YAML, then default."""
    env_value = os.environ.get(env_var)
    # An empty value (compose's ``${VAR:-}``) means "not set".
    if env_value is not None and env_value.strip():
        source, value = env_var, env_value.strip()
    else:
        source, value = f"{yaml_key} (YAML)", str(raw.get(yaml_key, default)).strip()
    try:
        number = int(value)
    except ValueError:
        raise ValueError(f"{source} must be a whole number of 1 or more, got {value!r}") from None
    if number < 1:
        raise ValueError(f"{source} must be a whole number of 1 or more, got {value!r}")
    return number


def _bounded_int(
    env_var: str, yaml_key: str, raw: dict[str, object], default: int, upper: int
) -> int:
    """A :func:`_positive_int` that may not exceed *upper*."""
    number = _positive_int(env_var, yaml_key, raw, default)
    if number > upper:
        raise ValueError(f"{env_var} (YAML {yaml_key}) must be at most {upper}, got {number}")
    return number


def _optional_positive_int(env_var: str, yaml_key: str, raw: dict[str, object]) -> int | None:
    """A positive whole number from the env var or YAML; None when neither sets it."""
    env_value = os.environ.get(env_var)
    yaml_value = raw.get(yaml_key)
    if (env_value is None or not env_value.strip()) and yaml_value in (None, ""):
        return None
    return _positive_int(env_var, yaml_key, raw, 1)


def _parse_public_chat_model(raw: dict[str, object]) -> str:
    """``DOCSERVER_PUBLIC_CHAT_MODEL``, then YAML ``public_chat_model``, then the default."""
    env_value = os.environ.get("DOCSERVER_PUBLIC_CHAT_MODEL", "").strip()
    if env_value:
        return env_value
    yaml_value = raw.get("public_chat_model")
    if isinstance(yaml_value, str) and yaml_value.strip():
        return yaml_value.strip()
    return Config.public_chat_model


def _parse_sources(raw: list[dict[str, object]]) -> list[RepoSource]:
    sources: list[RepoSource] = []
    for item in raw:
        name = str(item["name"])
        # The name becomes the clone directory <data_dir>/clones/<name>, which
        # ingestion may delete and re-clone, so it must be one plain segment.
        if name.strip() in ("", ".", "..") or "/" in name or "\\" in name:
            raise ValueError(
                f"Invalid source name {name!r}: a source name must be a single path "
                "segment (not empty, '.' or '..', and no '/' or '\\')."
            )
        raw_path = str(item["path"])
        expanded_path = _expand_env_vars(raw_path)
        is_remote = _looks_like_git_url(expanded_path)

        # Log path with credentials redacted
        if "@" in expanded_path:
            display_path = re.sub(r"://[^@]+@", "://<redacted>@", expanded_path)
        else:
            display_path = expanded_path

        branch = str(item.get("branch", "main"))
        patterns_raw = item.get("patterns")
        if isinstance(patterns_raw, list):
            glob_patterns = [str(p) for p in cast("list[object]", patterns_raw)]
        else:
            glob_patterns = ["**/*.md"]

        public_raw = item.get("public", False)
        if not isinstance(public_raw, bool):
            raise ValueError(
                f"Source '{name}': 'public' must be true or false (unquoted), got {public_raw!r}."
            )

        exclude_raw = item.get("exclude_patterns")
        if isinstance(exclude_raw, list):
            exclude_patterns = [str(p) for p in cast("list[object]", exclude_raw)]
        else:
            exclude_patterns = []

        logger.info(
            "Configured source '%s': path=%s, remote=%s, branch=%s",
            name,
            display_path,
            is_remote,
            branch,
            extra={"event": "config", "source": name},
        )

        sources.append(
            RepoSource(
                name=name,
                path=expanded_path,
                branch=branch,
                glob_patterns=glob_patterns,
                exclude_patterns=exclude_patterns,
                is_remote=is_remote,
                public=public_raw,
            )
        )
    seen_names: dict[str, str] = {}
    for src in sources:
        if src.name in seen_names:
            raise ValueError(
                f"Duplicate source name '{src.name}': "
                + f"paths '{seen_names[src.name]}' and '{src.path}' "
                + "both use the same name. Each source must have a unique name."
            )
        seen_names[src.name] = src.path

    return sources


def load_config(path: str | None = None) -> Config:
    """Load configuration from a YAML file, with env var overrides.

    Config file location precedence:
      1. ``path`` argument
      2. ``DOCSERVER_CONFIG`` environment variable
      3. ``/config/sources.yaml`` (default)

    Environment variables override YAML values:
      - DOCSERVER_DATA_DIR
      - DOCSERVER_POLL_INTERVAL
      - DOCSERVER_HOST
      - DOCSERVER_PORT
      - DOCSERVER_INGEST_TIMEOUT (YAML ``ingest_timeout``)
      - DOCSERVER_INGEST_STALL_TIMEOUT (YAML ``ingest_stall_timeout``)
      - DOCSERVER_ACCESS_MODE (YAML ``access_mode``; default ``enforce``)
      - DOCSERVER_ACCESS_TEAM_DOMAIN (YAML ``access_team_domain``)
      - DOCSERVER_ACCESS_AUDS, comma-separated (YAML ``access_auds``, a list)
      - DOCSERVER_SERVICE_TOKENS, ``name:sha256hex,...`` (YAML ``service_tokens``, a map)
      - DOCSERVER_PROXY_SECRET (YAML ``proxy_secret``)
      - DOCSERVER_PUBLIC_CHAT_PER_HOUR (YAML ``public_chat_per_hour``; default 10)
      - DOCSERVER_PUBLIC_CHAT_PER_DAY (YAML ``public_chat_per_day``; default 200)
      - DOCSERVER_PUBLIC_CHAT_MODEL (YAML ``public_chat_model``; default ``claude-haiku-5-5``)
      - DOCSERVER_RERANK_CANDIDATES (YAML ``rerank_candidates``; default 40)
      - DOCSERVER_CHAT_RERANK_CANDIDATES (YAML ``chat_rerank_candidates``; default 30)
      - DOCSERVER_RERANK_MAX_TOKENS (YAML ``rerank_max_tokens``; default 256, at most 512)
      - DOCSERVER_QUERY_PAD_TOKENS (YAML ``query_pad_tokens``; default 128, at most 384)
      - DOCSERVER_ORT_THREADS (YAML ``ort_threads``; unset = ONNX Runtime's default)

    Raises ``ValueError`` for a setting that cannot work, including ``log`` or
    ``enforce`` without the team domain and an AUD (``check_access_settings``).
    """
    if path is None:
        path = os.environ.get("DOCSERVER_CONFIG", "/config/sources.yaml")

    logger.info("Loading config from %s", path, extra={"event": "config"})

    raw: dict[str, object] = {}
    if os.path.exists(path):
        with open(path) as fh:
            loaded = cast("dict[str, object] | None", yaml.safe_load(fh))
        if isinstance(loaded, dict):
            raw = loaded
        logger.info("Config file parsed successfully", extra={"event": "config"})
    else:
        logger.warning(
            "Config file not found at %s, using defaults", path, extra={"event": "config"}
        )

    raw_sources = raw.get("sources")
    if isinstance(raw_sources, list):
        dict_items: list[dict[str, object]] = [
            cast("dict[str, object]", item)
            for item in cast("list[object]", raw_sources)
            if isinstance(item, dict)
        ]
        sources = _parse_sources(dict_items)
    else:
        sources: list[RepoSource] = []

    data_dir = os.environ.get(
        "DOCSERVER_DATA_DIR",
        str(raw.get("data_dir", "/data")),
    )

    poll_interval_seconds = int(
        os.environ.get(
            "DOCSERVER_POLL_INTERVAL",
            str(raw.get("poll_interval", 1800)),
        )
    )

    _FALSEY = {"0", "false", "no", "off", ""}
    ingest_on_start_raw = os.environ.get("DOCSERVER_INGEST_ON_START")
    if ingest_on_start_raw is not None:
        ingest_on_start = ingest_on_start_raw.strip().lower() not in _FALSEY
    else:
        ingest_on_start = bool(raw.get("ingest_on_start", True))

    server_host = os.environ.get(
        "DOCSERVER_HOST",
        str(raw.get("server_host", "0.0.0.0")),
    )

    server_port = int(
        os.environ.get(
            "DOCSERVER_PORT",
            str(raw.get("server_port", 8080)),
        )
    )

    chroma_host_env = os.environ.get("DOCSERVER_CHROMA_HOST")
    chroma_host: str | None
    if chroma_host_env is not None:
        chroma_host = chroma_host_env or None
    else:
        chroma_host_yaml = raw.get("chroma_host")
        chroma_host = str(chroma_host_yaml) if chroma_host_yaml else None

    chroma_port = int(
        os.environ.get(
            "DOCSERVER_CHROMA_PORT",
            str(raw.get("chroma_port", 8000)),
        )
    )

    ingest_timeout_seconds = _ingest_limit(
        "DOCSERVER_INGEST_TIMEOUT", "ingest_timeout", raw, Config.ingest_timeout_seconds
    )
    ingest_stall_seconds = _ingest_limit(
        "DOCSERVER_INGEST_STALL_TIMEOUT", "ingest_stall_timeout", raw, Config.ingest_stall_seconds
    )

    access_mode = _parse_access_mode(raw)
    access_team_domain = _parse_team_domain(raw)
    access_auds = _parse_auds(raw)
    service_tokens = _parse_service_tokens(raw)
    proxy_secret = _parse_proxy_secret(raw)
    check_access_settings(access_mode, access_team_domain, access_auds)

    public_chat_per_hour = _positive_int(
        "DOCSERVER_PUBLIC_CHAT_PER_HOUR",
        "public_chat_per_hour",
        raw,
        Config.public_chat_per_hour,
    )
    public_chat_per_day = _positive_int(
        "DOCSERVER_PUBLIC_CHAT_PER_DAY", "public_chat_per_day", raw, Config.public_chat_per_day
    )
    public_chat_model = _parse_public_chat_model(raw)

    rerank_candidates = _positive_int(
        "DOCSERVER_RERANK_CANDIDATES", "rerank_candidates", raw, DEFAULT_RERANK_CANDIDATES
    )
    chat_rerank_candidates = _positive_int(
        "DOCSERVER_CHAT_RERANK_CANDIDATES",
        "chat_rerank_candidates",
        raw,
        DEFAULT_CHAT_RERANK_CANDIDATES,
    )
    rerank_max_tokens = _bounded_int(
        "DOCSERVER_RERANK_MAX_TOKENS",
        "rerank_max_tokens",
        raw,
        DEFAULT_RERANK_MAX_TOKENS,
        RERANK_MAX_TOKENS_LIMIT,
    )
    query_pad_tokens = _bounded_int(
        "DOCSERVER_QUERY_PAD_TOKENS",
        "query_pad_tokens",
        raw,
        DEFAULT_QUERY_PAD_TOKENS,
        QUERY_PAD_TOKENS_LIMIT,
    )
    ort_threads = _optional_positive_int("DOCSERVER_ORT_THREADS", "ort_threads", raw)

    return Config(
        sources=sources,
        data_dir=data_dir,
        poll_interval_seconds=poll_interval_seconds,
        ingest_on_start=ingest_on_start,
        server_host=server_host,
        server_port=server_port,
        chroma_host=chroma_host,
        chroma_port=chroma_port,
        ingest_timeout_seconds=ingest_timeout_seconds,
        ingest_stall_seconds=ingest_stall_seconds,
        access_mode=access_mode,
        access_team_domain=access_team_domain,
        access_auds=access_auds,
        service_tokens=service_tokens,
        proxy_secret=proxy_secret,
        public_chat_per_hour=public_chat_per_hour,
        public_chat_per_day=public_chat_per_day,
        public_chat_model=public_chat_model,
        rerank_candidates=rerank_candidates,
        chat_rerank_candidates=chat_rerank_candidates,
        rerank_max_tokens=rerank_max_tokens,
        query_pad_tokens=query_pad_tokens,
        ort_threads=ort_threads,
    )


# ---------------------------------------------------------------------------
# Document-type classifier (Stage 2 W2.2).
# ---------------------------------------------------------------------------

# Vocabulary returned when no document-types.yml exists. Stage 2 ships four types;
# the YAML schema's ``types`` block lets the operator extend without code
# changes. Keep ``DEFAULT_FALLBACK_TYPE`` in this list.
_DEFAULT_DOC_TYPES: tuple[str, ...] = ("documentation", "journal", "prompt", "not-docs")
DEFAULT_FALLBACK_TYPE = "documentation"


@dataclass(frozen=True)
class DocTypeRule:
    """A single classifier rule. Order within a list defines precedence."""

    pattern: str
    type: str


# Baked-in defaults that mirror config/document-types.example.yml. These apply
# when no document-types.yml is present so the common cases (journal/, prompts/,
# *.lock, .DS_Store) classify correctly out of the box. An explicit YAML that
# defines its own ``global_rules`` REPLACES these — see ``load_doc_types_config``.
# When changing this tuple, bump ``_DOC_TYPES_DEFAULTS_VERSION`` in
# ``knowledge_base.py`` so existing deployments reclassify on next startup.
_DEFAULT_GLOBAL_RULES: tuple[DocTypeRule, ...] = (
    DocTypeRule(pattern="**/journal/**", type="journal"),
    DocTypeRule(pattern="journal/**", type="journal"),
    DocTypeRule(pattern="**/prompts/**", type="prompt"),
    DocTypeRule(pattern="prompts/**", type="prompt"),
    DocTypeRule(pattern="**/.DS_Store", type="not-docs"),
    DocTypeRule(pattern="**/*.lock", type="not-docs"),
)


@dataclass(frozen=True)
class DocTypesConfig:
    """Parsed ``document-types.yml``. Frozen so it can be shared across threads."""

    types: tuple[str, ...] = _DEFAULT_DOC_TYPES
    fallback_type: str = DEFAULT_FALLBACK_TYPE
    global_rules: tuple[DocTypeRule, ...] = _DEFAULT_GLOBAL_RULES
    source_rules: dict[str, tuple[DocTypeRule, ...]] = field(default_factory=dict)


def _parse_rule_list(
    raw: object,
    valid_types: set[str],
    context: str,
) -> tuple[DocTypeRule, ...]:
    """Parse a list of ``{pattern, type}`` dicts. Raises on malformed entries."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError(f"{context}: expected a list of rules, got {type(raw).__name__}")

    rules: list[DocTypeRule] = []
    for idx, item in enumerate(cast("list[object]", raw)):
        if not isinstance(item, dict):
            raise ValueError(f"{context}[{idx}]: expected a mapping with 'pattern' and 'type'")
        entry = cast("dict[str, object]", item)
        pattern = entry.get("pattern")
        type_name = entry.get("type")
        if not isinstance(pattern, str) or not pattern:
            raise ValueError(f"{context}[{idx}]: 'pattern' must be a non-empty string")
        if not isinstance(type_name, str) or not type_name:
            raise ValueError(f"{context}[{idx}]: 'type' must be a non-empty string")
        if type_name not in valid_types:
            raise ValueError(
                f"{context}[{idx}]: type '{type_name}' is not in the configured "
                f"vocabulary {sorted(valid_types)}"
            )
        rules.append(DocTypeRule(pattern=pattern, type=type_name))
    return tuple(rules)


_DEFAULT_DOC_TYPES_CONFIG_PATH = "/config/document-types.yml"
_YAML_SIBLING_EXTENSIONS = {".yml": ".yaml", ".yaml": ".yml"}


def resolve_doc_types_path(path: str | None = None) -> str | None:
    """Return the doc-types config file to read, or None to use the defaults.

    Location precedence:
      1. ``path`` argument
      2. ``DOCSERVER_DOCUMENT_TYPES_CONFIG`` environment variable
      3. ``/config/document-types.yml`` (default)

    - A regular file is returned as is.
    - A directory returns None with a ``doc_types_config_is_directory``
      warning. Docker creates a directory when a bind-mounted file is missing
      on the host, and reading it would raise ``IsADirectoryError``.
    - A missing ``.yml`` (or ``.yaml``) file falls back to its sibling with
      the other extension, with a ``doc_types_config_alt_extension`` warning.
    - Otherwise None, with the ``doc_types_config_missing`` warning.
    """
    if path is None:
        path = os.environ.get("DOCSERVER_DOCUMENT_TYPES_CONFIG", _DEFAULT_DOC_TYPES_CONFIG_PATH)

    if os.path.isdir(path):
        logger.warning(
            "document-types config path %s is a directory, not a file; using built-in "
            "defaults. A missing file behind a Docker bind mount shows up this way.",
            path,
            extra={"event": "doc_types_config_is_directory", "path": path},
        )
        return None

    if os.path.isfile(path):
        return path

    stem, ext = os.path.splitext(path)
    sibling_ext = _YAML_SIBLING_EXTENSIONS.get(ext.lower())
    if sibling_ext is not None:
        sibling = stem + sibling_ext
        if os.path.isfile(sibling):
            logger.warning(
                "document-types config not found at %s; using %s instead",
                path,
                sibling,
                extra={
                    "event": "doc_types_config_alt_extension",
                    "path": path,
                    "resolved": sibling,
                },
            )
            return sibling

    logger.warning(
        "document-types config not found at %s; using built-in defaults "
        "(journal/, prompts/, *.lock, .DS_Store) with fallback '%s'",
        path,
        DEFAULT_FALLBACK_TYPE,
        extra={"event": "doc_types_config_missing", "path": path},
    )
    return None


def load_doc_types_config(
    path: str | None = None,
    *,
    known_source_names: set[str] | None = None,
) -> DocTypesConfig:
    """Load classifier config from a YAML file; see ``load_doc_types_config_and_path``."""
    config, _resolved = load_doc_types_config_and_path(path, known_source_names=known_source_names)
    return config


def load_doc_types_config_and_path(
    path: str | None = None,
    *,
    known_source_names: set[str] | None = None,
) -> tuple[DocTypesConfig, str | None]:
    """Load classifier config and return it with the file it came from.

    The path is resolved by ``resolve_doc_types_path``. When it resolves to
    None (directory, or no file), the result is ``DocTypesConfig()``, which
    carries the baked-in default ``global_rules`` (journal/, prompts/, *.lock,
    .DS_Store), and the returned path is None. Callers that hash the config
    (``KnowledgeBase.backfill_types_if_needed``) must use the returned path so
    classification and the hash agree. Validation errors raise ``ValueError``;
    references to unknown source names emit a warning.
    """
    resolved = resolve_doc_types_path(path)
    if resolved is None:
        return DocTypesConfig(), None
    return _parse_doc_types_file(resolved, known_source_names), resolved


def _parse_doc_types_file(
    path: str,
    known_source_names: set[str] | None,
) -> DocTypesConfig:
    """Parse and validate the doc-types YAML at *path* (an existing file)."""
    with open(path) as fh:
        loaded = cast("dict[str, object] | None", yaml.safe_load(fh))
    raw: dict[str, object] = loaded if isinstance(loaded, dict) else {}

    raw_types = raw.get("types")
    if isinstance(raw_types, list):
        types_list = [str(t) for t in cast("list[object]", raw_types)]
        if not types_list:
            raise ValueError("document-types config: 'types' must contain at least one entry")
        types = tuple(types_list)
    else:
        types = _DEFAULT_DOC_TYPES
    valid_types = set(types)

    fallback_raw = raw.get("fallback_type", DEFAULT_FALLBACK_TYPE)
    if not isinstance(fallback_raw, str) or not fallback_raw:
        raise ValueError("document-types config: 'fallback_type' must be a non-empty string")
    if fallback_raw not in valid_types:
        raise ValueError(
            f"document-types config: fallback_type '{fallback_raw}' is not in the "
            f"vocabulary {sorted(valid_types)}"
        )

    global_rules = _parse_rule_list(raw.get("global_rules"), valid_types, "global_rules")

    raw_source_rules = raw.get("source_rules")
    source_rules: dict[str, tuple[DocTypeRule, ...]] = {}
    if isinstance(raw_source_rules, dict):
        for source_name, raw_rules in cast("dict[str, object]", raw_source_rules).items():
            source_name_str = str(source_name)
            parsed = _parse_rule_list(raw_rules, valid_types, f"source_rules['{source_name_str}']")
            source_rules[source_name_str] = parsed
            if known_source_names is not None and source_name_str not in known_source_names:
                logger.warning(
                    "document-types config: source '%s' is not in sources.yaml; rules ignored",
                    source_name_str,
                    extra={"event": "doc_types_unknown_source", "source": source_name_str},
                )
    elif raw_source_rules is not None:
        raise ValueError(
            "document-types config: 'source_rules' must be a mapping of source name → rule list"
        )

    return DocTypesConfig(
        types=types,
        fallback_type=fallback_raw,
        global_rules=global_rules,
        source_rules=source_rules,
    )


def _pattern_matches(file_path: str, pattern: str) -> bool:
    """Match *file_path* against *pattern* with gitignore-style ``**/`` semantics.

    Standard :func:`fnmatch.fnmatch` already lets ``*`` cross slashes, so most
    glob patterns work as written. The one place fnmatch diverges from
    gitignore is the leading ``**/`` prefix: in gitignore, ``**/foo`` matches
    ``foo`` at any depth *including* the repo root. fnmatch requires the
    leading slash so it would miss top-level matches. We try the pattern
    verbatim first; on a miss we also try the version with the ``**/`` prefix
    stripped, so operators can write a single rule for "foo anywhere".
    """
    if fnmatch.fnmatch(file_path, pattern):
        return True
    if pattern.startswith("**/"):
        return fnmatch.fnmatch(file_path, pattern[3:])
    return False


def classify_doc_type(file_path: str, source_name: str, config: DocTypesConfig) -> str:
    """Return the type for *file_path* under *source_name*.

    Per-source rules are evaluated first, then ``global_rules``; the first
    pattern that matches wins. If nothing matches, ``config.fallback_type`` is
    returned. See :func:`_pattern_matches` for the matching semantics.
    """
    for rule in config.source_rules.get(source_name, ()):
        if _pattern_matches(file_path, rule.pattern):
            return rule.type
    for rule in config.global_rules:
        if _pattern_matches(file_path, rule.pattern):
            return rule.type
    return config.fallback_type
