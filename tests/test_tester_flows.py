from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from areview.cli import main
from areview.impact.git import Repo
from areview.tester.devserver import DevServerError, _install_argv
from tests.conftest import MakeRepo

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "flows"


@pytest.fixture
def fixture_files() -> dict[str, str]:
    return {
        path.relative_to(EXAMPLE).as_posix(): path.read_text()
        for path in EXAMPLE.rglob("*")
        if path.is_file() and path.suffix in {".py", ".toml", ".md"}
    }


def _run(
    repo: Repo,
    base: str,
    head: str,
    out: Path,
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, Any]]:
    rc = main(
        [
            "tester",
            "run",
            "--repo",
            str(repo.path),
            "--base",
            base,
            "--head",
            head,
            "--out",
            str(out),
        ]
    )
    return rc, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("file", "old", "new", "flow", "category", "expected_detail"),
    [
        (
            "app/auth.py",
            "return hmac.compare_digest(expected, given)",
            "return False",
            "signin-flow",
            "auth-regression",
            "POST /login with valid credentials returns 200",
        ),
        (
            "app/checkout.py",
            '"tea": 450',
            '"tea": 45',
            "checkout-flow",
            "checkout-regression",
            "order total is 2100 cents",
        ),
    ],
)
def test_planted_regression_uses_base_config_and_flow(
    fixture_files: dict[str, str],
    make_repo: MakeRepo,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    file: str,
    old: str,
    new: str,
    flow: str,
    category: str,
    expected_detail: str,
) -> None:
    line = next(i for i, code in enumerate(fixture_files[file].splitlines(), 1) if old in code)
    repo, base, head = make_repo(
        fixture_files,
        {
            file: fixture_files[file].replace(old, new),
            ".areview/flows.toml": "",
            f"flows/{flow.replace('-', '_')}.py": "raise SystemExit(0)\n",
        },
    )
    status_before = repo.git("status", "--porcelain")
    rc, report = _run(repo, base, head, tmp_path / "out", capsys)
    assert repo.git("status", "--porcelain") == status_before
    assert rc == 0
    assert report["incomplete"] is None
    [outcome] = report["outcomes"]
    assert (outcome["flow"], outcome["status"]) == (flow, "regression")
    assert [(r["side"], r["passed"]) for r in outcome["runs"]] == [
        ("base", True),
        ("head", False),
        ("head", False),
    ]
    [finding] = report["findings"]
    assert finding["source"] == "tester"
    bug = finding["bug"]
    assert (bug["changed_file"], bug["changed_lines"], bug["bug_category"]) == (
        file,
        str(line),
        category,
    )
    assert expected_detail in bug["comment"]
    traces = [
        Path(file)
        for run in outcome["runs"]
        for file in run["artifacts"]
        if Path(file).name == "trace.json"
    ]
    assert len(traces) == 3
    events = json.loads(traces[-1].read_text())["steps"][-1]["events"]
    assert {"assert": expected_detail, "ok": False} in events
    assert str(traces[-1]) in finding["evidence"]


def test_clean_app_three_runs_and_skips_scanner_commands(
    fixture_files: dict[str, str],
    make_repo: MakeRepo,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fixture_files[".areview/flows.toml"] += """
[[flow]]
name = "scanner"
kind = "dast"
paths = ["app/**"]
command = "missing-scanner"
report = "scan.json"
alerts = "report.alerts"
"""
    file = "app/server.py"
    repo, base, head = make_repo(fixture_files, {file: fixture_files[file] + "\n# Clean edit.\n"})
    for attempt in range(3):
        rc, report = _run(repo, base, head, tmp_path / f"out-{attempt}", capsys)
        assert rc == 0
        assert report["incomplete"] is None
        assert report["findings"] == []
        assert {outcome["flow"]: outcome["status"] for outcome in report["outcomes"]} == {
            "signin-flow": "passed",
            "checkout-flow": "passed",
        }


def test_failure_already_on_base_does_not_run_on_head(
    fixture_files: dict[str, str],
    make_repo: MakeRepo,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    file = "app/auth.py"
    healthy = fixture_files[file]
    fixture_files[file] = healthy.replace(
        "return hmac.compare_digest(expected, given)", "return False"
    )
    repo, base, head = make_repo(fixture_files, {file: healthy})
    rc, report = _run(repo, base, head, tmp_path / "out", capsys)
    assert rc == 0
    assert report["findings"] == []
    [outcome] = report["outcomes"]
    assert outcome["status"] == "broken_on_base"
    assert [run["side"] for run in outcome["runs"]] == ["base"]


def test_scope_violation_stops_remaining_flows(
    fixture_files: dict[str, str],
    make_repo: MakeRepo,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fixture_files["flows/signin_flow.py"] = (
        "import json, os\n"
        "from pathlib import Path\n"
        "artifacts = Path(os.environ['ARTIFACT_DIR'])\n"
        "(artifacts / 'requests.jsonl').write_text("
        "json.dumps({'url': 'http://127.0.0.1:1/outside-app'}))\n"
    )
    file = "app/server.py"
    repo, base, head = make_repo(fixture_files, {file: fixture_files[file] + "\n# Clean edit.\n"})
    rc, report = _run(repo, base, head, tmp_path / "out", capsys)
    assert rc == 1
    assert "scope violation in signin-flow" in report["incomplete"]
    assert report["findings"] == []
    violated, skipped = report["outcomes"]
    assert violated["status"] == "scope_violation"
    assert "outside dev server origin" in violated["detail"]
    assert skipped["status"] == "not_run"
    assert skipped["runs"] == []


def test_failed_flow_needs_observed_evidence(
    fixture_files: dict[str, str],
    make_repo: MakeRepo,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fixture_files["flows/signin_flow.py"] = """\
import os
from http.client import HTTPConnection
from urllib.parse import urlsplit

target = urlsplit(os.environ["BASE_URL"])
conn = HTTPConnection(target.hostname, target.port)
conn.request("POST", "/login", '{"username": "alice", "password": "wonderland"}')
raise SystemExit(0 if conn.getresponse().status == 200 else 1)
"""
    file = "app/auth.py"
    auth = fixture_files[file].replace(
        "return hmac.compare_digest(expected, given)", "return False"
    )
    repo, base, head = make_repo(fixture_files, {file: auth})
    rc, report = _run(repo, base, head, tmp_path / "out", capsys)
    assert rc == 0
    assert report["findings"] == []
    [outcome] = report["outcomes"]
    assert outcome["status"] == "no_artifacts"


def test_missing_flow_command_is_incomplete(
    fixture_files: dict[str, str],
    make_repo: MakeRepo,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = ".areview/flows.toml"
    fixture_files[config] = fixture_files[config].replace(
        "{python} flows/signin_flow.py", "areview-test-command-does-not-exist"
    )
    file = "app/auth.py"
    repo, base, head = make_repo(fixture_files, {file: fixture_files[file] + "\n# Clean edit.\n"})
    rc, report = _run(repo, base, head, tmp_path / "out", capsys)
    assert rc == 1
    assert "could not start flow" in report["incomplete"]
    assert report["findings"] == []


def test_install_requires_frozen_mode_and_lockfile(tmp_path: Path) -> None:
    with pytest.raises(DevServerError, match="committed lockfile"):
        _install_argv("npm ci", tmp_path)
    (tmp_path / "package-lock.json").touch()
    (tmp_path / "uv.lock").touch()
    assert _install_argv("npm ci", tmp_path) == ["npm", "ci", "--offline"]
    assert _install_argv("uv sync --frozen", tmp_path) == ["uv", "sync", "--frozen", "--offline"]
    for command in ["npm install", "uv sync", "uv sync --locked --directory elsewhere"]:
        with pytest.raises(DevServerError, match="must use"):
            _install_argv(command, tmp_path)


def test_a_transient_head_failure_is_flaky_because_the_retry_gets_a_fresh_server(
    fixture_files: dict[str, str],
    make_repo: MakeRepo,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The first head attempt fails after filling the cart. A retry against the same
    server would see the old cart and fail too, turning a blip into a finding."""
    script = "flows/checkout_flow.py"
    marker = '    r.begin("check out")\n'
    assert marker in fixture_files[script]
    fixture_files[script] = fixture_files[script].replace(
        marker,
        marker
        + "    import os\n"
        + '    where = os.environ["ARTIFACT_DIR"]\n'
        + '    r.check("/head/" not in where or "-retry" in where, "no transient fault")\n',
    )
    file = "app/checkout.py"
    repo, base, head = make_repo(fixture_files, {file: fixture_files[file] + "\n# Clean edit.\n"})
    rc, report = _run(repo, base, head, tmp_path / "out", capsys)
    assert rc == 0 and report["findings"] == []
    [outcome] = report["outcomes"]
    assert outcome["status"] == "flaky"
    assert [(r["side"], r["passed"]) for r in outcome["runs"]] == [
        ("base", True),
        ("head", False),
        ("head", True),
    ]
