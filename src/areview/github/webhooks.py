"""Webhook verification and routing (plan §6.1; spec §2.1, §2.2 step 1).

`verify_signature` checks `X-Hub-Signature-256` (HMAC-SHA256 over the raw
body, constant-time compare). `handle` dedupes by `X-GitHub-Delivery` and turns
an event into queued jobs:

    pull_request opened/reopened/ready_for_review/synchronize -> "review"
    pull_request synchronize (also)                           -> "feedback" (before/after)
    pull_request_review_comment, issue_comment on a PR        -> "feedback" (the comment)
    push to the default branch                                -> "wiki_refresh" (paths)

Everything in a payload is untrusted text: it is stored for later phases and
reaches a prompt only through `areview.context.untrusted.wrap` (D5).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from typing import Any

from areview.risk.breaker import StoreCounts
from areview.store import Store

REVIEW_ACTIONS = frozenset({"opened", "reopened", "ready_for_review", "synchronize"})
COMMENT_EVENTS = frozenset({"pull_request_review_comment", "issue_comment"})
_REVERT = re.compile(r"^This reverts commit [a-f0-9]{7,64}\.$", re.MULTILINE)


class SignatureError(Exception):
    pass


@dataclass
class WebhookResult:
    status: str  # "accepted" | "ignored" | "duplicate"
    reason: str = ""
    jobs: list[int] = field(default_factory=list)


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), header.encode())


def handle(
    store: Store,
    *,
    secret: str,
    event: str,
    delivery: str,
    signature: str | None,
    body: bytes,
    bot_login: str = "areview[bot]",
) -> WebhookResult:
    """Verify, dedupe, and route one delivery. Raises SignatureError on a bad signature."""
    if not verify_signature(secret, body, signature):
        raise SignatureError("bad or missing X-Hub-Signature-256")
    try:
        payload = json.loads(body)
    except ValueError:
        return WebhookResult("ignored", "body is not JSON")
    if not isinstance(payload, dict):
        return WebhookResult("ignored", "body is not a JSON object")
    with store.tx():
        return _route(store, event, delivery, payload, bot_login)


def _route(
    store: Store, event: str, delivery: str, payload: dict[str, Any], bot_login: str
) -> WebhookResult:
    # Dedupe only after the signature check so unsigned requests cannot burn delivery IDs.
    if delivery and store.seen_delivery(delivery, event):
        return WebhookResult("duplicate", f"delivery {delivery} already handled")
    if _login(payload.get("sender")) == bot_login:
        return WebhookResult("ignored", "event sent by our own bot")
    if event == "pull_request":
        return _pull_request(store, payload)
    if event in COMMENT_EVENTS:
        return _comment(store, event, payload, bot_login)
    if event == "pull_request_review":
        return _approval_event(store, payload)
    if event == "push":
        return _push(store, payload)
    return WebhookResult("ignored", f"event {event!r} not handled")


def _pull_request(store: Store, p: dict[str, Any]) -> WebhookResult:
    action = str(p.get("action", ""))
    pr = p.get("pull_request") or {}
    if action == "closed" and pr.get("merged"):
        StoreCounts(store).record(_repo(p), "merge", str(pr["number"]))
        return WebhookResult("accepted", "merged pull request recorded")
    if action not in REVIEW_ACTIONS:
        return WebhookResult("ignored", f"pull_request action {action!r} not handled")
    if pr.get("state") == "closed":
        return WebhookResult("ignored", "pull request is closed")
    repo = _repo(p)
    number = int(pr["number"])
    head = str(pr["head"]["sha"])
    base = str(pr["base"]["sha"])
    iid = _installation(p)
    jobs: list[int] = []
    if action == "synchronize":
        # Phase 5 reads which findings the new commits addressed, drafts included.
        jobs.append(
            store.enqueue(
                repo,
                number,
                head,
                base,
                installation_id=iid,
                kind="feedback",
                payload={
                    "event": "synchronize",
                    "before": p.get("before"),
                    "after": p.get("after"),
                },
            )
        )
    if pr.get("draft"):
        return WebhookResult("accepted" if jobs else "ignored", "draft: no review", jobs)
    jobs.append(
        store.enqueue(
            repo,
            number,
            head,
            base,
            installation_id=iid,
            kind="review",
            payload={
                "action": action,
                "title": pr.get("title") or "",
                "pr_body": pr.get("body") or "",
                "author": _login(pr.get("user")),
                "author_type": (pr.get("user") or {}).get("type", ""),
                "head_ref": pr["head"].get("ref", ""),
                "base_ref": pr["base"].get("ref", ""),
                "before": p.get("before"),
            },
        )
    )
    return WebhookResult("accepted", f"pull_request {action}", jobs)


def _approval_event(store: Store, p: dict[str, Any]) -> WebhookResult:
    pr = p.get("pull_request") or {}
    review = p.get("review") or {}
    action = p.get("action")
    if pr.get("state") != "open" or pr.get("draft"):
        return WebhookResult("ignored", "risk checks run on open, ready pull requests")
    if action != "dismissed" and (
        action != "submitted" or review.get("state") not in {"approved", "changes_requested"}
    ):
        return WebhookResult("ignored", "review does not change approvals")
    job = store.enqueue(
        _repo(p),
        int(pr["number"]),
        str(pr["head"]["sha"]),
        str(pr["base"]["sha"]),
        kind="risk",
        installation_id=_installation(p),
    )
    return WebhookResult("accepted", "approval state changed", [job])


def _comment(store: Store, event: str, p: dict[str, Any], bot_login: str) -> WebhookResult:
    comment = p.get("comment") or {}
    if _login(comment.get("user")) == bot_login:
        return WebhookResult("ignored", "comment by our own bot")
    if event == "issue_comment":
        issue = p.get("issue") or {}
        if "pull_request" not in issue:
            return WebhookResult("ignored", "issue comment not on a pull request")
        number, head, base = int(issue["number"]), "", ""
    else:
        pr = p.get("pull_request") or {}
        number = int(pr["number"])
        head = str((pr.get("head") or {}).get("sha", ""))
        base = str((pr.get("base") or {}).get("sha", ""))
    job = store.enqueue(
        _repo(p),
        number,
        head,
        base,
        installation_id=_installation(p),
        kind="feedback",
        payload={
            "event": event,
            "action": p.get("action"),
            "comment": {
                "id": comment.get("id"),
                "node_id": comment.get("node_id"),
                "body": comment.get("body") or "",
                "user": _login(comment.get("user")),
                "in_reply_to_id": comment.get("in_reply_to_id"),
                "path": comment.get("path"),
                "line": comment.get("line"),
                "created_at": comment.get("created_at"),
            },
        },
    )
    return WebhookResult("accepted", f"{event} {p.get('action')}", [job])


def _push(store: Store, p: dict[str, Any]) -> WebhookResult:
    repository = p.get("repository") or {}
    default = repository.get("default_branch")
    if not default or p.get("ref") != f"refs/heads/{default}":
        return WebhookResult("ignored", "push not to the default branch")
    if p.get("deleted"):
        return WebhookResult("ignored", "branch deleted")
    repo = _repo(p)
    paths: set[str] = set()
    for commit in p.get("commits") or []:
        for key in ("added", "modified", "removed"):
            paths.update(commit.get(key) or [])
        if commit.get("id") and _REVERT.search(str(commit.get("message") or "")):
            StoreCounts(store).record(repo, "revert", str(commit["id"]))
    job = store.enqueue(
        repo,
        0,
        str(p.get("after", "")),
        str(p.get("before", "")),
        installation_id=_installation(p),
        kind="wiki_refresh",
        payload={"ref": p.get("ref"), "changed_paths": sorted(paths)},
    )
    return WebhookResult("accepted", "push to default branch", [job])


def _repo(p: dict[str, Any]) -> str:
    return str(p["repository"]["full_name"])


def _installation(p: dict[str, Any]) -> int | None:
    inst = p.get("installation") or {}
    return int(inst["id"]) if "id" in inst else None


def _login(user: Any) -> str:
    return str(user.get("login", "")) if isinstance(user, dict) else ""
