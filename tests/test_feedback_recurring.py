from __future__ import annotations

from areview.feedback.recurring import find_groups, normalise_summary, proposals_markdown
from areview.schema.bugs import BugCategory
from areview.store import Store
from tests.test_feedback_support import REPO, bug, post


def test_normalise_summary_drops_identifiers_and_numbers() -> None:
    a = normalise_summary("`load_user` returns None on line 42 and 'name' is read")
    b = normalise_summary('`get_order` returns None on line 7 and "id" is read')
    assert a == b


def _seed(
    store: Store, prs: list[int], summary: str, cat: BugCategory, outcome: str | None
) -> None:
    for pr in prs:
        post(store, bug(file=f"f{pr}.py", summary=summary, category=cat), pr=pr, outcome=outcome)


def test_proposes_groups_seen_on_three_prs() -> None:
    store = Store(":memory:")
    _seed(store, [1, 2], "`a` is not awaited", BugCategory.UNHANDLED_ERROR_PATH, None)
    _seed(store, [3], "`b` is not awaited", BugCategory.UNHANDLED_ERROR_PATH, "fixed")
    _seed(store, [4, 5, 6], "Token expiry `x` compared in ms", BugCategory.SECURITY, None)
    _seed(store, [7, 8], "Rare thing happens", BugCategory.LOGIC_ERROR, None)  # only 2 PRs
    _seed(store, [9, 10, 11], "Noisy pattern", BugCategory.LOGIC_ERROR, "wrong")  # rejected
    post(
        store,
        bug(summary="`c` is not awaited", category=BugCategory.UNHANDLED_ERROR_PATH),
        pr=12,
        posted=False,
    )  # never posted
    groups = find_groups(store, REPO)
    assert [(g.category, g.prs) for g in groups] == [
        (BugCategory.SECURITY, [4, 5, 6]),
        (BugCategory.UNHANDLED_ERROR_PATH, [1, 2, 3]),
    ]
    md = proposals_markdown(REPO, groups)
    assert md.startswith(f"# Recurring findings in {REPO}")
    assert "Proposed: lint rule" in md and "Proposed: review.md gotcha" in md
    assert "#1, #2, #3" in md and "fixed 1, unlabelled 2" in md
    assert "Noisy pattern" not in md and "Rare thing" not in md


def test_no_groups_message_and_window() -> None:
    store = Store(":memory:")
    _seed(store, [1, 2, 3], "Same bug", BugCategory.LOGIC_ERROR, None)
    assert find_groups(store, REPO, now=10**12) == []  # all older than the window
    assert "No finding recurred" in proposals_markdown(REPO, [])
