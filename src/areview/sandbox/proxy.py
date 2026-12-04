"""Model-API reverse proxy: the only egress a review sandbox has (spec D6).

The proxy holds the real upstream API key. Each sandboxed run gets a short-lived
token from `TokenRegistry.mint_token(run_id, budget)`; the sandbox sends it as its
"API key". The proxy

- forwards only allow-listed (method, path) pairs, e.g. `POST /v1/chat/completions`;
- rejects unknown, expired, and revoked tokens with 401;
- enforces per-token limits: request-body size (413), request count and a token
  budget read from upstream `usage` (429, which the pipeline surfaces as "review
  incomplete");
- drops every client-supplied header except content negotiation, then adds the real
  key itself, so a caller cannot pick credentials or smuggle headers upstream.

Two ASGI apps share one registry:
- `create_app`: the model API the sandbox talks to (on the internal review network);
- `create_admin_app`: mint / revoke / usage for the worker, behind an admin secret,
  served on a separate listener the sandbox network should not reach.
"""

from __future__ import annotations

import hmac
import json
import logging
import secrets
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

log = logging.getLogger("areview.sandbox.proxy")

DEFAULT_ALLOWED: tuple[str, ...] = ("POST /v1/chat/completions", "POST /v1/embeddings")
# Only these client headers reach upstream; everything else (Authorization, api-key,
# OpenAI-Organization, cookies, X-Forwarded-*, ...) is dropped.
FORWARDED_HEADERS = ("content-type", "accept")


@dataclass(frozen=True)
class TokenBudget:
    max_tokens: int = 2_000_000  # upstream usage.total_tokens summed over the run
    max_requests: int = 500
    max_body_bytes: int = 4_000_000
    ttl_s: float = 3600.0


@dataclass
class Grant:
    run_id: str
    budget: TokenBudget
    expires_at: float
    revoked: bool = False
    requests: int = 0
    used_tokens: int = 0
    rejected: int = 0
    statuses: dict[str, int] = field(default_factory=dict)

    def usage(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "requests": self.requests,
            "used_tokens": self.used_tokens,
            "rejected": self.rejected,
            "revoked": self.revoked,
            "statuses": dict(self.statuses),
            "budget": asdict(self.budget),
        }


class TokenError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class TokenRegistry:
    """In-memory per-run tokens. Tokens are random; the registry is the only record."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._grants: dict[str, Grant] = {}  # token -> grant

    def mint_token(self, run_id: str, budget: TokenBudget | None = None) -> str:
        budget = budget or TokenBudget()
        token = "arv-" + secrets.token_urlsafe(32)
        with self._lock:
            self._grants[token] = Grant(run_id, budget, self._clock() + budget.ttl_s)
        log.info("minted token for run %s (budget %s)", run_id, budget)
        return token

    def revoke(self, run_id: str) -> None:
        with self._lock:
            for g in self._grants.values():
                if g.run_id == run_id:
                    g.revoked = True
        log.info("revoked tokens for run %s; usage %s", run_id, self.usage(run_id))

    def usage(self, run_id: str) -> dict[str, Any] | None:
        with self._lock:
            for g in self._grants.values():
                if g.run_id == run_id:
                    return g.usage()
        return None

    def purge(self) -> None:
        """Forget revoked and expired grants (call periodically in long-running proxies)."""
        now = self._clock()
        with self._lock:
            self._grants = {
                t: g for t, g in self._grants.items() if not g.revoked and g.expires_at > now
            }

    def admit(self, token: str, body_len: int) -> Grant:
        """Check a request against its token's limits and count it. Raises TokenError."""
        with self._lock:
            g = self._lookup(token)
            if g is None:
                raise TokenError(401, "unknown token")
            if g.revoked:
                raise TokenError(401, "token revoked")
            if g.expires_at <= self._clock():
                raise TokenError(401, "token expired")
            if body_len > g.budget.max_body_bytes:
                g.rejected += 1
                raise TokenError(413, f"request body over {g.budget.max_body_bytes} bytes")
            if g.requests >= g.budget.max_requests:
                g.rejected += 1
                raise TokenError(429, f"request budget of {g.budget.max_requests} exhausted")
            if g.used_tokens >= g.budget.max_tokens:
                g.rejected += 1
                raise TokenError(429, f"token budget of {g.budget.max_tokens} exhausted")
            g.requests += 1
            return g

    def charge(self, grant: Grant, tokens: int, status: int) -> None:
        with self._lock:
            grant.used_tokens += tokens
            grant.statuses[str(status)] = grant.statuses.get(str(status), 0) + 1

    def _lookup(self, token: str) -> Grant | None:
        # Constant-time comparison against every live token; the map is small.
        found = None
        for t, g in self._grants.items():
            if hmac.compare_digest(t.encode(), token.encode()):
                found = g
        return found


def parse_allowed(rules: Iterable[str]) -> frozenset[tuple[str, str]]:
    out = set()
    for rule in rules:
        method, _, path = rule.strip().partition(" ")
        if not method or not path.startswith("/"):
            raise ValueError(f"allow rule must look like 'POST /v1/chat/completions': {rule!r}")
        out.add((method.upper(), path.strip()))
    return frozenset(out)


def _bearer(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    scheme, _, value = auth.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


def _usage_tokens(body: bytes) -> int:
    try:
        usage = json.loads(body).get("usage") or {}
    except (ValueError, AttributeError):
        return 0
    if not isinstance(usage, dict):
        return 0
    total = usage.get("total_tokens")
    if isinstance(total, int):
        return total
    parts = [usage.get("prompt_tokens"), usage.get("completion_tokens")]
    return sum(p for p in parts if isinstance(p, int))


def _error(status: int, message: str) -> JSONResponse:
    # OpenAI-shaped error body so the client SDK raises the matching exception class.
    return JSONResponse({"error": {"message": message, "type": "proxy_error"}}, status_code=status)


def create_app(
    registry: TokenRegistry,
    upstream_base_url: str,
    upstream_api_key: str,
    allowed: Iterable[str] = DEFAULT_ALLOWED,
    transport: httpx.AsyncBaseTransport | None = None,
    timeout_s: float = 600.0,
) -> FastAPI:
    """`upstream_base_url` includes the API version prefix, like AREVIEW_BASE_URL
    (e.g. https://api.openai.com/v1); proxy path `/v1/x` maps to `<upstream>/x`."""
    if not upstream_api_key:
        raise ValueError("upstream API key is empty")
    rules = parse_allowed(allowed)
    base = upstream_base_url.rstrip("/")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with httpx.AsyncClient(transport=transport, timeout=timeout_s) as client:
            app.state.client = client
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def forward(path: str, request: Request) -> Response:
        method, full = request.method.upper(), "/" + path
        if (method, full) not in rules or request.url.query:
            log.warning("blocked %s %s", method, full)
            return _error(403, f"{method} {full} is not allowed through the model proxy")
        token = _bearer(request)
        if token is None:
            return _error(401, "missing bearer token")
        declared = request.headers.get("content-length")
        try:
            # Reject on the declared length before reading the body; re-check after.
            grant = registry.admit(token, int(declared) if declared else 0)
            body = await request.body()
            if len(body) > grant.budget.max_body_bytes:
                registry.charge(grant, 0, 413)
                raise TokenError(413, f"request body over {grant.budget.max_body_bytes} bytes")
        except TokenError as e:
            log.warning("rejected %s %s: %s", method, full, e.message)
            return _error(e.status, e.message)
        except ValueError:
            return _error(400, "invalid content-length")
        if _is_stream(body):
            registry.charge(grant, 0, 400)
            return _error(400, "streaming is not supported: usage cannot be metered")

        headers = {k: v for k in FORWARDED_HEADERS if (v := request.headers.get(k))}
        headers["authorization"] = f"Bearer {upstream_api_key}"
        url = base + (full.removeprefix("/v1") if base.endswith("/v1") else full)
        client: httpx.AsyncClient = request.app.state.client
        try:
            upstream = await client.request(method, url, content=body, headers=headers)
        except httpx.HTTPError as e:
            registry.charge(grant, 0, 502)
            log.error("upstream error for run %s: %s", grant.run_id, type(e).__name__)
            return _error(502, "upstream unreachable")
        tokens = _usage_tokens(upstream.content) if upstream.status_code < 400 else 0
        registry.charge(grant, tokens, upstream.status_code)
        log.info(
            "run=%s %s %s -> %d tokens=%d total=%d/%d requests=%d/%d",
            grant.run_id,
            method,
            full,
            upstream.status_code,
            tokens,
            grant.used_tokens,
            grant.budget.max_tokens,
            grant.requests,
            grant.budget.max_requests,
        )
        out_headers = {}
        if ct := upstream.headers.get("content-type"):
            out_headers["content-type"] = ct
        return Response(upstream.content, status_code=upstream.status_code, headers=out_headers)

    return app


def _is_stream(body: bytes) -> bool:
    try:
        data = json.loads(body) if body else {}
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("stream") is True


def create_admin_app(registry: TokenRegistry, admin_secret: str) -> FastAPI:
    """Token management for the worker. Every call needs `Authorization: Bearer <secret>`."""
    if not admin_secret:
        raise ValueError("admin secret is empty")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def _auth(request: Request) -> None:
        given = _bearer(request) or ""
        if not hmac.compare_digest(given.encode(), admin_secret.encode()):
            raise HTTPException(401, "bad admin credentials")

    @app.post("/tokens")
    async def mint(request: Request) -> dict[str, str]:
        _auth(request)
        data = await request.json()
        if not isinstance(data, dict) or not isinstance(data.get("run_id"), str):
            raise HTTPException(400, "run_id required")
        known = {f for f in TokenBudget.__dataclass_fields__}
        try:
            budget = TokenBudget(**{k: v for k, v in data.items() if k in known})
        except TypeError as e:
            raise HTTPException(400, str(e)) from e
        return {"token": registry.mint_token(data["run_id"], budget)}

    @app.delete("/tokens/{run_id}")
    async def revoke(run_id: str, request: Request) -> dict[str, Any]:
        _auth(request)
        registry.revoke(run_id)
        return {"revoked": run_id, "usage": registry.usage(run_id)}

    @app.get("/usage/{run_id}")
    async def usage(run_id: str, request: Request) -> dict[str, Any]:
        _auth(request)
        u = registry.usage(run_id)
        if u is None:
            raise HTTPException(404, "unknown run")
        return u

    return app
