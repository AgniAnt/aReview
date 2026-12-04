"""Service configuration: `areview.toml` plus environment overrides.

Each phase owns one table and parses it with its own dataclass via `section()`:

    [github]    app_id, private_key_path, webhook_secret, shadow, ...
    [sandbox]   runtime, image, model_proxy_url, ...
    [feedback]  filter_threshold, ...
    [tester]    flows ...
    [wiki]      ...
    [risk]      weights, bands, hard_blocks ...

Secrets never live in the file: a key ending in `_env` names an environment
variable to read instead (e.g. `webhook_secret_env = "AREVIEW_WEBHOOK_SECRET"`).
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")

DEFAULT_PATH = Path("areview.toml")


def load(path: Path | None = None) -> dict[str, Any]:
    p = path or Path(os.environ.get("AREVIEW_CONFIG", DEFAULT_PATH))
    if not p.exists():
        return {}
    with p.open("rb") as fh:
        return tomllib.load(fh)


def resolve_env(values: dict[str, Any]) -> dict[str, Any]:
    """Replace `<name>_env = "VAR"` with `<name> = os.environ["VAR"]` (missing -> None)."""
    out = dict(values)
    for key in list(values):
        if key.endswith("_env") and isinstance(values[key], str):
            out[key[: -len("_env")]] = os.environ.get(values[key])
            del out[key]
    return out


def section[T](cfg: dict[str, Any], name: str, cls: type[T]) -> T:
    """Build dataclass `cls` from table `name`, ignoring unknown keys with an error."""
    raw = resolve_env(dict(cfg.get(name, {})))
    if not is_dataclass(cls):
        raise TypeError(f"{cls} is not a dataclass")
    known = {f.name for f in fields(cls)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"[{name}] has unknown keys: {sorted(unknown)}")
    return cls(**raw)
