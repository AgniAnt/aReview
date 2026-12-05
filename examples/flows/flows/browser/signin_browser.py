"""signin-flow in a real browser (skills/signin-flow/SKILL.md, browser variant)."""

from __future__ import annotations

import sys

from browserlib import BrowserRecorder, run


def sign_in(r: BrowserRecorder, password: str) -> None:
    r.page.get_by_label("Username").fill("alice")
    r.page.get_by_label("Password").fill(password)
    r.page.get_by_role("button", name="Sign in").click()


def steps(r: BrowserRecorder) -> None:
    r.begin("reject wrong password")
    r.page.goto("/")
    sign_in(r, "nope")
    r.text("#status", "Sign-in failed")

    r.begin("sign in with valid credentials")
    sign_in(r, "wonderland")
    r.text("#who", "Signed in as alice")

    r.begin("anonymous access returns to sign-in")
    r.page.evaluate("sessionStorage.clear()")
    r.page.goto("/shop")
    r.text("h1", "Sign in")


if __name__ == "__main__":
    sys.exit(run("signin-flow", steps))
