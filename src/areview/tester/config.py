"""The flow map: `.areview/flows.toml`, always read from the base branch.

Reading it at the base commit means a PR cannot weaken or delete the flows that
test it. Example (see `examples/flows/flows.toml`):

    [app]
    install = "npm ci"                       # lockfile-only install, optional
    command = "{python} app/server.py"      # dev server; gets PORT and HOST=127.0.0.1
    port = 0                                 # 0 picks a free localhost port
    ready_path = "/healthz"
    ready_timeout = 30

    [[flow]]
    name = "signin-flow"
    paths = ["app/auth/**"]
    triggers = ["sign-in", "login"]
    command = "{python} flows/signin_flow.py" # gets BASE_URL and ARTIFACT_DIR
    bug_category = "auth-regression"
    skill = "skills/signin-flow/SKILL.md"
    description = "A user can sign in and keep a session"
    model_selectable = true                 # the flow selector may ask for it
    plan = "flows/directed/signin.toml"     # optional; used only in directed mode

Placeholders in commands: `{python}`, `{port}`, `{base_url}`, `{artifact_dir}`.
"""

from __future__ import annotations

import shlex
import sys
import tomllib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from areview.impact.git import Repo
from areview.schema.bugs import BugCategory

FLOWS_PATH = ".areview/flows.toml"
# Categories a flow may report if a model is allowed to ask for it. Scanners and
# security probes are not among them.
SELECTABLE_CATEGORIES = frozenset(
    {BugCategory.AUTH_REGRESSION, BugCategory.CHECKOUT_REGRESSION, BugCategory.LOGIC_ERROR}
)


class FlowConfigError(ValueError):
    pass


class AppSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    command: str = Field(min_length=1)
    install: str = ""
    port: int = Field(default=0, ge=0, le=65535)
    ready_path: str = "/"
    ready_timeout: float = Field(default=30.0, gt=0)
    install_timeout: float = Field(default=600.0, gt=0)
    env_passthrough: list[str] = Field(default_factory=list)

    @field_validator("ready_path")
    @classmethod
    def _path_only(cls, v: str) -> str:
        # Readiness is always polled on localhost; only the path is configurable.
        if not v.startswith("/"):
            raise ValueError("ready_path must be a path starting with '/'")
        return v


class FlowSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    kind: Literal["flow", "dast"] = "flow"
    paths: list[str] = Field(default_factory=list)  # globs that trigger the flow
    triggers: list[str] = Field(default_factory=list)  # words matched in suspected behaviours
    command: str = Field(min_length=1)
    bug_category: BugCategory = BugCategory.LOGIC_ERROR
    skill: str = ""  # SKILL.md hub (D10), passed to the flow as AREVIEW_SKILL
    description: str = ""  # what the flow verifies, in one line
    # Approval, given on the target branch, for the model-assisted selector to ask for
    # this flow when the changed paths alone would not run it (areview.agent.flow_select).
    model_selectable: bool = False
    # A plan of reviewed steps on the target branch, walked instead of `command` when
    # model-directed decision points are switched on (areview.tester.directed).
    plan: str = ""
    timeout: float = Field(default=120.0, gt=0)

    # kind = "dast": a scanner command that writes a JSON report into ARTIFACT_DIR.
    report: str = ""  # report path relative to ARTIFACT_DIR
    alerts: str = ""  # dotted path to the alert list, e.g. "site.alerts"
    risk_field: str = "riskcode"
    high_risk: list[str] = Field(default_factory=lambda: ["3"])
    title_field: str = "alert"
    url_field: str = "instances.uri"  # dotted path inside one alert
    url_map: dict[str, list[str]] = Field(default_factory=dict)  # URL path glob -> file globs

    @model_validator(mode="after")
    def _dast_fields(self) -> FlowSpec:
        if self.kind == "dast" and not (self.report and self.alerts):
            raise ValueError(f"dast flow {self.name!r} needs `report` and `alerts`")
        return self

    @model_validator(mode="after")
    def _plan_fields(self) -> FlowSpec:
        if self.plan and not (self.kind == "flow" and self.bug_category in SELECTABLE_CATEGORIES):
            raise ValueError(f"flow {self.name!r}: only a functional flow may name a `plan`")
        return self

    @model_validator(mode="after")
    def _selectable_fields(self) -> FlowSpec:
        if self.model_selectable and not (
            self.kind == "flow" and self.skill and self.bug_category in SELECTABLE_CATEGORIES
        ):
            allowed = ", ".join(sorted(c.value for c in SELECTABLE_CATEGORIES))
            raise ValueError(
                f"model_selectable flow {self.name!r} must be a functional flow with a "
                f"`skill` document and a bug_category in: {allowed}"
            )
        return self


class FlowConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    app: AppSpec
    flow: list[FlowSpec] = Field(default_factory=list)

    def functional_only(self) -> FlowConfig:
        return self.model_copy(update={"flow": [item for item in self.flow if item.kind == "flow"]})

    def by_name(self, name: str) -> FlowSpec:
        for f in self.flow:
            if f.name == name:
                return f
        raise KeyError(name)


def parse_flow_config(text: str) -> FlowConfig:
    try:
        data = tomllib.loads(text)
        cfg = FlowConfig.model_validate(data)
    except (tomllib.TOMLDecodeError, ValidationError) as e:
        raise FlowConfigError(f"invalid {FLOWS_PATH}: {e}") from e
    names = [f.name for f in cfg.flow]
    if len(set(names)) != len(names):
        raise FlowConfigError(f"duplicate flow names in {FLOWS_PATH}")
    return cfg


def load_flow_config(repo: Repo, base: str) -> FlowConfig | None:
    """The flow map at the base commit, or None if the base branch has none.

    Never read from head or from a working tree: the PR under test must not be able
    to change its own tests.
    """
    text = repo.show(repo.resolve(base), FLOWS_PATH)
    return None if text is None else parse_flow_config(text)


def expand(command: str, **values: str) -> list[str]:
    """Split a command (no shell) and fill placeholders in each argument."""
    values.setdefault("python", sys.executable)
    out = []
    for arg in shlex.split(command):
        for k, v in values.items():
            arg = arg.replace("{" + k + "}", v)
        out.append(arg)
    return out
