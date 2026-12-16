"""Copy-mode ownership checks: a user's edit to a placed copy is never destroyed (#328, TST-1).

Copy mode is the Windows default, so these two checks in ``cohort.executor`` are the
only thing standing between a user's hand-edit and silent data loss:

* **reverse COPY** — uninstall removes a copied file/dir only while its content still
  hashes to the ``tree_hash`` recorded at install time. A user-edited copy is foreign
  now and must be left in place.
* **classify COPY** — recompile overwrites a copy without a backup only while it still
  hashes to the recorded hash (our stale copy). A user-edited copy is a CLOBBER: refused
  without ``--force``, and backed up before replacement with it.

Audit r6 (M19) found that deleting either condition left the whole suite green. Each
test below goes red under the corresponding mutation; the executor-level tests pin the
contract directly and the CLI-level tests pin it end to end through ``install --copy``,
``recompile --copy`` and ``uninstall``. None needs symlinks, so all run on Windows.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from click.testing import Result
from typer.testing import CliRunner

from cohort.cli import app
from cohort.executor import ClobberRefused, apply, path_hash, preflight, reverse_full
from cohort.install_model import GLOBAL_IDE, CohortPaths, Op, OpStatus, OpType
from cohort.manifest import Manifest

COHORT_SRC = Path(__file__).resolve().parents[1]
USER_EDIT = "\n<!-- the user's own hand-edit -->\n"

runner = CliRunner()


def _copy_manifest() -> Manifest:
    return Manifest(install_id="ownership0001", created_at="2026-01-01T00:00:00+00:00", mode="copy")


@pytest.fixture()
def home(tmp_path: Path) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    return h


@pytest.fixture()
def src(tmp_path: Path) -> Path:
    """A source tree with a top-level file and a nested file to copy from."""
    d = tmp_path / "src"
    (d / "sub").mkdir(parents=True)
    (d / "file.txt").write_text("ours\n", encoding="utf-8")
    (d / "sub" / "nested.txt").write_text("nested ours\n", encoding="utf-8")
    return d


def _install_copy(op: Op, home: Path) -> tuple[CohortPaths, Manifest]:
    paths = CohortPaths(home=home)
    manifest = _copy_manifest()
    apply([op], paths, manifest, force=False)
    return paths, manifest


# --- reverse: uninstall keeps a user-edited copy ----------------------------------


def test_uninstall_removes_an_unedited_copy_mode_file(home: Path, src: Path) -> None:
    """Control: without an edit the copy is ours and uninstall does remove it — so the
    keep-the-edit tests below are not passing merely because reverse never removes."""
    dest = home / "copy.txt"
    paths, manifest = _install_copy(Op(OpType.COPY.value, GLOBAL_IDE, str(dest), src=str(src / "file.txt")), home)
    reverse_full(manifest, paths)
    assert not dest.exists()


def test_uninstall_keeps_a_user_edited_copy_mode_file(home: Path, src: Path) -> None:
    dest = home / "copy.txt"
    paths, manifest = _install_copy(Op(OpType.COPY.value, GLOBAL_IDE, str(dest), src=str(src / "file.txt")), home)
    with dest.open("a", encoding="utf-8") as fh:
        fh.write(USER_EDIT)

    result = reverse_full(manifest, paths)

    assert dest.read_text(encoding="utf-8") == "ours\n" + USER_EDIT
    assert result.skipped >= 1
    assert all(o.status != "removed" or o.op.dest != str(dest) for o in result.outcomes)


def test_uninstall_keeps_a_copy_mode_dir_with_a_user_edited_nested_file(home: Path, src: Path) -> None:
    dest = home / "copied_dir"
    paths, manifest = _install_copy(Op(OpType.COPY.value, GLOBAL_IDE, str(dest), src=str(src)), home)
    nested = dest / "sub" / "nested.txt"
    nested.write_text("the user rewrote this\n", encoding="utf-8")

    reverse_full(manifest, paths)

    assert nested.read_text(encoding="utf-8") == "the user rewrote this\n"
    assert (dest / "file.txt").exists()  # the whole dir is foreign now, not partially removed


def test_uninstall_keeps_a_copy_mode_dir_the_user_added_a_file_to(home: Path, src: Path) -> None:
    dest = home / "copied_dir"
    paths, manifest = _install_copy(Op(OpType.COPY.value, GLOBAL_IDE, str(dest), src=str(src)), home)
    (dest / "mine.txt").write_text("user file\n", encoding="utf-8")

    reverse_full(manifest, paths)

    assert (dest / "mine.txt").read_text(encoding="utf-8") == "user file\n"


# --- classify: recompile never overwrites a user-edited copy without a backup -----


def test_preflight_classifies_a_user_edited_recorded_copy_as_clobber(home: Path, src: Path) -> None:
    dest = home / "copy.txt"
    op = Op(OpType.COPY.value, GLOBAL_IDE, str(dest), src=str(src / "file.txt"))
    _, manifest = _install_copy(op, home)
    with dest.open("a", encoding="utf-8") as fh:
        fh.write(USER_EDIT)

    pf = preflight([op], manifest, force=False)

    assert [c.status for c in pf.classified] == [OpStatus.CLOBBER]


def test_recompile_refuses_to_overwrite_a_user_edited_copy_without_force(home: Path, src: Path) -> None:
    dest = home / "copy.txt"
    op = Op(OpType.COPY.value, GLOBAL_IDE, str(dest), src=str(src / "file.txt"))
    paths, manifest = _install_copy(op, home)
    with dest.open("a", encoding="utf-8") as fh:
        fh.write(USER_EDIT)
    (src / "file.txt").write_text("ours, upgraded\n", encoding="utf-8")  # a real upgrade

    with pytest.raises(ClobberRefused):
        apply([op], paths, manifest, force=False)

    assert dest.read_text(encoding="utf-8") == "ours\n" + USER_EDIT


def test_recompile_with_force_backs_up_a_user_edited_copy_before_replacing_it(home: Path, src: Path) -> None:
    dest = home / "copy.txt"
    op = Op(OpType.COPY.value, GLOBAL_IDE, str(dest), src=str(src / "file.txt"))
    paths, manifest = _install_copy(op, home)
    with dest.open("a", encoding="utf-8") as fh:
        fh.write(USER_EDIT)

    outcomes = apply([op], paths, manifest, force=True)

    backups = [o for o in outcomes if o.status == "backup"]
    assert len(backups) == 1
    assert Path(backups[0].op.backup or "").read_text(encoding="utf-8") == "ours\n" + USER_EDIT
    assert dest.read_text(encoding="utf-8") == "ours\n"


def test_recompile_refuses_a_copy_mode_dir_with_a_user_edited_nested_file(home: Path, src: Path) -> None:
    dest = home / "copied_dir"
    op = Op(OpType.COPY.value, GLOBAL_IDE, str(dest), src=str(src))
    paths, manifest = _install_copy(op, home)
    (dest / "sub" / "nested.txt").write_text("the user rewrote this\n", encoding="utf-8")
    before = path_hash(dest)

    with pytest.raises(ClobberRefused):
        apply([op], paths, manifest, force=False)

    assert path_hash(dest) == before


# --- end to end: install --copy / recompile --copy / uninstall ------------------------


@pytest.fixture()
def cli_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A throwaway HOME (and USERPROFILE, for Windows) with no COHORT_SOURCE leaking in."""
    h = tmp_path / "cli_home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("USERPROFILE", str(h))
    monkeypatch.delenv("COHORT_SOURCE", raising=False)
    return h


@pytest.fixture()
def office_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A private copy of the office source, so the test never reads the developer's checkout."""
    s = tmp_path / "office_src"
    s.mkdir()
    shutil.copytree(COHORT_SRC / "canonical", s / "canonical")
    shutil.copytree(COHORT_SRC / "adapters", s / "adapters")
    monkeypatch.setenv("COHORT_ADAPTERS_DIR", str(s / "adapters"))
    return s


def _recompile_copy(source: Path, *extra: str) -> Result:
    return runner.invoke(app, ["recompile", "--ide", "claude", "--copy", "--source", str(source), *extra])


@pytest.fixture()
def copied_agent(cli_home: Path, office_source: Path) -> Path:
    """A copy-mode claude install; returns one placed agent file (a real copy, not a link)."""
    installed = _recompile_copy(office_source)
    assert installed.exit_code == 0, installed.output
    agent = cli_home / ".claude" / "agents" / "counsel.md"
    assert agent.is_file() and not agent.is_symlink()
    return agent


def test_cli_uninstall_keeps_a_user_edited_copy_mode_agent(copied_agent: Path) -> None:
    original = copied_agent.read_text(encoding="utf-8")
    copied_agent.write_text(original + USER_EDIT, encoding="utf-8")

    result = runner.invoke(app, ["uninstall"])

    assert result.exit_code == 0, result.output
    assert copied_agent.read_text(encoding="utf-8") == original + USER_EDIT


def test_cli_recompile_refuses_a_user_edited_copy_mode_agent_then_force_backs_it_up(
    copied_agent: Path, cli_home: Path, office_source: Path
) -> None:
    original = copied_agent.read_text(encoding="utf-8")
    edited = original + USER_EDIT
    copied_agent.write_text(edited, encoding="utf-8")

    refused = _recompile_copy(office_source)
    assert refused.exit_code != 0, refused.output
    assert "refusing to overwrite" in refused.output
    assert copied_agent.read_text(encoding="utf-8") == edited

    forced = _recompile_copy(office_source, "--force")
    assert forced.exit_code == 0, forced.output
    assert copied_agent.read_text(encoding="utf-8") == original
    backed_up = [p for p in (cli_home / ".cohort" / "state" / "backups").rglob("counsel.md")]
    assert [p.read_text(encoding="utf-8") for p in backed_up] == [edited]
