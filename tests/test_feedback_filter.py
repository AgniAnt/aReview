from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from areview.feedback import FeedbackConfig
from areview.feedback.embed import HashingEmbedder, OpenAIEmbedder, cosine, make_embedder
from areview.feedback.filter import drops_for, index_repo, make_filter
from areview.schema.bugs import Bug, BugCategory
from areview.store import Store
from tests.test_feedback_support import REPO, bug, post

ON = FeedbackConfig(filter_enabled=True)

SUMMARY = "Missing None check before dereferencing the result of get_user"


def similar(i: int) -> Bug:
    return bug(
        file="profile.py",
        summary=SUMMARY,
        comment=f"profile.py:{i} reads user.name when get_user() returns None for a deleted "
        "account; test_profile_deleted crashes.",
    )


def unrelated(i: int) -> Bug:
    topics = [
        "Off-by-one in pagination loop skips the last page of results",
        "Retry loop never sleeps so the rate limiter bans the client",
        "Currency rounding uses float and loses cents on refunds",
        "Cache key ignores tenant id so tenants read each other's data",
        "Timeout is in milliseconds but the client expects seconds",
    ]
    return bug(
        file=f"m{i}.py",
        summary=topics[i % len(topics)],
        comment=f"m{i}.py:{i} variant {i} breaks test_case_{i} in module {i}.",
        category=BugCategory.DATA_INTEGRITY,
    )


def seed(store: Store, wrong: int, fixed: int, total: int = 20, pr: int = 1) -> list[int]:
    rows = [post(store, similar(100 + i), pr=pr, outcome="wrong") for i in range(wrong)]
    rows += [post(store, similar(200 + i), pr=pr, outcome="fixed") for i in range(fixed)]
    for i in range(max(total - wrong - fixed, 0)):
        post(store, unrelated(i), pr=pr, outcome="intentional")
    return rows


def test_embedder_basics() -> None:
    e = HashingEmbedder()
    a, b, c = e.embed([similar(1).comment, similar(2).comment, unrelated(0).comment])
    assert cosine(a, a) > 0.999
    assert cosine(a, b) > cosine(a, c)
    assert e.embed(["same text"]) == e.embed(["same text"])  # deterministic across calls


def test_drops_bug_similar_to_three_rejected_and_records_why() -> None:
    store = Store(":memory:")
    rejected_rows = seed(store, wrong=2, fixed=0)
    rejected_rows.append(post(store, similar(150), outcome="doesnt_matter"))
    filt = make_filter(store, HashingEmbedder(), ON)
    keep = unrelated(3)
    assert filt(REPO, [similar(7), keep]) == [keep]
    drops = drops_for(store, REPO)
    assert len(drops) == 1
    assert drops[0]["bug"]["summary"] == SUMMARY
    assert sorted(m["finding_row"] for m in drops[0]["rejected"]) == sorted(rejected_rows)
    assert all(m["score"] >= 0.86 for m in drops[0]["rejected"])


def test_keeps_bug_with_fewer_than_three_rejected() -> None:
    store = Store(":memory:")
    seed(store, wrong=2, fixed=0)
    assert make_filter(store, HashingEmbedder(), ON)(REPO, [similar(7)]) == [similar(7)]


def test_keeps_bug_when_as_similar_to_fixed_ones() -> None:
    store = Store(":memory:")
    seed(store, wrong=3, fixed=3)
    filt = make_filter(store, HashingEmbedder(), ON)
    [d] = filt.evaluate(REPO, [similar(7)])
    assert not d.drop and len(d.rejected) == 3 and len(d.fixed) == 3  # tie keeps
    store2 = Store(":memory:")
    seed(store2, wrong=4, fixed=3)
    assert make_filter(store2, HashingEmbedder(), ON)(REPO, [similar(7)]) == []


def test_cold_start_disables_filter() -> None:
    store = Store(":memory:")
    seed(store, wrong=3, fixed=0, total=19)
    filt = make_filter(store, HashingEmbedder(), ON)
    [d] = filt.evaluate(REPO, [similar(7)])
    assert not d.drop and d.reason.startswith("cold start: 19/20")
    post(store, unrelated(9), outcome="intentional")
    assert filt(REPO, [similar(7)]) == []


def test_other_repos_and_threshold_are_respected() -> None:
    store = Store(":memory:")
    for i in range(3):
        post(store, similar(100 + i), repo="other/repo", outcome="wrong")
    seed(store, wrong=0, fixed=0)
    assert make_filter(store, HashingEmbedder(), ON)(REPO, [similar(7)]) == [similar(7)]
    store2 = Store(":memory:")
    seed(store2, wrong=3, fixed=0)
    strict = FeedbackConfig(filter_enabled=True, filter_threshold=0.99)
    assert make_filter(store2, HashingEmbedder(), strict)(REPO, [similar(7)]) == [similar(7)]
    off = FeedbackConfig(filter_enabled=False)
    assert make_filter(store2, HashingEmbedder(), off)(REPO, [similar(7)]) == [similar(7)]


def test_relabel_takes_effect_without_reembedding() -> None:
    store = Store(":memory:")
    rows = seed(store, wrong=3, fixed=0)
    e = HashingEmbedder()
    assert index_repo(store, e, REPO) == 3
    assert index_repo(store, e, REPO) == 0
    store.update_finding(rows[0], outcome="intentional", outcome_source="human")
    assert make_filter(store, e, ON)(REPO, [similar(7)]) == [similar(7)]
    assert drops_for(store, REPO) == []


def test_openai_embedder_uses_embeddings_endpoint() -> None:
    calls: list[dict[str, Any]] = []

    def create(**kw: Any) -> SimpleNamespace:
        calls.append(kw)
        data = [
            SimpleNamespace(index=i, embedding=[3.0, 4.0])
            for i in reversed(range(len(kw["input"])))
        ]
        return SimpleNamespace(data=data)

    client = SimpleNamespace(embeddings=SimpleNamespace(create=create))
    e = OpenAIEmbedder("emb-1", client=client, batch=2)
    out = e.embed(["a", "b", "c"])
    assert [c["model"] for c in calls] == ["emb-1", "emb-1"]
    assert [c["input"] for c in calls] == [["a", "b"], ["c"]]
    assert out == [[0.6, 0.8]] * 3 and e.name == "openai:emb-1"


def test_make_embedder_defaults_to_hashing(monkeypatch: Any) -> None:
    monkeypatch.delenv("AREVIEW_EMBED_MODEL", raising=False)
    assert isinstance(make_embedder(), HashingEmbedder)
    monkeypatch.setenv("AREVIEW_EMBED_MODEL", "emb-x")
    monkeypatch.setenv("AREVIEW_EMBED_API_KEY", "k")
    e = make_embedder()
    assert isinstance(e, OpenAIEmbedder) and e.model == "emb-x"
