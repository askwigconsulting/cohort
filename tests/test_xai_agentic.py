"""Tests for the xai_agentic read-only exploration transport.

The security-critical surface is the path policy and the content-level secret gate —
both are exercised WITHOUT any network. The tool-calling loop is driven by an injected
poster so the whole loop (tool dispatch, transcript, bounds) is tested offline.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from cohort.engines import gates, xai_agentic
from cohort.engines.xai_agentic import ReadOnlyToolbox, ToolCall, run_agentic
from conftest import requires_symlinks


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A small fake repo with an ordinary source file, a secret file, and a .env."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("def main():\n    return 42\n", encoding="utf-8")
    (tmp_path / "src" / "auth.py").write_text("def login(user):\n    return True\n", encoding="utf-8")
    (tmp_path / ".env").write_text("SECRET_TOKEN=abc123def456\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (tmp_path / "config.py").write_text(
        'AWS_SECRET_ACCESS_KEY = "wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY"\n', encoding="utf-8"
    )
    return tmp_path


# --------------------------------------------------------------------------- #
# Path policy — the egress boundary (no network)
# --------------------------------------------------------------------------- #


def test_reads_ordinary_source_including_auth_named_files(repo: Path) -> None:
    box = ReadOnlyToolbox(repo)
    # A reviewer must be able to read source, including a file named auth.py.
    out = box.read_file("src/auth.py")
    assert "def login" in out
    assert out.startswith("     1\t")  # line-numbered


def test_refuses_dotenv_by_path(repo: Path) -> None:
    out = ReadOnlyToolbox(repo).read_file(".env")
    assert out.startswith("refused:")
    assert "abc123def456" not in out  # the secret value never appears


def test_refuses_git_internals(repo: Path) -> None:
    assert ReadOnlyToolbox(repo).read_file(".git/config").startswith("refused:")


@pytest.mark.parametrize("path", ["id_rsa", "server.pem", "app.key", ".netrc"])
def test_refuses_credential_files_by_name(repo: Path, path: str) -> None:
    (repo / path).write_text("sensitive", encoding="utf-8")
    assert ReadOnlyToolbox(repo).read_file(path).startswith("refused:")


def test_refuses_content_that_trips_the_secret_scanner(repo: Path) -> None:
    # config.py is not a credential *filename*, but its bytes are secret-shaped —
    # the content gate refuses it so the key never egresses.
    out = ReadOnlyToolbox(repo).read_file("config.py")
    assert out.startswith("refused:")
    assert "wJalrXUtnFEMIK" not in out


def _declare(repo: Path, value: str, rel: str) -> None:
    """Declare ``value`` in ``rel`` a known-fake fixture, **on the default branch**.

    The manifest must be committed to the default branch to count — a suppression may not
    authorise its own egress — so this initialises the repo if needed and commits there.
    """
    # Unconditional: the `repo` fixture plants a *fake* `.git/` (to exercise the
    # git-internals path refusal), so an existence check would skip the real init.
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
    manifest = repo / gates.SECRET_ALLOWLIST_PATH
    manifest.parent.mkdir(parents=True, exist_ok=True)
    with manifest.open("a", encoding="utf-8") as handle:
        handle.write(f"{gates.secret_digest(value)}  {rel}\n")
    subprocess.run(
        ["git", "add", "-f", gates.SECRET_ALLOWLIST_PATH],
        cwd=repo, check=True, capture_output=True,
    )
    subprocess.run(
        ["git", "-c", "user.email=t@t.co", "-c", "user.name=t", "commit", "-q",
         "-m", "declare fixture"],
        cwd=repo, check=True, capture_output=True,
    )


def test_an_uncommitted_manifest_grants_nothing(repo: Path) -> None:
    """Writing the manifest without committing it to the default branch must not widen
    what the reviewer may send (audit r3, M2) — this toolbox is an egress gate, so local
    write access is not the same as permission to move bytes off the machine."""
    manifest = repo / gates.SECRET_ALLOWLIST_PATH
    manifest.parent.mkdir(parents=True, exist_ok=True)
    digest = gates.secret_digest("wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY")
    manifest.write_text(f"{digest}  config.py\n", encoding="utf-8")
    assert ReadOnlyToolbox(repo).read_file("config.py").startswith("refused:")


def test_declared_fixture_becomes_readable_by_the_reviewer(repo: Path) -> None:
    """A repo whose fixtures are credential-shaped by construction — any secret scanner —
    must not hide its own source from its own reviewer (#233)."""
    _declare(repo, "wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY", "config.py")
    out = ReadOnlyToolbox(repo).read_file("config.py")
    assert not out.startswith("refused:")
    assert "AWS_SECRET_ACCESS_KEY" in out


def test_declared_fixture_does_not_expose_a_different_secret_in_that_file(
    repo: Path,
) -> None:
    """Declaring one fake value does not turn the file into a blind spot."""
    _declare(repo, "wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY", "config.py")
    with (repo / "config.py").open("a", encoding="utf-8") as handle:
        handle.write('GITHUB_TOKEN = "ghp_realLookingValue1234567890"\n')
    out = ReadOnlyToolbox(repo).read_file("config.py")
    assert out.startswith("refused:")
    assert "ghp_realLookingValue" not in out


def test_declaration_in_one_file_does_not_unlock_the_same_value_elsewhere(
    repo: Path,
) -> None:
    _declare(repo, "wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY", "config.py")
    (repo / "other.py").write_text(
        'AWS_SECRET_ACCESS_KEY = "wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY"\n',
        encoding="utf-8",
    )
    assert ReadOnlyToolbox(repo).read_file("other.py").startswith("refused:")


def test_grep_surfaces_declared_files_it_would_otherwise_skip_silently(repo: Path) -> None:
    """grep skipping is *silent*, so an undeclared fixture makes a review look complete
    while missing the file it was asked about."""
    assert "config.py" not in ReadOnlyToolbox(repo).grep("AWS_SECRET_ACCESS_KEY")
    _declare(repo, "wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY", "config.py")
    assert "config.py" in ReadOnlyToolbox(repo).grep("AWS_SECRET_ACCESS_KEY")


def test_grep_refuses_and_names_a_file_over_the_scan_ceiling(repo: Path) -> None:
    """A file too big to scan is refused out loud: never surfaced, never silently skipped."""
    (repo / "huge.log").write_text("needle\n" + "x" * 5_000_000, encoding="utf-8")
    (repo / "small.txt").write_text("needle\n", encoding="utf-8")

    out = ReadOnlyToolbox(repo).grep("needle")

    assert "small.txt:1: needle" in out
    assert "huge.log:1:" not in out
    assert "huge.log" in out and "scan ceiling" in out


@pytest.mark.parametrize("path", ["../outside.txt", "/etc/passwd", "src/../../escape"])
def test_refuses_paths_that_escape_the_root(repo: Path, path: str) -> None:
    assert ReadOnlyToolbox(repo).read_file(path).startswith("refused:")


def test_refuses_backslash_paths(repo: Path) -> None:
    assert ReadOnlyToolbox(repo).read_file("src\\app.py").startswith("refused:")


@requires_symlinks
def test_refuses_symlink_escaping_the_root(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside_secret.txt"
    outside.write_text("classified", encoding="utf-8")
    (repo / "link.txt").symlink_to(outside)
    out = ReadOnlyToolbox(repo).read_file("link.txt")
    assert out.startswith("refused:")
    assert "classified" not in out


def test_grep_skips_refused_and_secret_files(repo: Path) -> None:
    box = ReadOnlyToolbox(repo)
    # Search for a token present in both the .env and an ordinary file.
    (repo / "src" / "note.py").write_text("# see SECRET_TOKEN handling\n", encoding="utf-8")
    out = box.grep("SECRET_TOKEN")
    assert "note.py" in out  # ordinary file matched
    assert ".env" not in out  # refused-by-path file never searched
    assert "abc123def456" not in out


def test_find_files_omits_refused_paths(repo: Path) -> None:
    out = ReadOnlyToolbox(repo).find_files("**/*")
    assert "src/app.py" in out
    assert ".env" not in out
    assert ".git/config" not in out


def test_list_dir_lists_entries(repo: Path) -> None:
    out = ReadOnlyToolbox(repo).list_dir("src")
    assert "app.py" in out and "auth.py" in out


# --------------------------------------------------------------------------- #
# Cohort's own local records are invisible to the reviewer (#306)
# --------------------------------------------------------------------------- #

_RECORD_PREFIXES = [
    ".cohort/sessions",
    ".cohort/feedback",
    ".cohort/proposals",
    ".cohort/state",
]
# A token only the record holds: any hit on it means the record's bytes egressed.
_RECORD_MARKER = "jane-doe-private-note"


def _plant_record(repo: Path, prefix: str) -> str:
    rel = f"{prefix}/entry.md"
    (repo / prefix).mkdir(parents=True)
    (repo / rel).write_text(f"author: Jane Doe {_RECORD_MARKER}\n", encoding="utf-8")
    (repo / ".cohort" / "project_context.md").write_text("# context\n", encoding="utf-8")
    return rel


@pytest.mark.parametrize("prefix", _RECORD_PREFIXES)
def test_read_file_refuses_a_local_record(repo: Path, prefix: str) -> None:
    rel = _plant_record(repo, prefix)
    out = ReadOnlyToolbox(repo).read_file(rel)
    assert out.startswith("refused:")
    assert _RECORD_MARKER not in out


@pytest.mark.parametrize("prefix", _RECORD_PREFIXES)
def test_list_dir_hides_local_record_directories(repo: Path, prefix: str) -> None:
    _plant_record(repo, prefix)
    box = ReadOnlyToolbox(repo)
    listing = box.list_dir(".cohort")
    assert "project_context.md" in listing  # the repo's own instructions stay readable
    assert prefix.rsplit("/", 1)[1] not in listing
    assert box.list_dir(prefix).startswith("refused:")


@pytest.mark.parametrize("prefix", _RECORD_PREFIXES)
def test_grep_and_find_never_surface_a_local_record(repo: Path, prefix: str) -> None:
    rel = _plant_record(repo, prefix)
    box = ReadOnlyToolbox(repo)
    assert box.grep(_RECORD_MARKER) == "(no matches)"
    assert box.grep(_RECORD_MARKER, path=".cohort") == "(no matches)"
    assert box.grep(_RECORD_MARKER, path=prefix).startswith("refused:")
    assert rel not in box.find_files("**/*")


def test_a_differently_cased_record_path_is_refused(repo: Path) -> None:
    """On a case-insensitive filesystem ``.Cohort/Sessions`` IS the records directory,
    so the predicate folds case rather than trust the spelling it was handed."""
    (repo / ".Cohort" / "Sessions").mkdir(parents=True)
    (repo / ".Cohort" / "Sessions" / "entry.md").write_text(_RECORD_MARKER, encoding="utf-8")
    box = ReadOnlyToolbox(repo)
    assert box.read_file(".Cohort/Sessions/entry.md").startswith("refused:")
    assert box.grep(_RECORD_MARKER) == "(no matches)"


def test_a_dot_segment_spelling_of_a_record_is_refused(repo: Path) -> None:
    _plant_record(repo, ".cohort/sessions")
    box = ReadOnlyToolbox(repo)
    assert box.read_file("./.cohort//sessions/entry.md").startswith("refused:")


@requires_symlinks
def test_an_in_tree_symlink_alias_to_a_record_is_refused(repo: Path) -> None:
    """A symlink inside the root passes the escape check, so the record check must also
    run on what the path resolves to."""
    rel = _plant_record(repo, ".cohort/sessions")
    (repo / "notes.md").symlink_to(repo / rel)
    (repo / "notes_dir").symlink_to(repo / ".cohort" / "sessions", target_is_directory=True)
    box = ReadOnlyToolbox(repo)

    assert box.read_file("notes.md").startswith("refused:")
    assert box.read_file("notes_dir/entry.md").startswith("refused:")
    assert box.list_dir("notes_dir").startswith("refused:")
    listing = box.list_dir(".")
    assert "notes.md" not in listing and "notes_dir" not in listing
    assert box.grep(_RECORD_MARKER) == "(no matches)"
    assert _RECORD_MARKER not in box.grep("Jane Doe", path="notes_dir")


# --------------------------------------------------------------------------- #
# The agentic loop — injected poster, no network
# --------------------------------------------------------------------------- #


def _assistant_toolcall(name: str, arguments: dict) -> dict:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "call_1", "type": "function",
                         "function": {"name": name, "arguments": json.dumps(arguments)}}
                    ],
                }
            }
        ]
    }


def _assistant_final(text: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


@pytest.fixture(autouse=True)
def _dummy_key(monkeypatch):
    # The loop resolves the key before the (injected) poster runs; give it a dummy so
    # no real network/credential is needed.
    monkeypatch.setenv("GROK_API_KEY", "test-key-not-real")


def test_loop_executes_a_tool_then_returns_final_answer(repo: Path) -> None:
    calls = iter([
        _assistant_toolcall("read_file", {"path": "src/app.py"}),
        _assistant_final("The app returns 42."),
    ])

    def poster(spec, key, body):
        return next(calls)

    result = run_agentic("review src/app.py", root=repo, _poster=poster)
    assert result.text == "The app returns 42."
    assert result.stopped_reason == "final"
    assert len(result.transcript) == 1
    call = result.transcript[0]
    assert call.name == "read_file" and "return 42" in call.result
    assert not call.refused


def test_loop_records_a_refused_tool_result_in_the_transcript(repo: Path) -> None:
    calls = iter([
        _assistant_toolcall("read_file", {"path": ".env"}),
        _assistant_final("Could not read the env file."),
    ])
    result = run_agentic("try to read secrets", root=repo, _poster=lambda s, k, b: next(calls))
    assert result.transcript[0].refused is True
    assert "abc123def456" not in result.transcript[0].result


def test_loop_stops_at_max_iterations(repo: Path) -> None:
    def poster(spec, key, body):
        return _assistant_toolcall("list_dir", {"path": "."})  # never finishes

    result = run_agentic("loop forever", root=repo, _poster=poster, max_iterations=3)
    assert result.stopped_reason == "max_iterations"
    assert result.iterations == 3


def test_loop_stops_when_wall_clock_budget_exhausted(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A fake monotonic clock that advances a large step per read, so the cumulative
    # wall-clock budget is blown after a couple of rounds even though max_iterations is
    # nowhere near reached — proving the deadline, not the iteration cap, stopped it.
    clock = {"t": 0.0}

    def fake_monotonic() -> float:
        now = clock["t"]
        clock["t"] += 40.0
        return now

    monkeypatch.setattr(xai_agentic.time, "monotonic", fake_monotonic)

    def poster(spec, key, body):
        return _assistant_toolcall("list_dir", {"path": "."})  # never returns a final

    result = run_agentic(
        "slow loop",
        root=repo,
        _poster=poster,
        max_iterations=100,
        max_wall_seconds=100.0,
    )
    assert result.stopped_reason == "wall_clock"
    assert "wall-clock budget exhausted" in result.text
    # deadline = 0 + 100; rounds ran at t=40 and t=80 (<100), the check at t=120 tripped.
    assert result.iterations == 2
    assert len(result.transcript) == 2


def test_transcript_is_written_to_disk_when_a_path_is_given(repo: Path, tmp_path: Path) -> None:
    calls = iter([
        _assistant_toolcall("find_files", {"glob": "**/*.py"}),
        _assistant_final("done"),
    ])
    sink = tmp_path / "transcripts" / "run.jsonl"
    run_agentic("x", root=repo, _poster=lambda s, k, b: next(calls), transcript_path=sink)
    assert sink.exists()
    lines = sink.read_text(encoding="utf-8").strip().splitlines()
    record = json.loads(lines[0])
    assert record["tool"] == "find_files" and "refused" in record
