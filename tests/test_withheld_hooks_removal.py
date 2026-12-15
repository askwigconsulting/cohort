"""#329 (audit r6 M17): withholding a hook AFTER it was merged into
``~/.claude/settings.json`` must remove it on the next recompile.

Two gaps let a withheld hook keep running:

- every hook withheld → no ``settings.hooks.json`` fragment is staged → no merge op
  is planned, so the previously merged entries are never revisited;
- some hooks withheld → the merge only walks the events still in the fragment, so a
  withheld hook on an event no surviving hook uses stays in the file *and* drops out
  of the manifest's ownership tags (no later uninstall removes it).

Removal is ownership-checked: only entries whose content hash Cohort recorded are
dropped; user-authored hooks in the same file are never touched. Every test runs
under a throwaway ``$HOME``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cohort import merge, quarantine

REPO_ROOT = Path(__file__).resolve().parents[1]

USER_BASH_HOOK = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user-bash"}]}
USER_START_HOOK = {"matcher": "", "hooks": [{"type": "command", "command": "echo user-start"}]}


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)  # Windows: Path.home() reads USERPROFILE
    env.pop("COHORT_SOURCE", None)
    proc = subprocess.run(
        [sys.executable, "-m", "cohort", *args], capture_output=True, text=True, env=env
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return proc


def _recompile(home: Path) -> subprocess.CompletedProcess[str]:
    return _run_cli(home, "recompile", "--ide", "claude", "--source", str(REPO_ROOT))


def _settings(home: Path) -> dict:
    return json.loads((home / ".claude" / "settings.json").read_text(encoding="utf-8"))


def _commands(home: Path) -> list[str]:
    return [
        h["command"]
        for entries in _settings(home).get("hooks", {}).values()
        for entry in entries
        for h in entry["hooks"]
    ]


def _owned_tags(home: Path) -> list[dict]:
    manifest = json.loads((home / ".cohort" / "state" / "manifest.json").read_text(encoding="utf-8"))
    for op in manifest["ops"]:
        if op["op"] == "merge" and op["dest"].endswith("settings.json"):
            return op.get("tags") or []
    return []


def _author_my_hook(home: Path, name: str, event: str) -> Path:
    hooks_dir = home / ".cohort" / "my" / "canonical" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    path = hooks_dir / f"{name}.md"
    path.write_text(
        f"---\nname: {name}\nkind: hook\nscope: global\ndescription: pulled probe hook\n"
        f"targets: [claude]\nevent: {event}\naction: echo {name}\n---\nProbe.\n",
        encoding="utf-8",
    )
    return path


def _withhold_my_hook(home: Path, path: Path) -> None:
    """Quarantine a my-layer hook exactly as a pull that introduced it would."""
    quarantine.add_pending(
        home / ".cohort" / "state",
        [
            quarantine.QuarantinedArtifact(
                kind="hook",
                name=path.stem,
                content_hash=quarantine.content_hash(path),
                first_seen="2026-12-14T00:00:00Z",
            )
        ],
    )


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    (h / ".claude").mkdir(parents=True)
    return h


# --- merge primitive ---------------------------------------------------------


def test_merge_hooks_drops_prior_entry_whose_event_left_the_fragment():
    ours_bash = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo ours"}]}
    ours_start = {"matcher": "", "hooks": [{"type": "command", "command": "echo start"}]}
    existing = {"hooks": {"PreToolUse": [USER_BASH_HOOK, ours_bash], "SessionStart": [ours_start]}}
    prior = [
        {"event": "PreToolUse", "entry_hash": merge.entry_hash(ours_bash)},
        {"event": "SessionStart", "entry_hash": merge.entry_hash(ours_start)},
    ]

    new, owned, skipped = merge.merge_hooks(existing, {"hooks": {"SessionStart": [ours_start]}}, prior)

    assert new == {"hooks": {"PreToolUse": [USER_BASH_HOOK], "SessionStart": [ours_start]}}
    assert owned == [{"event": "SessionStart", "entry_hash": merge.entry_hash(ours_start)}]
    assert skipped == 0


def test_merge_hooks_with_empty_fragment_removes_only_recorded_entries():
    ours = {"matcher": "", "hooks": [{"type": "command", "command": "echo ours"}]}
    existing = {"model": "x", "hooks": {"SessionStart": [USER_START_HOOK, ours]}}
    prior = [{"event": "SessionStart", "entry_hash": merge.entry_hash(ours)}]

    new, owned, _ = merge.merge_hooks(existing, {"hooks": {}}, prior)

    assert new == {"model": "x", "hooks": {"SessionStart": [USER_START_HOOK]}}
    assert owned == []


# --- end to end through `cohort recompile` ------------------------------------


def test_withheld_hook_on_event_no_other_hook_uses_is_removed_on_recompile(home: Path):
    _recompile(home)
    pulled = _author_my_hook(home, "pulled-bash-hook", "pre_command")
    _recompile(home)
    assert "echo pulled-bash-hook" in _commands(home)

    _withhold_my_hook(home, pulled)
    _recompile(home)

    assert "echo pulled-bash-hook" not in _commands(home)
    assert all(t["event"] != "PreToolUse" for t in _owned_tags(home))


def test_withheld_hook_on_shared_event_is_removed_on_recompile(home: Path):
    _recompile(home)
    pulled = _author_my_hook(home, "pulled-start-hook", "session_start")
    _recompile(home)
    assert "echo pulled-start-hook" in _commands(home)

    _withhold_my_hook(home, pulled)
    _recompile(home)

    assert "echo pulled-start-hook" not in _commands(home)


def test_withholding_every_office_artifact_removes_all_cohort_hooks(home: Path):
    _recompile(home)
    assert _commands(home), "the shipped office should place hooks"

    _run_cli(home, "office", "review", "--reset", "--all")
    _recompile(home)

    assert _commands(home) == []
    assert _owned_tags(home) == []


def test_user_authored_hooks_survive_when_withheld_hooks_are_removed(home: Path):
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [USER_BASH_HOOK], "SessionStart": [USER_START_HOOK]}}),
        encoding="utf-8",
    )
    _recompile(home)
    pulled = _author_my_hook(home, "pulled-bash-hook", "pre_command")
    _recompile(home)
    _withhold_my_hook(home, pulled)
    _run_cli(home, "office", "review", "--reset", "--all")

    _recompile(home)

    assert _settings(home)["hooks"] == {
        "PreToolUse": [USER_BASH_HOOK],
        "SessionStart": [USER_START_HOOK],
    }


def test_approved_hook_is_placed_again_after_being_withheld(home: Path):
    _recompile(home)
    pulled = _author_my_hook(home, "pulled-bash-hook", "pre_command")
    _recompile(home)
    _withhold_my_hook(home, pulled)
    _recompile(home)
    assert "echo pulled-bash-hook" not in _commands(home)

    _run_cli(home, "my-office", "approve", "pulled-bash-hook")
    _recompile(home)

    assert "echo pulled-bash-hook" in _commands(home)


def test_uninstall_after_withholding_leaves_no_cohort_hook_behind(home: Path):
    (home / ".claude" / "settings.json").write_text(
        json.dumps({"hooks": {"PreToolUse": [USER_BASH_HOOK]}}), encoding="utf-8"
    )
    _recompile(home)
    pulled = _author_my_hook(home, "pulled-bash-hook", "pre_command")
    _recompile(home)
    _withhold_my_hook(home, pulled)
    _recompile(home)

    _run_cli(home, "uninstall")

    assert _commands(home) == ["echo user-bash"]
