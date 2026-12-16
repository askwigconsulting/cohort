"""Audit r6 M8 (#320): ``cohort deinit --dry-run`` must show the backup removal.

A full reverse deletes ``.cohort/state/backups/<install_id>/`` outside the op model, so a
preview built only from the manifest's ops hid that deletion. The preview must also refuse
what the real run refuses: a backup op whose recorded path leaves the backups root.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from cohort.install_model import CohortPaths

COHORT_SRC = Path(__file__).resolve().parents[1]


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test Dev"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.email", "dev@test.com"], cwd=path, check=True)
    (path / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=path, check=True)
    return path


def _run_cli(*args: str, repo: Path, home: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)  # Windows: Path.home() reads USERPROFILE, not HOME
    env.pop("COHORT_SOURCE", None)
    return subprocess.run(
        [sys.executable, "-m", "cohort", *args], cwd=repo, capture_output=True, text=True, env=env
    )


@pytest.fixture
def project(tmp_path: Path) -> tuple[Path, Path, CohortPaths, str]:
    """An initialised project, its throwaway home, its paths, and its install id."""
    repo = _git_repo(tmp_path / "repo")
    home = tmp_path / "home"
    home.mkdir()
    result = _run_cli("init", "--source", str(COHORT_SRC), repo=repo, home=home)
    assert result.returncode == 0, result.stderr
    paths = CohortPaths.for_project(repo)
    install_id = json.loads(paths.manifest.read_text(encoding="utf-8"))["install_id"]
    return repo, home, paths, install_id


def _preview(repo: Path, home: Path) -> list[dict[str, str]]:
    result = _run_cli("deinit", "--dry-run", "--json", repo=repo, home=home)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["ops"]


def test_deinit_dry_run_lists_the_backup_directory_it_would_delete(
    project: tuple[Path, Path, CohortPaths, str],
) -> None:
    repo, home, paths, install_id = project
    backup_dir = paths.backups / install_id
    (backup_dir / "nested").mkdir(parents=True)
    (backup_dir / "nested" / "displaced.txt").write_text("user file\n", encoding="utf-8")

    ops = _preview(repo, home)

    assert {"op": "rmtree", "dest": str(backup_dir), "action": "remove"} in ops
    assert (backup_dir / "nested" / "displaced.txt").exists()  # a preview writes nothing


def test_deinit_dry_run_claims_no_backup_removal_when_there_is_no_backup_directory(
    project: tuple[Path, Path, CohortPaths, str],
) -> None:
    repo, home, paths, install_id = project

    ops = _preview(repo, home)

    assert str(paths.backups / install_id) not in [op["dest"] for op in ops]


def test_the_real_deinit_removes_the_backup_directory_its_preview_named(
    project: tuple[Path, Path, CohortPaths, str],
) -> None:
    repo, home, paths, install_id = project
    backup_dir = paths.backups / install_id
    backup_dir.mkdir(parents=True)
    (backup_dir / "displaced.txt").write_text("user file\n", encoding="utf-8")
    assert str(backup_dir) in [op["dest"] for op in _preview(repo, home)]

    result = _run_cli("deinit", repo=repo, home=home)

    assert result.returncode == 0, result.stderr
    assert not backup_dir.exists()


def test_deinit_dry_run_refuses_a_backup_op_outside_the_backups_root(
    tmp_path: Path, project: tuple[Path, Path, CohortPaths, str],
) -> None:
    repo, home, paths, _install_id = project
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("not cohort's to move\n", encoding="utf-8")
    data = json.loads(paths.manifest.read_text(encoding="utf-8"))
    data["ops"].append(
        {"op": "backup", "ide": "project", "dest": str(repo / "restored.txt"), "backup": str(outside)}
    )
    paths.manifest.write_text(json.dumps(data), encoding="utf-8")

    result = _run_cli("deinit", "--dry-run", repo=repo, home=home)

    assert result.returncode != 0, result.stdout
    assert outside.read_text(encoding="utf-8") == "not cohort's to move\n"
    assert not (repo / "restored.txt").exists()
