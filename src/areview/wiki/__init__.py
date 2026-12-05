"""Living wiki and external context for the review agent (plan §9; spec §2.3, §2.4).

- `store`: wiki entries keyed by (repo, path, symbol) plus recorded bugs, reverts, and
  incidents, in the shared `Store`.
- `crawl`: full crawl at a commit and incremental refresh of changed paths.
- `incidents`: ingest confirmed revert/fix labels and incident records; derive gotchas.
- `tools`: read-only `ToolSpec`s and the gotchas context block for `ReviewOptions`.
- `tickets`, `mcp_client`: linked-issue text and allow-listed MCP tools, read-only.
- `refresh`: the `wiki_refresh` job worker and the scheduled full crawl.

Everything returned to a model is wrapped as untrusted (D5).
"""

from dataclasses import dataclass, field
from typing import Any

from areview import config
from areview.wiki.crawl import CrawlConfig
from areview.wiki.mcp_client import MCPServerConfig, load_servers


@dataclass(frozen=True)
class WikiConfig:
    enabled: bool = False
    tickets: bool = False
    use_model: bool = False
    crawl: CrawlConfig = field(default_factory=CrawlConfig)
    mcp: list[MCPServerConfig] = field(default_factory=list)


def load_wiki_config(cfg: dict[str, Any]) -> WikiConfig:
    raw = dict(cfg.get("wiki", {}))
    crawl = config.section(raw, "crawl", CrawlConfig)
    mcp = load_servers(raw.pop("mcp", []))
    return config.section({"wiki": {**raw, "crawl": crawl, "mcp": mcp}}, "wiki", WikiConfig)
