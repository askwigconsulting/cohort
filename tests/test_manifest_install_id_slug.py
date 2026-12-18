"""Audit r6 M8 (#320): a tracked project manifest must not steer ``cohort deinit``.

``.cohort/state/manifest.json`` is machine-local state the default ``.gitignore`` excludes,
but a hostile repository can force-track one. Its ``install_id`` was joined onto the backups
directory and ``rmtree``'d, and its backup ops were ``move``d from anywhere. An *absolute*
``install_id`` replaces the base under ``Path`` joining, so no path guess was needed.

Every decoy below lives under ``tmp_path``; nothing here touches the real home.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from cohort import executor
from cohort import manifest as manifest_module
from cohort.executor import apply, reverse_full
from cohort.install import do_uninstall
from cohort.install_model import GLOBAL_IDE, CohortPaths, Op, OpType
from cohort.manifest import Manifest, ManifestCorruptError, load_manifest, new_install_id
from conftest import requires_symlinks

COHORT_SRC = Path(__file__).resolve().parents[1]

_UNSAFE_NON_PATH_VALUES: dict[str, Any] = {
    "parent-traversal": "../x",
    "bare-dotdot": "..",
    "bare-dot": ".",
    "nested": "a/b",
    "backslash-nested": "a\\b",
    "empty": "",
    "nul-byte": "ab\x00cd",
    "windows-drive": "C:\\x",
    "windows-drive-relative": "C:x",
    "windows-unc": "\\\\server\\share",
    "trailing-newline": "abc\n",
    "leading-space": " abc",
    "overlong": "a" * 65,
    "integer": 123,
    "null": None,
    "list": ["a"],
}


@pytest.fixture(autouse=True)
def _run_from_a_throwaway_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty backup path is ``"."``, so an unguarded reverse would move the working
    directory. Keep the process off the checkout so a regression can only ever hit a decoy."""
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)


def _write_manifest(path: Path, install_id: Any, extra_ops: list[dict[str, Any]] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "install_id": install_id,
                "created_at": "2026-01-01T00:00:00+00:00",
                "mode": "copy",
                "ides": ["project"],
                "ops": extra_ops or [],
            }
        ),
        encoding="utf-8",
    )


def _make_decoy(tmp_path: Path) -> Path:
    """A tree that must survive every refusal below."""
    decoy = tmp_path / "decoy"
    (decoy / "deep").mkdir(parents=True)
    (decoy / "precious.txt").write_text("keep me\n", encoding="utf-8")
    (decoy / "deep" / "nested.txt").write_text("keep me too\n", encoding="utf-8")
    return decoy


def _assert_decoy_intact(decoy: Path) -> None:
    assert (decoy / "precious.txt").read_text(encoding="utf-8") == "keep me\n"
    assert (decoy / "deep" / "nested.txt").read_text(encoding="utf-8") == "keep me too\n"


# --- the loader: install_id must be a bare slug -----------------------------


def test_load_manifest_refuses_an_absolute_install_id(tmp_path: Path) -> None:
    decoy = _make_decoy(tmp_path)
    manifest_path = tmp_path / "state" / "manifest.json"
    _write_manifest(manifest_path, str(decoy))

    with pytest.raises(ManifestCorruptError) as excinfo:
        load_manifest(manifest_path)

    assert str(manifest_path) in str(excinfo.value)
    assert "install_id" in str(excinfo.value)
    _assert_decoy_intact(decoy)


@pytest.mark.parametrize("unsafe", list(_UNSAFE_NON_PATH_VALUES), ids=list(_UNSAFE_NON_PATH_VALUES))
def test_load_manifest_refuses_a_non_slug_install_id(tmp_path: Path, unsafe: str) -> None:
    manifest_path = tmp_path / "state" / "manifest.json"
    _write_manifest(manifest_path, _UNSAFE_NON_PATH_VALUES[unsafe])

    with pytest.raises(ManifestCorruptError) as excinfo:
        load_manifest(manifest_path)

    assert "install_id" in str(excinfo.value)


@pytest.mark.parametrize("legitimate", ["proj00000001", "testid000001", "i", "id", "A-b_9", "0" * 64])
def test_load_manifest_accepts_the_legacy_hand_written_install_ids(
    tmp_path: Path, legitimate: str
) -> None:
    manifest_path = tmp_path / "state" / "manifest.json"
    _write_manifest(manifest_path, legitimate)

    loaded = load_manifest(manifest_path)

    assert loaded is not None
    assert loaded.install_id == legitimate


def test_load_manifest_accepts_every_id_cohort_generates(tmp_path: Path) -> None:
    manifest_path = tmp_path / "state" / "manifest.json"
    for _ in range(50):
        generated = new_install_id()
        _write_manifest(manifest_path, generated)

        loaded = load_manifest(manifest_path)

        assert loaded is not None
        assert loaded.install_id == generated


def test_a_persisted_manifest_round_trips_through_the_loader(tmp_path: Path) -> None:
    manifest_path = tmp_path / "state" / "manifest.json"
    manifest_path.parent.mkdir(parents=True)
    original = Manifest(install_id=new_install_id(), created_at="t", mode="copy", ides=["project"])
    original.persist(manifest_path)

    loaded = load_manifest(manifest_path)

    assert loaded is not None
    assert loaded.install_id == original.install_id


# --- end to end: the real CLI refuses and the decoy survives ----------------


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
def project(tmp_path: Path) -> tuple[Path, Path, CohortPaths]:
    """An initialised project repo plus a throwaway home."""
    repo = _git_repo(tmp_path / "repo")
    home = tmp_path / "home"
    home.mkdir()
    result = _run_cli("init", "--source", str(COHORT_SRC), repo=repo, home=home)
    assert result.returncode == 0, result.stderr
    return repo, home, CohortPaths.for_project(repo)


def _tamper_install_id(paths: CohortPaths, install_id: str) -> None:
    data = json.loads(paths.manifest.read_text(encoding="utf-8"))
    data["install_id"] = install_id
    paths.manifest.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize("flavour", ["absolute", "relative-traversal", "nested", "empty", "windows-drive"])
def test_deinit_refuses_an_unsafe_install_id_and_the_decoy_survives(
    tmp_path: Path, project: tuple[Path, Path, CohortPaths], flavour: str
) -> None:
    repo, home, paths = project
    decoy = _make_decoy(tmp_path)
    paths.backups.mkdir(parents=True, exist_ok=True)
    sentinel = paths.backups / "sentinel.txt"
    sentinel.write_text("backups root content\n", encoding="utf-8")
    install_ids = {
        "absolute": str(decoy),
        "relative-traversal": os.path.relpath(decoy, paths.backups),
        "nested": "a/b",
        "empty": "",
        "windows-drive": "C:\\x",
    }
    _tamper_install_id(paths, install_ids[flavour])

    result = _run_cli("deinit", repo=repo, home=home)

    assert result.returncode != 0, result.stdout
    _assert_decoy_intact(decoy)
    assert sentinel.read_text(encoding="utf-8") == "backups root content\n"
    assert paths.manifest.exists()  # nothing was torn down: the refusal is atomic


def test_deinit_refuses_a_backup_op_pointing_outside_the_backups_root(
    tmp_path: Path, project: tuple[Path, Path, CohortPaths]
) -> None:
    repo, home, paths = project
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("not cohort's to move\n", encoding="utf-8")
    data = json.loads(paths.manifest.read_text(encoding="utf-8"))
    data["ops"].append(
        {"op": "backup", "ide": "project", "dest": str(repo / "restored.txt"), "backup": str(outside)}
    )
    paths.manifest.write_text(json.dumps(data), encoding="utf-8")

    result = _run_cli("deinit", repo=repo, home=home)

    assert result.returncode != 0, result.stdout
    assert outside.read_text(encoding="utf-8") == "not cohort's to move\n"
    assert not (repo / "restored.txt").exists()
    assert paths.manifest.exists()  # nothing was torn down: the refusal is atomic


def test_deinit_dry_run_also_refuses_an_unsafe_install_id(
    tmp_path: Path, project: tuple[Path, Path, CohortPaths]
) -> None:
    repo, home, paths = project
    decoy = _make_decoy(tmp_path)
    _tamper_install_id(paths, str(decoy))

    result = _run_cli("deinit", "--dry-run", repo=repo, home=home)

    assert result.returncode != 0, result.stdout
    _assert_decoy_intact(decoy)


# --- the delete site re-validates even when the loader is bypassed ----------


def _global_paths(tmp_path: Path) -> CohortPaths:
    home = tmp_path / "home"
    CohortPaths(home=home).state.mkdir(parents=True)
    return CohortPaths(home=home)


@pytest.mark.parametrize("flavour", ["absolute", "relative-traversal", "nested", "empty"])
def test_reverse_full_refuses_an_unsafe_install_id_built_in_memory(
    tmp_path: Path, flavour: str
) -> None:
    paths = _global_paths(tmp_path)
    decoy = _make_decoy(tmp_path)
    install_ids = {
        "absolute": str(decoy),
        "relative-traversal": os.path.relpath(decoy, paths.backups),
        "nested": "a/b",
        "empty": "",
    }
    manifest = Manifest(install_id=install_ids[flavour], created_at="t", mode="copy")

    with pytest.raises(manifest_module.InvalidInstallIdError):
        reverse_full(manifest, paths)

    _assert_decoy_intact(decoy)


@requires_symlinks
def test_reverse_full_refuses_a_backups_dir_that_is_a_symlink_out_of_the_backups_root(
    tmp_path: Path,
) -> None:
    paths = _global_paths(tmp_path)
    decoy = _make_decoy(tmp_path)
    paths.backups.mkdir()
    (paths.backups / "abc123def456").symlink_to(decoy, target_is_directory=True)
    manifest = Manifest(install_id="abc123def456", created_at="t", mode="copy")

    with pytest.raises(executor.BackupEscapesRoot):
        reverse_full(manifest, paths)

    _assert_decoy_intact(decoy)


# --- backup ops: the recorded backup path must stay inside the backups root -


def _applied_copy_manifest(tmp_path: Path) -> tuple[CohortPaths, Manifest, Path]:
    """A real global install of one copied file, so reversing it does observable work."""
    paths = _global_paths(tmp_path)
    src = tmp_path / "src.txt"
    src.write_text("ours\n", encoding="utf-8")
    dest = paths.home / "placed.txt"
    manifest = Manifest(install_id="testid000001", created_at="t", mode="copy")
    apply([Op(OpType.COPY.value, GLOBAL_IDE, str(dest), src=str(src))], paths, manifest, force=False)
    assert dest.read_text(encoding="utf-8") == "ours\n"
    return paths, manifest, dest


def _hostile_backup_targets(paths: CohortPaths, outside: Path) -> dict[str, str]:
    inside = paths.backups / "testid000001"
    traversal = inside / os.path.relpath(outside, inside)
    return {
        "absolute-outside": str(outside),
        "traversal-out": str(traversal),
        "sibling-with-shared-prefix": str(paths.state / "backups-evil" / outside.name),
        "state-manifest": str(paths.manifest),
        "empty": "",
    }


@pytest.mark.parametrize(
    "flavour",
    ["absolute-outside", "traversal-out", "sibling-with-shared-prefix", "state-manifest", "empty"],
)
def test_reverse_full_refuses_a_backup_op_pointing_outside_the_backups_root(
    tmp_path: Path, flavour: str
) -> None:
    paths, manifest, placed = _applied_copy_manifest(tmp_path)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("not cohort's to move\n", encoding="utf-8")
    (paths.state / "backups-evil").mkdir()
    (paths.state / "backups-evil" / outside.name).write_text("evil sibling\n", encoding="utf-8")
    restore_to = paths.home / "restored.txt"
    manifest.ops.insert(
        0,
        Op(
            OpType.BACKUP.value, GLOBAL_IDE, str(restore_to),
            backup=_hostile_backup_targets(paths, outside)[flavour],
        ),
    )

    with pytest.raises(executor.BackupEscapesRoot):
        reverse_full(manifest, paths)

    assert outside.read_text(encoding="utf-8") == "not cohort's to move\n"
    assert (paths.state / "backups-evil" / outside.name).exists()
    assert paths.manifest.exists()
    assert not restore_to.exists()
    assert placed.read_text(encoding="utf-8") == "ours\n"  # atomic: nothing was reversed first


@requires_symlinks
def test_reverse_full_refuses_a_backup_path_that_escapes_through_a_symlink(tmp_path: Path) -> None:
    paths, manifest, placed = _applied_copy_manifest(tmp_path)
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "secret.txt").write_text("not cohort's to move\n", encoding="utf-8")
    (paths.backups / "testid000001").mkdir(parents=True)
    (paths.backups / "testid000001" / "link").symlink_to(outside_dir, target_is_directory=True)
    restore_to = paths.home / "restored.txt"
    manifest.ops.insert(
        0,
        Op(
            OpType.BACKUP.value, GLOBAL_IDE, str(restore_to),
            backup=str(paths.backups / "testid000001" / "link" / "secret.txt"),
        ),
    )

    with pytest.raises(executor.BackupEscapesRoot):
        reverse_full(manifest, paths)

    assert (outside_dir / "secret.txt").read_text(encoding="utf-8") == "not cohort's to move\n"
    assert not restore_to.exists()
    assert placed.exists()


def test_reverse_slice_refuses_a_backup_op_pointing_outside_the_backups_root(tmp_path: Path) -> None:
    paths, manifest, placed = _applied_copy_manifest(tmp_path)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("not cohort's to move\n", encoding="utf-8")
    restore_to = paths.home / "restored.txt"
    manifest.ides = [GLOBAL_IDE]
    manifest.ops.insert(
        0, Op(OpType.BACKUP.value, GLOBAL_IDE, str(restore_to), backup=str(outside))
    )

    with pytest.raises(executor.BackupEscapesRoot):
        executor.reverse_slice(manifest, paths, GLOBAL_IDE)

    assert outside.read_text(encoding="utf-8") == "not cohort's to move\n"
    assert not restore_to.exists()
    assert placed.exists()


def test_a_forced_install_refuses_to_back_a_file_up_into_an_unsafe_install_id_directory(
    tmp_path: Path,
) -> None:
    paths = _global_paths(tmp_path)
    decoy = _make_decoy(tmp_path)
    src = tmp_path / "src.txt"
    src.write_text("ours\n", encoding="utf-8")
    dest = paths.home / "placed.txt"
    dest.write_text("MINE\n", encoding="utf-8")
    manifest = Manifest(install_id=str(decoy), created_at="t", mode="copy")

    with pytest.raises(manifest_module.InvalidInstallIdError):
        apply([Op(OpType.COPY.value, GLOBAL_IDE, str(dest), src=str(src))], paths, manifest, force=True)

    assert dest.read_text(encoding="utf-8") == "MINE\n"  # the user's file was not moved away
    assert sorted(p.name for p in decoy.iterdir()) == ["deep", "precious.txt"]  # nothing landed in it


# --- the previews refuse what the real run refuses ----------------------------


@pytest.mark.parametrize("selection", [None, [GLOBAL_IDE]], ids=["whole", "slice"])
def test_uninstall_dry_run_refuses_a_backup_op_pointing_outside_the_backups_root(
    tmp_path: Path, selection: list[str] | None
) -> None:
    paths, manifest, _placed = _applied_copy_manifest(tmp_path)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("not cohort's to move\n", encoding="utf-8")
    manifest.ides = [GLOBAL_IDE]
    manifest.ops.insert(
        0,
        Op(OpType.BACKUP.value, GLOBAL_IDE, str(paths.home / "restored.txt"), backup=str(outside)),
    )
    manifest.persist(paths.manifest)

    with pytest.raises(executor.BackupEscapesRoot):
        do_uninstall(paths.home, selection, dry_run=True)


@requires_symlinks
def test_uninstall_dry_run_refuses_a_backups_dir_that_links_out_of_the_backups_root(
    tmp_path: Path,
) -> None:
    paths, manifest, _placed = _applied_copy_manifest(tmp_path)
    manifest.persist(paths.manifest)
    decoy = _make_decoy(tmp_path)
    paths.backups.mkdir(exist_ok=True)
    (paths.backups / manifest.install_id).symlink_to(decoy, target_is_directory=True)

    with pytest.raises(executor.BackupEscapesRoot):
        do_uninstall(paths.home, None, dry_run=True)

    _assert_decoy_intact(decoy)


def _run_cohort(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home))
    env["PYTHONPATH"] = str(COHORT_SRC / "cli")
    return subprocess.run(
        [sys.executable, "-m", "cohort", *args], cwd=home, env=env, capture_output=True, text=True
    )


@pytest.mark.parametrize("args", [("uninstall",), ("uninstall", "--dry-run")])
def test_cli_reports_a_corrupt_manifest_without_a_traceback(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    paths = _global_paths(tmp_path)
    paths.manifest.write_text("{not json", encoding="utf-8")

    result = _run_cohort(paths.home, *args)

    assert result.returncode == 1
    assert "could not be read as a manifest" in result.stderr
    assert "Traceback" not in result.stderr


def test_cli_deinit_reports_a_corrupt_manifest_without_a_traceback(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    state = repo / ".cohort" / "state"
    state.mkdir(parents=True)
    (state / "manifest.json").write_text("{not json", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), PYTHONPATH=str(COHORT_SRC / "cli"))

    result = subprocess.run(
        [sys.executable, "-m", "cohort", "deinit"], cwd=repo, env=env, capture_output=True, text=True
    )

    assert result.returncode == 1
    assert "could not be read as a manifest" in result.stderr
    assert "Traceback" not in result.stderr


def test_cli_reports_an_escaping_backup_path_without_a_traceback(tmp_path: Path) -> None:
    paths, manifest, _placed = _applied_copy_manifest(tmp_path)
    manifest.ops.insert(
        0,
        Op(
            OpType.BACKUP.value, GLOBAL_IDE, str(paths.home / "restored.txt"),
            backup=str(tmp_path / "outside.txt"),
        ),
    )
    manifest.persist(paths.manifest)

    result = _run_cohort(paths.home, "uninstall", "--dry-run")

    assert result.returncode == 1
    assert "refusing to move or delete" in result.stderr
    assert "Traceback" not in result.stderr


# --- controls: the legitimate round trip is unchanged -----------------------


def test_a_forced_install_backup_is_restored_and_its_directory_removed_on_reverse(
    tmp_path: Path,
) -> None:
    paths = _global_paths(tmp_path)
    src = tmp_path / "src.txt"
    src.write_text("ours\n", encoding="utf-8")
    dest = paths.home / "placed.txt"
    dest.write_text("MINE\n", encoding="utf-8")
    manifest = Manifest(install_id=new_install_id(), created_at="t", mode="copy")
    apply([Op(OpType.COPY.value, GLOBAL_IDE, str(dest), src=str(src))], paths, manifest, force=True)
    backup_op = next(o for o in manifest.ops if o.op == OpType.BACKUP.value)
    assert Path(backup_op.backup or "").read_text(encoding="utf-8") == "MINE\n"

    result = reverse_full(manifest, paths)

    assert dest.read_text(encoding="utf-8") == "MINE\n"
    assert result.restored == 1
    assert not (paths.backups / manifest.install_id).exists()
