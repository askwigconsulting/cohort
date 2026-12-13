"""Wording-lock for the compiled /crew command.

/crew is the standard fan-out development protocol, widened across vendors: the
coordinating session (Fable, Opus, or Sonnet 5.5+ at extra-high effort) researches,
plans, routes tasks to model
tiers *and vendors*, and signs off. Claude subagents write directly; external
engines only ever propose gated patches. Several guards in its body are
load-bearing and must never silently regress, in the style of test_goal_command:

- the **concurrency cap** — never more than 20 agents in flight at once;
- the **coordinator signoff** — worker output is a claim, verified by the
  coordinator re-running tests, never rubber-stamped;
- the **isolation rule** — parallel writers need per-task worktrees and never
  commit in the coordinator's shared checkout;
- the **worker kickback** — a worker returns a beyond-tier task from below;
- the **tier routing** table (fable/opus/sonnet/haiku);
- the **coordinator floor** — never coordinate below Sonnet 5.5 at extra-high effort;
- **Opus as a first-class coordinator** that escalates a genuinely Fable-suited
  task to the user; and
- **Sonnet at extra-high effort as the floor coordinator**, which routes fable-tier
  work to a worker and escalates what it cannot coordinate.

If the wording is reworded, update these assertions deliberately.
"""

from __future__ import annotations

from pathlib import Path

from cohort.compile import compile_ide

REPO = Path(__file__).resolve().parents[1]


def _compiled_crew_body() -> str:
    """Return the compiled Claude /crew command body (fresh from the renderer)."""
    staged = {sf.staged_rel: sf.content for sf in compile_ide(REPO, "claude").staged}
    rel = "commands/crew.md"
    assert rel in staged, f"/crew did not compile for claude; got {sorted(staged)}"
    return staged[rel].decode("utf-8")


def test_crew_locks_the_global_agent_cap():
    body = _compiled_crew_body()
    assert "no more than 20 agents in flight at once, across all tiers" in body
    # the federated per-manager cap (phrase wraps across a line, so match a fragment)
    assert "per manager at a time" in body
    assert "Federated (three-tier)" in body


def test_crew_locks_coordinator_signoff():
    body = _compiled_crew_body()
    # Signoff verifies claims — the coordinator re-runs tests itself.
    assert "claim, not a completion" in body
    assert "re-running tests" in body
    assert "never rubber-stamps" in body


def test_crew_locks_parallel_writer_isolation():
    body = _compiled_crew_body()
    # Concurrent writers must use per-task worktrees, and workers may not commit
    # in the coordinator's shared checkout.
    assert "Concurrent writers require per-task git worktrees" in body
    assert "Forbids worker commits in the coordinator's shared checkout" in body


def test_crew_locks_the_worker_kickback():
    # Escalation runs both ways: coordinator from above (routing/signoff), worker
    # from below (kickback). A kickback skips the same-tier retry and escalates.
    flat = " ".join(_compiled_crew_body().split())
    assert "kickback rule" in flat
    assert "the worker's check from below" in flat
    assert "skips the retry and escalates a tier immediately" in flat


def test_crew_routes_all_four_tiers():
    body = _compiled_crew_body()
    for tier in ("fable", "opus", "sonnet", "haiku"):
        assert f"**{tier}**" in body, f"tier {tier} missing from routing table"


def test_crew_keeps_coordination_on_the_top_level_session():
    body = _compiled_crew_body()
    assert "never delegates the plan or the signoff to a subagent" in body


def test_crew_holds_the_claude_writes_external_proposes_line():
    # The cross-vendor invariant: Claude subagents write directly; external
    # engines only ever produce a gated patch proposal Cohort applies.
    body = _compiled_crew_body()
    assert "Claude subagents write directly" in body
    assert "External engines (Grok, ChatGPT) never touch the main working tree" in body
    assert "Gated patch proposal" in body
    assert "OS-sandboxed CLI doer" in body


def test_crew_opus_is_a_first_class_coordinator():
    # A native Opus session coordinates in its own right (not just a Fable
    # fallback), operating in Fable mode and handling fable-tier work itself.
    body = _compiled_crew_body()
    flat = " ".join(body.split())
    assert "coordinator-tier" in body
    assert "not a degraded fallback" in body
    assert "Handle fable-tier work yourself, routed to opus" in flat


def test_crew_opus_escalates_a_fable_suited_task_to_the_user():
    # Opus must not silently absorb a task genuinely better suited to Fable:
    # it raises the three-way decision (task it to Fable / save it / skip).
    flat = " ".join(_compiled_crew_body().split())
    assert "genuinely better suited to Fable" in flat
    assert "Raise it to the user" in flat
    assert "task that piece to Fable now" in flat
    assert "document and save it as future work" in flat
    assert "skip it" in flat


def test_crew_sonnet_at_extra_high_effort_is_the_coordinator_floor():
    # Sonnet 5.5+ at extra-high effort is the default lowest model *and* effort.
    flat = " ".join(_compiled_crew_body().split())
    assert "Sonnet 5.5 (or newer) at extra-high effort" in flat
    assert "the **coordinator floor**" in flat
    assert "the default lowest model *and* effort `/crew` runs on" in flat


def test_crew_sonnet_floor_routes_fable_work_to_a_worker_and_escalates():
    # A Sonnet coordinator never absorbs fable-tier work or a call beyond it:
    # it routes fable work to a worker and raises the rest to the user.
    flat = " ".join(_compiled_crew_body().split())
    assert "Route fable-tier work to a fable or opus *worker* rather than doing it yourself" in flat
    assert "genuinely beyond what you can coordinate with confidence" in flat
    assert "hand that piece to a Fable or Opus session now" in flat


def test_crew_never_coordinates_below_the_floor():
    # Below the floor (Sonnet at lower effort, or Haiku) the pattern never repeats:
    # recommend switching up instead of coordinating.
    body = _compiled_crew_body()
    flat = " ".join(body.split())
    assert "do not run `/crew`" in body
    assert "the pattern never repeats below the coordinator floor" in flat
    assert "recommend `/effort xhigh` (on Sonnet) or `/model opus`" in flat
