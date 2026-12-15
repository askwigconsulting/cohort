"""Host git on an engine-touched worktree must never run engine-chosen code (#317).

An engine that can write the whole worktree can replace its ``.git`` (``mv .git``,
``git init``, ``git config core.fsmonitor <command>``). Any host-side git that then
*discovers* its repository from that directory runs the command as the user. These tests
play the engine's part by hand — no jail needed for the host half — and then call the real
host helpers; the last section runs the real bubblewrap argv to show the swap is refused
inside the jail in the first place.

The planted commands are POSIX shell scripts, so the module is skipped on Windows.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from cohort.engines import cli_doer, patch_proposal, ratchet
from test_ratchet import _require_bwrap_or_skip

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="the planted fsmonitor/hook commands are POSIX shell scripts; bwrap is Linux-only",
)

_IDENTITY = ("-c", "user.email=t@t.co", "-c", "user.name=t")


def _run(cwd: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), cwd=cwd, check=True, capture_output=True, text=True)


def _init_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _run(repo, "git", "init", "-q")
    (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
    _run(repo, "git", "add", "-A")
    _run(repo, "git", *_IDENTITY, "commit", "-q", "-m", "init")
    return repo


def _marker_writer(root: Path, name: str = "planted") -> tuple[Path, Path]:
    """An executable script that records having run, and the marker file it writes."""
    marker = root / f"{name}-RAN"
    script = root / f"{name}.sh"
    script.write_text(f"#!/bin/sh\necho ran >> '{marker}'\n", encoding="utf-8")
    script.chmod(0o755)
    return script, marker


def _engine_replaces_dot_git(worktree: Path, command: Path) -> None:
    """What a jailed engine did before the fix: swap the worktree's ``.git`` pointer for a
    repository of its own whose config names a command for the host's git to run."""
    (worktree / ".git").rename(worktree / ".git-orig")
    _run(worktree, "git", "init", "-q")
    _run(worktree, "git", "config", "core.fsmonitor", str(command))
    hooks = worktree / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    for hook in ("pre-commit", "post-index-change"):
        shutil.copy(command, hooks / hook)


@pytest.fixture
def attacked(tmp_path: Path) -> tuple[Path, Path, Path]:
    """``(repo, worktree, marker)``: a real engine worktree whose ``.git`` the engine
    replaced after Cohort created it."""
    repo = _init_repo(tmp_path)
    script, marker = _marker_writer(tmp_path)
    worktree = patch_proposal._create_worktree(repo)
    (worktree / "engine-wrote.txt").write_text("x\n", encoding="utf-8")
    _engine_replaces_dot_git(worktree, script)
    return repo, worktree, marker


# === (a)/(b) the host half: a replaced .git runs nothing ==================================


def test_planted_fsmonitor_really_fires_for_unhardened_git(
    attacked: tuple[Path, Path, Path],
) -> None:
    """Control: the trap is live. Plain ``git -C <worktree> add -A`` — what the host ran
    before the fix — executes the engine's command, so a clean marker below means the
    hardening held, not that the trap was a dud."""
    _, worktree, marker = attacked
    subprocess.run(["git", "-C", str(worktree), "add", "-A"], capture_output=True, check=False)
    assert marker.exists()


def test_doer_git_add_does_not_run_a_command_planted_by_replacing_dot_git(
    attacked: tuple[Path, Path, Path],
) -> None:
    _, worktree, marker = attacked
    try:
        cli_doer._git(worktree, "add", "-A")
    except cli_doer.DoerError:
        pass
    assert not marker.exists()


def test_doer_git_refuses_a_worktree_whose_dot_git_was_replaced(
    attacked: tuple[Path, Path, Path],
) -> None:
    """Running pinned git and returning a diff would hand the reviewer a booby-trapped
    worktree; the doer fails instead (and its caller removes the worktree)."""
    _, worktree, _ = attacked
    with pytest.raises(cli_doer.DoerError, match=r"\.git"):
        cli_doer._git(worktree, "add", "-A")


def test_listing_tracked_files_does_not_run_a_command_planted_by_replacing_dot_git(
    attacked: tuple[Path, Path, Path],
) -> None:
    """The ratchet re-lists the worktree's tracked files before every Codex dispatch —
    after the engine has already written to it — and ``git ls-files`` queries fsmonitor."""
    _, worktree, marker = attacked
    try:
        cli_doer._tracked_worktree_files(worktree)
    except cli_doer.DoerError:
        pass
    assert not marker.exists()


def test_ratchet_keep_does_not_run_a_command_planted_by_replacing_dot_git(
    attacked: tuple[Path, Path, Path],
) -> None:
    _, worktree, marker = attacked
    try:
        ratchet._keep(worktree, "ratchet i=1")
    except ratchet.RatchetError:
        pass
    assert not marker.exists()


def test_ratchet_revert_does_not_run_a_command_planted_by_replacing_dot_git(
    attacked: tuple[Path, Path, Path],
) -> None:
    _, worktree, marker = attacked
    try:
        ratchet._revert(worktree)
    except ratchet.RatchetError:
        pass
    assert not marker.exists()


def test_ratchet_stops_on_a_worktree_whose_dot_git_was_replaced(
    attacked: tuple[Path, Path, Path],
) -> None:
    """A swapped ``.git`` is not a failed iteration to shrug off: the worktree is left for
    a human to review, and plain git run there would execute the engine's command."""
    _, worktree, _ = attacked
    with pytest.raises(ratchet.RatchetError, match=r"\.git"):
        ratchet._keep(worktree, "ratchet i=1")
    with pytest.raises(ratchet.RatchetError, match=r"\.git"):
        ratchet._revert(worktree)


def test_cleanup_does_not_run_a_command_planted_by_replacing_dot_git(
    attacked: tuple[Path, Path, Path],
) -> None:
    repo, worktree, marker = attacked
    patch_proposal.cleanup_worktree(repo, worktree)
    assert not marker.exists()
    assert not worktree.exists()
    listed = _run(repo, "git", "worktree", "list", "--porcelain").stdout
    assert str(worktree) not in listed


def test_a_dot_git_pointer_redirected_to_an_engine_built_git_dir_is_refused(
    tmp_path: Path,
) -> None:
    """Subtler than ``git init``: keep ``.git`` a pointer file, but aim it at a git dir the
    engine built inside the worktree. The pin was taken before the engine ran, so the
    rewritten pointer is a tamper, not a new truth."""
    repo = _init_repo(tmp_path)
    script, marker = _marker_writer(tmp_path)
    worktree = patch_proposal._create_worktree(repo)
    evil = worktree / "evil-git-dir"
    _run(tmp_path, "git", "init", "-q", "--bare", str(evil))
    _run(evil, "git", "config", "core.fsmonitor", str(script))
    _run(evil, "git", "config", "core.bare", "false")
    (worktree / ".git").write_text(f"gitdir: {evil}\n", encoding="utf-8")

    with pytest.raises(cli_doer.DoerError, match=r"\.git"):
        cli_doer._git(worktree, "add", "-A")
    assert not marker.exists()


def test_a_worktree_first_seen_with_its_git_dir_inside_it_is_refused(tmp_path: Path) -> None:
    """A git dir the engine can write is never a trustworthy pin: an ordinary repository
    (``.git`` directory in the work tree) is refused rather than pinned."""
    repo = _init_repo(tmp_path)
    with pytest.raises(cli_doer.DoerError, match=r"\.git"):
        cli_doer._git(repo, "status")


# === the config layer, independent of the pin =============================================


def _plant_in_trusted_config(repo: Path, root: Path) -> Path:
    """Point the REAL repository's own config at the marker writer (fsmonitor + hooks), so
    the pinned git dir is the one carrying the trap. Returns the marker."""
    script, marker = _marker_writer(root, "configured")
    hooks = root / "hooks"
    hooks.mkdir()
    for hook in ("pre-commit", "post-index-change", "post-commit"):
        shutil.copy(script, hooks / hook)
    _run(repo, "git", "config", "core.fsmonitor", str(script))
    _run(repo, "git", "config", "core.hooksPath", str(hooks))
    return marker


def test_keep_and_revert_run_no_fsmonitor_or_hook_even_from_the_pinned_repo_config(
    tmp_path: Path,
) -> None:
    """``-c core.fsmonitor= -c core.hooksPath=/dev/null`` are checked on their own: the
    trap sits in the config git legitimately reads, so only those flags can stop it."""
    repo = _init_repo(tmp_path)
    worktree = patch_proposal._create_worktree(repo)
    marker = _plant_in_trusted_config(repo, tmp_path)

    # Control: unhardened git in the same worktree runs the configured command.
    (worktree / "control.txt").write_text("c\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(worktree), "add", "-A"], capture_output=True, check=False)
    assert marker.exists()
    marker.unlink()

    (worktree / "tracked.txt").write_text("two\n", encoding="utf-8")
    ratchet._keep(worktree, "ratchet i=1")
    (worktree / "tracked.txt").write_text("three\n", encoding="utf-8")
    (worktree / "stray.txt").write_text("s\n", encoding="utf-8")
    ratchet._revert(worktree)

    assert not marker.exists()
    assert (worktree / "tracked.txt").read_text(encoding="utf-8") == "two\n"   # kept, then reset
    assert not (worktree / "stray.txt").exists()
    subject = _run(repo, "git", "-c", "core.fsmonitor=", "-C", str(worktree),
                   "log", "-1", "--format=%s").stdout.strip()
    assert subject == "ratchet i=1"
    patch_proposal.cleanup_worktree(repo, worktree)


def test_doer_diff_runs_no_fsmonitor_from_the_pinned_repo_config_and_still_reports_the_change(
    tmp_path: Path,
) -> None:
    repo = _init_repo(tmp_path)
    worktree = patch_proposal._create_worktree(repo)
    marker = _plant_in_trusted_config(repo, tmp_path)
    (worktree / "new.txt").write_text("n\n", encoding="utf-8")

    cli_doer._git(worktree, "add", "-A")
    changed = cli_doer._git(worktree, "diff", "--cached", "--name-only").splitlines()

    assert changed == ["new.txt"]
    assert not marker.exists()
    patch_proposal.cleanup_worktree(repo, worktree)


def test_configured_ssh_command_is_not_used_by_hardened_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``core.sshCommand`` is a command too. A stub ``ssh`` first on PATH stands in for the
    real one, so nothing touches the network: the stub is what runs, never the configured
    command."""
    repo = _init_repo(tmp_path)
    worktree = patch_proposal._create_worktree(repo)
    script, marker = _marker_writer(tmp_path, "sshcommand")
    _run(repo, "git", "config", "core.sshCommand", str(script))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub_ran = tmp_path / "stub-ssh-RAN"
    stub = bin_dir / "ssh"
    stub.write_text(f"#!/bin/sh\necho ran >> '{stub_ran}'\nexit 1\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    remote = "ssh://cohort-test.invalid/nothing.git"

    # Control: without the hardening the configured command is what git runs.
    subprocess.run(["git", "-C", str(worktree), "ls-remote", remote],
                   capture_output=True, check=False, timeout=30)
    assert marker.exists() and not stub_ran.exists()
    marker.unlink()

    subprocess.run(
        patch_proposal.hardened_git_argv(worktree, "ls-remote", remote),
        env=patch_proposal.hardened_git_env(), capture_output=True, check=False, timeout=30,
    )
    assert not marker.exists()
    assert stub_ran.exists()
    patch_proposal.cleanup_worktree(repo, worktree)


# === the environment ======================================================================


def test_host_git_ignores_git_overrides_in_the_host_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``GIT_CONFIG_*`` in the environment is config by another door; the doer's git must
    not inherit it."""
    repo = _init_repo(tmp_path)
    worktree = patch_proposal._create_worktree(repo)
    script, marker = _marker_writer(tmp_path, "envconfig")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.fsmonitor")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(script))
    (worktree / "new.txt").write_text("n\n", encoding="utf-8")

    cli_doer._git(worktree, "add", "-A")
    ratchet._keep(worktree, "ratchet i=1")

    assert not marker.exists()
    monkeypatch.delenv("GIT_CONFIG_COUNT")
    patch_proposal.cleanup_worktree(repo, worktree)


def test_hardened_git_env_drops_host_secrets_and_git_redirections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COHORT_FAKE_HOST_SECRET", "leak-me")
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_EXEC_PATH",
                 "GIT_CONFIG_GLOBAL", "GIT_EXTERNAL_DIFF", "GIT_TEST_FSMONITOR"):
        monkeypatch.setenv(name, "/somewhere/else")

    env = patch_proposal.hardened_git_env()

    assert "leak-me" not in env.values()
    assert "/somewhere/else" not in env.values()
    assert env["PATH"] == os.environ["PATH"]
    assert env["GIT_TERMINAL_PROMPT"] == "0"


# === (c) the jail: the swap is refused where it would start ===============================

_SWAP_DOT_GIT = "mv .git .git-orig && git init -q . ; touch jail-wrote.txt"


def _assert_dot_git_survived_the_jail(
    worktree: Path, pointer: bytes, proc: subprocess.CompletedProcess[str]
) -> None:
    assert (worktree / "jail-wrote.txt").exists(), proc.stderr   # the jail ran; worktree is rw
    assert not (worktree / ".git-orig").exists(), "the jailed process moved .git aside"
    assert (worktree / ".git").is_file()
    assert (worktree / ".git").read_bytes() == pointer


def test_grok_jail_refuses_to_move_or_rewrite_the_worktree_dot_git(tmp_path: Path) -> None:
    _require_bwrap_or_skip()
    repo = _init_repo(tmp_path)
    worktree = patch_proposal._create_worktree(repo)
    pointer = (worktree / ".git").read_bytes()
    sandbox_home = tmp_path / "home"
    sandbox_home.mkdir()

    for attempt in ("mv .git .git-orig", "rm -f .git", "echo 'gitdir: /tmp/x' > .git"):
        argv = cli_doer._grok_sandbox_argv(worktree, sandbox_home, ["/bin/sh", "-c", attempt])
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        assert proc.returncode != 0, f"{attempt!r} succeeded inside the jail"
        assert (worktree / ".git").read_bytes() == pointer

    argv = cli_doer._grok_sandbox_argv(worktree, sandbox_home, ["/bin/sh", "-c", _SWAP_DOT_GIT])
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)
    _assert_dot_git_survived_the_jail(worktree, pointer, proc)
    # And the host's git, run after the jail, sees an intact worktree.
    assert "jail-wrote.txt" in cli_doer._git(worktree, "status", "--porcelain")
    patch_proposal.cleanup_worktree(repo, worktree)


def test_ratchet_evaluator_jail_refuses_the_swap_even_when_the_worktree_is_under_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The evaluator jail drops every read-only bind sourced from the real home (the
    vendor binary, its credentials). A TMPDIR under ``$HOME`` puts the worktree — and so
    its ``.git`` — there too, and the protection must survive that filter."""
    _require_bwrap_or_skip()
    repo = _init_repo(tmp_path)
    worktree = patch_proposal._create_worktree(repo)
    pointer = (worktree / ".git").read_bytes()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: worktree.parent.parent))
    sandbox_home = tmp_path / "eval-home"
    sandbox_home.mkdir()

    argv = ratchet._confined_evaluator_argv(worktree, sandbox_home, _SWAP_DOT_GIT)
    assert argv is not None
    proc = subprocess.run(argv, capture_output=True, text=True, timeout=30)

    _assert_dot_git_survived_the_jail(worktree, pointer, proc)
    patch_proposal.cleanup_worktree(repo, worktree)


def test_jail_argv_protects_dot_git_after_binding_the_worktree(tmp_path: Path) -> None:
    """Pure argv check (no bwrap needed): the read-only ``.git`` mount comes AFTER the
    read-write worktree bind — bwrap applies mounts in order, so the reverse would leave
    ``.git`` writable."""
    worktree = tmp_path / "wt"
    worktree.mkdir()
    argv = cli_doer._grok_sandbox_argv(worktree, tmp_path / "home", ["true"])
    dot_git = str(worktree / ".git")
    rw_bind = next(i for i, tok in enumerate(argv)
                   if tok == "--bind" and argv[i + 1] == str(worktree))
    ro_dot_git = next(i for i, tok in enumerate(argv)
                      if tok.startswith("--ro-bind") and argv[i + 1 : i + 3] == [dot_git, dot_git])
    assert ro_dot_git > rw_bind
    assert ro_dot_git < argv.index("--")


def test_keep_does_not_run_a_hook_the_engine_wrote_under_a_relative_hooks_path(
    tmp_path: Path,
) -> None:
    """Why hooks are off outright rather than left to the trusted config: a repository
    that tracks its hooks (``core.hooksPath=.githooks``, husky's ``.husky/_``) resolves
    that path inside the work tree — where the engine writes — so the ratchet's own commit
    would run an engine-authored ``pre-commit`` on the host."""
    repo = _init_repo(tmp_path)
    _run(repo, "git", "config", "core.hooksPath", ".githooks")
    script, marker = _marker_writer(tmp_path, "tracked-hook")
    worktree = patch_proposal._create_worktree(repo)
    (worktree / ".githooks").mkdir()
    shutil.copy(script, worktree / ".githooks" / "pre-commit")

    ratchet._keep(worktree, "ratchet i=1")

    assert not marker.exists()
    patch_proposal.cleanup_worktree(repo, worktree)
