"""``cohort recompile`` must preflight before it mutates, and ``--dry-run`` must predict (#319).

Audit r6 M1/M2/M3/M5 and TST-3/TST-5:

* M1 — a foreign file at a project destination is refused *before* staging is rebuilt, so a
  refused run leaves the repo byte-identical (in link mode a rebuilt staging tree would
  already serve the edited content through the existing links).
* M2 — ``recompile --project --dry-run`` runs the same preflight and prune planning as the
  real run: same exit code, same refusal, and ``would_place`` / ``would_prune`` in the JSON.
* M3 — hand-deleting the last project specialist prunes its placement; a *missing* or
  unreadable ``canonical/`` still never wipes the tier.
* M5 — the global ``recompile --dry-run`` lists additions the fresh compile would place.
* TST-3/5 — the project manifest lock is held while placing, and the dry-run writes nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

COHORT_SRC = Path(__file__).resolve().parents[1]
OLD_LINE = "Always review the OLD-MARKER schema first."
NEW_LINE = "Always review the NEW-MARKER schema first."


def _run(*args: str, cwd: Path, home: Path) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)  # Windows: Path.home() reads USERPROFILE, not HOME
    env.pop("COHORT_SOURCE", None)
    return subprocess.run(
        [sys.executable, "-m", "cohort", *args], cwd=cwd, capture_output=True, text=True, env=env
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


def _tree_snapshot(root: Path) -> str:
    """Hash of every path, file byte and link target under ``root`` (``.git`` excluded)."""
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root)
        if rel.parts and rel.parts[0] == ".git":
            continue
        h.update(str(rel).encode())
        if p.is_symlink():
            h.update(b"L" + os.readlink(p).encode())
        elif p.is_file():
            h.update(b"F" + p.read_bytes())
    return h.hexdigest()


@pytest.fixture
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture
def project_repo(tmp_path: Path, home: Path) -> Path:
    """A Cohort project holding one specialist, ``demo``, whose body carries ``OLD_LINE``."""
    repo = _git_repo(tmp_path / "repo")
    assert _run("init", "--source", str(COHORT_SRC), cwd=repo, home=home).returncode == 0
    body = tmp_path / "body.md"
    body.write_text(f"{OLD_LINE}\n", encoding="utf-8")
    added = _run(
        "add-specialist", "--name", "demo", "--display-name", "Demo", "--department", "Data",
        "--description", "Original description.", "--body-file", str(body), cwd=repo, home=home,
    )
    assert added.returncode == 0, added.stderr
    return repo


def _agents_src(repo: Path) -> Path:
    return repo / ".cohort" / "canonical" / "agents"


def _placed(repo: Path, name: str) -> Path:
    return repo / ".claude" / "agents" / f"{name}.md"


def _edit_demo_by_hand(repo: Path) -> None:
    src = _agents_src(repo) / "demo.md"
    text = src.read_text(encoding="utf-8")
    src.write_text(
        text.replace(OLD_LINE, NEW_LINE).replace("Original description.", "Edited description."),
        encoding="utf-8",
    )


def _hand_author_beta(repo: Path) -> None:
    """Author a second specialist, ``beta``, directly in the canonical source."""
    demo = (_agents_src(repo) / "demo.md").read_text(encoding="utf-8")
    (_agents_src(repo) / "beta.md").write_text(
        demo.replace("name: demo", "name: beta"), encoding="utf-8"
    )


def _foreign_file_at_beta(repo: Path) -> None:
    _placed(repo, "beta").write_text("a teammate's hand-written agent\n", encoding="utf-8")


# --- M1: preflight before any mutation ---------------------------------------


def test_recompile_project_refuses_a_foreign_file_before_staging_or_placing_anything(
    project_repo: Path, home: Path
):
    _edit_demo_by_hand(project_repo)
    _hand_author_beta(project_repo)
    _foreign_file_at_beta(project_repo)
    before = _tree_snapshot(project_repo)

    result = _run("recompile", "--project", cwd=project_repo, home=home)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "beta.md" in result.stderr
    assert _tree_snapshot(project_repo) == before
    placed = _placed(project_repo, "demo").read_text(encoding="utf-8")
    assert OLD_LINE in placed and NEW_LINE not in placed


# --- M2: the dry-run predicts the real run -----------------------------------


def test_recompile_project_dry_run_refuses_a_foreign_file_like_the_real_run(
    project_repo: Path, home: Path
):
    _edit_demo_by_hand(project_repo)
    _hand_author_beta(project_repo)
    _foreign_file_at_beta(project_repo)
    before = _tree_snapshot(project_repo)

    dry = _run("recompile", "--project", "--dry-run", cwd=project_repo, home=home)
    real = _run("recompile", "--project", cwd=project_repo, home=home)

    assert dry.returncode == real.returncode == 1, dry.stdout + dry.stderr
    assert "beta.md" in dry.stderr
    assert _tree_snapshot(project_repo) == before


def test_recompile_project_dry_run_json_lists_what_it_would_place_and_prune(
    project_repo: Path, home: Path
):
    _hand_author_beta(project_repo)
    assert _run("recompile", "--project", cwd=project_repo, home=home).returncode == 0
    (_agents_src(project_repo) / "beta.md").unlink()
    gamma = (_agents_src(project_repo) / "demo.md").read_text(encoding="utf-8")
    (_agents_src(project_repo) / "gamma.md").write_text(
        gamma.replace("name: demo", "name: gamma"), encoding="utf-8"
    )

    dry = _run("recompile", "--project", "--dry-run", "--json", cwd=project_repo, home=home)

    assert dry.returncode == 0, dry.stderr
    report = json.loads(dry.stdout)
    assert report["dry_run"] is True
    assert str(_placed(project_repo, "gamma")) in report["would_place"]
    assert str(_placed(project_repo, "beta")) in report["would_prune"]
    assert str(_placed(project_repo, "demo")) not in report["would_place"]

    real = _run("recompile", "--project", "--json", cwd=project_repo, home=home)
    assert real.returncode == 0, real.stderr
    applied = json.loads(real.stdout)
    assert applied["pruned"] == len(report["would_prune"])
    assert not _placed(project_repo, "beta").exists()
    assert _placed(project_repo, "gamma").exists()


def test_recompile_project_dry_run_text_names_the_prune(project_repo: Path, home: Path):
    _hand_author_beta(project_repo)
    assert _run("recompile", "--project", cwd=project_repo, home=home).returncode == 0
    (_agents_src(project_repo) / "beta.md").unlink()

    dry = _run("recompile", "--project", "--dry-run", cwd=project_repo, home=home)

    assert dry.returncode == 0, dry.stderr
    assert "prune 1" in dry.stdout
    assert _placed(project_repo, "beta").exists() or _placed(project_repo, "beta").is_symlink()


def test_recompile_project_dry_run_without_canonical_still_reports_a_dry_run(
    project_repo: Path, home: Path
):
    canonical = project_repo / ".cohort" / "canonical"
    os.rename(canonical, project_repo / ".cohort" / "canonical-moved-away")

    dry = _run("recompile", "--project", "--dry-run", "--json", cwd=project_repo, home=home)

    assert dry.returncode == 0, dry.stderr
    assert json.loads(dry.stdout)["dry_run"] is True


# --- TST-5: the dry-run writes nothing ---------------------------------------


def test_recompile_project_dry_run_leaves_the_repo_byte_identical(project_repo: Path, home: Path):
    _edit_demo_by_hand(project_repo)  # also changes the context roster's description
    _hand_author_beta(project_repo)
    (_agents_src(project_repo) / "demo.md").unlink()  # and a prune is pending
    before = _tree_snapshot(project_repo)

    dry = _run("recompile", "--project", "--dry-run", cwd=project_repo, home=home)

    assert dry.returncode == 0, dry.stderr
    assert _tree_snapshot(project_repo) == before


# --- M3: the last specialist is pruned; a missing source never wipes ----------


def test_removing_the_only_specialist_by_hand_prunes_its_placement(
    project_repo: Path, home: Path
):
    (_agents_src(project_repo) / "demo.md").unlink()

    result = _run("recompile", "--project", "--json", cwd=project_repo, home=home)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["pruned"] == 1
    placed = _placed(project_repo, "demo")
    assert not placed.exists() and not placed.is_symlink()


def test_removing_the_only_specialist_by_hand_prunes_its_copy(tmp_path: Path, home: Path):
    repo = _git_repo(tmp_path / "copyrepo")
    assert _run("init", "--source", str(COHORT_SRC), cwd=repo, home=home).returncode == 0
    canonical = _agents_src(repo)
    canonical.mkdir(parents=True, exist_ok=True)
    (canonical / "demo.md").write_text(
        "---\nname: demo\nkind: agent\nscope: project\ndescription: Demo.\ntargets: [all]\n"
        "department: Data\ntopology: specialist\nadvisory: true\ntools: [read, grep, glob]\n"
        "display_name: Demo\n---\nBody.\n",
        encoding="utf-8",
    )
    assert _run("recompile", "--project", "--copy", cwd=repo, home=home).returncode == 0
    placed = _placed(repo, "demo")
    assert placed.is_file() and not placed.is_symlink()
    (canonical / "demo.md").unlink()

    result = _run("recompile", "--project", "--copy", cwd=repo, home=home)

    assert result.returncode == 0, result.stderr
    assert not placed.exists()


def test_a_missing_canonical_source_never_wipes_the_tier(project_repo: Path, home: Path):
    os.rename(project_repo / ".cohort" / "canonical", project_repo / ".cohort" / "moved")

    result = _run("recompile", "--project", cwd=project_repo, home=home)

    assert result.returncode == 0, result.stderr
    assert _placed(project_repo, "demo").exists()


def test_a_canonical_source_that_is_not_a_directory_never_wipes_the_tier(
    project_repo: Path, home: Path
):
    canonical = project_repo / ".cohort" / "canonical"
    os.rename(canonical, project_repo / ".cohort" / "moved")
    canonical.write_text("not a directory\n", encoding="utf-8")

    result = _run("recompile", "--project", cwd=project_repo, home=home)

    assert result.returncode == 1, result.stdout + result.stderr
    assert _placed(project_repo, "demo").exists()


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX permission bits; root reads anything",
)
def test_an_unreadable_canonical_source_never_wipes_the_tier(project_repo: Path, home: Path):
    agents = _agents_src(project_repo)
    agents.chmod(0)
    try:
        result = _run("recompile", "--project", cwd=project_repo, home=home)
    finally:
        agents.chmod(0o755)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "cannot read" in result.stderr
    assert _placed(project_repo, "demo").exists()


# --- TST-3: the manifest lock is held while placing ---------------------------


def test_project_recompile_places_and_persists_under_the_manifest_lock(
    project_repo: Path, monkeypatch: pytest.MonkeyPatch
):
    from cohort import install

    held = {"depth": 0}
    seen: list[str] = []
    real_lock = install.manifest_lock
    real_apply = install.apply

    @contextmanager
    def observed_lock(path: Path) -> Iterator[None]:
        with real_lock(path):
            held["depth"] += 1
            try:
                yield
            finally:
                held["depth"] -= 1

    def observed_apply(*args: object, **kwargs: object) -> object:
        seen.append("held" if held["depth"] else "UNLOCKED")
        return real_apply(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(install, "manifest_lock", observed_lock)
    monkeypatch.setattr(install, "apply", observed_apply)
    _edit_demo_by_hand(project_repo)

    install.do_install_project(project_repo)

    assert seen == ["held"]


# --- M5: the global dry-run lists additions -----------------------------------


@pytest.fixture
def global_source(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    shutil.copytree(COHORT_SRC / "canonical", src / "canonical")
    return src


def test_global_recompile_dry_run_lists_an_agent_the_real_run_would_add(
    global_source: Path, home: Path
):
    first = _run("recompile", "--ide", "claude", "--source", str(global_source), cwd=home, home=home)
    assert first.returncode == 0, first.stderr
    counsel = (global_source / "canonical" / "agents" / "counsel.md").read_text(encoding="utf-8")
    (global_source / "canonical" / "agents" / "newbie.md").write_text(
        counsel.replace("name: counsel", "name: newbie"), encoding="utf-8"
    )
    newbie_dest = str(home / ".claude" / "agents" / "newbie.md")
    before = _tree_snapshot(home)

    dry = _run(
        "recompile", "--ide", "claude", "--source", str(global_source), "--dry-run", "--json",
        cwd=home, home=home,
    )

    assert dry.returncode == 0, dry.stderr
    assert _tree_snapshot(home) == before
    planned = json.loads(dry.stdout)
    would_apply = {o["dest"] for o in planned["ops"] if o["status"] == "applied"}
    assert newbie_dest in would_apply

    real = _run(
        "recompile", "--ide", "claude", "--source", str(global_source), "--json", cwd=home, home=home
    )
    assert real.returncode == 0, real.stderr
    applied = {o["dest"] for o in json.loads(real.stdout)["ops"] if o["status"] == "applied"}
    assert applied == would_apply
