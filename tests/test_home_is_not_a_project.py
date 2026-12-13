"""Project commands must never treat ``$HOME`` as a project (audit r6, H3).

With no ``.git`` above the cwd, ``find_repo_root`` falls back to the cwd itself. From
``$HOME`` that "project" is the global install — the same ``.cohort/`` and ``.claude/`` —
so a project command there acted on the global office. ``deinit --purge`` deleted
``~/.cohort`` including the personal layer (and its dry-run never said so);
``add-specialist`` wrote through ``~/.cohort/canonical`` into the office clone. ``init``
refused this from the start; these tests pin the same refusal on every command that
writes the project tier, and pin the ``--purge`` preview that names the ``.cohort`` removal.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

COHORT_SRC = Path(__file__).resolve().parents[1]


def _run(*args: str, cwd: Path, home: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)  # Windows: Path.home() reads USERPROFILE, not HOME
    env.pop("COHORT_SOURCE", None)
    return subprocess.run(
        [sys.executable, "-m", "cohort", *args], cwd=cwd, capture_output=True, text=True, env=env
    )


def _snapshot(*roots: Path) -> dict[str, tuple[str, bytes | str]]:
    """Every entry under ``roots`` (symlinks not followed): its kind and bytes/link target."""
    seen: dict[str, tuple[str, bytes | str]] = {}
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            for name in dirnames + filenames:
                path = Path(dirpath) / name
                if path.is_symlink():
                    seen[str(path)] = ("link", os.readlink(path))
                elif path.is_dir():
                    seen[str(path)] = ("dir", b"")
                else:
                    seen[str(path)] = ("file", path.read_bytes())
    return seen


@pytest.fixture
def global_install(tmp_path: Path) -> tuple[Path, Path]:
    """A global install in a throwaway HOME, built from a *copy* of the canonical source
    (so a command that wrongly wrote through the install could not touch this checkout),
    plus one personal-layer file the user would not want lost. Returns ``(home, source)``."""
    source = tmp_path / "src"
    shutil.copytree(COHORT_SRC / "canonical", source / "canonical")
    shutil.copytree(COHORT_SRC / "adapters", source / "adapters")
    home = tmp_path / "home"
    home.mkdir()
    done = _run(
        "recompile", "--ide", "claude", "--source", str(source), cwd=home, home=home
    )
    assert done.returncode == 0, done.stderr
    (home / ".cohort" / "my").mkdir(parents=True, exist_ok=True)
    (home / ".cohort" / "my" / "NOTES.md").write_text("personal, unpushed\n", encoding="utf-8")
    return home, source


HOME_COMMANDS = [
    pytest.param(["deinit", "--purge"], id="deinit-purge"),
    pytest.param(["deinit", "--purge", "--dry-run"], id="deinit-purge-dry-run"),
    pytest.param(["deinit"], id="deinit"),
    pytest.param(
        ["add-specialist", "--name", "zeta", "--display-name", "Zeta", "--department", "X",
         "--description", "A specialist."],
        id="add-specialist",
    ),
    pytest.param(["remove-specialist", "zeta"], id="remove-specialist"),
    pytest.param(
        ["add-memory", "--name", "zmem", "--description", "A memory.", "--to", "project"],
        id="add-memory-to-project",
    ),
]


@pytest.mark.parametrize("args", HOME_COMMANDS)
def test_project_commands_refuse_the_home_directory_and_change_nothing(
    global_install: tuple[Path, Path], args: list[str]
):
    home, source = global_install
    before = _snapshot(home / ".cohort", home / ".claude", source)

    result = _run(*args, cwd=home, home=home)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "home directory" in result.stderr
    assert _snapshot(home / ".cohort", home / ".claude", source) == before
    assert (home / ".cohort" / "my" / "NOTES.md").read_text(encoding="utf-8") == (
        "personal, unpushed\n"
    )


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test Dev"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@test.com"], cwd=path, check=True)
    (path / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return path


@pytest.fixture
def project(tmp_path: Path) -> tuple[Path, Path]:
    """A Cohort project in a throwaway HOME. Returns ``(repo, home)``."""
    home = tmp_path / "home"
    home.mkdir()
    repo = _git_repo(tmp_path / "repo")
    done = _run("init", "--source", str(COHORT_SRC), cwd=repo, home=home)
    assert done.returncode == 0, done.stderr
    return repo, home


def test_deinit_purge_dry_run_names_the_cohort_directory_it_would_delete(
    project: tuple[Path, Path]
):
    repo, home = project

    result = _run("deinit", "--purge", "--dry-run", cwd=repo, home=home)

    assert result.returncode == 0, result.stderr
    assert f"rmtree {repo / '.cohort'}" in result.stdout
    assert (repo / ".cohort").is_dir(), "a dry-run must delete nothing"


def test_deinit_dry_run_without_purge_does_not_claim_a_directory_removal(
    project: tuple[Path, Path]
):
    repo, home = project

    result = _run("deinit", "--dry-run", cwd=repo, home=home)

    assert result.returncode == 0, result.stderr
    assert "rmtree" not in result.stdout


def test_deinit_purge_still_works_in_a_real_project(project: tuple[Path, Path]):
    repo, home = project

    result = _run("deinit", "--purge", cwd=repo, home=home)

    assert result.returncode == 0, result.stderr
    assert not (repo / ".cohort").exists()
