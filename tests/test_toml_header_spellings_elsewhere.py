"""#324 follow-up: the other hand-written cohort TOML readers and editors take a valid header.

``[update] # a comment`` and ``[ update ]`` are valid TOML spellings of the same table.
Three more places than the update reader recognise headers by hand, and each one that
compares a whole line to ``"[name]"`` silently files keys in the wrong table when the
author writes a trailing comment or a space:

* the editor ``wire_company`` uses to set ``[update] upstream_remote`` appended a second
  ``[update]`` table (invalid TOML) and left the old keys behind;
* the Python 3.10 fallback for a project's ``cohort.toml`` filed ``[dashboard] # note``'s
  keys at the top level, so ``private = true`` was ignored and the project stayed public;
* the 3.10 reader for ``parity-gaps.toml`` merged ``[[ gaps ]]`` blocks into the previous one.
"""

from __future__ import annotations

from typing import Any

import pytest

from cohort.office_setup import _set_update_table
from cohort.parity import _parse_gaps_toml_minimal
from cohort.project import _parse_toml_minimal
from cohort.update import _parse_update_table

NEW_KEYS = {"upstream_remote": "company", "upstream_branch": "release"}
SETTLED = {"upstream_remote": "company", "upstream_branch": "release"}

# These run on the Python 3.10 floor, which has no ``tomllib``: the edited text is read back
# with the update reader (``tomllib`` where it exists, its line scanner on 3.10), and what
# should have been left alone is checked as text.


@pytest.mark.parametrize(
    "header",
    ["[update]", "[update] # global", "[ update ]", "[ update ]   # global", "\t[update]\t"],
)
def test_the_update_editor_finds_the_table_however_its_header_is_spelled(header: str) -> None:
    text = f'{header}\nupstream_remote = "origin"\nrequire_signed = true\n'

    edited = _set_update_table(text, NEW_KEYS)

    assert _parse_update_table(edited) == {**SETTLED, "require_signed": True}
    assert edited.count("upstream_remote") == 1


def test_the_update_editor_stops_at_a_next_header_that_carries_a_comment() -> None:
    text = (
        '[update] # global\nupstream_remote = "origin"\n'
        '[dashboard] # keep\nupstream_remote = "not ours"\nprivate = true\n'
    )

    edited = _set_update_table(text, NEW_KEYS)

    assert _parse_update_table(edited) == SETTLED
    assert '[dashboard] # keep\nupstream_remote = "not ours"\nprivate = true\n' in edited


def test_the_update_editor_stops_at_an_array_table_header() -> None:
    text = '[update]\nupstream_remote = "origin"\n[[gaps]] # first\nupstream_remote = "x"\n'

    edited = _set_update_table(text, NEW_KEYS)

    assert _parse_update_table(edited) == SETTLED
    assert '[[gaps]] # first\nupstream_remote = "x"\n' in edited


@pytest.mark.parametrize("header", ["[dashboard]", "[dashboard] # keep", "[ dashboard ]"])
def test_the_310_project_reader_files_keys_under_the_header_however_it_is_spelled(
    header: str,
) -> None:
    parsed = _parse_toml_minimal(f"auto_capture = false\n{header}\nprivate = true\n")

    assert parsed == {"auto_capture": False, "dashboard": {"private": True}}


def test_the_310_project_reader_drops_keys_of_a_header_it_cannot_read() -> None:
    """A table it cannot name must not lend its keys to the one before it."""
    parsed: dict[str, Any] = _parse_toml_minimal(
        '[dashboard]\nprivate = true\n[["odd"]]\nprivate = false\n'
    )

    assert parsed == {"dashboard": {"private": True}}


@pytest.mark.parametrize("header", ["[[gaps]]", "[[gaps]] # first", "[[ gaps ]]"])
def test_the_310_parity_reader_starts_a_gap_at_each_header_however_it_is_spelled(
    header: str,
) -> None:
    text = f'{header}\nkind = "a"\nreason = "r1"\n\n[[gaps]]\nkind = "b"\n'

    assert _parse_gaps_toml_minimal(text) == [
        {"kind": "a", "reason": "r1"},
        {"kind": "b"},
    ]


def test_the_310_parity_reader_does_not_credit_another_tables_keys_to_a_gap() -> None:
    text = '[[gaps]]\nkind = "a"\n[meta] # not a gap\nkind = "stray"\n'

    assert _parse_gaps_toml_minimal(text) == [{"kind": "a"}]
