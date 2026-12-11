"""Who is calling, and what they may see: request identity and scope.

Every HTTP request, REST and ``/mcp`` alike, passes through :class:`AccessMiddleware`
(added in ``server.build_app``). It works out the caller's identity once, from the first
source that checks out:

1. ``Cf-Access-Jwt-Assertion``: a Cloudflare Access JWT, verified against the team's
   JWKS (``https://<team_domain>/cdn-cgi/access/certs``): RS256 only, a known ``kid``,
   ``iss`` exactly ``https://<team_domain>``, an ``aud`` in ``access_auds``, and
   ``exp``/``iat``/``nbf`` within :data:`LEEWAY_SECONDS`. A user token (``email``) is
   labelled ``user``; a service token (``common_name``) ``service``.
2. ``Authorization: Bearer <token>``: the token's SHA-256 compared in constant time with
   each ``service_tokens`` hash. Labelled with the token's name.
3. A loopback socket peer (``127.0.0.0/8``, ``::1``): the operator's ``docker exec ...
   curl localhost`` inside the container. Labelled ``loopback``. Only the socket peer
   counts (``run_server`` turns uvicorn's proxy headers off). Behind the webapp or
   cloudflared the peer is another container or host, never loopback; in local dev
   everything is loopback, which is fine because local dev runs ``off``.
4. Anything else is ``anonymous``.

Sources 1 to 3 mean private :class:`Scope`; 4, or a credential that fails, means the public
scope: only sources marked ``public: true``, no writes, no stored chat.

``access_mode`` decides what is granted: ``off`` grants private without checking anything,
``log`` checks and logs the scope each request would get but grants private, and
``enforce`` grants what the check says.

Each request logs one ``access_decision`` event (``docserver.access`` logger; INFO, DEBUG
for ``/health`` and in ``off`` mode). It names the mode, the identity kind, a label, the
would-be and granted scope, the path and the peer. It never holds a token, an email, a
service token's client ID or the proxy secret.

Reading the result: a route calls :func:`access_from_request` (or :func:`current_access`);
a tool body, which runs on a worker thread through ``asyncio.to_thread``, calls
:func:`current_access` / :func:`current_scope`, because ``to_thread`` copies the request's
context variables into the thread. ``RequestAccess.client_ip`` is the rate-limit key:
``X-Docs-Client-IP`` when ``X-Docs-Proxy-Secret`` matches ``proxy_secret``, else the peer.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import hmac
import ipaddress
import json
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

import httpx
import jwt

from docserver.config import check_access_settings

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterator

    from starlette.requests import Request
    from starlette.types import ASGIApp, Receive, Send
    from starlette.types import Scope as ASGIScope

    from docserver.config import AccessMode, Config

logger = logging.getLogger(__name__)

ALGORITHM = "RS256"
JWKS_TTL_SECONDS = 3600.0
# An unknown kid, or a failed fetch, triggers a refetch at most this often (counted from
# the last fetch attempt), so forged kids cannot make every request call Cloudflare.
JWKS_MIN_REFETCH_SECONDS = 60.0
JWKS_TIMEOUT_SECONDS = 5.0
JWKS_MAX_BYTES = 256 * 1024
LEEWAY_SECONDS = 60
MAX_TOKEN_CHARS = 16 * 1024
MAX_CLAIM_CHARS = 320

JWT_HEADER = b"cf-access-jwt-assertion"
AUTHORIZATION_HEADER = b"authorization"
PROXY_SECRET_HEADER = b"x-docs-proxy-secret"
CLIENT_IP_HEADER = b"x-docs-client-ip"
STATE_KEY = "access"
ANONYMOUS = "anonymous"
# Paths polled by health checks every few seconds: their decisions are logged at DEBUG.
QUIET_PATHS = frozenset({"/health"})

type IdentityKind = Literal[
    "user_jwt",
    "service_jwt",
    "bearer",
    "loopback",
    "anonymous",
    "invalid_jwt",
    "invalid_bearer",
    "unchecked",
]
type JwksFetcher = Callable[[str], Awaitable[dict[str, Any]]]

# Tests replace this with an ``httpx.MockTransport``.
_JWKS_TRANSPORT: httpx.AsyncBaseTransport | None = None


def _monotonic() -> float:
    return time.monotonic()


class AccessDenied(Exception):
    """A credential did not verify. The message is a short reason, never token text."""


# ---------------------------------------------------------------------------
# Scope and identity
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Scope:
    """What a request may see and do. ``allowed_sources=None`` means every source."""

    allowed_sources: frozenset[str] | None
    can_write: bool
    persist_chat: bool
    label: str

    @classmethod
    def private(cls, label: str) -> Scope:
        return cls(allowed_sources=None, can_write=True, persist_chat=True, label=label)

    @classmethod
    def public(cls, allowed_sources: frozenset[str]) -> Scope:
        return cls(
            allowed_sources=allowed_sources, can_write=False, persist_chat=False, label=ANONYMOUS
        )

    @property
    def is_private(self) -> bool:
        return self.allowed_sources is None

    @property
    def name(self) -> Literal["private", "public"]:
        return "private" if self.is_private else "public"


@dataclass(frozen=True)
class Identity:
    """Who the caller proved to be. ``label`` is safe to log; ``reason`` says why a
    credential failed (``invalid_*`` kinds only) and is safe to log too."""

    kind: IdentityKind
    label: str
    reason: str | None = None

    @property
    def is_verified(self) -> bool:
        return self.kind in ("user_jwt", "service_jwt", "bearer", "loopback")


@dataclass(frozen=True)
class RequestAccess:
    """The access decision for one request: the identity, the scope granted, the scope the
    identity alone would get (they differ in ``log`` and ``off`` mode), and the client IP
    to key rate limits on."""

    mode: AccessMode
    identity: Identity
    scope: Scope
    would_be: Scope
    client_ip: str


def public_source_names(config: Config) -> frozenset[str]:
    """The sources a public-scope request may see: those marked ``public: true``."""
    return frozenset(s.name for s in config.sources if s.public)


def hash_service_token(token: str) -> str:
    """The SHA-256 hex digest ``DOCSERVER_SERVICE_TOKENS`` stores for *token*."""
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------------------
# The current request's access (contextvar)
# ---------------------------------------------------------------------------

_current: contextvars.ContextVar[RequestAccess] = contextvars.ContextVar("docserver_access")


def current_access() -> RequestAccess:
    """The access decision of the request being served.

    Works in routes and in tool bodies on worker threads (``asyncio.to_thread`` copies
    the context). Raises ``RuntimeError`` outside a request: code that needs a scope
    must never fall back to one silently.
    """
    try:
        return _current.get()
    except LookupError:
        raise RuntimeError(
            "no request access decision in this context: the code runs outside a request "
            "that passed through AccessMiddleware"
        ) from None


def current_scope() -> Scope:
    """Shorthand for ``current_access().scope``."""
    return current_access().scope


def access_from_request(request: Request) -> RequestAccess:
    """The access decision the middleware stored on *request* (``request.state.access``)."""
    access = request.scope.get("state", {}).get(STATE_KEY)
    if not isinstance(access, RequestAccess):
        raise RuntimeError("request has no access decision: AccessMiddleware did not run")
    return access


@contextlib.contextmanager
def bind_access(access: RequestAccess) -> Iterator[RequestAccess]:
    """Make *access* the current one for the ``with`` block (the middleware; tests)."""
    token = _current.set(access)
    try:
        yield access
    finally:
        _current.reset(token)


# ---------------------------------------------------------------------------
# Cloudflare Access JWTs
# ---------------------------------------------------------------------------


async def fetch_jwks(url: str) -> dict[str, Any]:
    """GET the team's JWKS. Raises ``AccessDenied`` (a reason, no response text)."""
    try:
        async with (
            httpx.AsyncClient(
                timeout=JWKS_TIMEOUT_SECONDS, follow_redirects=False, transport=_JWKS_TRANSPORT
            ) as client,
            client.stream("GET", url) as response,
        ):
            if response.status_code != 200:
                raise AccessDenied(f"JWKS fetch returned HTTP {response.status_code}")
            body = b""
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > JWKS_MAX_BYTES:
                    raise AccessDenied("JWKS response too large")
    except httpx.HTTPError as exc:
        raise AccessDenied(f"JWKS fetch failed ({type(exc).__name__})") from None
    try:
        data: Any = json.loads(body)
    except ValueError:
        raise AccessDenied("JWKS is not JSON") from None
    if not isinstance(data, dict):
        raise AccessDenied("JWKS is not a JSON object")
    return data


def _rs256_keys(data: dict[str, Any]) -> dict[str, jwt.PyJWK]:
    """The RSA keys of a JWKS usable with RS256 and carrying a ``kid``."""
    try:
        keyset = jwt.PyJWKSet.from_dict(data)
    except jwt.PyJWTError as exc:
        raise AccessDenied(f"JWKS unreadable ({type(exc).__name__})") from None
    keys = {
        k.key_id: k
        for k in keyset.keys
        if k.key_id and k.key_type == "RSA" and k.algorithm_name == ALGORITHM
    }
    if not keys:
        raise AccessDenied("JWKS has no RS256 keys")
    return keys


class AccessJwtVerifier:
    """Verifies Cloudflare Access JWTs for one team domain and a list of audiences.

    Keys are cached for :data:`JWKS_TTL_SECONDS`. A fetch happens when there are no
    fresh keys or the token's ``kid`` is unknown (key rotation), but at most once per
    :data:`JWKS_MIN_REFETCH_SECONDS` since the last attempt, successful or not. With no
    fresh keys every JWT fails (public scope in ``enforce``): it fails closed.
    """

    def __init__(
        self, team_domain: str, audiences: list[str], fetch: JwksFetcher | None = None
    ) -> None:
        self.team_domain = team_domain
        self.issuer = f"https://{team_domain}"
        self.jwks_url = f"https://{team_domain}/cdn-cgi/access/certs"
        self.audiences = list(audiences)
        self._fetch = fetch
        self._keys: dict[str, jwt.PyJWK] = {}
        self._fetched_at = float("-inf")
        self._last_attempt = float("-inf")
        self._lock: asyncio.Lock | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None

    def _get_lock(self) -> asyncio.Lock:
        # One lock per event loop: production has one, tests start several.
        loop = asyncio.get_running_loop()
        if self._lock is None or self._lock_loop is not loop:
            self._lock = asyncio.Lock()
            self._lock_loop = loop
        return self._lock

    async def _refresh(self) -> None:
        self._last_attempt = _monotonic()
        fetch = self._fetch if self._fetch is not None else fetch_jwks
        try:
            keys = _rs256_keys(await fetch(self.jwks_url))
        except AccessDenied as exc:
            logger.warning(
                "Could not load the Cloudflare Access signing keys from %s (%s); JWTs are "
                "refused until a fetch succeeds. The next try is in %d s at the earliest.",
                self.jwks_url,
                exc,
                int(JWKS_MIN_REFETCH_SECONDS),
                extra={"event": "access_jwks_failed", "reason": str(exc)},
            )
            return
        except Exception as exc:
            logger.warning(
                "Could not load the Cloudflare Access signing keys from %s (%s)",
                self.jwks_url,
                type(exc).__name__,
                extra={"event": "access_jwks_failed", "reason": type(exc).__name__},
            )
            return
        self._keys = keys
        self._fetched_at = _monotonic()

    async def _key_for(self, kid: str) -> jwt.PyJWK:
        async with self._get_lock():
            now = _monotonic()
            fresh = now - self._fetched_at < JWKS_TTL_SECONDS
            if (
                not fresh or kid not in self._keys
            ) and now - self._last_attempt >= JWKS_MIN_REFETCH_SECONDS:
                await self._refresh()
            if _monotonic() - self._fetched_at >= JWKS_TTL_SECONDS:
                raise AccessDenied("signing keys unavailable")
            key = self._keys.get(kid)
            if key is None:
                raise AccessDenied("unknown key id")
            return key

    async def verify(self, token: str) -> Identity:
        """Return the identity a valid token speaks for, or raise ``AccessDenied``."""
        if len(token) > MAX_TOKEN_CHARS:
            raise AccessDenied("token too long")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise AccessDenied(f"unreadable token ({type(exc).__name__})") from None
        # Checked before any key lookup: never ``none``, never an HMAC algorithm that
        # would treat the RSA public key as a shared secret.
        if header.get("alg") != ALGORITHM:
            raise AccessDenied("token algorithm is not RS256")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise AccessDenied("token has no key id")
        key = await self._key_for(kid)
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                key=key.key,
                algorithms=[ALGORITHM],
                audience=self.audiences,
                issuer=self.issuer,
                leeway=LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud"], "verify_nbf": True},
            )
        except jwt.PyJWTError as exc:
            raise AccessDenied(f"token rejected ({type(exc).__name__})") from None
        if _usable_claim(claims, "email"):
            return Identity(kind="user_jwt", label="user")
        if _usable_claim(claims, "common_name"):
            return Identity(kind="service_jwt", label="service")
        raise AccessDenied("token has no email or common_name")


def _usable_claim(claims: dict[str, Any], name: str) -> bool:
    value = claims.get(name)
    return isinstance(value, str) and 0 < len(value) <= MAX_CLAIM_CHARS


# ---------------------------------------------------------------------------
# The policy: identity → scope, per mode
# ---------------------------------------------------------------------------


def _headers(scope: ASGIScope) -> Iterator[tuple[bytes, bytes]]:
    yield from scope.get("headers") or []


def _header(scope: ASGIScope, name: bytes) -> str | None:
    for key, value in _headers(scope):
        if key == name:
            return value.decode("latin-1")
    return None


def _peer(scope: ASGIScope) -> str:
    client = scope.get("client")
    return str(client[0]) if client else "unknown"


def _is_loopback(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def _bearer_token(value: str | None) -> str | None:
    if value is None:
        return None
    scheme, _, token = value.strip().partition(" ")
    if scheme.lower() != "bearer":
        return None
    return token.strip() or None


class AccessPolicy:
    """Turns a request into a :class:`RequestAccess` under one config. Built once, in
    ``build_app``; :meth:`from_config` re-checks the settings, so a Config made in code
    fails the same way ``load_config`` does."""

    def __init__(
        self,
        *,
        mode: AccessMode,
        verifier: AccessJwtVerifier | None,
        service_tokens: dict[str, str],
        proxy_secret: str,
        public_sources: frozenset[str],
    ) -> None:
        self.mode: AccessMode = mode
        self.verifier = verifier
        self._token_hashes = [
            (name, bytes.fromhex(digest)) for name, digest in service_tokens.items()
        ]
        self._proxy_secret = proxy_secret.encode()
        self.public_scope = Scope.public(public_sources)

    @classmethod
    def from_config(cls, config: Config, *, fetch: JwksFetcher | None = None) -> AccessPolicy:
        check_access_settings(config.access_mode, config.access_team_domain, config.access_auds)
        verifier = (
            AccessJwtVerifier(config.access_team_domain, config.access_auds, fetch)
            if config.access_mode != "off"
            else None
        )
        policy = cls(
            mode=config.access_mode,
            verifier=verifier,
            service_tokens=config.service_tokens,
            proxy_secret=config.proxy_secret,
            public_sources=public_source_names(config),
        )
        logger.info(
            "Access: mode=%s, team domain %s, %d AUD(s), service tokens %s, proxy secret %s, "
            "%d public source(s)",
            config.access_mode,
            config.access_team_domain or "unset",
            len(config.access_auds),
            sorted(config.service_tokens) or "none",
            "set" if config.proxy_secret else "unset",
            len(policy.public_scope.allowed_sources or ()),
            extra={"event": "access_config", "access_mode": config.access_mode},
        )
        return policy

    def client_ip(self, scope: ASGIScope) -> str:
        """``X-Docs-Client-IP`` when ``X-Docs-Proxy-Secret`` matches, else the peer."""
        peer = _peer(scope)
        if not self._proxy_secret:
            return peer
        offered = _header(scope, PROXY_SECRET_HEADER)
        claimed = _header(scope, CLIENT_IP_HEADER)
        if offered is None or claimed is None:
            return peer
        if not hmac.compare_digest(offered.encode("latin-1"), self._proxy_secret):
            return peer
        try:
            return str(ipaddress.ip_address(claimed.strip()))
        except ValueError:
            return peer

    def _bearer_identity(self, token: str) -> Identity | None:
        digest = hashlib.sha256(token.encode("latin-1")).digest()
        match: str | None = None
        for name, expected in self._token_hashes:  # no early exit: same work for any token
            if hmac.compare_digest(digest, expected):
                match = name
        return Identity(kind="bearer", label=match) if match is not None else None

    async def identify(self, scope: ASGIScope) -> Identity:
        """The caller's identity, from the first source that checks out (module docstring)."""
        failure: Identity | None = None

        token = _header(scope, JWT_HEADER)
        if token and self.verifier is not None:
            try:
                return await self.verifier.verify(token)
            except AccessDenied as exc:
                failure = Identity(kind="invalid_jwt", label=ANONYMOUS, reason=str(exc))
            except Exception as exc:
                # A bug in verification must not grant access, nor log the token (an
                # exception message could quote it): the class name only.
                logger.error(
                    "Access JWT verification failed unexpectedly (%s)",
                    type(exc).__name__,
                    extra={"event": "access_verify_error"},
                )
                failure = Identity(
                    kind="invalid_jwt",
                    label=ANONYMOUS,
                    reason=f"verification error ({type(exc).__name__})",
                )

        bearer = _bearer_token(_header(scope, AUTHORIZATION_HEADER))
        if bearer is not None:
            identity = self._bearer_identity(bearer)
            if identity is not None:
                return identity
            failure = failure or Identity(
                kind="invalid_bearer", label=ANONYMOUS, reason="no matching service token"
            )

        if _is_loopback(_peer(scope)):
            return Identity(kind="loopback", label="loopback")

        return failure or Identity(kind="anonymous", label=ANONYMOUS)

    async def resolve(self, scope: ASGIScope) -> RequestAccess:
        """The access decision for one request under this policy's mode."""
        client_ip = self.client_ip(scope)
        if self.mode == "off":
            identity = Identity(kind="unchecked", label="off")
            private = Scope.private(identity.label)
            return RequestAccess("off", identity, private, private, client_ip)

        identity = await self.identify(scope)
        would_be = Scope.private(identity.label) if identity.is_verified else self.public_scope
        granted = would_be if self.mode == "enforce" else Scope.private(identity.label)
        return RequestAccess(self.mode, identity, granted, would_be, client_ip)


# ---------------------------------------------------------------------------
# ASGI middleware
# ---------------------------------------------------------------------------


def _log_decision(access: RequestAccess, scope: ASGIScope) -> None:
    path = str(scope.get("path", ""))
    quiet = access.mode == "off" or path in QUIET_PATHS
    identity = access.identity
    logger.log(
        logging.DEBUG if quiet else logging.INFO,
        "access_decision mode=%s kind=%s label=%s would_be=%s granted=%s path=%s",
        access.mode,
        identity.kind,
        identity.label,
        access.would_be.name,
        access.scope.name,
        path,
        extra={
            "event": "access_decision",
            "mode": access.mode,
            "kind": identity.kind,
            "label": identity.label,
            "reason": identity.reason,
            "would_be_scope": access.would_be.name,
            "granted_scope": access.scope.name,
            "path": path,
            "method": scope.get("method"),
            "peer": _peer(scope),
            "client_ip": access.client_ip,
        },
    )


class AccessMiddleware:
    """ASGI middleware: one access decision per HTTP request, stored in
    ``scope["state"]["access"]`` and in a context variable for the request's lifetime.
    Lifespan events pass through untouched (the app's lifespan runs the MCP session
    manager)."""

    def __init__(self, app: ASGIApp, policy: AccessPolicy) -> None:
        self.app = app
        self.policy = policy

    async def __call__(self, scope: ASGIScope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        access = await self.policy.resolve(scope)
        state: dict[str, Any] = scope.setdefault("state", {})
        state[STATE_KEY] = access
        _log_decision(access, scope)
        with bind_access(access):
            await self.app(scope, receive, send)
