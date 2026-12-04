"""signin-flow: the verification skill in skills/signin-flow/SKILL.md, as a script."""

from __future__ import annotations

import sys

from flowlib import Recorder, run


def steps(r: Recorder) -> None:
    r.begin("reject wrong password")
    status, _ = r.request("POST", "/login", {"username": "alice", "password": "nope"})
    r.check(status == 401, "POST /login with a wrong password returns 401")

    r.begin("sign in with valid credentials")
    status, body = r.request("POST", "/login", {"username": "alice", "password": "wonderland"})
    r.check(status == 200, "POST /login with valid credentials returns 200")
    token = str(body.get("token", ""))
    r.check(bool(token), "the response carries a session token")

    r.begin("session identifies the user")
    status, body = r.request("GET", "/me", token=token)
    r.check(status == 200 and body.get("user") == "alice", "GET /me returns user alice")

    r.begin("anonymous access is refused")
    status, _ = r.request("GET", "/me")
    r.check(status == 401, "GET /me without a token returns 401")


if __name__ == "__main__":
    sys.exit(run("signin-flow", steps))
