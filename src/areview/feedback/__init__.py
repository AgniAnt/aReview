"""Phase 5 feedback loop (plan §7; spec §9, D4, D9).

- `addressed`: diff-based "addressed" detection for posted findings.
- `outcomes`: fixed / wrong / intentional / doesnt_matter labels from replies and reactions.
- `embed`, `filter`: per-repo comment filter against findings developers rejected.
- `metrics`, `recurring`: weekly measurement and recurring-finding proposals.
- `evaluate`: human shadow labels and the filter's holdout measurement.
- `processor`: worker for `feedback` jobs; `cli`: `areview feedback ...`.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class FeedbackConfig:
    """The `[feedback]` table of `areview.toml` (all keys optional)."""

    filter_enabled: bool = False  # opt in after `feedback holdout` shows a gain
    filter_threshold: float = 0.86  # cosine similarity counted as "similar" (Q31)
    filter_min_similar: int = 3  # drop when similar to at least this many rejected findings
    min_labelled: int = 20  # cold start: filter off until the repo has this many labels
    use_model_labeller: bool = True  # cheap-model fallback for replies the rules don't settle
    embed_model: str | None = None  # else AREVIEW_EMBED_MODEL; unset -> HashingEmbedder
    embed_base_url: str | None = None  # else AREVIEW_EMBED_BASE_URL / AREVIEW_BASE_URL
    embed_api_key: str | None = None  # set via embed_api_key_env = "VAR"
