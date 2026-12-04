"""Asynchronous OpenAI Batch purpose summaries for an already-indexed commit."""

from __future__ import annotations

import json
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING, Any, Final

from areview.impact.git import Repo
from areview.wiki.crawl import (
    SNIPPET_LINES,
    SYSTEM,
    TERMINAL,
    CrawlConfig,
    purpose_answers,
    purpose_prompt,
)
from areview.wiki.model import WikiEntry
from areview.wiki.store import BatchManifest, WikiStore

if TYPE_CHECKING:
    from openai import OpenAI

ENDPOINT: Final = "/v1/chat/completions"


@dataclass(frozen=True)
class BatchSubmission:
    batch_id: str | None
    requests: int
    symbols: int


@dataclass(frozen=True)
class BatchApply:
    status: str
    requested: int
    returned: int = 0
    applied: int = 0


def submit(
    wiki: WikiStore,
    client: OpenAI,
    repo: Repo,
    name: str,
    ref: str,
    model: str,
    cfg: CrawlConfig,
) -> BatchSubmission:
    sha = repo.resolve(ref)
    size = max(cfg.batch_size, 1)
    limit = min(max(cfg.max_model_calls, 0), 50_000) * size
    entries = wiki.unsummarized(name, sha, limit)
    manifest = BatchManifest(name, sha, {})
    lines: list[bytes] = []
    for batch in batched(entries, size):
        items = [(entry, _snippet(repo, sha, entry, cfg.max_snippet_chars)) for entry in batch]
        request_id = f"wiki-{len(lines)}"
        manifest.requests[request_id] = [entry.purpose_key for entry in batch]
        lines.append(json.dumps(_request(request_id, model, purpose_prompt(items))).encode())
    if not lines:
        return BatchSubmission(None, 0, 0)
    if sum(len(line) + 1 for line in lines) > 200_000_000:
        raise ValueError("wiki batch input exceeds OpenAI's 200 MB file limit")

    uploaded = client.files.create(file=("wiki.jsonl", b"\n".join(lines) + b"\n"), purpose="batch")
    batch_ref = client.batches.create(
        input_file_id=uploaded.id,
        endpoint=ENDPOINT,
        completion_window="24h",
        metadata={"source": "areview-wiki"},
    )
    wiki.save_batch(batch_ref.id, manifest)
    return BatchSubmission(batch_ref.id, len(lines), len(entries))


def apply(wiki: WikiStore, client: OpenAI, batch_id: str) -> BatchApply:
    manifest = wiki.batch(batch_id)
    if manifest is None:
        raise ValueError(f"wiki batch {batch_id} is not recorded in this database")
    requested = sum(len(keys) for keys in manifest.requests.values())
    batch_ref = client.batches.retrieve(batch_id)
    if batch_ref.status != "completed" or not batch_ref.output_file_id:
        return BatchApply(batch_ref.status, requested)

    purposes: dict[str, str] = {}
    content = client.files.content(batch_ref.output_file_id).text
    for line in content.splitlines():
        if line.strip():
            purposes.update(_read_results(line, manifest))
    return BatchApply(
        batch_ref.status, requested, len(purposes), wiki.apply_purposes(manifest, purposes)
    )


def _snippet(repo: Repo, sha: str, entry: WikiEntry, max_chars: int) -> str:
    lines = (repo.show(sha, entry.path) or "").splitlines()
    start = max(entry.start_line - 1, 0)
    return "\n".join(lines[start : min(entry.end_line, start + SNIPPET_LINES)])[:max_chars]


def _request(request_id: str, model: str, user: str) -> dict[str, Any]:
    tool = {
        "name": TERMINAL.name,
        "description": TERMINAL.description,
        "parameters": TERMINAL.parameters,
        "strict": True,
    }
    return {
        "custom_id": request_id,
        "method": "POST",
        "url": ENDPOINT,
        "body": {
            "model": model,
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}],
            "tools": [{"type": "function", "function": tool}],
            "tool_choice": {"type": "function", "function": {"name": TERMINAL.name}},
        },
    }


def _read_results(line: str, manifest: BatchManifest) -> dict[str, str]:
    try:
        row = json.loads(line)
        keys = manifest.requests.get(row["custom_id"])
        response = row["response"]
        if not keys or response["status_code"] != 200:
            return {}
        msg = response["body"]["choices"][0]["message"]
        if msg.get("refusal"):
            return {}
        for call in msg.get("tool_calls") or []:
            function = call["function"]
            if function["name"] == TERMINAL.name:
                out = json.loads(function["arguments"])
                return purpose_answers(out, set(keys)) if isinstance(out, dict) else {}
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        pass  # a failed individual request leaves those symbols on their fallback purpose
    return {}
