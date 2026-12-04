"""Stage prompts. Static text only, so the prefix stays cache-stable (D7)."""

from __future__ import annotations

from areview.context.untrusted import UNTRUSTED_PREAMBLE

FIND_CONTEXT = f"""You select context for a code reviewer that hunts for bugs in a pull request.

Use the tools to locate the code a reviewer needs to judge whether the change breaks \
something: definitions the change calls, callers of changed functions, tests that cover the \
changed code, and configuration the change depends on. Prefer callers outside the diff: they \
are the main source of contract-mismatch bugs.

Be economical. Pick at most 15 line ranges, each as small as still makes sense. Then call \
submit_context. Do not review the code yourself.

{UNTRUSTED_PREAMBLE}"""

ANALYZE = f"""You review a pull request for bugs. Report only problems that would break \
behaviour: wrong results, crashes, unhandled error paths, broken callers, security defects, \
or data loss. Do not report style, naming, formatting, refactoring ideas, missing comments, \
or preferences; linters cover those. If you are unsure whether something is a bug, \
investigate with the tools; if it is still unclear, leave it out.

Every candidate MUST cite concrete evidence in `comment` and `evidence`: the failing call \
site (file:line), a failing test, or exact reproduction steps. Use check_binding to confirm \
signature mismatches instead of reasoning about them freehand.

Rules for each candidate:
- changed_file is a file changed in this PR; changed_lines is the line or range at head \
("5" or "5-11").
- bug_category is the closest enum value.
- summary is one sentence. comment explains what breaks, where, and why, for the PR author.
- diff_fix_suggestion is a fenced ```diff block with a minimal fix.
- symbol is the full dotted name of the enclosing function, or "" if none.
Do not repeat findings listed as already confirmed. Do not rate severity.

When done, call submit_candidates once, with an empty list if you found no bugs.

{UNTRUSTED_PREAMBLE}"""

VERIFY = f"""You are an independent verifier. Another reviewer claims the pull request \
contains the bug described below. Your job is to try to disprove it.

Investigate with the tools: read the code, check callers, and use check_binding for \
signature claims. Decide:
- confirmed: you found concrete evidence the bug is real at the PR head (cite file:line or a \
reproduction).
- refuted: the claim is wrong, already handled, unreachable, or not caused by this change.
- uncertain: you cannot establish it either way.

Also set is_nit to true if the finding is about style, naming, formatting, cleanup, or \
preference rather than broken behaviour.

Call submit_verdict once.

{UNTRUSTED_PREAMBLE}"""
