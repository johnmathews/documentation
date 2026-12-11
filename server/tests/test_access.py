"""Tests for request identity and scope (``docserver.access``) and its config.

A locally generated RSA key signs the test JWTs; ``docserver.access.fetch_jwks`` is
replaced by a fake that serves its public half as the team's JWKS, and counts calls.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from typing import TYPE_CHECKING, Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

import docserver.access as access_module
import docserver.server as server_module
from docserver.access import (
    AccessMiddleware,
    AccessPolicy,
    RequestAccess,
    Scope,
    current_access,
    current_scope,
    hash_service_token,
    public_source_names,
)
from docserver.config import Config, RepoSource, load_config
from docserver.logging_config import JSONFormatter

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from starlette.requests import Request

TEAM = "myteam.cloudflareaccess.com"
ISSUER = f"https://{TEAM}"
AUD_WEB = "a" * 64
AUD_MCP = "b" * 64
KID = "kid-1"
EMAIL = "alice@example.com"
CLIENT_ID = "4f2c9e1d0b.access"
BEARER = "s3cret-bearer-token-for-sre-agent"
PROXY_SECRET = "proxy-shared-secret"


# ---------------------------------------------------------------------------
# Keys, tokens and a fake JWKS endpoint
# ---------------------------------------------------------------------------


def _rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


SIGNING_KEY = _rsa_key()
OTHER_KEY = _rsa_key()


def _jwk(key: rsa.RSAPrivateKey, kid: str) -> dict[str, Any]:
    jwk: dict[str, Any] = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return jwk


class FakeJwks:
    """Stands in for ``fetch_jwks``: serves ``keys`` and records every URL asked for."""

    def __init__(self) -> None:
        self.keys: list[dict[str, Any]] = [_jwk(SIGNING_KEY, KID)]
        self.urls: list[str] = []
        self.fail = False

    async def __call__(self, url: str) -> dict[str, Any]:
        self.urls.append(url)
        if self.fail:
            raise httpx.ConnectError("unreachable")
        return {"keys": list(self.keys)}


def _claims(**overrides: Any) -> dict[str, Any]:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": ISSUER,
        "aud": [AUD_WEB],
        "iat": now,
        "nbf": now,
        "exp": now + 300,
        "type": "app",
    }
    claims.update(overrides)
    return {k: v for k, v in claims.items() if v is not None}


def user_jwt(**overrides: Any) -> str:
    return _sign(_claims(email=EMAIL, sub="user-123", **overrides))


def service_jwt(**overrides: Any) -> str:
    return _sign(_claims(common_name=CLIENT_ID, sub="", **overrides))


def _sign(
    claims: dict[str, Any], key: rsa.RSAPrivateKey = SIGNING_KEY, kid: str | None = KID
) -> str:
    headers = {"kid": kid} if kid is not None else {}
    return jwt.encode(claims, key, algorithm="RS256", headers=headers)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unsigned_jwt(claims: dict[str, Any]) -> str:
    header = {"alg": "none", "typ": "JWT", "kid": KID}
    return f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}."


def _hs256_with_public_key(claims: dict[str, Any]) -> str:
    """The classic key-confusion forgery: HMAC-sign with the RSA public key as secret."""
    pem = SIGNING_KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    header = {"alg": "HS256", "typ": "JWT", "kid": KID}
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"
    signature = hmac.new(pem, signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{_b64(signature)}"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_jwks(monkeypatch: pytest.MonkeyPatch) -> FakeJwks:
    fake = FakeJwks()
    monkeypatch.setattr(access_module, "fetch_jwks", fake)
    return fake


def _config(mode: str = "enforce", **overrides: Any) -> Config:
    values: dict[str, Any] = {
        "sources": [
            RepoSource(name="open", path="/repos/open", public=True),
            RepoSource(name="secret", path="/repos/secret"),
        ],
        "data_dir": "/tmp/unused",
        "access_mode": mode,
        "access_team_domain": TEAM,
        "access_auds": [AUD_WEB, AUD_MCP],
        "service_tokens": {"sre-agent": hash_service_token(BEARER)},
        "proxy_secret": PROXY_SECRET,
    }
    values.update(overrides)
    return Config(**values)


def _asgi_scope(
    headers: dict[str, str] | None = None,
    peer: str | None = "10.0.0.5",
    path: str = "/api/search",
) -> dict[str, Any]:
    return {
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "client": (peer, 40000) if peer is not None else None,
    }


async def _resolve(
    policy: AccessPolicy, headers: dict[str, str] | None = None, peer: str | None = "10.0.0.5"
) -> RequestAccess:
    return await policy.resolve(_asgi_scope(headers, peer))


def _policy(mode: str = "enforce", **overrides: Any) -> AccessPolicy:
    return AccessPolicy.from_config(_config(mode, **overrides))


PUBLIC = Scope(
    allowed_sources=frozenset({"open"}), can_write=False, persist_chat=False, label="anonymous"
)


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------


def test_private_and_public_scope_shapes() -> None:
    assert Scope.private("user") == Scope(
        allowed_sources=None, can_write=True, persist_chat=True, label="user"
    )
    assert Scope.public(frozenset({"open"})) == PUBLIC
    assert Scope.private("user").is_private
    assert not PUBLIC.is_private


def test_public_source_names_reads_the_public_flag() -> None:
    assert public_source_names(_config()) == frozenset({"open"})
    assert public_source_names(_config(sources=[])) == frozenset()


# ---------------------------------------------------------------------------
# Cloudflare Access JWTs (enforce mode)
# ---------------------------------------------------------------------------


async def test_valid_user_jwt_is_private(fake_jwks: FakeJwks) -> None:
    access = await _resolve(_policy(), {"Cf-Access-Jwt-Assertion": user_jwt()})
    assert access.identity.kind == "user_jwt"
    assert access.identity.label == "user"
    assert access.scope == Scope.private("user")
    assert fake_jwks.urls == [f"https://{TEAM}/cdn-cgi/access/certs"]


async def test_valid_service_jwt_is_private(fake_jwks: FakeJwks) -> None:
    access = await _resolve(_policy(), {"Cf-Access-Jwt-Assertion": service_jwt()})
    assert access.identity.kind == "service_jwt"
    assert access.identity.label == "service"
    assert access.scope.is_private


async def test_second_audience_in_the_allow_list_is_accepted(fake_jwks: FakeJwks) -> None:
    access = await _resolve(_policy(), {"Cf-Access-Jwt-Assertion": service_jwt(aud=[AUD_MCP])})
    assert access.scope.is_private


@pytest.mark.parametrize(
    ("name", "token_factory"),
    [
        ("wrong aud", lambda: user_jwt(aud=["c" * 64])),
        ("wrong iss", lambda: user_jwt(iss="https://other.cloudflareaccess.com")),
        ("iss with a trailing slash", lambda: user_jwt(iss=ISSUER + "/")),
        ("expired", lambda: user_jwt(exp=int(time.time()) - 3600, iat=int(time.time()) - 7200)),
        ("not yet valid", lambda: user_jwt(nbf=int(time.time()) + 3600)),
        ("no exp", lambda: user_jwt(exp=None)),
        ("alg none", lambda: _unsigned_jwt(_claims(email=EMAIL))),
        ("HS256 signed with the public key", lambda: _hs256_with_public_key(_claims(email=EMAIL))),
        ("signed by another key", lambda: _sign(_claims(email=EMAIL), key=OTHER_KEY)),
        ("no kid", lambda: _sign(_claims(email=EMAIL), kid=None)),
        ("neither email nor common_name", lambda: _sign(_claims(sub="x"))),
        ("garbage", lambda: "not.a.jwt"),
    ],
)
async def test_bad_jwt_gets_public_scope_in_enforce(
    fake_jwks: FakeJwks, name: str, token_factory: Any
) -> None:
    access = await _resolve(_policy(), {"Cf-Access-Jwt-Assertion": token_factory()})
    assert access.identity.kind == "invalid_jwt", name
    assert access.identity.reason
    assert access.scope == PUBLIC


async def test_no_credentials_is_anonymous_public(fake_jwks: FakeJwks) -> None:
    access = await _resolve(_policy())
    assert access.identity.kind == "anonymous"
    assert access.scope == PUBLIC
    assert fake_jwks.urls == []


# ---------------------------------------------------------------------------
# JWKS cache
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_jwks_is_cached_and_refetched_after_its_ttl(
    fake_jwks: FakeJwks, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    monkeypatch.setattr(access_module, "_monotonic", clock)
    policy = _policy()
    for _ in range(3):
        assert (await _resolve(policy, {"Cf-Access-Jwt-Assertion": user_jwt()})).scope.is_private
    assert len(fake_jwks.urls) == 1
    clock.now += access_module.JWKS_TTL_SECONDS + 1
    assert (await _resolve(policy, {"Cf-Access-Jwt-Assertion": user_jwt()})).scope.is_private
    assert len(fake_jwks.urls) == 2


async def test_unknown_kid_refetch_is_rate_limited(
    fake_jwks: FakeJwks, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    monkeypatch.setattr(access_module, "_monotonic", clock)
    policy = _policy()
    await _resolve(policy, {"Cf-Access-Jwt-Assertion": user_jwt()})
    assert len(fake_jwks.urls) == 1
    clock.now += access_module.JWKS_MIN_REFETCH_SECONDS + 1
    for n in range(5):
        forged = _sign(_claims(email=EMAIL), key=OTHER_KEY, kid=f"forged-{n}")
        access = await _resolve(policy, {"Cf-Access-Jwt-Assertion": forged})
        assert access.identity.kind == "invalid_jwt"
    # One refetch for the first unknown kid, none for the next four.
    assert len(fake_jwks.urls) == 2


async def test_rotated_key_is_picked_up_by_an_unknown_kid_refetch(
    fake_jwks: FakeJwks, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    monkeypatch.setattr(access_module, "_monotonic", clock)
    policy = _policy()
    await _resolve(policy, {"Cf-Access-Jwt-Assertion": user_jwt()})
    fake_jwks.keys.append(_jwk(OTHER_KEY, "kid-2"))
    clock.now += access_module.JWKS_MIN_REFETCH_SECONDS + 1
    rotated = _sign(_claims(email=EMAIL), key=OTHER_KEY, kid="kid-2")
    access = await _resolve(policy, {"Cf-Access-Jwt-Assertion": rotated})
    assert access.scope.is_private


async def test_jwks_outage_fails_closed_and_is_not_retried_per_request(
    fake_jwks: FakeJwks, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock()
    monkeypatch.setattr(access_module, "_monotonic", clock)
    fake_jwks.fail = True
    policy = _policy()
    for _ in range(3):
        access = await _resolve(policy, {"Cf-Access-Jwt-Assertion": user_jwt()})
        assert access.scope == PUBLIC
        assert access.identity.reason == "signing keys unavailable"
    assert len(fake_jwks.urls) == 1
    fake_jwks.fail = False
    clock.now += access_module.JWKS_MIN_REFETCH_SECONDS + 1
    assert (await _resolve(policy, {"Cf-Access-Jwt-Assertion": user_jwt()})).scope.is_private


async def test_fetch_jwks_rejects_a_non_200_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    transport = httpx.MockTransport(lambda _req: httpx.Response(503, json={}))
    monkeypatch.setattr(access_module, "_JWKS_TRANSPORT", transport)
    with pytest.raises(access_module.AccessDenied, match="HTTP 503"):
        await access_module.fetch_jwks(f"https://{TEAM}/cdn-cgi/access/certs")


async def test_fetch_jwks_returns_the_key_set(monkeypatch: pytest.MonkeyPatch) -> None:
    body = {"keys": [_jwk(SIGNING_KEY, KID)]}
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json=body))
    monkeypatch.setattr(access_module, "_JWKS_TRANSPORT", transport)
    assert await access_module.fetch_jwks(f"https://{TEAM}/cdn-cgi/access/certs") == body


# ---------------------------------------------------------------------------
# Bearer service tokens, loopback, fall-through
# ---------------------------------------------------------------------------


async def test_matching_bearer_token_is_private_with_its_name(fake_jwks: FakeJwks) -> None:
    access = await _resolve(_policy(), {"Authorization": f"Bearer {BEARER}"})
    assert access.identity.kind == "bearer"
    assert access.identity.label == "sre-agent"
    assert access.scope == Scope.private("sre-agent")


async def test_bearer_scheme_is_case_insensitive(fake_jwks: FakeJwks) -> None:
    access = await _resolve(_policy(), {"Authorization": f"bearer {BEARER}"})
    assert access.scope.is_private


@pytest.mark.parametrize(
    "header",
    [f"Bearer {BEARER}x", "Bearer ", "Bearer", f"Basic {BEARER}", BEARER],
)
async def test_wrong_bearer_token_is_public(fake_jwks: FakeJwks, header: str) -> None:
    access = await _resolve(_policy(), {"Authorization": header})
    assert access.scope == PUBLIC
    assert access.identity.kind in ("invalid_bearer", "anonymous")


async def test_bearer_without_configured_tokens_is_public(fake_jwks: FakeJwks) -> None:
    policy = _policy(service_tokens={})
    access = await _resolve(policy, {"Authorization": f"Bearer {BEARER}"})
    assert access.scope == PUBLIC


@pytest.mark.parametrize("peer", ["127.0.0.1", "::1", "127.0.0.2", "::ffff:127.0.0.1"])
async def test_loopback_peer_is_private(fake_jwks: FakeJwks, peer: str) -> None:
    access = await _resolve(_policy(), peer=peer)
    assert access.identity.kind == "loopback"
    assert access.scope == Scope.private("loopback")


@pytest.mark.parametrize("peer", ["10.0.0.5", "192.168.2.101", "testclient", "localhost", None])
async def test_other_peers_are_not_loopback(fake_jwks: FakeJwks, peer: str | None) -> None:
    access = await _resolve(_policy(), peer=peer)
    assert access.identity.kind == "anonymous"


async def test_invalid_jwt_falls_through_to_a_valid_bearer(fake_jwks: FakeJwks) -> None:
    headers = {"Cf-Access-Jwt-Assertion": "junk", "Authorization": f"Bearer {BEARER}"}
    access = await _resolve(_policy(), headers)
    assert access.identity.kind == "bearer"


# ---------------------------------------------------------------------------
# Client IP and the proxy secret
# ---------------------------------------------------------------------------


async def test_client_ip_header_is_trusted_with_the_proxy_secret(fake_jwks: FakeJwks) -> None:
    headers = {"X-Docs-Proxy-Secret": PROXY_SECRET, "X-Docs-Client-IP": "203.0.113.9"}
    access = await _resolve(_policy(), headers)
    assert access.client_ip == "203.0.113.9"


@pytest.mark.parametrize(
    "headers",
    [
        {"X-Docs-Client-IP": "203.0.113.9"},
        {"X-Docs-Proxy-Secret": "wrong", "X-Docs-Client-IP": "203.0.113.9"},
        {"X-Docs-Proxy-Secret": PROXY_SECRET, "X-Docs-Client-IP": "not-an-ip"},
        {"X-Docs-Proxy-Secret": PROXY_SECRET},
    ],
)
async def test_client_ip_falls_back_to_the_socket_peer(
    fake_jwks: FakeJwks, headers: dict[str, str]
) -> None:
    access = await _resolve(_policy(), headers, peer="10.0.0.5")
    assert access.client_ip == "10.0.0.5"


async def test_client_ip_header_ignored_when_no_secret_is_configured(
    fake_jwks: FakeJwks,
) -> None:
    headers = {"X-Docs-Proxy-Secret": "", "X-Docs-Client-IP": "203.0.113.9"}
    access = await _resolve(_policy(proxy_secret=""), headers, peer="10.0.0.5")
    assert access.client_ip == "10.0.0.5"


async def test_proxy_secret_grants_no_scope(fake_jwks: FakeJwks) -> None:
    headers = {"X-Docs-Proxy-Secret": PROXY_SECRET, "X-Docs-Client-IP": "127.0.0.1"}
    access = await _resolve(_policy(), headers, peer="10.0.0.5")
    assert access.scope == PUBLIC


# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------


async def test_off_mode_grants_private_without_checking(fake_jwks: FakeJwks) -> None:
    policy = AccessPolicy.from_config(
        _config("off", access_team_domain="", access_auds=[], service_tokens={})
    )
    access = await _resolve(policy, {"Cf-Access-Jwt-Assertion": "junk"})
    assert access.scope.is_private
    assert access.identity.kind == "unchecked"
    assert fake_jwks.urls == []


async def test_log_mode_grants_private_but_records_the_would_be_scope(
    fake_jwks: FakeJwks,
) -> None:
    access = await _resolve(_policy("log"))
    assert access.identity.kind == "anonymous"
    assert access.would_be == PUBLIC
    assert access.scope.is_private

    access = await _resolve(_policy("log"), {"Cf-Access-Jwt-Assertion": user_jwt()})
    assert access.would_be.is_private
    assert access.scope.is_private


# ---------------------------------------------------------------------------
# The middleware, on a small Starlette app
# ---------------------------------------------------------------------------


def _probe_app(policy: AccessPolicy) -> Starlette:
    async def probe(request: Request) -> JSONResponse:
        from_state = request.state.access
        assert from_state is current_access()
        scope = current_scope()
        return JSONResponse(
            {"private": scope.is_private, "label": scope.label, "ip": from_state.client_ip}
        )

    app = Starlette(routes=[Route("/probe", probe), Route("/health", probe)])
    app.add_middleware(AccessMiddleware, policy=policy)
    return app


def _decisions(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", None) == "access_decision"]


def test_middleware_logs_one_decision_per_request(
    fake_jwks: FakeJwks, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        caplog.at_level(logging.DEBUG, logger="docserver.access"),
        TestClient(_probe_app(_policy("log"))) as client,
    ):
        body = client.get("/probe").json()
    assert body == {"private": True, "label": "anonymous", "ip": "testclient"}
    [record] = _decisions(caplog)
    assert record.levelno == logging.INFO
    assert record.mode == "log"
    assert record.kind == "anonymous"
    assert record.label == "anonymous"
    assert record.would_be_scope == "public"
    assert record.granted_scope == "private"
    assert record.path == "/probe"


def test_health_decisions_are_logged_at_debug(
    fake_jwks: FakeJwks, caplog: pytest.LogCaptureFixture
) -> None:
    with (
        caplog.at_level(logging.DEBUG, logger="docserver.access"),
        TestClient(_probe_app(_policy())) as client,
    ):
        client.get("/health")
    [record] = _decisions(caplog)
    assert record.levelno == logging.DEBUG


def test_scope_does_not_leak_between_requests(fake_jwks: FakeJwks) -> None:
    with TestClient(_probe_app(_policy())) as client:
        first = client.get("/probe", headers={"Authorization": f"Bearer {BEARER}"}).json()
        second = client.get("/probe").json()
    assert first["private"] is True
    assert second == {"private": False, "label": "anonymous", "ip": "testclient"}


def test_current_access_outside_a_request_raises() -> None:
    with pytest.raises(RuntimeError, match="no request access"):
        current_access()


def test_no_log_line_carries_a_token_email_or_client_id(
    fake_jwks: FakeJwks, caplog: pytest.LogCaptureFixture
) -> None:
    user, service = user_jwt(), service_jwt()
    secrets_ = [
        user,
        service,
        BEARER,
        EMAIL,
        CLIENT_ID,
        PROXY_SECRET,
        hash_service_token(BEARER),
    ]
    requests = [
        {"Cf-Access-Jwt-Assertion": user},
        {"Cf-Access-Jwt-Assertion": service},
        {"Cf-Access-Jwt-Assertion": user_jwt(aud=["c" * 64])},
        {"Cf-Access-Jwt-Assertion": user + "tampered"},
        {"Authorization": f"Bearer {BEARER}"},
        {"Authorization": f"Bearer {BEARER}x"},
        {"X-Docs-Proxy-Secret": PROXY_SECRET, "X-Docs-Client-IP": "203.0.113.9"},
    ]
    caplog.set_level(logging.DEBUG)
    for mode in ("log", "enforce"):
        with TestClient(_probe_app(_policy(mode))) as client:
            for headers in requests:
                client.get("/probe", headers=headers)
    assert len(_decisions(caplog)) == 2 * len(requests)
    formatter = JSONFormatter()
    lines = [formatter.format(r) for r in caplog.records]
    for line in lines:
        for secret in secrets_:
            assert secret not in line
        assert "alice" not in line


# ---------------------------------------------------------------------------
# Config: env vars, YAML keys and startup validation
# ---------------------------------------------------------------------------


ACCESS_ENV = (
    "DOCSERVER_ACCESS_MODE",
    "DOCSERVER_ACCESS_TEAM_DOMAIN",
    "DOCSERVER_ACCESS_AUDS",
    "DOCSERVER_SERVICE_TOKENS",
    "DOCSERVER_PROXY_SECRET",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    for name in ACCESS_ENV:
        monkeypatch.delenv(name, raising=False)
    yield monkeypatch


def _yaml(tmp_path: Path, text: str) -> str:
    path = tmp_path / "sources.yaml"
    path.write_text(text)
    return str(path)


def test_access_settings_from_env(clean_env: pytest.MonkeyPatch) -> None:
    sha = hash_service_token("t1")
    clean_env.setenv("DOCSERVER_ACCESS_MODE", "Log")
    clean_env.setenv("DOCSERVER_ACCESS_TEAM_DOMAIN", TEAM)
    clean_env.setenv("DOCSERVER_ACCESS_AUDS", f" {AUD_WEB}, {AUD_MCP} ,,")
    clean_env.setenv("DOCSERVER_SERVICE_TOKENS", f"sre-agent:{sha.upper()}, nanoclaw:{sha}")
    clean_env.setenv("DOCSERVER_PROXY_SECRET", "abc")
    config = load_config("/nonexistent/path.yaml")
    assert config.access_mode == "log"
    assert config.access_team_domain == TEAM
    assert config.access_auds == [AUD_WEB, AUD_MCP]
    assert config.service_tokens == {"sre-agent": sha, "nanoclaw": sha}
    assert config.proxy_secret == "abc"


def test_access_settings_from_yaml_and_env_wins(
    clean_env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sha = hash_service_token("t1")
    path = _yaml(
        tmp_path,
        f"""
access_mode: off
access_team_domain: {TEAM}
access_auds: [{AUD_WEB}]
service_tokens:
  sre-agent: {sha}
proxy_secret: from-yaml
""",
    )
    config = load_config(path)
    # YAML reads a bare ``off`` as false; that still means off.
    assert config.access_mode == "off"
    assert config.access_auds == [AUD_WEB]
    assert config.service_tokens == {"sre-agent": sha}
    assert config.proxy_secret == "from-yaml"

    clean_env.setenv("DOCSERVER_ACCESS_MODE", "enforce")
    clean_env.setenv("DOCSERVER_PROXY_SECRET", "from-env")
    config = load_config(path)
    assert config.access_mode == "enforce"
    assert config.proxy_secret == "from-env"


def test_default_mode_is_enforce(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("DOCSERVER_ACCESS_TEAM_DOMAIN", TEAM)
    clean_env.setenv("DOCSERVER_ACCESS_AUDS", AUD_WEB)
    assert load_config("/nonexistent/path.yaml").access_mode == "enforce"
    assert Config(sources=[]).access_mode == "enforce"


def test_enforce_without_team_domain_refuses_to_start(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("DOCSERVER_ACCESS_AUDS", AUD_WEB)
    with pytest.raises(ValueError, match="DOCSERVER_ACCESS_TEAM_DOMAIN") as exc:
        load_config("/nonexistent/path.yaml")
    assert "DOCSERVER_ACCESS_MODE=off" in str(exc.value)
    assert "DOCSERVER_ACCESS_AUDS" not in str(exc.value).split("not set")[0]


def test_log_without_auds_refuses_to_start(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("DOCSERVER_ACCESS_MODE", "log")
    clean_env.setenv("DOCSERVER_ACCESS_TEAM_DOMAIN", TEAM)
    with pytest.raises(ValueError, match="DOCSERVER_ACCESS_AUDS"):
        load_config("/nonexistent/path.yaml")


def test_off_needs_no_access_settings(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("DOCSERVER_ACCESS_MODE", "off")
    assert load_config("/nonexistent/path.yaml").access_mode == "off"


@pytest.mark.parametrize(
    ("env", "value", "message"),
    [
        ("DOCSERVER_ACCESS_MODE", "strict", "off, log or enforce"),
        ("DOCSERVER_ACCESS_TEAM_DOMAIN", f"https://{TEAM}", "bare host name"),
        ("DOCSERVER_ACCESS_TEAM_DOMAIN", "example.com", "cloudflareaccess.com"),
        ("DOCSERVER_SERVICE_TOKENS", "sre-agent", "name:sha256hex"),
        ("DOCSERVER_SERVICE_TOKENS", "sre-agent:abc123", "64 hex"),
        ("DOCSERVER_SERVICE_TOKENS", f"bad name:{'0' * 64}", "invalid name"),
        ("DOCSERVER_SERVICE_TOKENS", f"a:{'0' * 64},a:{'1' * 64}", "twice"),
    ],
)
def test_bad_access_settings_are_rejected(
    clean_env: pytest.MonkeyPatch, env: str, value: str, message: str
) -> None:
    clean_env.setenv("DOCSERVER_ACCESS_MODE", "enforce")
    clean_env.setenv("DOCSERVER_ACCESS_TEAM_DOMAIN", TEAM)
    clean_env.setenv("DOCSERVER_ACCESS_AUDS", AUD_WEB)
    clean_env.setenv(env, value)
    with pytest.raises(ValueError, match=message) as exc:
        load_config("/nonexistent/path.yaml")
    assert env in str(exc.value)


def test_a_pasted_raw_token_is_not_echoed_in_the_error(clean_env: pytest.MonkeyPatch) -> None:
    clean_env.setenv("DOCSERVER_ACCESS_MODE", "off")
    clean_env.setenv("DOCSERVER_SERVICE_TOKENS", f"sre-agent:{BEARER}")
    with pytest.raises(ValueError) as exc:
        load_config("/nonexistent/path.yaml")
    assert BEARER not in str(exc.value)
    clean_env.setenv("DOCSERVER_SERVICE_TOKENS", BEARER)
    with pytest.raises(ValueError) as exc:
        load_config("/nonexistent/path.yaml")
    assert BEARER not in str(exc.value)


def test_public_flag_on_a_source(clean_env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    clean_env.setenv("DOCSERVER_ACCESS_MODE", "off")
    path = _yaml(
        tmp_path,
        """
sources:
  - name: open
    path: /repos/open
    public: true
  - name: secret
    path: /repos/secret
""",
    )
    config = load_config(path)
    assert [s.public for s in config.sources] == [True, False]
    bad = _yaml(tmp_path, "sources:\n  - name: x\n    path: /r\n    public: 'yes'\n")
    with pytest.raises(ValueError, match="public"):
        load_config(bad)


# ---------------------------------------------------------------------------
# The real app: build_app, /api/session, MCP and REST through the middleware
# ---------------------------------------------------------------------------


@pytest.fixture
def real_app(tmp_path: Path, fake_jwks: FakeJwks) -> Any:
    config = _config(sources=[], data_dir=str(tmp_path / "data"), poll_interval_seconds=9999)
    mcp = server_module.init_app(config)
    return server_module.build_app(mcp, config)


def test_build_app_refuses_enforce_without_team_domain(tmp_path: Path) -> None:
    config = Config(sources=[], data_dir=str(tmp_path / "data"), poll_interval_seconds=9999)
    mcp = server_module.init_app(config)
    with pytest.raises(ValueError, match="DOCSERVER_ACCESS_TEAM_DOMAIN"):
        server_module.build_app(mcp, config)


def test_run_server_exits_with_a_clear_message(
    clean_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clean_env.setenv("DOCSERVER_CONFIG", "/nonexistent/path.yaml")
    clean_env.setattr(server_module, "setup_logging", lambda **_kwargs: None)
    with caplog.at_level(logging.CRITICAL), pytest.raises(SystemExit) as exc:
        server_module.run_server()
    assert exc.value.code == 1
    assert any("DOCSERVER_ACCESS_TEAM_DOMAIN" in r.getMessage() for r in caplog.records)


def test_api_session_reports_the_scope(real_app: Any) -> None:
    with TestClient(real_app) as client:
        assert client.get("/api/session").json() == {"scope": "public"}
        jwt_headers = {"Cf-Access-Jwt-Assertion": user_jwt()}
        assert client.get("/api/session", headers=jwt_headers).json() == {"scope": "private"}
        bearer = {"Authorization": f"Bearer {BEARER}"}
        assert client.get("/api/session", headers=bearer).json() == {"scope": "private"}


def test_api_session_in_off_mode_is_private(tmp_path: Path) -> None:
    config = Config(
        sources=[], data_dir=str(tmp_path / "data"), poll_interval_seconds=9999, access_mode="off"
    )
    app = server_module.build_app(server_module.init_app(config), config)
    with TestClient(app) as client:
        assert client.get("/api/session").json() == {"scope": "private"}


_MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def _mcp_result(response: httpx.Response) -> dict[str, Any]:
    data = [line[6:] for line in response.text.splitlines() if line.startswith("data: ")]
    result: dict[str, Any] = json.loads(data[-1])["result"]
    return result


def test_mcp_and_rest_requests_pass_through_the_middleware(
    real_app: Any, caplog: pytest.LogCaptureFixture
) -> None:
    tools_list = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    with (
        caplog.at_level(logging.INFO, logger="docserver.access"),
        TestClient(real_app) as client,
    ):
        response = client.post("/mcp", json=tools_list, headers=_MCP_HEADERS)
        assert response.status_code == 200
        assert len(_mcp_result(response)["tools"]) == 7
        # Reached the route as anonymous: refused there (W4), not by the middleware.
        assert client.get("/api/conversations").status_code == 403
    paths = [(r.path, r.kind) for r in _decisions(caplog)]
    assert ("/mcp", "anonymous") in paths
    assert ("/api/conversations", "anonymous") in paths


def test_tool_body_sees_the_request_scope(real_app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Scope] = []
    original = server_module.tools.run_list_sources

    def spy(*args: Any, **kwargs: Any) -> str:
        seen.append(current_scope())  # runs on a worker thread
        return original(*args, **kwargs)

    monkeypatch.setattr(server_module.tools, "run_list_sources", spy)
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "list_sources", "arguments": {}},
    }
    with TestClient(real_app) as client:
        bearer = {**_MCP_HEADERS, "Authorization": f"Bearer {BEARER}"}
        assert not _mcp_result(client.post("/mcp", json=call, headers=bearer))["isError"]
        assert not _mcp_result(client.post("/mcp", json=call, headers=_MCP_HEADERS))["isError"]
    assert seen == [Scope.private("sre-agent"), Scope.public(frozenset())]
