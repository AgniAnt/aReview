# Experiment variants

Model names come from the environment (`AREVIEW_CHEAP_MODEL`,
`AREVIEW_FRONTIER_MODEL`, `AREVIEW_BASE_URL`, `AREVIEW_API_KEY`) unless a variant sets
them. The first `--variant` is the baseline.

```sh
# Synthetic records (development only; never headline numbers)
uv run areview dataset make-seeds --out eval/seeds

# Wiki on vs off (Q21): one base-commit wiki per record, then A/B
uv run areview experiments prepare-wiki --dataset eval/seeds/dataset.jsonl \
    --wiki-db runs/wiki-ab/wiki.db --out runs/wiki-ab/dataset.jsonl
uv run areview experiments compare --dataset runs/wiki-ab/dataset.jsonl \
    --variant eval/variants/agent.toml --variant eval/variants/agent-wiki.toml \
    --wiki-db runs/wiki-ab/wiki.db --runs 3 --out runs/wiki-ab/result

# Verifier panel (Q16) and effort sweep (Q19)
uv run areview experiments compare --dataset eval/seeds/dataset.jsonl \
    --variant eval/variants/agent.toml --variant eval/variants/panel.toml --runs 3
uv run areview experiments sweep --dataset eval/seeds/dataset.jsonl \
    --variant eval/variants/agent.toml --split all --runs 3

# Verifier inversion (D12): copy inversion.toml, set the other family's model name
uv run areview experiments compare --dataset <records with author signals> \
    --variant eval/variants/agent.toml --variant my-inversion.toml --author-family openai

# Specialised review profiles (Q14), on vs off
uv run areview experiments compare --dataset eval/seeds/dataset.jsonl \
    --variant eval/variants/agent.toml --variant eval/variants/agent-profiles.toml --runs 3

# Refusal smoke test (Q20): run on every model update, and with every profile you enable
uv run areview experiments refusal-smoke --variant eval/variants/agent-profiles.toml
uv run areview experiments refusal-smoke --variant eval/variants/agent.toml
```
