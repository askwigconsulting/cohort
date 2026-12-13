"""``cohort recompile --project`` — the CLI entry to the project-tier writer.

Hand-editing ``.cohort/canonical/agents/<name>.md`` used to leave the compiled copy
(which ``.claude/agents/`` links to) and the specialist roster in ``project_context.md``
stale, with no command to refresh them. These tests drive the real CLI in a temp repo.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

COHORT_SRC = Path(__file__).resolve().parents[1]
OLD_LINE = "Always review the OLD-MARKER schema first."
NEW_LINE = "Always review the NEW-MARKER schema first."


def _run(*args: str, repo: Path, home: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)  # Windows: Path.home() reads USERPROFILE, not HOME
    env.pop("COHORT_SOURCE", None)
    return subprocess.run(
        [sys.executable, "-m", "cohort", *args], cwd=repo, capture_output=True, text=True, env=env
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
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture
def project_repo(tmp_path: Path, home: Path) -> Path:
    """A Cohort project holding one specialist, ``demo``, whose body carries ``OLD_LINE``."""
    repo = _git_repo(tmp_path / "repo")
    assert _run("init", "--source", str(COHORT_SRC), repo=repo, home=home).returncode == 0
    body = tmp_path / "body.md"
    body.write_text(f"{OLD_LINE}\n", encoding="utf-8")
    added = _run(
        "add-specialist", "--name", "demo", "--display-name", "Demo", "--department", "Data",
        "--description", "Original description.", "--body-file", str(body), repo=repo, home=home,
    )
    assert added.returncode == 0, added.stderr
    return repo


def _canonical(repo: Path) -> Path:
    return repo / ".cohort" / "canonical" / "agents" / "demo.md"


def _placed(repo: Path) -> str:
    return (repo / ".claude" / "agents" / "demo.md").read_text(encoding="utf-8")


def _edit_by_hand(repo: Path) -> None:
    """The report's repro: change the canonical source (body and description) directly."""
    src = _canonical(repo)
    text = src.read_text(encoding="utf-8")
    assert OLD_LINE in text
    src.write_text(
        text.replace(OLD_LINE, NEW_LINE).replace("Original description.", "Edited description."),
        encoding="utf-8",
    )


def test_hand_edited_specialist_stays_stale_until_recompile_project(project_repo: Path, home: Path):
    _edit_by_hand(project_repo)
    # `init` refreshes the context block but never recompiles the agents (the reported gap).
    assert _run("init", "--source", str(COHORT_SRC), repo=project_repo, home=home).returncode == 0
    assert OLD_LINE in _placed(project_repo)

    result = _run("recompile", "--project", repo=project_repo, home=home)

    assert result.returncode == 0, result.stderr
    placed = _placed(project_repo)
    assert NEW_LINE in placed and OLD_LINE not in placed
    context = (project_repo / ".cohort" / "project_context.md").read_text(encoding="utf-8")
    assert "Edited description." in context and "Original description." not in context


def test_recompile_project_dry_run_writes_nothing(project_repo: Path, home: Path):
    _edit_by_hand(project_repo)

    result = _run("recompile", "--project", "--dry-run", repo=project_repo, home=home)

    assert result.returncode == 0, result.stderr
    assert "(dry-run)" in result.stdout
    assert OLD_LINE in _placed(project_repo)


def test_global_dry_run_flag_also_makes_recompile_project_a_dry_run(project_repo: Path, home: Path):
    _edit_by_hand(project_repo)

    result = _run("--dry-run", "recompile", "--project", repo=project_repo, home=home)

    assert result.returncode == 0, result.stderr
    assert OLD_LINE in _placed(project_repo)


def test_recompile_project_json_reports_the_project_recompile(project_repo: Path, home: Path):
    _edit_by_hand(project_repo)

    result = _run("recompile", "--project", "--json", repo=project_repo, home=home)

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["action"] == "project-recompile"
    assert any(rel.endswith("agents/demo.md") for rel in report["staged"])


def test_recompile_project_twice_leaves_the_compiled_copy_unchanged(project_repo: Path, home: Path):
    _edit_by_hand(project_repo)
    assert _run("recompile", "--project", repo=project_repo, home=home).returncode == 0
    first = _placed(project_repo)

    again = _run("recompile", "--project", "--json", repo=project_repo, home=home)

    assert again.returncode == 0, again.stderr
    assert _placed(project_repo) == first
    assert json.loads(again.stdout)["pruned"] == 0


@pytest.mark.parametrize("flag", [["--ide", "claude"], ["--agents", "all"], ["--force"]])
def test_recompile_project_refuses_global_only_flags(project_repo: Path, home: Path, flag: list[str]):
    result = _run("recompile", "--project", *flag, repo=project_repo, home=home)

    assert result.returncode == 2
    assert flag[0] in result.stderr and "only apply to the global install" in result.stderr


@pytest.mark.parametrize("extra", [[], ["--dry-run"]])
def test_recompile_project_from_home_leaves_the_global_install_intact(
    home: Path, extra: list[str]
):
    # COR-1: with no .git above $HOME, the "project" resolved to $HOME itself, whose
    # .cohort/ and .claude/ are the global install — a project recompile there staged
    # nothing and left every global agent link dangling, while exiting 0.
    installed = _run(
        "recompile", "--ide", "claude", "--source", str(COHORT_SRC), repo=home, home=home
    )
    assert installed.returncode == 0, installed.stderr
    agents = home / ".claude" / "agents"
    before = sorted(p.name for p in agents.iterdir())
    assert before and all(p.exists() for p in agents.iterdir())

    result = _run("recompile", "--project", *extra, repo=home, home=home)

    assert result.returncode == 2
    assert "home directory" in result.stderr
    assert sorted(p.name for p in agents.iterdir()) == before
    assert all(p.exists() for p in agents.iterdir()), "a global agent link was left dangling"


def test_recompile_project_outside_a_cohort_project_says_to_run_init(tmp_path: Path, home: Path):
    repo = _git_repo(tmp_path / "plain")

    result = _run("recompile", "--project", repo=repo, home=home)

    assert result.returncode == 2
    assert "not a Cohort project" in result.stderr and "cohort init" in result.stderr
