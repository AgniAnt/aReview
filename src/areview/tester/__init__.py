"""Autonomous tester (Phase 6; spec §2.5, D3, D6, D10).

Runs the app on base and on head, drives configured user flows against it, and turns
a flow that passes on base but fails on head into an `ExternalFinding` with artifacts.
The flow map is read from the base branch so a PR cannot change its own tests.
"""

from areview.tester.config import AppSpec, FlowConfig, FlowSpec, load_flow_config
from areview.tester.runner import FlowOutcome, TesterReport, TesterRunner

__all__ = [
    "AppSpec",
    "FlowConfig",
    "FlowOutcome",
    "FlowSpec",
    "TesterReport",
    "TesterRunner",
    "load_flow_config",
]
