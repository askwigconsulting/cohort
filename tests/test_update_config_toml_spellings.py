"""#324: every valid spelling of cohort.toml's ``[update]`` table reads as a TOML parser reads it.

The opt-in security settings (``require_signed``, ``signed_by``) and the upstream
settings are read from the global cohort.toml. A reader that mishandles a *valid*
spelling — ``[update] # keep releases signed``, ``[ update ]``, a dotted key, an inline
table, a ``#`` inside a quoted value — silently leaves the security gate off. Each case
below states what ``tomllib`` yields for the text (checked against ``tomllib`` itself
wherever it exists) and is run on both reading paths:

* ``tomllib``  — Python 3.11+, the file is parsed by the stdlib parser;
* ``scanner``  — the Python 3.10 floor ships no ``tomllib`` (forced here by hiding the
  module), so a hand-written reader must give the same answer or fail closed.
"""

from __future__ import annotations

import random
import sys
import warnings
from pathlib import Path
from typing import NamedTuple, Optional

import pytest

import cohort.update as update
from cohort.install_model import CohortPaths
from cohort.update import _read_update_config, _require_signed, _signed_by


class Reading(NamedTuple):
    """What the update code concludes from one cohort.toml."""

    require_signed: bool
    signed_by: list[str]
    upstream_remote: Optional[str]
    upstream_branch: Optional[str]


UNSET = Reading(False, [], None, None)
SIGNED = Reading(True, [], None, None)
#: What an unreadable file must yield: the gate stays ON and nothing else is trusted.
FAILED_CLOSED = Reading(True, [], None, None)


class Spelling(NamedTuple):
    """One cohort.toml text, how to write it, and what a TOML parser reads from it."""

    text: str
    expected: Reading
    crlf: bool = False


SPELLINGS: dict[str, Spelling] = {
    "plain_header": Spelling("[update]\nrequire_signed = true\n", SIGNED),
    "header_trailing_comment": Spelling(
        "[update] # keep releases signed\nrequire_signed = true\n", SIGNED
    ),
    "header_inner_spaces": Spelling("[ update ]\nrequire_signed = true\n", SIGNED),
    "header_inner_tabs_and_trailing_comment": Spelling(
        "[\tupdate\t]\t# keep releases signed\nrequire_signed = true\n", SIGNED
    ),
    "header_quoted_basic_name": Spelling('["update"]\nrequire_signed = true\n', SIGNED),
    "header_quoted_literal_name": Spelling("['update']\nrequire_signed = true\n", SIGNED),
    "dotted_key_at_the_root": Spelling("update.require_signed = true\n", SIGNED),
    "dotted_key_with_spaces_and_quotes": Spelling(
        "\"update\" . 'require_signed' = true # on\n", SIGNED
    ),
    "dotted_keys_for_every_setting": Spelling(
        "update.require_signed = true\n"
        'update.upstream_branch = "rel"\n'
        "update.upstream_remote = 'up'\n"
        'update.signed_by = ["SHA256:aaa"]\n',
        Reading(True, ["SHA256:aaa"], "up", "rel"),
    ),
    "inline_table": Spelling(
        "update = { require_signed = true, upstream_branch = \"rel\","
        ' signed_by = ["SHA256:aaa", "SHA256:bbb"] }\n',
        Reading(True, ["SHA256:aaa", "SHA256:bbb"], None, "rel"),
    ),
    "inline_table_with_hash_in_a_string_and_a_comment": Spelling(
        'update = { upstream_branch = "fix#12" } # trailing comment\n',
        Reading(False, [], None, "fix#12"),
    ),
    "crlf_line_endings_with_a_header_comment": Spelling(
        '[update] # keep releases signed\nrequire_signed = true\nupstream_branch = "rel"\n',
        Reading(True, [], None, "rel"),
        crlf=True,
    ),
    "next_header_with_trailing_comment_does_not_leak_keys": Spelling(
        '[update]\nupstream_branch = "main"\n\n[other] # section\n'
        'require_signed = true\nupstream_branch = "evil"\n',
        Reading(False, [], None, "main"),
    ),
    "next_header_with_inner_spaces_does_not_leak_keys": Spelling(
        '[update]\nupstream_branch = "main"\n[ other ]\nrequire_signed = true\n',
        Reading(False, [], None, "main"),
    ),
    "next_header_is_an_array_of_tables_with_a_comment": Spelling(
        '[update]\nupstream_branch = "main"\n[[other]] # c\nrequire_signed = true\n',
        Reading(False, [], None, "main"),
    ),
    "next_header_is_a_subtable_with_a_comment": Spelling(
        '[update]\nupstream_branch = "main"\n[update.sub] # c\nrequire_signed = true\n',
        Reading(False, [], None, "main"),
    ),
    "hash_inside_a_basic_string": Spelling(
        '[update]\nupstream_branch = "fix#12"\n', Reading(False, [], None, "fix#12")
    ),
    "hash_inside_a_literal_string_then_a_real_comment": Spelling(
        "[update]\nupstream_remote = 'my#remote' # the real comment\n",
        Reading(False, [], "my#remote", None),
    ),
    "brackets_inside_string_values_and_comments": Spelling(
        '[update]\nupstream_branch = "a]b[c"\nrequire_signed = true # [x]\n',
        Reading(True, [], None, "a]b[c"),
    ),
    "false_with_true_in_the_comment": Spelling(
        "[update]\nrequire_signed = false # true\n", UNSET
    ),
    "string_valued_flag": Spelling('[update]\nrequire_signed = "true"\n', SIGNED),
    "integer_valued_flag": Spelling("[update]\nrequire_signed = 1\n", SIGNED),
    "no_spaces_around_equals": Spelling(
        '[update]\nrequire_signed=true\nupstream_branch="b"\n', Reading(True, [], None, "b")
    ),
    "update_declared_after_another_table": Spelling(
        "[other]\nx = 1\n\n[update]\nrequire_signed = true\n", SIGNED
    ),
    "multi_line_pin_array_with_brackets_in_comments": Spelling(
        "[update]\n"
        "signed_by = [  # pins ]\n"
        '  "SHA256:aaa", # ]\n'
        "  'SHA256:bbb',\n"
        "]\n"
        "require_signed = true\n",
        Reading(True, ["SHA256:aaa", "SHA256:bbb"], None, None),
    ),
    "pin_containing_a_hash": Spelling(
        '[update]\nsigned_by = ["SHA256:a#b"]\n', Reading(False, ["SHA256:a#b"], None, None)
    ),
    "pin_given_as_a_bare_string": Spelling(
        '[update]\nsigned_by = "SHA256:aaa"\n', Reading(False, ["SHA256:aaa"], None, None)
    ),
    "table_named_update_nested_in_another_table": Spelling(
        "[other.update]\nrequire_signed = true\n", UNSET
    ),
    "dotted_update_key_inside_another_table": Spelling(
        "[other]\nupdate.require_signed = true\n", UNSET
    ),
    "dotted_key_inside_update_names_a_subtable": Spelling(
        "[update]\nsub.require_signed = true\n", UNSET
    ),
    "header_lookalike_inside_a_multi_line_basic_string": Spelling(
        '[other]\nnote = """\n[update]\nrequire_signed = true\n"""\n\n'
        '[update]\nupstream_branch = "main"\n',
        Reading(False, [], None, "main"),
    ),
    "header_lookalike_inside_a_multi_line_literal_string": Spelling(
        "[other]\nnote = '''\n[update]\nrequire_signed = true\n'''\n\n"
        '[update]\nupstream_branch = "main"\n',
        Reading(False, [], None, "main"),
    ),
}

#: Texts no TOML reader can use as written; the gate must come up ON, with a warning.
UNREADABLE: dict[str, str] = {
    "bom_prefixed_file_with_the_flag_on": "﻿[update]\nrequire_signed = true\n",
    "bom_prefixed_file_with_the_flag_off": "﻿[update]\nrequire_signed = false\n",
    "update_declared_as_an_array_of_tables": "[[update]]\nrequire_signed = false\n",
    "update_is_not_a_table": "update = 5\n",
    "unterminated_string_value": '[update]\nrequire_signed = false\nupstream_branch = "oops\n',
    "unterminated_header": "[update\nrequire_signed = false\n",
    "key_assigned_twice": "[update]\nrequire_signed = false\nrequire_signed = true\n",
    "backslash_before_a_newline_swallowing_the_header": (
        '[other]\nx = "abc\\\n[update]\nrequire_signed = true\n"\n'
    ),
    "stray_byte_order_mark_hiding_the_header": (
        "[other]\nx = 1\n\ufeff[update]\nrequire_signed = true\n"
    ),
    "unparseable_line_in_another_table": (
        "[other]\nprivate true\n[update]\nrequire_signed = false\n"
    ),
}


@pytest.fixture(params=["tomllib", "scanner"])
def backend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """Run a test once through ``tomllib`` and once through the 3.10 fallback reader."""
    if request.param == "tomllib":
        pytest.importorskip("tomllib")  # the 3.10 floor has none: that run is the scanner
    else:
        monkeypatch.setitem(sys.modules, "tomllib", None)  # `import tomllib` -> ImportError
    return str(request.param)


def _write_config(home: Path, text: str, *, crlf: bool = False) -> None:
    """Write cohort.toml as raw bytes, so BOMs and CRLFs survive on every platform."""
    cfg = CohortPaths(home).cohort_home / "cohort.toml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_bytes((text.replace("\n", "\r\n") if crlf else text).encode("utf-8"))


def _read(home: Path) -> Reading:
    remote, branch = _read_update_config(home)
    return Reading(_require_signed(home), _signed_by(home), remote, branch)


def _tomllib_reading(text: str) -> Reading:
    """The reading a real TOML parser's ``[update]`` table gives (Python 3.11+ only)."""
    import tomllib

    table = tomllib.loads(text).get("update", {})
    pins = table.get("signed_by", [])
    return Reading(
        require_signed=table.get("require_signed") in (True, "true"),
        signed_by=pins if isinstance(pins, list) else [pins],
        upstream_remote=table.get("upstream_remote"),
        upstream_branch=table.get("upstream_branch"),
    )


# === valid spellings read exactly as a TOML parser reads them =================


@pytest.mark.parametrize("name", sorted(SPELLINGS))
def test_expected_reading_is_what_tomllib_yields(name: str) -> None:
    """The expectations in this file are tomllib's own answer, not a guess."""
    pytest.importorskip("tomllib")
    case = SPELLINGS[name]
    assert _tomllib_reading(case.text) == case.expected


@pytest.mark.parametrize("name", sorted(SPELLINGS))
def test_update_table_spelling_reads_like_tomllib(
    name: str, backend: str, tmp_path: Path
) -> None:
    case = SPELLINGS[name]
    home = tmp_path / "home"
    _write_config(home, case.text, crlf=case.crlf)
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # a valid config must read without a single warning
        assert _read(home) == case.expected


def test_raw_crlf_text_reads_like_lf_text(backend: str) -> None:
    """The reader itself, handed CRLF text, which a file read may already have translated."""
    text = '[update] # keep releases signed\r\nrequire_signed = true\r\nupstream_branch = "rel"\r\n'
    assert update._parse_update_table(text) == {"require_signed": True, "upstream_branch": "rel"}


# === what cannot be read must not switch the security setting off ============


@pytest.mark.parametrize("name", sorted(UNREADABLE))
def test_unreadable_config_fails_closed_with_a_warning(
    name: str, backend: str, tmp_path: Path
) -> None:
    home = tmp_path / "home"
    _write_config(home, UNREADABLE[name])
    expected_warning = r"cannot read the \[update\] table"
    with pytest.warns(UserWarning, match=expected_warning):
        assert _require_signed(home) is FAILED_CLOSED.require_signed
    with pytest.warns(UserWarning, match=expected_warning):
        assert _read_update_config(home) == (None, None)
    with pytest.warns(UserWarning, match=expected_warning):
        assert _signed_by(home) == FAILED_CLOSED.signed_by


def test_bom_prefixed_file_names_the_byte_order_mark(backend: str, tmp_path: Path) -> None:
    """The warning says what is wrong, so the user can re-save the file without a BOM."""
    home = tmp_path / "home"
    _write_config(home, UNREADABLE["bom_prefixed_file_with_the_flag_on"])
    with pytest.warns(UserWarning, match="byte-order mark"):
        assert _require_signed(home) is True


def test_a_value_the_fallback_cannot_read_is_not_taken_as_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid but exotic value (multi-line string) the 3.10 reader cannot parse fails closed."""
    monkeypatch.setitem(sys.modules, "tomllib", None)
    home = tmp_path / "home"
    _write_config(home, '[update]\nrequire_signed = false\nupstream_branch = """main"""\n')
    with pytest.warns(UserWarning, match=r"cannot read the \[update\] table"):
        assert _require_signed(home) is True
    with pytest.warns(UserWarning, match=r"cannot read the \[update\] table"):
        assert _read_update_config(home) == (None, None)


def test_malformed_pin_list_keeps_the_pin_gate_engaged(backend: str, tmp_path: Path) -> None:
    """``signed_by = 5`` is an attempt to pin: it must not read as 'no pins'."""
    home = tmp_path / "home"
    _write_config(home, "[update]\nsigned_by = 5\n")
    with pytest.warns(UserWarning, match="signed_by"):
        pins = _signed_by(home)
    assert pins
    assert not set(pins) & {"SHA256:aaa", "SHA256:bbb"}  # and matches no real key


# === invalid TOML is still read leniently, with the warning ==================


def test_two_update_tables_are_merged_not_dropped(backend: str, tmp_path: Path) -> None:
    """A second ``[update]`` (what a naive appender writes) is invalid TOML, not a reason to
    lose the keys in the first."""
    home = tmp_path / "home"
    _write_config(
        home, '[update] # signed\nrequire_signed = true\n\n[update]\nupstream_branch = "rel"\n'
    )
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        assert _read(home) == Reading(True, [], None, "rel")


def test_invalid_toml_is_reported_when_tomllib_is_available(tmp_path: Path) -> None:
    pytest.importorskip("tomllib")
    home = tmp_path / "home"
    _write_config(home, "[update]\nrequire_signed = true\n[update]\n")
    with pytest.warns(UserWarning, match="not valid TOML"):
        assert _require_signed(home) is True


# === the fallback reader agrees with tomllib on generated configs ============


_GENERATED_VALUES: dict[str, list[str]] = {
    "require_signed": ["true", "false", '"true"', "1"],
    "upstream_branch": ['"main"', '"fix#12"', "'rel#1'", '"a]b[c"', '""'],
    "upstream_remote": ['"up"', "'o#r'", '"x\\"y"', "'x\\y'"],
    "signed_by": ['["SHA256:a"]', "[\"a#b\", 'c']", "[]", '[\n  "x", # ]\n  "y",\n]'],
    "noise": ["1", '"s"', "[1, [2]]", "{ a = 1 }", "false"],
}
_GENERATED_TABLES: list[list[str]] = [
    ["[update]", "[ update ]", '["update"]', "['update']", "[\tupdate ]"],
    ["[other]", "[ other ]", "[other.update]", "[update.sub]", "[[arr]]"],
    ["[zeta]", "[ zeta.deep ]", "[a.b.c]"],
]


def _generated_config(rng: random.Random) -> str:
    """A random cohort.toml made of spellings the fallback reader claims to support."""

    def comment() -> str:
        return rng.choice(["", "", " # c", "\t# [update] ]", " #"])

    def pad() -> str:
        return rng.choice(["", " ", "  ", "\t"])

    lines: list[str] = []
    tables = list(_GENERATED_TABLES)
    rng.shuffle(tables)
    update_style = rng.choice(["header", "dotted", "inline"])
    for headers in tables:
        if headers[0] == "[update]" and update_style != "header":
            keys = rng.sample(sorted(_GENERATED_VALUES), k=rng.randint(1, 4))
            if update_style == "dotted":
                for key in keys:
                    prefix = rng.choice(["update.", '"update" . ', "update . "])
                    value = rng.choice(_GENERATED_VALUES[key])
                    lines.append(f"{prefix}{key}{pad()}={pad()}{value}{comment()}")
            else:
                # an inline table is one line, so a comment cannot sit inside its array
                items = [
                    f"{key} = {rng.choice(_GENERATED_VALUES[key])}".replace(" # ]", "")
                    .replace("\n", " ")
                    for key in keys
                ]
                lines.append(f"update = {{ {', '.join(items)} }}{comment()}")
            continue
        lines.append(f"{rng.choice(headers)}{comment()}")
        for key in rng.sample(sorted(_GENERATED_VALUES), k=rng.randint(0, 4)):
            lines.append(f"{key}{pad()}={pad()}{rng.choice(_GENERATED_VALUES[key])}{comment()}")
        if rng.random() < 0.3:
            lines.append(rng.choice(["", "# only a comment", "   "]))
    return "\n".join(lines) + "\n"


def test_fallback_reader_agrees_with_tomllib_on_generated_configs() -> None:
    tomllib = pytest.importorskip("tomllib")
    rng = random.Random(324)
    compared = 0
    for _ in range(600):
        text = _generated_config(rng)
        try:
            expected = tomllib.loads(text).get("update")
        except tomllib.TOMLDecodeError:
            continue  # the generator can emit invalid TOML; only valid texts are the oracle's
        compared += 1
        assert update._scan_update_table(text) == expected, text
    assert compared >= 150  # the generator must mostly produce valid TOML, or this proves nothing
