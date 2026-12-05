"""HTTP doubles for GitHub and an OpenAI-compatible model service.

Unlike `areview.github.fake` and `tests.fakes`, these speak the wire protocol, so the
real `HttpGitHub`, `AppAuth`, and `openai` SDK run against them. The model double is
scripted: it exercises plumbing and says nothing about model quality.

Used by the offline tests and by `docker/integration/check.py`, which runs the model
double inside a container. It needs only the stdlib, fastapi, and uvicorn.

    python tests/fake_services.py model --host 0.0.0.0 --port 9000 [--candidate F]
    python tests/fake_services.py github --port 9100 --state pulls.json

Model names select behaviour: a name containing "fail" answers HTTP 500, one containing
"refuse" returns a refusal, and one containing "offlist" picks a step nobody permitted.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import re
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from email.parser import BytesParser
from email.policy import default as email_policy
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse

EMBED_DIMS = 64


# --- model service -------------------------------------------------------------


class ModelState:
    def __init__(self, candidate: dict[str, Any] | None = None) -> None:
        self.candidate = candidate
        self.requests: list[dict[str, Any]] = []
        self.files: dict[str, bytes] = {}
        self.batches: dict[str, dict[str, Any]] = {}
        self.ids = itertools.count(1)


def create_model_app(state: ModelState) -> FastAPI:
    app = FastAPI()

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/_log")
    def log() -> list[dict[str, Any]]:
        return state.requests

    @app.post("/v1/chat/completions")
    async def chat(request: Request) -> JSONResponse:
        body = await request.json()
        state.requests.append(
            {
                "path": "/v1/chat/completions",
                "authorization": request.headers.get("authorization", ""),
                "body": body,
            }
        )
        status, payload = _chat(state, body)
        return JSONResponse(payload, status_code=status)

    @app.post("/v1/embeddings")
    async def embeddings(request: Request) -> JSONResponse:
        body = await request.json()
        texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
        return JSONResponse(
            {
                "object": "list",
                "model": body["model"],
                "data": [
                    {"object": "embedding", "index": i, "embedding": _embed(t)}
                    for i, t in enumerate(texts)
                ],
                "usage": {"prompt_tokens": len(texts), "total_tokens": len(texts)},
            }
        )

    @app.post("/v1/files")
    async def upload(request: Request) -> JSONResponse:
        header = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
        message = BytesParser(policy=email_policy).parsebytes(header + await request.body())
        parts = {p.get_param("name", header="content-disposition"): p for p in message.iter_parts()}
        data = parts["file"].get_payload(decode=True)
        assert isinstance(data, bytes)
        file_id = f"file-{next(state.ids)}"
        state.files[file_id] = data
        return JSONResponse(_file(file_id, len(data), str(parts["purpose"].get_content()).strip()))

    @app.get("/v1/files/{file_id}/content")
    def content(file_id: str) -> PlainTextResponse:
        return PlainTextResponse(state.files[file_id].decode())

    @app.post("/v1/batches")
    async def create_batch(request: Request) -> JSONResponse:
        body = await request.json()
        batch_id = f"batch-{next(state.ids)}"
        state.batches[batch_id] = {
            "id": batch_id,
            "object": "batch",
            "endpoint": body["endpoint"],
            "input_file_id": body["input_file_id"],
            "completion_window": body["completion_window"],
            "metadata": body.get("metadata"),
            "status": "validating",
            "created_at": int(time.time()),
            "output_file_id": None,
        }
        return JSONResponse(state.batches[batch_id])

    @app.get("/v1/batches/{batch_id}")
    def retrieve(batch_id: str) -> JSONResponse:
        batch = state.batches[batch_id]
        if batch["status"] == "validating":  # completes on the first poll
            rows = []
            for line in state.files[batch["input_file_id"]].decode().splitlines():
                item = json.loads(line)
                status, payload = _chat(state, item["body"])
                rows.append(
                    {
                        "id": f"req-{next(state.ids)}",
                        "custom_id": item["custom_id"],
                        "response": {"status_code": status, "body": payload},
                        "error": None,
                    }
                )
            output = f"file-{next(state.ids)}"
            state.files[output] = "".join(json.dumps(r) + "\n" for r in rows).encode()
            batch.update(status="completed", output_file_id=output)
        return JSONResponse(batch)

    return app


def _file(file_id: str, size: int, purpose: str) -> dict[str, Any]:
    return {
        "id": file_id,
        "object": "file",
        "bytes": size,
        "created_at": int(time.time()),
        "filename": f"{file_id}.jsonl",
        "purpose": purpose,
        "status": "processed",
    }


def _embed(text: str) -> list[float]:
    vec = [0.0] * EMBED_DIMS
    for token in re.findall(r"[a-z0-9_]+", text.lower()):
        vec[int(hashlib.sha256(token.encode()).hexdigest(), 16) % EMBED_DIMS] += 1.0
    return vec


def _chat(state: ModelState, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    model = str(body["model"])
    if "fail" in model:
        return 500, {"error": {"message": "scripted failure", "type": "server_error"}}
    messages = body["messages"]
    tools = {t["function"]["name"] for t in body.get("tools") or []}
    user = next((str(m["content"]) for m in messages if m["role"] == "user"), "")
    if "refuse" in model:
        return 200, _completion(model, refusal="scripted refusal")
    if body.get("response_format"):
        verdict = {"verdict": "confirmed", "evidence": "scripted: see the quoted source lines"}
        return 200, _completion(model, content=json.dumps(verdict))
    if "submit_context" in tools:
        asked = any(m["role"] == "tool" for m in messages)
        changed = re.search(r'<untrusted source="changed_files">\n(.+)\n', user)
        if "wiki_lookup" in tools and changed and not asked:
            args = {"path": changed.group(1).strip(), "symbol": ""}
            return 200, _completion(model, call=("wiki_lookup", args))
        return 200, _completion(model, call=("submit_context", {"selections": []}))
    if "submit_candidates" in tools:
        found = [state.candidate] if state.candidate else []
        return 200, _completion(model, call=("submit_candidates", {"candidates": found}))
    if "submit_flow_selection" in tools:  # asks for every flow in the closed list
        spec = next(
            t["function"] for t in body["tools"] if t["function"]["name"] == "submit_flow_selection"
        )
        names = spec["parameters"]["properties"]["flows"]["items"]["properties"]["name"]["enum"]
        picked = [{"name": n, "reason": "scripted selector"} for n in names]
        return 200, _completion(model, call=("submit_flow_selection", {"flows": picked}))
    if "choose_step" in tools:  # takes the last permitted step, so order differs from the plan
        spec = next(t["function"] for t in body["tools"] if t["function"]["name"] == "choose_step")
        step = spec["parameters"]["properties"]["step"]["enum"][-1]
        step = "delete-account" if "offlist" in model else step
        return 200, _completion(model, call=("choose_step", {"step": step}))
    if "submit_verdict" in tools:
        verdict = {
            "verdict": "confirmed",
            "is_nit": False,
            "reason": "scripted verifier",
            "evidence": "scripted: see the diff",
        }
        return 200, _completion(model, call=("submit_verdict", verdict))
    if "record_purposes" in tools:
        keys = re.findall(r"^key: (.+?) \(\w+\)$", user, re.MULTILINE)
        purposes = [{"symbol": k, "purpose": f"Scripted summary of {k}."} for k in keys]
        return 200, _completion(model, call=("record_purposes", {"purposes": purposes}))
    return 400, {"error": {"message": f"no script for tools {sorted(tools)}", "type": "bad"}}


def _completion(
    model: str,
    *,
    content: str | None = None,
    refusal: str | None = None,
    call: tuple[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content, "refusal": refusal}
    if call:
        message["tool_calls"] = [
            {
                "id": "call-1",
                "type": "function",
                "function": {"name": call[0], "arguments": json.dumps(call[1])},
            }
        ]
    return {
        "id": "chatcmpl-scripted",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [
            {"index": 0, "message": message, "finish_reason": "tool_calls" if call else "stop"}
        ],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120},
    }


# --- GitHub ----------------------------------------------------------------------


class GitHubState:
    def __init__(self) -> None:
        self.pulls: dict[str, dict[str, Any]] = {}  # "owner/name#7" -> pull JSON
        self.requests: list[dict[str, Any]] = []
        self.check_runs: list[dict[str, Any]] = []
        self.reviews: list[dict[str, Any]] = []
        self.review_comments: list[dict[str, Any]] = []
        self.issue_comments: list[dict[str, Any]] = []
        self.token_requests: list[dict[str, Any]] = []
        self.ids = itertools.count(5000)

    def add_pull(self, repo: str, pr: int, head: str, base: str, body: str = "") -> None:
        self.pulls[f"{repo}#{pr}"] = {
            "number": pr,
            "state": "open",
            "draft": False,
            "body": body,
            "user": {"login": "dev", "type": "User"},
            "head": {"sha": head, "ref": f"feature-{pr}"},
            "base": {"sha": base, "ref": "main"},
        }


INSTALLATION_TOKEN = "ghs_scripted_installation_token"


def create_github_app(state: GitHubState) -> FastAPI:
    app = FastAPI()

    @app.middleware("http")
    async def record(request: Request, call_next: Any) -> Any:
        auth = request.headers.get("authorization", "")
        state.requests.append(
            {"method": request.method, "path": request.url.path, "authorization": auth}
        )
        if request.url.path.startswith("/repos/") and auth != f"Bearer {INSTALLATION_TOKEN}":
            return JSONResponse({"message": "Bad credentials"}, status_code=401)
        return await call_next(request)

    @app.post("/app/installations/{iid}/access_tokens")
    async def token(iid: int, request: Request) -> JSONResponse:
        state.token_requests.append(await request.json())
        return JSONResponse({"token": INSTALLATION_TOKEN}, status_code=201)

    @app.get("/repos/{owner}/{name}/pulls/{pr}")
    def pull(owner: str, name: str, pr: int) -> JSONResponse:
        found = state.pulls.get(f"{owner}/{name}#{pr}")
        return JSONResponse(found or {"message": "Not Found"}, status_code=200 if found else 404)

    @app.post("/repos/{owner}/{name}/check-runs")
    async def check_run(owner: str, name: str, request: Request) -> JSONResponse:
        row = {**await request.json(), "id": next(state.ids), "repo": f"{owner}/{name}"}
        state.check_runs.append(row)
        return JSONResponse({"id": row["id"]}, status_code=201)

    @app.patch("/repos/{owner}/{name}/check-runs/{check_id}")
    async def update_check(owner: str, name: str, check_id: int, request: Request) -> JSONResponse:
        row = next(c for c in state.check_runs if c["id"] == check_id)
        row.update(await request.json())
        return JSONResponse({"id": check_id})

    @app.post("/repos/{owner}/{name}/pulls/{pr}/reviews")
    async def review(owner: str, name: str, pr: int, request: Request) -> JSONResponse:
        body = await request.json()
        review_id = next(state.ids)
        state.reviews.append({**body, "id": review_id, "repo": f"{owner}/{name}", "pr": pr})
        for c in body.get("comments", []):
            cid = next(state.ids)
            state.review_comments.append(
                {**c, "id": cid, "node_id": f"PRRC_{cid}", "review_id": review_id, "pr": pr}
            )
        return JSONResponse({"id": review_id}, status_code=200)

    @app.get("/repos/{owner}/{name}/pulls/{pr}/reviews/{review_id}/comments")
    def comments_of(owner: str, name: str, pr: int, review_id: int) -> list[dict[str, Any]]:
        return [c for c in state.review_comments if c["review_id"] == review_id]

    @app.get("/repos/{owner}/{name}/pulls/{pr}/reviews")
    def reviews(owner: str, name: str, pr: int) -> list[dict[str, Any]]:
        return []

    @app.get("/repos/{owner}/{name}/pulls/{pr}/comments")
    def review_comments(owner: str, name: str, pr: int) -> list[dict[str, Any]]:
        return [c for c in state.review_comments if c["pr"] == pr]

    @app.post("/repos/{owner}/{name}/issues/{pr}/comments")
    async def issue_comment(owner: str, name: str, pr: int, request: Request) -> JSONResponse:
        cid = next(state.ids)
        row = {**await request.json(), "id": cid, "node_id": f"IC_{cid}", "pr": pr}
        state.issue_comments.append(row)
        return JSONResponse(row, status_code=201)

    return app


# --- serving ---------------------------------------------------------------------


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def serve(app: FastAPI, host: str = "127.0.0.1", port: int = 0) -> Iterator[str]:
    """Run `app` on a background thread; yields its loopback URL."""
    port = port or free_port()
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError(f"test server did not start on {host}:{port}")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service", choices=["model", "github"])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--candidate", type=Path, help="JSON candidate the analyst proposes")
    args = parser.parse_args()
    if args.service == "model":
        candidate = json.loads(args.candidate.read_text()) if args.candidate else None
        app = create_model_app(ModelState(candidate))
    else:
        app = create_github_app(GitHubState())
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
