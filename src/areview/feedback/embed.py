"""Text embeddings for the comment filter (D4).

`OpenAIEmbedder` calls an OpenAI-compatible `/v1/embeddings` endpoint through
the openai SDK. `HashingEmbedder` needs no service: a normalised bag of hashed
tokens, good enough for offline use, tests, and near-duplicate comments.

Environment (CLI and `[feedback]` config override):

    AREVIEW_EMBED_MODEL      embedding model; unset -> HashingEmbedder
    AREVIEW_EMBED_BASE_URL   else AREVIEW_BASE_URL, else the SDK's OPENAI_BASE_URL
    AREVIEW_EMBED_API_KEY    else AREVIEW_API_KEY, else the SDK's OPENAI_API_KEY
"""

from __future__ import annotations

import hashlib
import math
import os
import re
from typing import Any, Protocol

import openai

from areview.feedback import FeedbackConfig

_TOKEN = re.compile(r"[a-z0-9_]+")


class Embedder(Protocol):
    name: str  # stored with each vector; a different name forces re-embedding

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class HashingEmbedder:
    def __init__(self, dims: int = 1024) -> None:
        self.dims = dims
        self.name = f"hashing-{dims}"

    def embed(self, texts: list[str]) -> list[list[float]]:
        return [self._one(t) for t in texts]

    def _one(self, text: str) -> list[float]:
        vec = [0.0] * self.dims
        tokens = _TOKEN.findall(text.lower())
        for tok in tokens + [f"{a} {b}" for a, b in zip(tokens, tokens[1:], strict=False)]:
            h = int.from_bytes(hashlib.blake2b(tok.encode(), digest_size=8).digest(), "big")
            vec[h % self.dims] += -1.0 if (h >> 63) & 1 else 1.0
        return _normalise(vec)


class OpenAIEmbedder:
    def __init__(
        self,
        model: str,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        client: Any | None = None,
        batch: int = 64,
    ) -> None:
        self.model = model
        self.name = f"openai:{model}"
        self.batch = batch
        self.client = client or openai.OpenAI(
            base_url=base_url, api_key=api_key, timeout=60, max_retries=2
        )

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch):
            resp = self.client.embeddings.create(model=self.model, input=texts[i : i + self.batch])
            data = sorted(resp.data, key=lambda d: d.index)
            out.extend(_normalise([float(x) for x in d.embedding]) for d in data)
        return out


def make_embedder(cfg: FeedbackConfig | None = None) -> Embedder:
    cfg = cfg or FeedbackConfig()
    env = os.environ
    model = cfg.embed_model or env.get("AREVIEW_EMBED_MODEL")
    if not model:
        return HashingEmbedder()
    return OpenAIEmbedder(
        model,
        base_url=cfg.embed_base_url
        or env.get("AREVIEW_EMBED_BASE_URL")
        or env.get("AREVIEW_BASE_URL")
        or None,
        api_key=cfg.embed_api_key
        or env.get("AREVIEW_EMBED_API_KEY")
        or env.get("AREVIEW_API_KEY")
        or None,
    )


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        raise ValueError("vectors have different dimensions")
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _normalise(vec: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in vec))
    return [x / n for x in vec] if n else vec
