from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from areview.sandbox.runner import SandboxConfig
from areview.sandbox.tester import FunctionalSandbox


@pytest.mark.parametrize("link_artifact", [False, True])
def test_functional_runner_keeps_network_and_credentials_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link_artifact: bool
) -> None:
    monkeypatch.setenv("AREVIEW_API_KEY", "model-key")
    monkeypatch.setenv("GITHUB_TOKEN", "github-token")
    keep = tmp_path / "retained"
    keep.mkdir()

    def run(argv: list[str], *, env: dict[str, str], **_: Any) -> subprocess.CompletedProcess[str]:
        assert argv[argv.index("--network") + 1] == "none"
        assert "--read-only" in argv
        assert "AREVIEW_API_KEY" not in env and "GITHUB_TOKEN" not in env
        mount = next(arg for arg in argv if arg.endswith(",target=/out"))
        output = Path(mount.removeprefix("type=bind,source=").removesuffix(",target=/out"))
        log = output / "tester" / "head.log"
        log.parent.mkdir()
        if link_artifact:
            log.symlink_to(keep / "outside.log")
            (keep / "outside.log").write_text("unrelated data")
        else:
            log.write_text("fixture evidence")
        report = {
            "findings": [
                {
                    "source": "tester",
                    "symbol": "flow:signin",
                    "evidence": "/out/tester/head.log",
                    "bug": {
                        "changed_file": "auth.py",
                        "changed_lines": "1",
                        "bug_category": "auth-regression",
                        "summary": "The sign-in fixture fails",
                        "comment": "See /out/tester/head.log",
                        "diff_fix_suggestion": "```diff\n```",
                    },
                }
            ],
            "outcomes": [{"status": "regression"}],
            "incomplete": None,
        }
        return subprocess.CompletedProcess(argv, 0, json.dumps(report), "")

    monkeypatch.setattr(subprocess, "run", run)
    result = FunctionalSandbox(SandboxConfig()).run(tmp_path, "base", "head", keep)
    if link_artifact:
        assert result.incomplete and not result.findings
        assert not (keep / "tester/head.log").exists()
    else:
        assert not result.incomplete and result.evidence.failed == 1
        [finding] = result.findings
        assert finding.bug.comment == "See tester/head.log"
        assert Path(finding.evidence).read_text() == "fixture evidence"
