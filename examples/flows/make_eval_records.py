"""Write labelled eval records for the functional regression categories (plan §8).

    uv run python examples/flows/make_eval_records.py --out eval/seeds-flows
    uv run areview eval --dataset eval/seeds-flows/dataset.jsonl --split all --tester

Builds one Git repository from the example app with a planted sign-in regression, a
planted checkout regression, and a clean change. These are synthetic: use them to check
the pipeline, never for headline numbers.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from verify_browser import EXAMPLE, REGRESSIONS, change, git

from areview.evaluation.dataset import DatasetRecord, KnownBug

CLEAN = ("app/server.py", '"""A tiny stdlib app', '"""A small stdlib app')


def build(out: Path) -> list[DatasetRecord]:
    repo = out / "app"
    shutil.copytree(EXAMPLE, repo, ignore=shutil.ignore_patterns("__pycache__"))
    git(repo, "init", "--quiet", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "--quiet", "-m", "base")
    base = git(repo, "rev-parse", "HEAD")
    records = []
    rows = [("flow-signin", REGRESSIONS[0], "test"), ("flow-checkout", REGRESSIONS[1], "train")]
    for name, (why, path, old, new, _, category), split in rows:
        line = next(
            n for n, text in enumerate((EXAMPLE / path).read_text().splitlines(), 1) if old in text
        )
        head = change(repo, base, path, old, new)
        git(repo, "branch", name, head)
        records.append(
            DatasetRecord(
                pr_id=f"seed/{name}",
                repo=str(repo.resolve()),
                base_ref=base,
                head_ref=head,
                known_bugs=[KnownBug(path, str(line), category)],
                split=split,
                reason=why,
                audited=True,
            )
        )
    head = change(repo, base, *CLEAN)
    git(repo, "branch", "flow-clean", head)
    records.append(
        DatasetRecord(
            pr_id="seed/flow-clean",
            repo=str(repo.resolve()),
            base_ref=base,
            head_ref=head,
            known_bugs=[],
            split="test",
            reason="Known-clean change that still selects both flows.",
            audited=True,
        )
    )
    (out / "dataset.jsonl").write_text("".join(json.dumps(r.to_dict()) + "\n" for r in records))
    return records


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--out", type=Path, required=True, help="an empty or new directory")
    args = parser.parse_args()
    if args.out.exists() and any(args.out.iterdir()):
        print(f"{args.out} is not empty; choose an empty directory", file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    print(f"wrote {len(build(args.out))} records to {args.out / 'dataset.jsonl'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
