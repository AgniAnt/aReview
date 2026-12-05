from __future__ import annotations

from areview.risk import RiskConfig
from areview.risk.bands import Band, assess, band_for
from areview.risk.hardblocks import detect
from tests.conftest import MakeRepo


def test_all_default_hard_block_areas() -> None:
    cfg = RiskConfig()
    paths = [
        "auth/login.py",
        "payments/card.py",
        "db/migrations/0001.py",
        "service/.env",
        "permissions/roles.py",
        "app/api/index.py",
        ".github/workflows/ci.yml",
    ]
    assert {block.area for block in detect(paths, [], None, cfg)} == set(cfg.block_globs)
    assert band_for(24, cfg) is Band.MEDIUM


def test_risk_follows_calls_from_hard_blocked_areas(make_repo: MakeRepo) -> None:
    repo, base, head = make_repo(
        {
            "helpers.py": "def normalize(value):\n    return value\n",
            "auth.py": "from helpers import normalize\n\ndef login(value):\n    return normalize(value)\n",
        },
        {"helpers.py": "def normalize(value):\n    return value.strip()\n"},
    )
    result = assess(repo, base, head, RiskConfig())
    assert result.hard_blocked and result.band in {Band.MEDIUM, Band.HIGH}
    [auth] = [block for block in result.hard_blocks if block.area == "auth"]
    assert "auth.login" in auth.reasons[0] and result.effort == "max"
