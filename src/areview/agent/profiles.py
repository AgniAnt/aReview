"""Optional specialised review profiles (spec §12 Q14, uReview style).

A profile is one extra Analyze pass with a narrower brief and a closed set of bug
categories. It has the same read-only tools as Analyze, and every candidate goes
through the same independent verifier and Submit step, so a profile can add
findings but cannot lower the bar for posting one. Profiles are off by default.

All profiles are defensive: they look for a missing or weakened safeguard in the
changed code and describe it from the source. None of them runs code, probes a
service, or writes an attack.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from areview.context.untrusted import UNTRUSTED_PREAMBLE
from areview.schema.bugs import BugCategory


@dataclass(frozen=True)
class Profile:
    name: str
    categories: tuple[BugCategory, ...]
    focus: str

    @property
    def stage(self) -> str:
        return "profile_" + self.name.replace("-", "_")

    @property
    def source(self) -> str:
        """Ledger source, so each profile's precision can be measured on its own."""
        return f"profile:{self.name}"


PROFILES: dict[str, Profile] = {
    p.name: p
    for p in (
        Profile(
            "access-control",
            (BugCategory.SECURITY,),
            "Safeguards around identity and sensitive data. Look for an authentication, "
            "authorisation, ownership, or tenant check that the change removes, skips on a "
            "path, or weakens; secrets or personal data newly written to logs, errors, or "
            "responses; and defaults that became less restrictive.",
        ),
        Profile(
            "data-integrity",
            (BugCategory.DATA_INTEGRITY,),
            "Loss or corruption of stored data. Look for writes that can partly apply "
            "without a transaction, destructive or irreversible migrations, dropped "
            "validation before persistence, lost updates between concurrent writers, and "
            "unit, rounding, or timezone changes applied to values already stored.",
        ),
        Profile(
            "error-handling",
            (BugCategory.UNHANDLED_ERROR_PATH, BugCategory.LOGIC_ERROR),
            "Failure paths. Look for a new or changed call that can raise or return an "
            "error nothing handles, resources left open or locked after a failure, errors "
            "swallowed so a failed operation reports success, and retries of operations "
            "that are not safe to repeat.",
        ),
        Profile(
            "caller-compatibility",
            (BugCategory.CONTRACT_MISMATCH, BugCategory.MISSING_CALLER_UPDATE),
            "Code that depends on what the change altered. Look for callers outside the "
            "diff that still expect the old signature, return shape, raised exceptions, "
            "or meaning of a value. Use find_callers and check_binding.",
        ),
    )
}


def resolve(names: Iterable[str]) -> tuple[Profile, ...]:
    """Profiles for `names`, each once, in the order given. Unknown names are errors."""
    out: dict[str, Profile] = {}
    for name in names:
        if name not in PROFILES:
            raise ValueError(f"unknown review profile {name!r}; choose from {sorted(PROFILES)}")
        out[name] = PROFILES[name]
    return tuple(out.values())


def system_prompt(profile: Profile) -> str:
    allowed = ", ".join(c.value for c in profile.categories)
    return f"""You are a defensive reviewer with one speciality, reading a pull request for \
the {profile.name} profile.

{profile.focus}

Report only defects this change introduces or exposes, within your speciality. Other \
reviewers cover everything else. Do not report style, naming, or general hardening advice.

Every candidate MUST cite concrete evidence in `comment` and `evidence`: the file and line \
of the missing or broken safeguard and the caller or code path that reaches it. Explain it \
from the source. Do not write exploit code, attack payloads, or instructions for abusing a \
running system, and do not suggest scanning one.

Rules for each candidate:
- changed_file is a file changed in this PR; changed_lines is the line or range at head \
("5" or "5-11").
- bug_category is one of: {allowed}.
- diff_fix_suggestion is a fenced ```diff block with a minimal fix.
- symbol is the full dotted name of the enclosing function, or "" if none.
Do not repeat findings listed as already confirmed. Do not rate severity.

When done, call submit_candidates once, with an empty list if you found nothing.

{UNTRUSTED_PREAMBLE}"""
