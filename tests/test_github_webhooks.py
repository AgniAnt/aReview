from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from areview.github.server import create_app
from areview.github.webhooks import SignatureError, handle, verify_signature
from areview.store import Store

SECRET = "s3cret"


def sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def pr_event(
    action: str = "opened",
    *,
    number: int = 1,
    head: str = "h" * 40,
    base: str = "b" * 40,
    draft: bool = False,
    state: str = "open",
    sender: str = "dev",
    body: str = "PR body",
) -> dict[str, Any]:
    return {
        "action": action,
        "before": "0" * 40,
        "after": head,
        "pull_request": {
            "number": number,
            "state": state,
            "draft": draft,
            "title": "Change",
            "body": body,
            "user": {"login": "dev", "type": "User"},
            "head": {"sha": head, "ref": "feature"},
            "base": {"sha": base, "ref": "main"},
        },
        "repository": {"full_name": "o/r", "default_branch": "main"},
        "installation": {"id": 7},
        "sender": {"login": sender, "type": "Bot" if sender.endswith("[bot]") else "User"},
    }


@pytest.fixture
def store() -> Store:
    return Store(":memory:")


@pytest.fixture
def client(store: Store) -> TestClient:
    return TestClient(create_app(store, SECRET))


def post(
    client: TestClient,
    event: str,
    payload: dict[str, Any],
    delivery: str = "d1",
    signature: str | None = "auto",
) -> Any:
    body = json.dumps(payload).encode()
    headers = {"X-GitHub-Event": event, "X-GitHub-Delivery": delivery}
    if signature == "auto":
        headers["X-Hub-Signature-256"] = sign(body)
    elif signature is not None:
        headers["X-Hub-Signature-256"] = signature
    return client.post("/webhook", content=body, headers=headers)


def jobs(store: Store) -> list[dict[str, Any]]:
    rows = store.query("SELECT * FROM jobs ORDER BY id")
    return [dict(r) | {"payload": json.loads(r["payload"])} for r in rows]


def test_verify_signature() -> None:
    body = b'{"a": 1}'
    assert verify_signature(SECRET, body, sign(body))
    assert not verify_signature(SECRET, body, sign(body, "other"))
    assert not verify_signature(SECRET, body, None)
    assert not verify_signature(SECRET, body, "sha1=abc")
    assert not verify_signature("", body, sign(body, ""))


def test_healthz(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}


def test_bad_or_missing_signature_rejected(client: TestClient, store: Store) -> None:
    r = post(client, "pull_request", pr_event(), signature="sha256=" + "0" * 64)
    assert r.status_code == 401
    r = post(client, "pull_request", pr_event(), delivery="d2", signature=None)
    assert r.status_code == 401
    assert jobs(store) == []
    # A rejected request does not burn the delivery id.
    assert post(client, "pull_request", pr_event()).status_code == 202


def test_handle_raises_on_bad_signature(store: Store) -> None:
    with pytest.raises(SignatureError):
        handle(store, secret=SECRET, event="ping", delivery="x", signature=None, body=b"{}")


def test_app_requires_secret(store: Store) -> None:
    with pytest.raises(ValueError):
        create_app(store, "")


def test_opened_enqueues_review(client: TestClient, store: Store) -> None:
    r = post(client, "pull_request", pr_event(body="please review"))
    assert r.status_code == 202
    [job] = jobs(store)
    assert (job["kind"], job["repo"], job["pr"]) == ("review", "o/r", 1)
    assert job["head_sha"] == "h" * 40 and job["base_sha"] == "b" * 40
    assert job["installation_id"] == 7
    assert job["payload"]["pr_body"] == "please review"
    assert job["payload"]["author"] == "dev"
    assert job["payload"]["head_ref"] == "feature"


@pytest.mark.parametrize("action", ["reopened", "ready_for_review"])
def test_other_review_actions(client: TestClient, store: Store, action: str) -> None:
    assert post(client, "pull_request", pr_event(action)).status_code == 202
    assert [j["kind"] for j in jobs(store)] == ["review"]


def test_synchronize_enqueues_review_and_feedback(client: TestClient, store: Store) -> None:
    assert post(client, "pull_request", pr_event("synchronize")).status_code == 202
    by_kind = {j["kind"]: j for j in jobs(store)}
    assert set(by_kind) == {"review", "feedback"}
    assert by_kind["feedback"]["payload"]["before"] == "0" * 40
    assert by_kind["feedback"]["payload"]["after"] == "h" * 40


def test_drafts_and_closed_ignored(client: TestClient, store: Store) -> None:
    r = post(client, "pull_request", pr_event(draft=True))
    assert r.status_code == 200 and r.json()["status"] == "ignored"
    r = post(client, "pull_request", pr_event("reopened", state="closed"), delivery="d2")
    assert r.status_code == 200
    r = post(client, "pull_request", pr_event("closed", state="closed"), delivery="d3")
    assert r.status_code == 200
    assert jobs(store) == []


def test_draft_synchronize_still_tracks_feedback(client: TestClient, store: Store) -> None:
    post(client, "pull_request", pr_event("synchronize", draft=True))
    assert [j["kind"] for j in jobs(store)] == ["feedback"]


def test_delivery_dedupe(client: TestClient, store: Store) -> None:
    assert post(client, "pull_request", pr_event(), delivery="same").status_code == 202
    r = post(client, "pull_request", pr_event(), delivery="same")
    assert r.status_code == 200 and r.json()["status"] == "duplicate"
    assert len(jobs(store)) == 1


def test_supersede_queued_review_on_new_push(client: TestClient, store: Store) -> None:
    post(client, "pull_request", pr_event(head="1" * 40), delivery="a")
    post(client, "pull_request", pr_event("synchronize", head="2" * 40), delivery="b")
    reviews = [j for j in jobs(store) if j["kind"] == "review"]
    assert [(j["head_sha"][0], j["status"]) for j in reviews] == [
        ("1", "superseded"),
        ("2", "queued"),
    ]


def comment_event(event: str, login: str, *, on_pr: bool = True) -> dict[str, Any]:
    comment = {
        "id": 55,
        "node_id": "C_55",
        "body": "this is wrong",
        "user": {"login": login},
        "in_reply_to_id": 1001,
        "path": "a.py",
        "line": 3,
    }
    p: dict[str, Any] = {
        "action": "created",
        "comment": comment,
        "repository": {"full_name": "o/r"},
        "installation": {"id": 7},
        "sender": {"login": login},
    }
    if event == "issue_comment":
        p["issue"] = {"number": 4, **({"pull_request": {}} if on_pr else {})}
    else:
        p["pull_request"] = pr_event(number=4)["pull_request"]
    return p


@pytest.mark.parametrize("event", ["pull_request_review_comment", "issue_comment"])
def test_comments_enqueue_feedback(client: TestClient, store: Store, event: str) -> None:
    assert post(client, event, comment_event(event, "dev")).status_code == 202
    [job] = jobs(store)
    assert (job["kind"], job["pr"]) == ("feedback", 4)
    assert job["payload"]["comment"]["id"] == 55
    assert job["payload"]["comment"]["body"] == "this is wrong"
    assert job["payload"]["event"] == event


def test_issue_comment_not_on_pr_ignored(client: TestClient, store: Store) -> None:
    r = post(client, "issue_comment", comment_event("issue_comment", "dev", on_pr=False))
    assert r.status_code == 200
    assert jobs(store) == []


@pytest.mark.parametrize("event", ["pull_request_review_comment", "issue_comment"])
def test_bot_own_comments_ignored(client: TestClient, store: Store, event: str) -> None:
    r = post(client, event, comment_event(event, "areview[bot]"))
    assert r.status_code == 200 and r.json()["status"] == "ignored"
    # Also when someone else's action carries our bot's comment.
    p = comment_event(event, "areview[bot]")
    p["sender"] = {"login": "dev"}
    assert post(client, event, p, delivery="d2").status_code == 200
    assert jobs(store) == []


def test_push_to_default_branch_enqueues_wiki_refresh(client: TestClient, store: Store) -> None:
    payload = {
        "ref": "refs/heads/main",
        "before": "a" * 40,
        "after": "c" * 40,
        "commits": [
            {"added": ["new.py"], "modified": ["x.py"], "removed": []},
            {"added": [], "modified": ["x.py"], "removed": ["old.py"]},
        ],
        "repository": {"full_name": "o/r", "default_branch": "main"},
        "installation": {"id": 7},
        "sender": {"login": "dev"},
    }
    assert post(client, "push", payload).status_code == 202
    [job] = jobs(store)
    assert job["kind"] == "wiki_refresh"
    assert job["payload"]["changed_paths"] == ["new.py", "old.py", "x.py"]
    payload["ref"] = "refs/heads/feature"
    assert post(client, "push", payload, delivery="d2").status_code == 200
    assert len(jobs(store)) == 1


def test_unknown_event_ignored(client: TestClient, store: Store) -> None:
    r = post(client, "ping", {"zen": "hi", "sender": {"login": "dev"}})
    assert r.status_code == 200 and r.json()["status"] == "ignored"
