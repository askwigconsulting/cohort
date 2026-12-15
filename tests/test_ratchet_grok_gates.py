"""Gate tests for the ratchet's proposal phase (audit r6 M7, issue #323).

A *default* ``ratchet grok`` run (no ``--footprint``) used to skip the path/sensitive-file
gate entirely and secret-scan only the task, so an engine's patch could write
``.env.example``, a CI workflow or the executed worktree's own ``.git`` pointer, and the
assembled instruction (task + the repo's ``project_context.md``) rode to the vendor
unscanned and uncapped. The Codex branch likewise ignored ``--footprint`` altogether.

Every vendor call here is a fake: ``xai_agentic.run_agentic`` and
``cli_doer.run_codex_in_worktree`` are replaced, so nothing touches a network or a real CLI.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cohort.cli import app
from cohort.engines import cli_doer, gates, patch_proposal, ratchet, xai_agentic

_EVAL = "python read.py"
_READ_PY = 'import os\nprint(open("metric.txt").read() if os.path.exists("metric.txt") else "")\n'
# Assembled at runtime so no scanner flags this file; matches the AWS access-key shape.
_AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"


def _init_git_repo(root: Path, files: dict[str, str]) -> None:
    """Commit ``files`` (plus the metric reader) as the repo's only commit."""
    files = {**files, "read.py": _READ_PY}
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, capture_output=True)
    for rel, content in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t.co", "-c", "user.name=t", "commit", "-q", "-m", "init"],
        cwd=root, check=True, capture_output=True,
    )


class _FinalAnswer:
    """The shape of ``xai_agentic.AgenticResult`` the ratchet reads."""

    stopped_reason = "final"

    def __init__(self, text: str) -> None:
        self.text = text


def _patch_json(
    *, new_files: dict[str, str] | None = None, edits: list[dict[str, str]] | None = None
) -> str:
    """The JSON wire contract grok's final answer must follow."""
    return json.dumps({
        "summary": "s",
        "edits": edits or [],
        "new_files": [{"path": p, "content": c} for p, c in (new_files or {}).items()],
    })


def _grok_answers(monkeypatch: pytest.MonkeyPatch, text: str) -> list[str]:
    """Fake grok's agentic loop: record each dispatched instruction, answer with ``text``."""
    dispatched: list[str] = []

    def fake_agentic(instruction: str, **kwargs: object) -> _FinalAnswer:
        dispatched.append(instruction)
        return _FinalAnswer(text)

    monkeypatch.setattr(xai_agentic, "run_agentic", fake_agentic)
    return dispatched


def _propose_grok(
    repo_root: Path,
    worktree: Path,
    *,
    footprint: list[str] | None = None,
    project_context_text: str = "",
) -> None:
    ratchet._propose_into_worktree(
        "grok", "make it faster", worktree, repo_root=repo_root, model=None,
        footprint=footprint, project_context_text=project_context_text,
        timeout=1.0, max_wire_bytes=10_000_000,
    )


def _propose_codex(
    repo_root: Path, worktree: Path, *, footprint: list[str] | None = None
) -> None:
    ratchet._propose_into_worktree(
        "gpt", "make it faster", worktree, repo_root=repo_root, model=None,
        footprint=footprint, project_context_text="", timeout=1.0, max_wire_bytes=10_000_000,
    )


def _git_status(worktree: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(worktree), "status", "--porcelain"],
        capture_output=True, text=True, check=True,
    ).stdout


# === Default (no --footprint) grok run: the path / sensitive-file gate still applies ====


@pytest.mark.parametrize("sensitive_path", [".env.example", ".github/workflows/x.yml"])
def test_default_grok_run_refuses_a_patch_that_writes_a_sensitive_new_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sensitive_path: str
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n"})
    _grok_answers(monkeypatch, _patch_json(new_files={sensitive_path: "X=1\n"}))
    worktree = patch_proposal._create_worktree(tmp_path)

    with pytest.raises(gates.PathViolationError):
        _propose_grok(tmp_path, worktree, footprint=None)

    assert not (worktree / sensitive_path).exists()
    assert _git_status(worktree) == ""


def test_default_grok_run_refuses_a_patch_that_rewrites_the_worktree_git_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n"})
    worktree = patch_proposal._create_worktree(tmp_path)
    pointer_before = (worktree / ".git").read_text(encoding="utf-8")
    assert pointer_before.startswith("gitdir: ")
    _grok_answers(monkeypatch, _patch_json(
        edits=[{"path": ".git", "search": "gitdir: ", "replace": "gitdir: /nowhere/"}]
    ))

    with pytest.raises(gates.PathViolationError):
        _propose_grok(tmp_path, worktree, footprint=None)

    assert (worktree / ".git").read_text(encoding="utf-8") == pointer_before


def test_default_grok_ratchet_aborts_with_a_path_violation_instead_of_climbing_over_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n"})
    _grok_answers(monkeypatch, _patch_json(new_files={".env.example": "X=1\n"}))

    with pytest.raises(gates.PathViolationError, match=r"\.env\.example"):
        ratchet.run_ratchet(
            "grok", "make it faster", repo_root=tmp_path, evaluator_cmd=_EVAL, budget=2,
        )


def test_default_grok_run_still_applies_an_ordinary_patch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n"})
    worktree = patch_proposal._create_worktree(tmp_path)
    _grok_answers(monkeypatch, _patch_json(new_files={"src/fast.py": "VALUE = 1\n"}))

    _propose_grok(tmp_path, worktree, footprint=None)

    assert (worktree / "src" / "fast.py").read_text(encoding="utf-8") == "VALUE = 1\n"


def test_declared_footprint_still_refuses_a_path_outside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n"})
    worktree = patch_proposal._create_worktree(tmp_path)
    _grok_answers(monkeypatch, _patch_json(new_files={"docs/notes.md": "hi\n"}))

    with pytest.raises(gates.PathViolationError, match="outside-footprint"):
        _propose_grok(tmp_path, worktree, footprint=["src/"])

    assert not (worktree / "docs").exists()


# === The assembled grok instruction is secret-scanned and capped before dispatch =======


def test_grok_ratchet_refuses_a_secret_committed_in_project_context_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {
        "metric.txt": "10\n",
        ".cohort/project_context.md": f"# Context\n\naws access key: {_AWS_KEY}\n",
    })
    dispatched = _grok_answers(monkeypatch, _patch_json())

    with pytest.raises(gates.SecretFoundError):
        ratchet.run_ratchet(
            "grok", "make it faster", repo_root=tmp_path, evaluator_cmd=_EVAL, budget=1,
        )

    assert dispatched == []


def test_grok_ratchet_refuses_a_secret_in_the_context_the_caller_passes_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n"})
    worktree = patch_proposal._create_worktree(tmp_path)
    dispatched = _grok_answers(monkeypatch, _patch_json())

    with pytest.raises(gates.SecretFoundError):
        _propose_grok(tmp_path, worktree, project_context_text=f"deploy with {_AWS_KEY}\n")

    assert dispatched == []


def test_grok_ratchet_refuses_an_oversized_assembled_instruction_before_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {
        "metric.txt": "10\n",
        ".cohort/project_context.md": "context line\n" * 20_000,
    })
    dispatched = _grok_answers(monkeypatch, _patch_json())

    with pytest.raises(gates.PayloadTooLargeError):
        ratchet.run_ratchet(
            "grok", "make it faster", repo_root=tmp_path, evaluator_cmd=_EVAL, budget=1,
        )

    assert dispatched == []


def test_grok_ratchet_dispatches_an_ordinary_instruction_with_the_project_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {
        "metric.txt": "10\n",
        ".cohort/project_context.md": "# Context\n\nPrefer small pure functions.\n",
    })
    dispatched = _grok_answers(monkeypatch, _patch_json(new_files={"src/fast.py": "VALUE = 1\n"}))

    ratchet.run_ratchet(
        "grok", "make it faster", repo_root=tmp_path, evaluator_cmd=_EVAL, budget=1,
    )

    assert len(dispatched) == 1
    assert "Prefer small pure functions." in dispatched[0]


# === `ratchet gpt --footprint`: the Codex branch honours the declared scope ============


def test_codex_ratchet_refuses_and_reverts_an_edit_outside_the_declared_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n", "src/a.py": "A = 1\n"})
    worktree = patch_proposal._create_worktree(tmp_path)

    def fake_codex(worktree: Path, task: str, **kwargs: object) -> None:
        (worktree / "src" / "a.py").write_text("A = 2\n", encoding="utf-8")
        (worktree / "docs").mkdir()
        (worktree / "docs" / "notes.md").write_text("stray\n", encoding="utf-8")

    monkeypatch.setattr(cli_doer, "run_codex_in_worktree", fake_codex)

    with pytest.raises(gates.PathViolationError, match="docs/notes.md"):
        _propose_codex(tmp_path, worktree, footprint=["src/"])

    assert not (worktree / "docs" / "notes.md").exists()
    assert (worktree / "src" / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert _git_status(worktree) == ""


def test_codex_ratchet_refuses_a_deletion_outside_the_declared_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n", "src/a.py": "A = 1\n", "README.md": "hi\n"})
    worktree = patch_proposal._create_worktree(tmp_path)
    monkeypatch.setattr(
        cli_doer, "run_codex_in_worktree",
        lambda worktree, task, **kw: (worktree / "README.md").unlink(),
    )

    with pytest.raises(gates.PathViolationError, match="README.md"):
        _propose_codex(tmp_path, worktree, footprint=["src/"])

    assert (worktree / "README.md").read_text(encoding="utf-8") == "hi\n"


def test_codex_ratchet_keeps_an_edit_inside_the_declared_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n", "src/a.py": "A = 1\n"})
    worktree = patch_proposal._create_worktree(tmp_path)
    monkeypatch.setattr(
        cli_doer, "run_codex_in_worktree",
        lambda worktree, task, **kw: (worktree / "src" / "a.py").write_text("A = 2\n", encoding="utf-8"),
    )

    _propose_codex(tmp_path, worktree, footprint=["src/"])

    assert (worktree / "src" / "a.py").read_text(encoding="utf-8") == "A = 2\n"


def test_codex_ratchet_does_not_blame_codex_for_files_the_baseline_evaluator_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n", "src/a.py": "A = 1\n"})
    worktree = patch_proposal._create_worktree(tmp_path)
    (worktree / "build").mkdir()
    (worktree / "build" / "a.o").write_text("evaluator output\n", encoding="utf-8")
    monkeypatch.setattr(
        cli_doer, "run_codex_in_worktree",
        lambda worktree, task, **kw: (worktree / "src" / "a.py").write_text("A = 2\n", encoding="utf-8"),
    )

    _propose_codex(tmp_path, worktree, footprint=["src/"])

    assert (worktree / "src" / "a.py").read_text(encoding="utf-8") == "A = 2\n"


def test_codex_ratchet_still_refuses_a_new_stray_file_beside_baseline_leftovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n", "src/a.py": "A = 1\n"})
    worktree = patch_proposal._create_worktree(tmp_path)
    (worktree / "build").mkdir()
    (worktree / "build" / "a.o").write_text("evaluator output\n", encoding="utf-8")
    monkeypatch.setattr(
        cli_doer, "run_codex_in_worktree",
        lambda worktree, task, **kw: (worktree / "build" / "b.o").write_text("x\n", encoding="utf-8"),
    )

    with pytest.raises(gates.PathViolationError, match="build/b.o"):
        _propose_codex(tmp_path, worktree, footprint=["src/"])


def test_codex_ratchet_without_a_footprint_leaves_the_edit_unrestricted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n", "pyproject.toml": "[project]\n"})
    worktree = patch_proposal._create_worktree(tmp_path)
    monkeypatch.setattr(
        cli_doer, "run_codex_in_worktree",
        lambda worktree, task, **kw: (worktree / "pyproject.toml").write_text("[tool]\n", encoding="utf-8"),
    )

    _propose_codex(tmp_path, worktree, footprint=None)

    assert (worktree / "pyproject.toml").read_text(encoding="utf-8") == "[tool]\n"


def test_codex_ratchet_tells_codex_the_declared_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n"})
    worktree = patch_proposal._create_worktree(tmp_path)
    seen: list[str] = []
    monkeypatch.setattr(
        cli_doer, "run_codex_in_worktree", lambda worktree, task, **kw: seen.append(task)
    )

    _propose_codex(tmp_path, worktree, footprint=["src/handler.py"])

    assert len(seen) == 1
    assert "make it faster" in seen[0]
    assert "src/handler.py" in seen[0]


def test_codex_ratchet_leaves_the_kept_staircase_clean_when_a_later_proposal_leaves_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n"})
    worktrees: list[Path] = []
    attempts = iter([("9", None), ("7", "extra.txt")])

    def fake_codex(worktree: Path, task: str, **kwargs: object) -> None:
        worktrees.append(worktree)
        metric, stray = next(attempts)
        (worktree / "metric.txt").write_text(metric, encoding="utf-8")
        if stray is not None:
            (worktree / stray).write_text("stray\n", encoding="utf-8")

    monkeypatch.setattr(cli_doer, "run_codex_in_worktree", fake_codex)

    with pytest.raises(gates.PathViolationError):
        ratchet.run_ratchet(
            "gpt", "lower it", repo_root=tmp_path, evaluator_cmd=_EVAL, budget=3,
            footprint=["metric.txt"],
        )

    kept_worktree = worktrees[-1]
    assert (kept_worktree / "metric.txt").read_text(encoding="utf-8").strip() == "9"
    assert not (kept_worktree / "extra.txt").exists()
    assert _git_status(kept_worktree) == ""


# === The CLI reports a refused path as a clean error, not a traceback ==================


def test_engine_ratchet_cli_reports_a_refused_path_as_a_clean_error(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_git_repo(tmp_path, {"metric.txt": "10\n"})
    task_file = tmp_path_factory.mktemp("ratchet-task") / "task.txt"
    task_file.write_text("make it faster", encoding="utf-8")
    _grok_answers(monkeypatch, _patch_json(new_files={".env.example": "X=1\n"}))
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, [
        "engine", "ratchet", "grok", "--task-file", str(task_file),
        "--evaluator", _EVAL, "--budget", "1",
    ])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)  # a clean exit, not a raised GateError
    assert "disallowed paths" in result.output
    assert ".env.example" in result.output
