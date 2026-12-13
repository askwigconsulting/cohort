"""Wording-lock for the coordinator floor across the multi-agent fan-outs.

The default lowest model *and* effort a fan-out coordinator may run on is Sonnet 5.5
(or newer) at extra-high effort. ``/crew`` locks the full protocol in
``test_crew_command``; this file locks that the *other* fan-outs and the shared memory
and registry state the same floor, so one of them cannot silently drift back to
"Fable or Opus only". If the wording is reworded, update these assertions deliberately.
"""

from __future__ import annotations

from pathlib import Path

from cohort.compile import compile_ide

REPO = Path(__file__).resolve().parents[1]


def _staged() -> dict[str, str]:
    """The compiled Claude tree, keyed by staged path, with each body whitespace-flattened."""
    return {
        sf.staged_rel: " ".join(sf.content.decode("utf-8").split())
        for sf in compile_ide(REPO, "claude").staged
    }


def test_scout_runs_from_the_coordinator_floor():
    body = _staged()["commands/scout.md"]
    assert "Sonnet 5.5 (or newer) at extra-high effort" in body
    assert "the **coordinator floor**" in body
    assert "recommend `/effort xhigh` or `/model opus`" in body


def test_audit_and_brainstorm_accept_the_coordinator_floor():
    staged = _staged()
    for name in ("audit", "brainstorm"):
        body = staged[f"commands/{name}.md"]
        assert "Sonnet 5.5 or newer at extra-high effort" in body, name
        assert "the coordinator floor" in body, name


def test_orchestration_memory_states_the_floor_and_never_below_it():
    corpus = _staged()["cohort/CLAUDE.cohort.md"]
    assert "Sonnet 5.5 (or newer) at extra-high effort is the coordinator floor" in corpus
    assert "Never orchestrate below the floor" in corpus
    assert "Never orchestrate below Opus" not in corpus


def test_model_tiers_registry_declares_the_floor():
    # docs/model-tiers.md is the single source for the floor, like the in-flight cap.
    doc = " ".join((REPO / "docs" / "model-tiers.md").read_text(encoding="utf-8").split())
    assert "## Coordinator floor" in doc
    assert "Sonnet **5.5** (or newer)" in doc
    assert "**extra-high** (`xhigh`; set with `/effort xhigh`)" in doc
