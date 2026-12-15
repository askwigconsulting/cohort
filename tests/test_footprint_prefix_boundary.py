"""The footprint gate respects path-segment boundaries (#328, TST-2).

A plain footprint entry ``src`` authorizes ``src`` itself and anything *below* the
``src/`` directory — never a sibling whose name merely starts with the same letters
(``srcevil/``, ``src_old/``, ``src.py``). Audit r6 (M19) found that mutating the
segment check ``path.startswith(entry + "/")`` to ``path.startswith(entry)`` left the
suite green, because the existing tests only used clearly-inside or clearly-outside
paths. These tests sit exactly on the boundary.
"""

from __future__ import annotations

import pytest

from cohort.engines.gates import PathViolationError, assert_paths_allowed, check_changed_paths


@pytest.mark.parametrize("entry", ["src", "src/", "src//", "src\\"])
@pytest.mark.parametrize(
    "sibling",
    ["srcevil/x.py", "src_old/x.py", "src-v2/main.py", "src.py", "srcx", "src2/a/b.py"],
)
def test_footprint_entry_does_not_authorize_a_sibling_sharing_its_prefix(entry: str, sibling: str) -> None:
    assert check_changed_paths([sibling], allowed_footprint=[entry]) == [f"{sibling}: outside-footprint"]


@pytest.mark.parametrize("entry", ["src", "src/", "src//", "src\\"])
@pytest.mark.parametrize("inside", ["src/x.py", "src/a/b/c.py", "src/srcevil/x.py", "src"])
def test_footprint_entry_authorizes_itself_and_its_descendants(entry: str, inside: str) -> None:
    assert check_changed_paths([inside], allowed_footprint=[entry]) == []


def test_nested_footprint_entry_does_not_authorize_a_nested_sibling_prefix() -> None:
    footprint = ["pkg/core"]
    assert check_changed_paths(["pkg/core/a.py"], allowed_footprint=footprint) == []
    assert check_changed_paths(["pkg/corex/a.py"], allowed_footprint=footprint) == [
        "pkg/corex/a.py: outside-footprint"
    ]
    assert check_changed_paths(["pkg/core.py"], allowed_footprint=footprint) == [
        "pkg/core.py: outside-footprint"
    ]
    # The parent is not authorized by a child entry either.
    assert check_changed_paths(["pkg/other.py"], allowed_footprint=footprint) == [
        "pkg/other.py: outside-footprint"
    ]


def test_dotdot_cannot_walk_out_of_an_authorized_dir_into_a_sibling_prefix() -> None:
    # Normalization collapses the `..` first, so the real target is judged, not the spelling.
    assert check_changed_paths(["src/../srcevil/x.py"], allowed_footprint=["src"]) == [
        "srcevil/x.py: outside-footprint"
    ]
    assert check_changed_paths(["src/./a.py"], allowed_footprint=["src"]) == []


def test_windows_separators_cannot_smuggle_a_sibling_prefix_past_the_boundary() -> None:
    assert check_changed_paths(["srcevil\\x.py"], allowed_footprint=["src"]) == ["srcevil/x.py: outside-footprint"]
    assert check_changed_paths(["src\\x.py"], allowed_footprint=["src"]) == []


@pytest.mark.parametrize("escaping", ["../src/x.py", "src/../../x.py", "/src/x.py", "/etc/passwd", "C:\\src\\x.py"])
def test_paths_escaping_the_repo_are_rejected_even_under_a_matching_or_whole_repo_footprint(escaping: str) -> None:
    for footprint in (["src"], ["."], ["**"]):
        assert check_changed_paths([escaping], allowed_footprint=footprint) == [f"{escaping}: escapes-repo-root"]


def test_whole_repo_footprint_allows_any_relative_non_sensitive_path() -> None:
    for footprint in (["."], ["./"]):
        assert check_changed_paths(["srcevil/x.py", "docs/a.md"], allowed_footprint=footprint) == []


def test_footprint_matching_is_case_sensitive_and_fails_closed() -> None:
    # A case-folded spelling is not treated as inside: the gate fails closed rather than
    # guessing at the filesystem's case sensitivity.
    assert check_changed_paths(["SRC/x.py"], allowed_footprint=["src"]) == ["SRC/x.py: outside-footprint"]
    assert check_changed_paths(["src/x.py"], allowed_footprint=["SRC"]) == ["src/x.py: outside-footprint"]


@pytest.mark.parametrize("entry", ["", "   ", "/"])
def test_degenerate_footprint_entries_authorize_nothing(entry: str) -> None:
    assert check_changed_paths(["x.py", "src/x.py"], allowed_footprint=[entry]) == [
        "x.py: outside-footprint",
        "src/x.py: outside-footprint",
    ]


def test_assert_paths_allowed_raises_for_a_sibling_prefix_path() -> None:
    with pytest.raises(PathViolationError, match="srcevil/x.py: outside-footprint"):
        assert_paths_allowed(["src/ok.py", "srcevil/x.py"], allowed_footprint=["src"])
