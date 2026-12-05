"""Read-only MCP context tools (spec §2.3: docs and tickets over MCP).

Config (`[[wiki.mcp]]` tables in `areview.toml`):

    [[wiki.mcp]]
    name = "docs"
    command = "uvx"                     # stdio server ...
    args = ["my-docs-mcp"]
    # url = "https://mcp.example/mcp"   # ... or a Streamable HTTP endpoint
    allow = ["search_docs", "get_page"] # only these tools are ever exposed
    timeout = 20
    max_chars = 8000

Only allow-listed tools are exposed; anything else the server offers is never
shown to the model. Tools marked as state-changing are rejected. The operator
must use read-only credentials and verify the selected tools are read-only.
Each exposed tool becomes a `ToolSpec` named `mcp_<server>_<tool>`
whose handler opens a session, calls the tool, and returns its text wrapped as
untrusted (D5), size-capped, under a timeout. Errors come back as tool text so
the agent can carry on; a context source never fails a review.

A session is opened per call: simple and stateless, at the cost of process
start-up for stdio servers. Uses the optional `mcp` extra (mcp>=2, where
`mcp.Client` wraps `ClientSession` and the stdio transport).
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from areview.context.untrusted import wrap
from areview.llm.base import ToolSpec

if TYPE_CHECKING:
    from mcp import Client

MAX_DESCRIPTION = 400
_NAME_OK = re.compile(r"[^A-Za-z0-9_-]")


@dataclass(frozen=True)
class MCPServerConfig:
    name: str
    allow: tuple[str, ...]
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] | None = None
    url: str | None = None
    timeout: float = 20.0
    max_chars: int = 8000

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> MCPServerConfig:
        known = {"name", "allow", "command", "args", "env", "url", "timeout", "max_chars"}
        unknown = set(d) - known
        if unknown:
            raise ValueError(f"[[wiki.mcp]] has unknown keys: {sorted(unknown)}")
        cfg = cls(
            name=str(d["name"]),
            allow=tuple(str(t) for t in d.get("allow", [])),
            command=d.get("command"),
            args=tuple(str(a) for a in d.get("args", [])),
            env=dict(d["env"]) if d.get("env") else None,
            url=d.get("url"),
            timeout=float(d.get("timeout", 20.0)),
            max_chars=int(d.get("max_chars", 8000)),
        )
        if bool(cfg.command) == bool(cfg.url):
            raise ValueError(f"MCP server '{cfg.name}': set exactly one of command or url")
        if cfg.timeout <= 0 or cfg.max_chars <= 0:
            raise ValueError(f"MCP server '{cfg.name}': timeout and max_chars must be positive")
        return cfg


def load_servers(raw: list[dict[str, Any]]) -> list[MCPServerConfig]:
    return [MCPServerConfig.from_dict(d) for d in raw]


@dataclass
class MCPContext:
    servers: list[MCPServerConfig]
    problems: list[str] = field(default_factory=list)

    def tools(self) -> list[ToolSpec]:
        """Discover allow-listed tools on every server. Unreachable servers and allow-listed
        tools the server does not offer are recorded in `problems`, not raised."""
        specs: list[ToolSpec] = []
        names: set[str] = set()
        for cfg in self.servers:
            if not cfg.allow:
                continue
            try:
                listed = _run(lambda cfg=cfg: _list_tools(cfg), cfg.timeout)  # type: ignore[misc]
            except Exception as e:  # noqa: BLE001 - any transport failure means "no tools"
                self.problems.append(f"{cfg.name}: cannot list tools ({type(e).__name__})")
                continue
            by_name = {t["name"]: t for t in listed}
            for tool_name in cfg.allow:
                t = by_name.get(tool_name)
                if t is None:
                    self.problems.append(f"{cfg.name}: allow-listed tool '{tool_name}' not offered")
                    continue
                if t.get("mutating"):
                    self.problems.append(
                        f"{cfg.name}: tool '{tool_name}' is marked as state-changing"
                    )
                    continue
                spec = _spec(cfg, t)
                if spec.name in names:
                    self.problems.append(f"{cfg.name}: duplicate review tool name '{spec.name}'")
                    continue
                names.add(spec.name)
                specs.append(spec)
        return specs


def _spec(cfg: MCPServerConfig, tool: dict[str, Any]) -> ToolSpec:
    name = _NAME_OK.sub("_", f"mcp_{cfg.name}_{tool['name']}")[:64]
    schema = tool.get("input_schema") or {"type": "object", "properties": {}}
    properties = set(schema.get("properties", {}))
    optional = properties - set(schema.get("required", []))
    desc = " ".join(str(tool.get("description") or "").split())[:MAX_DESCRIPTION]
    source = f"mcp:{cfg.name}/{tool['name']}"

    def handler(args: dict[str, Any]) -> str:
        clean = {
            k: v for k, v in args.items() if k in properties and not (v is None and k in optional)
        }
        try:
            text = _run(lambda: _call(cfg, tool["name"], clean), cfg.timeout)
        except TimeoutError:
            return f"error: {source} timed out after {cfg.timeout:g}s"
        except Exception as e:  # noqa: BLE001 - surfaced to the agent as tool output
            return f"error: {source} failed ({type(e).__name__})"
        if len(text) > cfg.max_chars:
            text = text[: cfg.max_chars] + f"\n... ({len(text) - cfg.max_chars} more chars)"
        return wrap(source, text)

    return ToolSpec(
        name,
        f"Read-only external context from MCP server '{cfg.name}'. "
        + wrap("MCP tool description", desc),
        strict_schema(schema),
        handler,
    )


# --- MCP calls ----------------------------------------------------------------


def _client(cfg: MCPServerConfig) -> Client:
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    if cfg.url:
        return Client(cfg.url, read_timeout_seconds=cfg.timeout)
    assert cfg.command is not None
    params = StdioServerParameters(command=cfg.command, args=list(cfg.args), env=cfg.env)
    return Client(params, read_timeout_seconds=cfg.timeout)


async def _list_tools(cfg: MCPServerConfig) -> list[dict[str, Any]]:
    wanted = set(cfg.allow)
    found: list[dict[str, Any]] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    async with _client(cfg) as c:
        while wanted:
            page = await c.list_tools(cursor=cursor)
            for tool in page.tools:
                if tool.name not in wanted:
                    continue
                wanted.remove(tool.name)
                hints = tool.annotations
                found.append(
                    {
                        "name": tool.name,
                        "description": tool.description or "",
                        "input_schema": tool.input_schema,
                        "mutating": hints is not None
                        and (hints.read_only_hint is False or hints.destructive_hint is True),
                    }
                )
            cursor = page.next_cursor
            if not cursor or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
    return found


async def _call(cfg: MCPServerConfig, tool: str, args: dict[str, Any]) -> str:
    async with _client(cfg) as c:
        result = await c.call_tool(tool, args)
    parts: list[str] = []
    for block in result.content:
        text = getattr(block, "text", None)
        parts.append(text if isinstance(text, str) else f"[{block.type} content omitted]")
    if not parts and result.structured_content is not None:
        parts.append(json.dumps(result.structured_content, indent=1))
    body = "\n".join(parts)
    return f"tool error: {body}" if result.is_error else body


def _run[T](make: Callable[[], Coroutine[Any, Any, T]], timeout: float) -> T:
    """Run a coroutine to completion from sync code, in its own thread and event loop
    (safe whether or not the caller already runs a loop)."""

    async def guarded() -> T:
        return await asyncio.wait_for(make(), timeout)

    with ThreadPoolExecutor(1) as ex:
        return ex.submit(asyncio.run, guarded()).result()


# --- schemas ------------------------------------------------------------------


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Make an MCP input schema fit strict function calling: every property required,
    optional ones nullable (nulls are dropped before the call), no extra properties."""
    s = {k: v for k, v in schema.items() if k not in ("title", "default", "$schema")}
    if isinstance(s.get("description"), str):
        s["description"] = wrap("MCP parameter description", s["description"][:MAX_DESCRIPTION])
    if s.get("type") == "object" or "properties" in s:
        required = set(s.get("required", []))
        props: dict[str, Any] = {}
        for k, v in dict(s.get("properties", {})).items():
            p = strict_schema(v) if isinstance(v, dict) else v
            props[k] = p if k in required else _nullable(p)
        return {**s, "type": "object", "properties": props, "required": list(props),
                "additionalProperties": False}  # fmt: skip
    if s.get("type") == "array" and isinstance(s.get("items"), dict):
        s["items"] = strict_schema(s["items"])
    return s


def _nullable(p: dict[str, Any]) -> dict[str, Any]:
    t = p.get("type")
    if t is None:
        return {"anyOf": [p, {"type": "null"}]}
    types = list(t) if isinstance(t, list) else [t]
    out = {**p, "type": types if "null" in types else [*types, "null"]}
    if "enum" in out and None not in out["enum"]:
        out["enum"] = [*out["enum"], None]
    return out
