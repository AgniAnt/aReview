"""A tiny stdlib app with sign-in and checkout, for the tester example and tests.

Binds HOST (default 127.0.0.1) on PORT. Endpoints:
  GET  /healthz             readiness
  POST /login {username, password} -> {token}
  GET  /me                  (Authorization: Bearer <token>) -> {user}
  POST /cart {sku, qty}     (auth) -> {cart}
  POST /checkout            (auth) -> {order}
  GET  /  and  /shop        the sign-in and checkout pages (web.py)
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import auth
import checkout
import web


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _page(self, html: str) -> None:
        data = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self) -> dict[str, Any]:
        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return {}
        return body if isinstance(body, dict) else {}

    def _user(self) -> str | None:
        h = self.headers.get("Authorization", "")
        return auth.user_for(h[7:]) if h.startswith("Bearer ") else None

    def do_GET(self) -> None:  # noqa: N802
        if self.path in web.PAGES:
            self._page(web.PAGES[self.path])
        elif self.path == "/healthz":
            self._send(200, {"ok": True})
        elif self.path == "/me":
            user = self._user()
            self._send(200, {"user": user}) if user else self._send(401, {"error": "unauthorized"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        body = self._json()
        if self.path == "/login":
            token = auth.login(str(body.get("username", "")), str(body.get("password", "")))
            if token:
                self._send(200, {"token": token})
            else:
                self._send(401, {"error": "bad credentials"})
            return
        user = self._user()
        if user is None:
            self._send(401, {"error": "unauthorized"})
            return
        try:
            if self.path == "/cart":
                cart = checkout.add_to_cart(user, str(body.get("sku")), int(body.get("qty", 1)))
                self._send(200, {"cart": cart})
            elif self.path == "/checkout":
                self._send(200, {"order": checkout.checkout(user)})
            else:
                self._send(404, {"error": "not found"})
        except ValueError as e:
            self._send(400, {"error": str(e)})

    def log_message(self, fmt: str, *args: Any) -> None:
        print(fmt % args, flush=True)


def main() -> None:
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    ThreadingHTTPServer((host, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
