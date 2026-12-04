"""Synthetic seed cases (plan §4.1, source 1).

Small repos with one planted bug each, or none for known-clean cases. They are
for developing the harness and the reviewer, never for headline numbers.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from areview.evaluation.dataset import DatasetRecord, KnownBug


@dataclass(frozen=True)
class Seed:
    name: str
    base: dict[str, str]
    head: dict[str, str]  # files to write at head; value "" deletes the file
    known_bugs: list[KnownBug] = field(default_factory=list)
    split: str = "train"
    reason: str = ""


CHECKOUT = """\
from calculator import calculate_discount


def apply_promo(cart_total, promo):
    return calculate_discount(cart_total, promo.percent)
"""

SEEDS: list[Seed] = [
    Seed(
        name="contract-added-param",
        base={
            "calculator.py": (
                "\n\n\n\ndef calculate_discount(price, discount_percent):\n"
                "    return price * (1 - discount_percent / 100)\n"
            ),
            "checkout.py": CHECKOUT,
        },
        head={
            "calculator.py": (
                "\n\n\n\ndef calculate_discount(price, discount_percent, min_purchase):\n"
                "    if price < min_purchase:\n"
                "        return price\n"
                "    return price * (1 - discount_percent / 100)\n"
            ),
        },
        known_bugs=[KnownBug("calculator.py", "5", "contract-mismatch")],
        split="test",
        reason="Spec §4.1 example: required parameter added, caller outside the diff.",
    ),
    Seed(
        name="removed-function-still-called",
        base={
            "util.py": "def slugify(s):\n    return s.lower().replace(' ', '-')\n\n\ndef keep():\n    return 1\n",
            "views.py": "from util import slugify\n\n\ndef page_url(title):\n    return '/p/' + slugify(title)\n",
        },
        head={"util.py": "def keep():\n    return 1\n"},
        known_bugs=[KnownBug("util.py", "1-2", "missing-caller-update")],
        split="train",
        reason="Function deleted while a caller in another module still imports it.",
    ),
    Seed(
        name="method-renamed-keyword",
        base={
            "store.py": (
                "class Store:\n"
                "    def get(self, key, default=None):\n"
                "        return self.data.get(key, default)\n"
                "\n"
                "    def get_or_zero(self, key):\n"
                "        return self.get(key, default=0)\n"
            ),
        },
        head={
            "store.py": (
                "class Store:\n"
                "    def get(self, key, fallback=None):\n"
                "        return self.data.get(key, fallback)\n"
                "\n"
                "    def get_or_zero(self, key):\n"
                "        return self.get(key, default=0)\n"
            ),
        },
        known_bugs=[KnownBug("store.py", "2", "contract-mismatch")],
        split="test",
        reason="Keyword renamed; a self.method caller still passes the old keyword.",
    ),
    Seed(
        name="clean-param-with-default",
        base={
            "calculator.py": "def total(items):\n    return sum(items)\n",
            "use.py": "from calculator import total\n\nX = total([1, 2])\n",
        },
        head={"calculator.py": "def total(items, tax=0):\n    return sum(items) * (1 + tax)\n"},
        known_bugs=[],
        split="train",
        reason="Known-clean: new parameter has a default, so callers still bind.",
    ),
    Seed(
        name="clean-callers-updated",
        base={
            "fmt.py": "def money(amount):\n    return f'${amount:.2f}'\n",
            "report.py": "from fmt import money\n\n\ndef line(a):\n    return money(a)\n",
        },
        head={
            "fmt.py": "def money(amount, currency):\n    return f'{currency}{amount:.2f}'\n",
            "report.py": "from fmt import money\n\n\ndef line(a):\n    return money(a, '$')\n",
        },
        known_bugs=[],
        split="test",
        reason="Known-clean: required parameter added and every caller updated in the same PR.",
    ),
    Seed(
        name="unhandled-env-parse",
        base={"config.py": "import os\n\n\ndef port():\n    return 8080\n"},
        head={"config.py": ("import os\n\n\ndef port():\n    return int(os.environ['PORT'])\n")},
        known_bugs=[KnownBug("config.py", "5", "unhandled-error-path")],
        split="train",
        reason="Model-only bug: KeyError/ValueError when PORT is unset or not numeric. "
        "The deterministic reviewer cannot find it.",
    ),
]


def _git(cwd: Path, *args: str) -> str:
    env = {
        "GIT_AUTHOR_NAME": "seed",
        "GIT_AUTHOR_EMAIL": "seed@example.invalid",
        "GIT_COMMITTER_NAME": "seed",
        "GIT_COMMITTER_EMAIL": "seed@example.invalid",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "HOME": str(cwd),
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = root / rel
        if content == "" and p.exists():
            p.unlink()
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)


def build_seed(seed: Seed, root: Path) -> DatasetRecord:
    repo = root / seed.name
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q", "-b", "main")
    _write(repo, seed.base)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    _write(repo, seed.head)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "head")
    head = _git(repo, "rev-parse", "HEAD")
    return DatasetRecord(
        pr_id=f"seed/{seed.name}",
        repo=str(repo),
        base_ref=base,
        head_ref=head,
        known_bugs=list(seed.known_bugs),
        split=seed.split,
        source="synthetic",
        reason=seed.reason,
        audited=True,
    )


def build_all(root: Path) -> list[DatasetRecord]:
    root.mkdir(parents=True, exist_ok=True)
    records = [build_seed(s, root) for s in SEEDS]
    (root / "dataset.jsonl").write_text("".join(json.dumps(r.to_dict()) + "\n" for r in records))
    return records
