"""The end-to-end check in `docker/integration/check.py`, without containers.

Real receiver and worker processes, real GitHub client and `openai` SDK, HTTP doubles
for GitHub and the model service. Isolation is only checked in Docker mode (CI).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

CHECK = Path(__file__).resolve().parents[1] / "docker" / "integration" / "check.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("areview_integration_check", CHECK)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_webhook_to_github_wiring(tmp_path: Path) -> None:
    report = _load().run(tmp_path / "out", local=True)
    assert report.checks and not report.failed, report.failed
