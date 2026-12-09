"""No canonical command or skill may take a Claude Code built-in's name.

A custom command or skill with a built-in name silently replaces the built-in, and for a
few reserved names (``ship``, ``steward``) Claude Code refuses to load the custom one at
all. Agents are exempt: they are not slash commands.

The name list is a dated copy of https://code.claude.com/docs/en/commands, so it cannot
catch a built-in added after that date. Refresh it from that page when one appears.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cohort.loader import load_artifact

REPO = Path(__file__).resolve().parents[1]

# Built-in commands, bundled skills and every alias of either, as of 2026-12-08.
BUILTIN_NAMES = frozenset(
    """
    access add-dir advisor agents allowed-tools android app artifact-capabilities
    artifact-diagramming artifacts auto-mode-setup autocompact autofix-pr background bashes
    batch bg branch btw bug cd checkpoint checkup chrome claude-api claude-approvals
    claude-in-chrome clear code-review color compact config context continue copy cost
    dataviz debug deep-research design design-login design-sync desktop diff doctor effort
    exit export extra-usage fast feedback fewer-permission-prompts focus fork goal heapdump
    help hooks ide import init insights install-github-app install-slack-app ios keybindings
    keybindings-help list-agents login logout loop mcp memory mobile model motion new
    output-style passes peers permissions plan plugin plugin-authoring powerup pr-comments
    privacy-settings proactive quit radio rate-limit-options rc recap release-notes
    reload-plugins reload-skills remote-control remote-env rename reset restart resume
    review rewind routines run run-skill-generator sandbox schedule scroll-speed
    security-review settings setup-bedrock setup-vertex share ship ship-local simplify
    skill-doctor skills slides stats status statusline steward stickers stop subtask tasks
    team-onboarding teleport terminal-setup theme tp tui ultraplan ultrareview undo update
    update-config upgrade usage usage-credits verify vim voice web-setup whiteboard
    workflow-authoring workflows
    """.split()
)

# Deliberate collisions. ``update`` is only an alias of the built-in ``/restart``.
ALLOWED_COLLISIONS = frozenset({"update"})

SLASH_ARTIFACTS = sorted(
    [*(REPO / "canonical" / "commands").glob("*.md"), *(REPO / "canonical" / "skills").glob("*.md")]
)


@pytest.mark.parametrize("path", SLASH_ARTIFACTS, ids=lambda path: f"{path.parent.name}/{path.stem}")
def test_canonical_slash_name_does_not_take_a_builtin_name(path: Path) -> None:
    frontmatter = load_artifact(path).frontmatter
    assert frontmatter is not None, f"{path.relative_to(REPO)} has unreadable frontmatter"
    names = {path.stem, frontmatter["name"], frontmatter.get("invocation", path.stem)}
    taken = (names & BUILTIN_NAMES) - ALLOWED_COLLISIONS
    assert not taken, (
        f"{path.relative_to(REPO)} takes a Claude Code built-in name: {sorted(taken)}. "
        "Rename it."
    )
