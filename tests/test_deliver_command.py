"""Wording-lock for the compiled /deliver command (#141).

/deliver drives a GitHub issue to a *draft* PR through an independent judge. Two
guards in its body are safety-critical and must never silently regress, so they
are locked here in the style of the other compiled-wording tests
(test_roster_compile, test_golden_lock):

- the **push prohibition** — push only via an explicit `git push -u origin HEAD`,
  and never merge the PR; and
- the **default-branch check** performed before any push.

The instruction-level prohibition's only backstop is the IDE permission system,
not Cohort — hence the draft PR and this lock. If the wording is reworded,
update these assertions deliberately.
"""

from __future__ import annotations

from pathlib import Path

from cohort.compile import compile_ide

REPO = Path(__file__).resolve().parents[1]


def _compiled_deliver_body() -> str:
    """Return the compiled Claude /deliver command body (fresh from the renderer)."""
    staged = {sf.staged_rel: sf.content for sf in compile_ide(REPO, "claude").staged}
    rel = "commands/deliver.md"
    assert rel in staged, f"/deliver did not compile for claude; got {sorted(staged)}"
    return staged[rel].decode("utf-8")


def test_deliver_locks_push_prohibition():
    body = _compiled_deliver_body()
    # Push only via the explicit, current-branch push — never a bare push, never merge.
    assert "git push -u origin HEAD" in body
    assert "Never merge the PR" in body


def test_deliver_locks_default_branch_check():
    body = _compiled_deliver_body()
    assert "verify the current branch is not the default branch" in body


def test_deliver_opens_only_a_draft_pr():
    body = _compiled_deliver_body()
    assert "gh pr create --draft" in body
    # Final-round FAIL must never present as a ready PR.
    assert "Do **not**\nopen a ready PR" in body or "Do **not** open a ready PR" in body


def test_deliver_judge_treats_repo_content_as_untrusted():
    body = _compiled_deliver_body()
    assert "untrusted claims" in body
    # Criteria are fetched once, body only, and confirmed before the loop.
    assert "gh issue view <number> --json body,title" in body


def test_deliver_judge_must_not_refetch_the_issue():
    # Security-critical: a judge that re-fetches the issue reopens the
    # comment-injection vector its fresh context exists to close.
    body = _compiled_deliver_body()
    assert "Do **not** fetch the issue or its comments" in body
    assert "your criteria input is the confirmed restatement only" in body


def test_deliver_refused_criteria_never_enter_a_round():
    body = _compiled_deliver_body()
    assert "dropped from the confirmed checklist" in body
    assert "they never enter a round" in body
