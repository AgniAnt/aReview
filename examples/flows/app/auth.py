"""Sign-in logic for the example app."""

from __future__ import annotations

import hashlib
import hmac
import secrets

# Demo credentials for the fixture only.
USERS = {"alice": hashlib.sha256(b"wonderland").hexdigest()}
SESSIONS: dict[str, str] = {}


def check_password(username: str, password: str) -> bool:
    expected = USERS.get(username)
    if expected is None:
        return False
    given = hashlib.sha256(password.encode()).hexdigest()
    return hmac.compare_digest(expected, given)


def login(username: str, password: str) -> str | None:
    if not check_password(username, password):
        return None
    token = secrets.token_hex(16)
    SESSIONS[token] = username
    return token


def user_for(token: str) -> str | None:
    return SESSIONS.get(token)
