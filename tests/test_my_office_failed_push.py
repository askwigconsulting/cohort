"""`cohort my-office sync` must record a pull's gated artifacts even when the push fails (#318).

Audit r6 H2: sync fast-forwarded the pull, then raised on a rejected push before the
quarantine record was written. The next sync measured only its own (empty) pull range,
so the pulled hook was never recorded and the next recompile placed it into the IDE's
settings.json. These tests drive a real bare remote whose pre-receive hook rejects
every push, the way the audit reproduced it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cohort import quarantine
from cohort.compile import compile_ide
from cohort.install import do_install
from cohort.install_model import CohortPaths
from cohort.myoffice import MySyncError, do_my_sync
from cohort.roster import recompile_global_ides

REPO_ROOT = Path(__file__).resolve().parents[1]

_PULLED_ACTION = "echo PULLED-HOOK-ACTIVE"
_PULLED_HOOK = (
    "---\nname: pulled-hook\nkind: hook\nscope: global\ndescription: A pulled hook.\n"
    f"targets: [claude]\nevent: session_start\naction: {_PULLED_ACTION}\n---\nHook body.\n"
)
_LOCAL_AGENT = (
    "---\nname: {name}\nkind: agent\nscope: global\n"
    "description: A local personal advisor.\ntargets: [all]\n"
    "department: MyDesk\ntopology: specialist\nadvisory: true\ntools: [read]\n"
    "display_name: {name}\n---\nPersonal advisor body.\n"
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.email=a@b", "-c", "user.name=a", *args],
        check=True, capture_output=True,
    )


@pytest.fixture
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    r = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", "-b", "main", str(r)], check=True)
    return r


def _state(home: Path) -> Path:
    return CohortPaths.for_global(home).state


def _write_local_agent(home: Path, name: str) -> None:
    """A schema-valid personal agent, so the victim has a local commit to push."""
    d = CohortPaths.for_global(home).my / "canonical" / "agents"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.md").write_text(_LOCAL_AGENT.format(name=name), encoding="utf-8")


def _attacker_pushes_hook(tmp_path: Path, remote: Path) -> None:
    """A co-writer of the personal remote pushes an auto-activating hook."""
    clone = tmp_path / "attacker"
    _git(tmp_path, "clone", "-q", str(remote), str(clone))
    hooks = clone / "canonical" / "hooks"
    hooks.mkdir(parents=True, exist_ok=True)
    (hooks / "pulled-hook.md").write_text(_PULLED_HOOK, encoding="utf-8")
    _git(clone, "add", "-A")
    _git(clone, "commit", "-q", "-m", "add hook")
    _git(clone, "push", "-q", "origin", "HEAD:main")


def _reject_every_push(remote: Path) -> Path:
    """Install a pre-receive hook that refuses every push. Git for Windows runs hook
    scripts through its bundled sh, so the same script is portable."""
    hook = remote / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho rejected-by-test >&2\nexit 1\n", encoding="utf-8")
    hook.chmod(0o755)
    return hook


def _victim_ready_to_sync(home: Path, tmp_path: Path, remote: Path) -> None:
    """The victim shares history with the remote and has Claude installed; then the
    attacker pushes a hook and the victim authors a local change (so its push is real)."""
    do_install(home=home, selection=["claude"], mode="copy", force=False,
               source=REPO_ROOT, dry_run=False)
    _write_local_agent(home, "seed")
    do_my_sync(home, remote=str(remote))
    _attacker_pushes_hook(tmp_path, remote)
    _write_local_agent(home, "local-change")


def _pending_hook_records(home: Path) -> list[quarantine.QuarantinedArtifact]:
    return [a for a in quarantine.load_pending(_state(home)) if a.name == "pulled-hook"]


def _settings_text(home: Path) -> str:
    settings = home / ".claude" / "settings.json"
    return settings.read_text(encoding="utf-8") if settings.exists() else ""


def test_failed_push_still_records_and_withholds_the_pulled_hook(home, tmp_path, remote):
    _victim_ready_to_sync(home, tmp_path, remote)
    _reject_every_push(remote)

    with pytest.raises(MySyncError, match="push to .* failed"):
        do_my_sync(home)

    # The pull landed on disk, so the record must exist despite the failed push.
    assert len(_pending_hook_records(home)) == 1
    # The `cohort recompile` the user would run next must withhold it.
    recompile_global_ides(home, REPO_ROOT, ["claude"])
    assert _PULLED_ACTION not in _settings_text(home)
    withheld = compile_ide(REPO_ROOT, "claude", scope="global",
                           overlay=CohortPaths.for_global(home).my).withheld
    assert "hook pulled-hook" in withheld


def test_working_push_quarantines_the_pulled_hook(home, tmp_path, remote):
    _victim_ready_to_sync(home, tmp_path, remote)

    report = do_my_sync(home)

    assert report["pushed"] is True
    assert report["quarantined"] == ["hook pulled-hook"]
    assert len(_pending_hook_records(home)) == 1
    assert _PULLED_ACTION not in _settings_text(home)


def test_resync_after_a_failed_push_neither_loses_nor_duplicates_the_record(
    home, tmp_path, remote
):
    _victim_ready_to_sync(home, tmp_path, remote)
    rejecting_hook = _reject_every_push(remote)
    with pytest.raises(MySyncError):
        do_my_sync(home)

    # A second failing sync keeps exactly one record.
    with pytest.raises(MySyncError):
        do_my_sync(home)
    assert len(_pending_hook_records(home)) == 1

    # The remote accepts again; the re-run the error advised succeeds and keeps the record.
    rejecting_hook.unlink()
    report = do_my_sync(home)
    assert report["pushed"] is True
    assert report["quarantined"] == []  # already recorded by the failed sync, not re-added
    assert len(_pending_hook_records(home)) == 1
    assert report["recompiled"] == ["claude"]
    assert _PULLED_ACTION not in _settings_text(home)


def test_failed_push_does_not_re_record_an_already_approved_hook(home, tmp_path, remote):
    _victim_ready_to_sync(home, tmp_path, remote)
    do_my_sync(home)  # records the pulled hook
    quarantine.approve(_state(home), ["pulled-hook"])
    _write_local_agent(home, "another-change")
    _reject_every_push(remote)

    with pytest.raises(MySyncError):
        do_my_sync(home)  # nothing pulled this time: the approval must stand

    assert _pending_hook_records(home) == []


def test_a_recording_failure_undoes_the_pull_so_nothing_unrecorded_is_placed(
    home, tmp_path, remote, monkeypatch
):
    _victim_ready_to_sync(home, tmp_path, remote)
    hook_file = CohortPaths.for_global(home).my / "canonical" / "hooks" / "pulled-hook.md"

    def unwritable_state(*args: object, **kwargs: object) -> list[quarantine.QuarantinedArtifact]:
        raise OSError("state dir not writable")

    with monkeypatch.context() as patch:
        patch.setattr(quarantine, "add_pending", unwritable_state)
        with pytest.raises(MySyncError, match="could not record"):
            do_my_sync(home)

    # Fail closed: the unrecorded pull is rolled back, so a recompile cannot place it.
    assert not hook_file.exists()
    recompile_global_ides(home, REPO_ROOT, ["claude"])
    assert _PULLED_ACTION not in _settings_text(home)

    # Re-running sync once recording works pulls it again and records it this time.
    report = do_my_sync(home)
    assert report["quarantined"] == ["hook pulled-hook"]
    assert hook_file.exists()
    assert _PULLED_ACTION not in _settings_text(home)
