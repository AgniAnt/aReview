"""Least privilege for GitHub credentials (plan §12: nothing may write contents; D14)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from areview.github.cli import load_config
from areview.github.client import POSTER_PERMISSIONS, AppAuth, require_secure_url


def _key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


@pytest.mark.parametrize("read_issues", [False, True])
@pytest.mark.parametrize("contents_only", [False, True])
def test_every_installation_token_is_downscoped_without_contents_write(
    read_issues: bool, contents_only: bool
) -> None:
    requested: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(json.loads(request.content)["permissions"])
        return httpx.Response(201, json={"token": "ghs_x"})

    http = httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(handler))
    auth = AppAuth("1", _key(), http=http, read_issues=read_issues)
    assert auth.installation_token(7, contents_only=contents_only) == "ghs_x"
    [permissions] = requested
    assert permissions["contents"] == "read"
    if contents_only:
        assert permissions == {"contents": "read"}
    else:
        assert permissions.get("issues") == ("read" if read_issues else None)
        assert {k for k, v in permissions.items() if v == "write"} == {"pull_requests", "checks"}


def test_poster_permissions_have_no_contents_write() -> None:
    assert POSTER_PERMISSIONS["contents"] == "read"


@pytest.mark.parametrize(
    "url", ["http://example.com", "ftp://example.com", "https://user:pw@example.com", "example.com"]
)
def test_credentials_never_go_to_an_insecure_endpoint(url: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        require_secure_url(url, "api_url")
    conf = tmp_path / "areview.toml"
    conf.write_text(f'[github]\napi_url = "{url}"\n')
    with pytest.raises(ValueError):
        load_config(str(conf))


@pytest.mark.parametrize(
    "url", ["https://github.example.com/api/v3", "http://127.0.0.1:8000", "http://localhost:1"]
)
def test_https_and_loopback_endpoints_are_accepted(url: str) -> None:
    assert require_secure_url(url + "/", "api_url") == url
