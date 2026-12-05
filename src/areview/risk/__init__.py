"""Risk scoring and gating (plan §10; spec §7, D2, D7).

Advisory by default: the gate publishes a neutral check run until `advisory`
is turned off, and it never approves a pull request. Low-band auto-approval is
a separate flag that defaults to off.

Configuration lives in the `[risk]` table of `areview.toml`:

    [risk]
    weights_version = "2026-12-v1"
    medium_at = 24          # score >= 24 is Medium (24 counts as Medium)
    high_at = 65
    reachability_depth = 3
    advisory = true
    auto_approve_low = false
    insufficient_conclusion = "action_required"   # or "failure"
    app_logins = ["areview[bot]"]
    flag_patterns = ['...regex...']
    breaker_window_days = 28
    breaker_threshold = 0.05

    [risk.weights]          # all six, summing to 10
    change_surface = 1.5
    ...

    [risk.hard_blocks]      # per-area globs; replaces that area's defaults
    payments = ["**/billing/**"]
"""

from __future__ import annotations

from dataclasses import dataclass, field

FACTORS = (
    "change_surface",
    "blast_radius",
    "reversibility",
    "data_security",
    "operations",
    "verification_gap",
)

# Versioned with WEIGHTS_VERSION: change both together so audit rows stay comparable.
WEIGHTS_VERSION = "2026-12-v1"
DEFAULT_WEIGHTS: dict[str, float] = {
    "change_surface": 1.5,
    "blast_radius": 2.0,
    "reversibility": 1.5,
    "data_security": 2.0,
    "operations": 1.5,
    "verification_gap": 1.5,
}

DEFAULT_HARD_BLOCKS: dict[str, list[str]] = {
    "auth": [
        "**/auth/**",
        "**/auth.*",
        "**/auth_*",
        "**/*_auth.*",
        "**/authn/**",
        "**/authz/**",
        "**/authentication/**",
        "**/authorization/**",
        "**/oauth*",
        "**/login*",
        "**/sessions/**",
        "**/session.*",
    ],
    "payments": [
        "**/payment*/**",
        "**/payment*",
        "**/billing/**",
        "**/billing*",
        "**/checkout/**",
        "**/stripe*",
        "**/invoic*",
    ],
    "migrations": [
        "**/migrations/**",
        "**/migrate/**",
        "**/alembic/**",
        "**/*.sql",
        "**/schema.prisma",
        "**/flyway/**",
        "**/liquibase/**",
    ],
    "secrets": [
        "**/.env",
        "**/.env.*",
        "**/secrets/**",
        "**/*secret*",
        "**/*.pem",
        "**/*.key",
        "**/*.p12",
        "**/credentials*",
        "**/vault/**",
        "**/.npmrc",
        "**/.pypirc",
    ],
    "permissions": [
        "**/permissions/**",
        "**/permission*",
        "**/rbac/**",
        "**/acl/**",
        "**/acls/**",
        "**/policies/**",
        "**/policy.*",
        "**/roles.*",
        "CODEOWNERS",
        "**/CODEOWNERS",
    ],
    "public_api": [
        "**/api/**",
        "**/openapi*",
        "**/swagger*",
        "**/*.proto",
        "**/*.graphql",
        "**/routes/**",
        "**/public/**",
    ],
    "ci_workflows": [".github/workflows/**", ".github/actions/**"],
}

# Default-off feature-flag guards (§7.5). Regexes over added lines.
DEFAULT_FLAG_PATTERNS: list[str] = [
    r"(?i)\b\w*(?:feature|flag|toggle)\w*\s*\([^)\n]*\bdefault\s*=\s*(?:false|0|off|none)\b",
    r"(?i)\bdefault[_-]?off\b",
]

DEFAULT_OPS_GLOBS: dict[str, list[str]] = {
    "deployment": [
        "**/Dockerfile*",
        "**/docker-compose*",
        "**/Procfile",
        "**/deploy/**",
        "**/k8s/**",
        "**/kubernetes/**",
        "**/helm/**",
        "**/charts/**",
    ],
    "infra": ["**/*.tf", "**/*.tfvars", "**/terraform/**", "**/pulumi/**", "**/cloudformation/**"],
    "ci": [".github/**", "**/.gitlab-ci.yml", "**/Jenkinsfile", "**/.circleci/**"],
    "dependencies": [
        "**/requirements*.txt",
        "**/pyproject.toml",
        "**/uv.lock",
        "**/poetry.lock",
        "**/Pipfile*",
        "**/setup.py",
        "**/setup.cfg",
        "**/package.json",
        "**/package-lock.json",
        "**/yarn.lock",
        "**/pnpm-lock.yaml",
        "**/go.mod",
        "**/go.sum",
        "**/Cargo.toml",
        "**/Cargo.lock",
        "**/Gemfile*",
    ],
    "config": [
        "**/*.toml",
        "**/*.yaml",
        "**/*.yml",
        "**/*.ini",
        "**/*.cfg",
        "**/*.conf",
        "**/settings.py",
        "**/settings/**",
        "**/config/**",
        "**/.env.example",
    ],
}

# Security-sensitive vocabulary (data security factor). Regexes, lowercase input.
DEFAULT_SECURITY_PATTERNS: dict[str, str] = {
    "auth": r"auth|login|logout|session|oauth|\bsso\b|jwt|password|passwd|credential"
    r"|permission|rbac|\bacl\b|csrf",
    "secrets": r"secret|api[_-]?key|private[_-]?key|access[_-]?key|\.pem\b|\bvault\b|\bkms\b",
    "crypto": r"crypt|hashlib|hmac|bcrypt|scrypt|argon2|cipher|\bssl\b|\btls\b|signature|nonce",
    "pii": r"\bpii\b|\bssn\b|social[_-]?security|date[_-]?of[_-]?birth|\bdob\b|credit[_-]?card"
    r"|card[_-]?number|passport|phone[_-]?number|email[_-]?address|\bgdpr\b",
}

DEFAULT_TEST_GLOBS: list[str] = [
    "**/test_*",
    "**/*_test.*",
    "**/tests/**",
    "**/test/**",
    "**/__tests__/**",
    "**/*.test.*",
    "**/*.spec.*",
    "**/conftest.py",
]


@dataclass
class RiskConfig:
    """The `[risk]` table. Dict-valued keys merge over the defaults per key."""

    weights_version: str = WEIGHTS_VERSION
    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    medium_at: float = 24.0
    high_at: float = 65.0
    hard_blocks: dict[str, list[str]] = field(default_factory=dict)
    flag_patterns: list[str] = field(default_factory=lambda: list(DEFAULT_FLAG_PATTERNS))
    ops_globs: dict[str, list[str]] = field(default_factory=dict)
    security_patterns: dict[str, str] = field(default_factory=dict)
    test_globs: list[str] = field(default_factory=lambda: list(DEFAULT_TEST_GLOBS))
    reachability_depth: int = 3
    trunk_in_degree: int = 5
    advisory: bool = True
    auto_approve_low: bool = False
    insufficient_conclusion: str = "action_required"
    app_logins: list[str] = field(default_factory=lambda: ["areview[bot]"])
    check_name: str = "areview/risk"
    breaker_enabled: bool = True
    breaker_window_days: float = 28.0
    breaker_threshold: float = 0.05

    def __post_init__(self) -> None:
        if set(self.weights) != set(FACTORS):
            raise ValueError(f"[risk.weights] must set exactly {list(FACTORS)}")
        if any(not w >= 0 for w in self.weights.values()):
            raise ValueError("[risk.weights] must be non-negative")
        if abs(sum(self.weights.values()) - 10.0) > 1e-6:
            raise ValueError(f"[risk.weights] must sum to 10 (got {sum(self.weights.values()):g})")
        if not 0 < self.medium_at < self.high_at <= 100:
            raise ValueError("[risk] needs 0 < medium_at < high_at <= 100")
        if self.insufficient_conclusion not in ("action_required", "failure"):
            raise ValueError("[risk] insufficient_conclusion must be action_required or failure")

    @property
    def block_globs(self) -> dict[str, list[str]]:
        return {**DEFAULT_HARD_BLOCKS, **self.hard_blocks}

    @property
    def ops(self) -> dict[str, list[str]]:
        return {**DEFAULT_OPS_GLOBS, **self.ops_globs}

    @property
    def security(self) -> dict[str, str]:
        return {**DEFAULT_SECURITY_PATTERNS, **self.security_patterns}
