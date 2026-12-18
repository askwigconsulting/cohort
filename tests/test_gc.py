"""`cohort gc` reclaims what Cohort leaves behind — and nothing else.

The motivating failure was real: doer and ratchet runs deliberately keep their worktree so
a human can review the diff, nothing ever collected them, and 1,592 accumulated over nine
days until the tmpfs quota gave out mid-test-run. These tests pin the two properties that
make an automatic deleter safe to ship — it removes only what Cohort created, and it does
not remove anything until asked.
"""

from __future__ import annotations

import json
import re

import subprocess
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cohort import gc
from cohort.cli import app

runner = CliRunner()


def _aged(path: Path, days: float) -> Path:
    """Backdate a path so age thresholds can be tested without waiting."""
    old = time.time() - days * 86400
    import os

    os.utime(path, (old, old))
    return path


def _proposal(tmp: Path, name: str, *, days: float, with_worktree: bool = True) -> Path:
    parent = tmp / f"cohort-proposal-{name}"
    parent.mkdir()
    (parent / "ratchet-results.tsv").write_text("x\n", encoding="utf-8")
    if with_worktree:
        (parent / "worktree").mkdir()
    return _aged(parent, days)


def test_scan_reports_without_removing_anything(tmp_path) -> None:
    """Dry-run is the default because reclaiming is deletion. Scanning must be inert."""
    stale = _proposal(tmp_path, "stale", days=30)

    report = gc.scan(min_age_days=7, temp_root=tmp_path)

    assert [i.path for i in report.items] == [stale]
    assert report.removed == []
    assert stale.exists()  # nothing touched


def test_recent_artifacts_are_left_alone(tmp_path) -> None:
    """Something created an hour ago is usually the thing someone is looking at."""
    _proposal(tmp_path, "fresh", days=0.04)
    assert gc.scan(min_age_days=7, temp_root=tmp_path).items == []


def test_only_cohorts_own_directories_are_candidates(tmp_path) -> None:
    """The prefix is the whole safety argument: never a path a user named."""
    _proposal(tmp_path, "mine", days=30)
    someone_elses = tmp_path / "important-user-data"
    someone_elses.mkdir()
    _aged(someone_elses, 400)
    (tmp_path / "tmpXYZ").mkdir()

    paths = [i.path for i in gc.scan(min_age_days=7, temp_root=tmp_path).items]

    assert someone_elses not in paths
    assert len(paths) == 1


def test_a_directory_with_no_worktree_is_reclaimable(tmp_path) -> None:
    """A run that failed before checkout, or one already half-reaped."""
    empty = _proposal(tmp_path, "empty", days=30, with_worktree=False)
    item = next(i for i in gc.scan(min_age_days=7, temp_root=tmp_path).items if i.path == empty)
    assert item.state == "empty" and item.safe_by_default


def test_a_worktree_git_no_longer_resolves_is_dead(tmp_path) -> None:
    """The unambiguous case: nothing can use it and no repo still lists it."""
    dead = _proposal(tmp_path, "dead", days=30)
    item = next(i for i in gc.scan(min_age_days=7, temp_root=tmp_path).items if i.path == dead)
    assert item.state == "dead" and item.safe_by_default


def test_a_live_worktree_is_reported_but_not_safe_by_default(tmp_path) -> None:
    """"Left for review" means someone may still want that diff — age alone is not
    evidence it is garbage."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
    (repo / "f.txt").write_text("1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i"],
        cwd=repo, check=True, capture_output=True,
    )
    parent = tmp_path / "cohort-proposal-live"
    parent.mkdir()
    subprocess.run(
        ["git", "worktree", "add", "--detach", str(parent / "worktree"), "HEAD"],
        cwd=repo, check=True, capture_output=True,
    )
    _aged(parent, 30)

    item = next(i for i in gc.scan(min_age_days=7, temp_root=tmp_path).items
                if i.path == parent)
    assert item.state == "live"
    assert not item.safe_by_default

    # And reclaim leaves it alone unless explicitly told otherwise.
    gc.reclaim(gc.scan(min_age_days=7, temp_root=tmp_path))
    assert parent.exists()


def test_reclaim_removes_the_safe_ones_and_reports_what_it_removed(tmp_path) -> None:
    dead = _proposal(tmp_path, "dead", days=30)
    empty = _proposal(tmp_path, "empty", days=30, with_worktree=False)

    report = gc.reclaim(gc.scan(min_age_days=7, temp_root=tmp_path))

    assert set(report.removed) == {dead, empty}
    assert not dead.exists() and not empty.exists()


def test_transcripts_keep_a_tail_however_old_they_are(tmp_path) -> None:
    """Transcripts are the record of what left the machine, so the newest are retained
    regardless of age — only the excess beyond the tail is a candidate."""
    tdir = tmp_path / "repo" / ".cohort" / "engine-transcripts"
    tdir.mkdir(parents=True)
    for i in range(1, 8):
        transcript = tdir / f"{i:04d}.jsonl"
        transcript.write_text("{}\n", encoding="utf-8")
        _aged(transcript, 30)

    report = gc.scan(
        repo_root=tmp_path / "repo", min_age_days=7, keep_transcripts=5,
        temp_root=tmp_path,
    )
    names = sorted(p.path.name for p in report.items if p.kind == "transcript")

    assert names == ["0001.jsonl", "0002.jsonl"]  # the two oldest only


def test_transcript_sort_is_numeric_across_the_9999_to_10000_boundary(tmp_path) -> None:
    """Filenames are zero-padded (`{n:04d}.jsonl`) but nothing enforces that padding
    forever. Lexicographic sort puts "10000.jsonl" between "1000.jsonl" and
    "1001.jsonl" — a name sort would treat the two *newest* transcripts (10000, 10001)
    as older than 9998/9999 and delete them instead of the actual oldest pair."""
    tdir = tmp_path / "repo" / ".cohort" / "engine-transcripts"
    tdir.mkdir(parents=True)
    for stem in ("9998", "9999", "10000", "10001"):
        transcript = tdir / f"{stem}.jsonl"
        transcript.write_text("{}\n", encoding="utf-8")
        _aged(transcript, 30)

    report = gc.scan(
        repo_root=tmp_path / "repo", min_age_days=7, keep_transcripts=2,
        temp_root=tmp_path,
    )
    names = sorted(p.path.name for p in report.items if p.kind == "transcript")

    # The two newest (10000, 10001) must be kept; 9998/9999 are the reclaim candidates.
    assert names == ["9998.jsonl", "9999.jsonl"]


_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def test_negative_keep_transcripts_is_rejected_by_the_cli(tmp_path, monkeypatch) -> None:
    """A negative `--keep-transcripts` has no sane meaning (`transcripts[:-k]` with a
    negative k would delete the |k| *newest*, not the excess), so the CLI must refuse it
    outright rather than silently doing the opposite of what the flag promises."""
    monkeypatch.setenv("HOME", str(tmp_path))
    result = runner.invoke(app, ["gc", "--keep-transcripts", "-1"])
    assert result.exit_code != 0
    # CI terminals colour the usage error; the option name is split by escape codes.
    assert "keep-transcripts" in _ANSI.sub("", result.output)


def test_nothing_to_do_is_not_an_error(tmp_path) -> None:
    report = gc.scan(min_age_days=7, temp_root=tmp_path)
    assert report.items == [] and report.reclaimable_bytes == 0


# --------------------------------------------------------------------------- #
# Scope: Cohort's own footprint, wherever it landed
# --------------------------------------------------------------------------- #


def test_all_projects_sweeps_every_repo_in_the_registry(tmp_path) -> None:
    """A project that merely *uses* Cohort should not have to visit each repo to reclaim
    what Cohort left there — the artifacts are Cohort's wherever they landed."""
    import json

    home = tmp_path / "home"
    other = tmp_path / "elsewhere" / "someproject"
    tdir = other / ".cohort" / "engine-transcripts"
    tdir.mkdir(parents=True)
    for i in range(1, 4):
        t = tdir / f"{i:04d}.jsonl"
        t.write_text("{}\n", encoding="utf-8")
        _aged(t, 30)
    state = home / ".cohort" / "state"
    state.mkdir(parents=True)
    (state / "projects.json").write_text(json.dumps({"projects": [str(other)]}), "utf-8")

    without = gc.scan(min_age_days=7, keep_transcripts=1, temp_root=tmp_path)
    assert without.items == []  # not this repo, so invisible without the flag

    with_flag = gc.scan(
        all_projects_home=home, min_age_days=7, keep_transcripts=1, temp_root=tmp_path
    )
    names = sorted(i.path.name for i in with_flag.items if i.kind == "transcript")
    assert names == ["0001.jsonl", "0002.jsonl"]


def test_a_repo_outside_the_registry_is_none_of_its_business(tmp_path) -> None:
    """The registry is the boundary. A repo Cohort was never initialised in is untouched
    even if it happens to contain a `.cohort` directory."""
    import json

    home = tmp_path / "home"
    stranger = tmp_path / "not-registered"
    tdir = stranger / ".cohort" / "engine-transcripts"
    tdir.mkdir(parents=True)
    t = tdir / "0001.jsonl"
    t.write_text("{}\n", encoding="utf-8")
    _aged(t, 400)
    state = home / ".cohort" / "state"
    state.mkdir(parents=True)
    (state / "projects.json").write_text(json.dumps({"projects": []}), "utf-8")

    report = gc.scan(
        all_projects_home=home, min_age_days=7, keep_transcripts=0, temp_root=tmp_path
    )
    assert report.items == []
    assert t.exists()


def test_working_notes_are_surfaced_but_never_deleted(tmp_path) -> None:
    """They are disposable by design, but an unpromoted note is the only copy of context a
    session meant to keep — and `gc` cannot tell promoted from unpromoted. Deleting them
    would destroy exactly what they exist to preserve."""
    notes = tmp_path / "repo" / ".cohort" / "state" / "working-memory"
    notes.mkdir(parents=True)
    note = notes / "20260101T000000Z-abc-note.md"
    note.write_text("staged context\n", encoding="utf-8")
    _aged(note, 90)

    report = gc.scan(repo_root=tmp_path / "repo", min_age_days=7, temp_root=tmp_path)
    item = next(i for i in report.items if i.kind == "working-note")
    assert not item.safe_by_default

    gc.reclaim(report)                      # even a full reclaim leaves it
    assert note.exists()


def test_include_live_still_does_not_delete_working_notes(tmp_path) -> None:
    """--include-live is about worktrees. Notes are excluded on a different ground, so the
    flag must not quietly sweep them up too."""
    notes = tmp_path / "repo" / ".cohort" / "state" / "working-memory"
    notes.mkdir(parents=True)
    note = notes / "n.md"
    note.write_text("x\n", encoding="utf-8")
    _aged(note, 90)

    gc.reclaim(
        gc.scan(repo_root=tmp_path / "repo", min_age_days=7, temp_root=tmp_path),
        include_live=True,
    )
    assert note.exists()


def test_the_report_separates_worktrees_from_working_notes(tmp_path) -> None:
    """A single "live" count lumped two things withheld for entirely different reasons.
    A reader saw 25 unreclaimable worktrees where there were 9, and diagnosed a leak from
    it (#258). A number wrong in the direction of alarm is worse than no number."""
    _proposal(tmp_path, "dead", days=30)
    notes = tmp_path / "repo" / ".cohort" / "state" / "working-memory"
    notes.mkdir(parents=True)
    for i in range(3):
        note = notes / f"n{i}.md"
        note.write_text("x\n", encoding="utf-8")
        _aged(note, 30)

    report = gc.scan(repo_root=tmp_path / "repo", min_age_days=7, temp_root=tmp_path)
    withheld = [i for i in report.items if not i.safe_by_default]

    assert sum(1 for i in withheld if i.kind == "working-note") == 3
    assert sum(1 for i in withheld if i.kind == "proposal-worktree") == 0


# --------------------------------------------------------------------------- #
# Scan budget: never run unbounded, never silently truncate
# --------------------------------------------------------------------------- #


def test_scan_stops_at_its_deadline_and_reports_what_it_missed(tmp_path) -> None:
    """Classifying a candidate shells out to git, so a directory full of stale proposals
    could otherwise make the supposedly-cheap, read-only `scan` run unbounded. Once the
    budget is spent, scan must stop and *say* how much it skipped rather than reporting
    a clean, empty-looking result that looks like nothing was ever there."""
    for i in range(5):
        _proposal(tmp_path, f"stale-{i}", days=30)

    report = gc.scan(min_age_days=7, temp_root=tmp_path, scan_deadline_seconds=0.0)

    assert report.items == []
    assert report.unexamined == 5  # every candidate was skipped, and it says so


def test_scan_with_a_generous_deadline_examines_everything(tmp_path) -> None:
    """A deadline that is never hit must behave exactly like an unbudgeted scan."""
    for i in range(5):
        _proposal(tmp_path, f"stale-{i}", days=30)

    report = gc.scan(min_age_days=7, temp_root=tmp_path, scan_deadline_seconds=60.0)

    assert len(report.items) == 5
    assert report.unexamined == 0


def test_scan_deadline_none_disables_the_budget(tmp_path) -> None:
    for i in range(5):
        _proposal(tmp_path, f"stale-{i}", days=30)

    report = gc.scan(min_age_days=7, temp_root=tmp_path, scan_deadline_seconds=None)

    assert len(report.items) == 5
    assert report.unexamined == 0


# --------------------------------------------------------------------------- #
# CLI: `--scan-deadline` plumbing, validation, and unexamined reporting (#306 T4)
# --------------------------------------------------------------------------- #


def test_scan_deadline_option_is_plumbed_to_scan(monkeypatch, tmp_path) -> None:
    """The CLI must forward the flag's value, not just accept it and drop it on the floor.

    ``cli.gc`` does ``from . import gc as gc_mod`` inside the command body, which binds the
    same module object already in ``sys.modules`` — so patching ``gc.scan`` here is visible
    to the CLI's call without needing to reach into ``cohort.cli`` internals.
    """
    captured: dict = {}

    def fake_scan(**kwargs):
        captured.update(kwargs)
        return gc.GcReport()

    monkeypatch.setattr(gc, "scan", fake_scan)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["gc", "--scan-deadline", "5"])

    assert result.exit_code == 0, result.output
    assert captured.get("scan_deadline_seconds") == 5.0


def test_scan_deadline_default_matches_the_gc_module_default(monkeypatch, tmp_path) -> None:
    """The CLI's Typer default is a separate literal (module-level import of `cohort.gc` is
    deferred, per `test_import_time.py`), so it must be pinned against drift rather than
    trusted to stay in sync by hand."""
    captured: dict = {}

    def fake_scan(**kwargs):
        captured.update(kwargs)
        return gc.GcReport()

    monkeypatch.setattr(gc, "scan", fake_scan)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["gc"])

    assert result.exit_code == 0, result.output
    assert captured.get("scan_deadline_seconds") == gc.DEFAULT_SCAN_DEADLINE_SECONDS


@pytest.mark.parametrize("bad", ["0", "-1", "-3.5", "nan", "inf", "-inf"])
def test_scan_deadline_rejects_non_positive_or_non_finite_values(bad: str, tmp_path) -> None:
    """0, negatives, NaN, and infinities have no sane meaning as a wall-clock budget, so the
    CLI must refuse them with a clear error rather than pass them through to `scan`."""
    result = runner.invoke(app, ["gc", "--scan-deadline", bad])
    assert result.exit_code == 2, result.output
    assert "scan-deadline" in result.output


def test_unexamined_candidates_are_reported_in_human_output(monkeypatch, tmp_path) -> None:
    def fake_scan(**kwargs):
        return gc.GcReport(unexamined=3)

    monkeypatch.setattr(gc, "scan", fake_scan)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["gc", "--scan-deadline", "0.001"])

    assert result.exit_code == 0, result.output
    assert "3" in result.output
    assert "not examined" in result.output
    assert "--scan-deadline" in result.output


def test_unexamined_candidates_are_reported_in_json_output(monkeypatch, tmp_path) -> None:
    def fake_scan(**kwargs):
        return gc.GcReport(unexamined=3)

    monkeypatch.setattr(gc, "scan", fake_scan)
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["gc", "--scan-deadline", "0.001", "--json"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["unexamined"] == 3


def test_unexamined_zero_prints_no_budget_message(tmp_path) -> None:
    """Default behaviour (an unbudgeted scan that reaches everything) must not grow a new
    line of noise."""
    result = runner.invoke(app, ["gc"])
    assert result.exit_code == 0, result.output
    assert "not examined" not in result.output


# --- classification never trusts the environment or the worktree's own linkage ------


def _repo_with_commit(path: Path) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i",
         "--allow-empty"],
        cwd=path, check=True, capture_output=True,
    )
    return path


def test_a_git_dir_in_the_environment_does_not_make_a_dead_worktree_look_live(
    tmp_path, monkeypatch
) -> None:
    repo = _repo_with_commit(tmp_path / "repo")
    dead = _proposal(tmp_path, "dead", days=30)
    monkeypatch.setenv("GIT_DIR", str(repo / ".git"))

    item = next(i for i in gc.scan(min_age_days=7, temp_root=tmp_path).items if i.path == dead)

    assert item.state == "dead"


def test_a_worktree_with_no_link_is_not_resolved_through_an_enclosing_repo(tmp_path) -> None:
    """``git -C`` discovers upward, so a temp dir inside a repo made every leftover live."""
    enclosing = _repo_with_commit(tmp_path / "repo")
    dead = _proposal(enclosing, "dead", days=30)

    item = next(i for i in gc.scan(min_age_days=7, temp_root=enclosing).items if i.path == dead)

    assert item.state == "dead"


def test_a_replaced_git_link_is_left_for_a_human_and_git_is_not_run_in_it(
    tmp_path, monkeypatch
) -> None:
    parent = _proposal(tmp_path, "tampered", days=30)
    (parent / "worktree" / ".git").mkdir()
    calls: list[list[str]] = []
    real_run = subprocess.run

    def recording_run(argv, *args, **kwargs):
        calls.append(list(argv))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(gc.subprocess, "run", recording_run)

    item = next(i for i in gc.scan(min_age_days=7, temp_root=tmp_path).items if i.path == parent)

    assert item.state == "live" and not item.safe_by_default
    assert calls == []


def test_the_stray_worktree_reclaim_ignores_a_git_dir_in_the_environment(
    tmp_path, monkeypatch
) -> None:
    from cohort.engines import patch_proposal
    from conftest import _reclaim_stray_proposal_worktree

    repo = _repo_with_commit(tmp_path / "repo")
    unrelated = _repo_with_commit(tmp_path / "unrelated")
    worktree = patch_proposal._create_worktree(repo)
    monkeypatch.setenv("GIT_DIR", str(unrelated / ".git"))

    _reclaim_stray_proposal_worktree(worktree.parent)

    monkeypatch.delenv("GIT_DIR")
    listed = subprocess.run(
        ["git", "worktree", "list", "--porcelain"], cwd=repo, check=True, capture_output=True,
        text=True,
    ).stdout
    assert "cohort-proposal-" not in listed
