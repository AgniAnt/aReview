"""Model proxy: allow-list, per-run tokens, header stripping, size and budget limits."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from areview.sandbox.proxy import (
    TokenBudget,
    TokenRegistry,
    create_admin_app,
    create_app,
    parse_allowed,
)
from areview.sandbox.runner import HttpTokenIssuer

REAL_KEY = "sk-real-upstream"
UPSTREAM = "https://upstream.example/v1"


class Upstream:
    def __init__(self, tokens_per_call: int = 100, status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self.tokens = tokens_per_call
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = {
            "id": "x",
            "choices": [],
            "usage": {"prompt_tokens": self.tokens - 10, "completion_tokens": 10},
        }
        return httpx.Response(self.status, json=body)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def setup() -> Iterator[tuple[TestClient, TokenRegistry, Upstream, Clock]]:
    clock = Clock()
    registry = TokenRegistry(clock=clock)
    upstream = Upstream()
    app = create_app(registry, UPSTREAM, REAL_KEY, transport=httpx.MockTransport(upstream))
    with TestClient(app) as client:
        yield client, registry, upstream, clock


def _chat(client: TestClient, token: str | None, **kw: Any) -> httpx.Response:
    headers = {"authorization": f"Bearer {token}"} if token else {}
    headers |= kw.pop("headers", {})
    body = kw.pop("json", {"model": "m", "messages": []})
    return client.post("/v1/chat/completions", json=body, headers=headers, **kw)


def test_forwards_allowed_path_with_real_key_and_strips_caller_auth(setup: Any) -> None:
    client, registry, upstream, _ = setup
    token = registry.mint_token("run1", TokenBudget())
    r = _chat(
        client,
        token,
        headers={
            "api-key": "caller-key",
            "x-api-key": "caller-key",
            "openai-organization": "org-evil",
            "cookie": "a=b",
            "x-forwarded-for": "1.2.3.4",
        },
    )
    assert r.status_code == 200
    assert r.json()["usage"]["completion_tokens"] == 10
    (req,) = upstream.requests
    assert str(req.url) == "https://upstream.example/v1/chat/completions"
    assert req.method == "POST"
    assert req.headers["authorization"] == f"Bearer {REAL_KEY}"
    for h in ("api-key", "x-api-key", "openai-organization", "cookie", "x-forwarded-for"):
        assert h not in req.headers
    assert token not in json.dumps(dict(req.headers))
    assert json.loads(req.content) == {"model": "m", "messages": []}


def test_embeddings_allowed(setup: Any) -> None:
    client, registry, upstream, _ = setup
    token = registry.mint_token("run1")
    r = client.post(
        "/v1/embeddings", json={"input": "x"}, headers={"authorization": f"Bearer {token}"}
    )
    assert r.status_code == 200
    assert str(upstream.requests[0].url) == "https://upstream.example/v1/embeddings"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/models"),
        ("POST", "/v1/files"),
        ("GET", "/v1/chat/completions"),
        ("POST", "/v1/chat/completions/../files"),
        ("POST", "/v2/chat/completions"),
    ],
)
def test_rejects_disallowed_paths(setup: Any, method: str, path: str) -> None:
    client, registry, upstream, _ = setup
    token = registry.mint_token("run1")
    r = client.request(method, path, headers={"authorization": f"Bearer {token}"})
    assert r.status_code in (403, 404)
    assert upstream.requests == []


def test_rejects_query_string(setup: Any) -> None:
    client, registry, upstream, _ = setup
    token = registry.mint_token("run1")
    r = client.post(
        "/v1/chat/completions?api-version=1", json={}, headers={"authorization": f"Bearer {token}"}
    )
    assert r.status_code == 403 and upstream.requests == []


def test_rejects_missing_unknown_revoked_expired_tokens(setup: Any) -> None:
    client, registry, upstream, clock = setup
    assert _chat(client, None).status_code == 401
    assert _chat(client, "arv-made-up").status_code == 401
    assert _chat(client, REAL_KEY).status_code == 401  # the real key is not a token
    assert (
        client.post(
            "/v1/chat/completions", json={}, headers={"authorization": "Basic Zm9vOmJhcg=="}
        ).status_code
        == 401
    )

    token = registry.mint_token("run1", TokenBudget(ttl_s=60))
    assert _chat(client, token).status_code == 200
    registry.revoke("run1")
    r = _chat(client, token)
    assert r.status_code == 401 and "revoked" in r.json()["error"]["message"]

    t2 = registry.mint_token("run2", TokenBudget(ttl_s=60))
    clock.now += 61
    r = _chat(client, t2)
    assert r.status_code == 401 and "expired" in r.json()["error"]["message"]
    assert len(upstream.requests) == 1


def test_rejects_oversize_body(setup: Any) -> None:
    client, registry, upstream, _ = setup
    token = registry.mint_token("run1", TokenBudget(max_body_bytes=100))
    r = _chat(client, token, json={"model": "m", "messages": [{"content": "x" * 200}]})
    assert r.status_code == 413
    assert upstream.requests == []


def test_rejects_streaming(setup: Any) -> None:
    client, registry, upstream, _ = setup
    token = registry.mint_token("run1")
    r = _chat(client, token, json={"model": "m", "messages": [], "stream": True})
    assert r.status_code == 400 and upstream.requests == []


def test_token_budget_exhaustion_returns_429(setup: Any) -> None:
    client, registry, upstream, _ = setup
    token = registry.mint_token("run1", TokenBudget(max_tokens=250))
    assert [_chat(client, token).status_code for _ in range(3)] == [200, 200, 200]
    r = _chat(client, token)
    assert r.status_code == 429 and "token budget" in r.json()["error"]["message"]
    assert len(upstream.requests) == 3
    usage = registry.usage("run1")
    assert usage is not None
    assert usage["used_tokens"] == 300 and usage["requests"] == 3 and usage["rejected"] == 1


def test_request_count_budget(setup: Any) -> None:
    client, registry, upstream, _ = setup
    token = registry.mint_token("run1", TokenBudget(max_requests=2))
    assert [_chat(client, token).status_code for _ in range(3)] == [200, 200, 429]
    assert len(upstream.requests) == 2


def test_tokens_are_independent_per_run(setup: Any) -> None:
    client, registry, _, _ = setup
    a = registry.mint_token("a", TokenBudget(max_requests=1))
    b = registry.mint_token("b", TokenBudget(max_requests=1))
    assert _chat(client, a).status_code == 200
    assert _chat(client, a).status_code == 429
    assert _chat(client, b).status_code == 200


def test_upstream_errors_pass_through_and_unreachable_is_502() -> None:
    registry = TokenRegistry()
    up = Upstream(status=500)
    with TestClient(
        create_app(registry, UPSTREAM, REAL_KEY, transport=httpx.MockTransport(up))
    ) as c:
        assert _chat(c, registry.mint_token("r")).status_code == 500

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with TestClient(
        create_app(registry, UPSTREAM, REAL_KEY, transport=httpx.MockTransport(boom))
    ) as c:
        r = _chat(c, registry.mint_token("r2"))
        assert r.status_code == 502 and REAL_KEY not in r.text


def test_healthz_needs_no_token(setup: Any) -> None:
    client, _, upstream, _ = setup
    assert client.get("/healthz").json() == {"status": "ok"}
    assert upstream.requests == []


def test_configurable_allow_list() -> None:
    assert parse_allowed(["post /v1/responses"]) == {("POST", "/v1/responses")}
    with pytest.raises(ValueError):
        parse_allowed(["/v1/responses"])
    registry = TokenRegistry()
    up = Upstream()
    app = create_app(
        registry,
        UPSTREAM,
        REAL_KEY,
        allowed=["POST /v1/responses"],
        transport=httpx.MockTransport(up),
    )
    with TestClient(app) as c:
        tok = registry.mint_token("r")
        h = {"authorization": f"Bearer {tok}"}
        assert c.post("/v1/responses", json={}, headers=h).status_code == 200
        assert c.post("/v1/chat/completions", json={}, headers=h).status_code == 403


def test_admin_app_and_http_issuer() -> None:
    registry = TokenRegistry()
    admin = TestClient(create_admin_app(registry, "admin-secret"))
    assert admin.post("/tokens", json={"run_id": "r"}).status_code == 401
    assert (
        admin.post(
            "/tokens", json={"run_id": "r"}, headers={"authorization": "Bearer wrong"}
        ).status_code
        == 401
    )

    issuer = HttpTokenIssuer("http://testserver", "admin-secret", client=admin)
    token = issuer.mint_token("run9", TokenBudget(max_requests=7))
    assert registry.admit(token, 10).budget.max_requests == 7
    usage = admin.get("/usage/run9", headers={"authorization": "Bearer admin-secret"}).json()
    assert usage["requests"] == 1
    issuer.revoke("run9")
    with pytest.raises(Exception, match="revoked"):
        registry.admit(token, 10)


def test_empty_secrets_refused() -> None:
    with pytest.raises(ValueError):
        create_app(TokenRegistry(), UPSTREAM, "")
    with pytest.raises(ValueError):
        create_admin_app(TokenRegistry(), "")
