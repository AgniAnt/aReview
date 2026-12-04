"""Webhook HTTP service (plan §6.1): receive, verify, enqueue. No review work here."""

from __future__ import annotations

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from areview.github.webhooks import SignatureError, handle
from areview.store import Store


def create_app(store: Store, webhook_secret: str, bot_login: str = "areview[bot]") -> FastAPI:
    if not webhook_secret:
        raise ValueError("webhook secret is required; unsigned webhooks are never accepted")
    app = FastAPI(title="areview webhook", docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhook")
    async def webhook(request: Request) -> Response:
        body = await request.body()
        try:
            result = handle(
                store,
                secret=webhook_secret,
                event=request.headers.get("X-GitHub-Event", ""),
                delivery=request.headers.get("X-GitHub-Delivery", ""),
                signature=request.headers.get("X-Hub-Signature-256"),
                body=body,
                bot_login=bot_login,
            )
        except SignatureError:
            return JSONResponse({"error": "invalid signature"}, status_code=401)
        code = 202 if result.status == "accepted" else 200
        return JSONResponse(
            {"status": result.status, "reason": result.reason, "jobs": result.jobs},
            status_code=code,
        )

    return app
