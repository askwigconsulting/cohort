"""Regression tests for the bare-assignment scanner's identifier bound (#322, reopens #287).

``_ASSIGNMENT_RE``'s identifier was unbounded, and every ``\\b`` after a hyphen restarts
the match, so one unbroken line of identifier characters with interior hyphens made the
secret scan quadratic: ``"a-" * 20000`` (40 KB) took 21 s, and a single-line base64url
blob (JWT/JWK test data, an encoded snapshot) took 3 s at 100 KB and 12 s at 200 KB. The
egress preflight scans every tracked file before every doer dispatch, so one such
committed fixture stalled it for minutes.

Each timing scan runs in a child process under a hard timeout. On the unfixed pattern a
64 KB hyphen run would otherwise occupy the test runner for a minute before failing; with
the timeout it fails in ten seconds with a clear message. No POSIX-only calls are used,
so the same tests run on Windows CI.
"""

from __future__ import annotations

import base64
import json
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

import cohort.engines.gates as gates_module
from cohort.engines.gates import scan_for_secrets

# Hard ceiling for one child scan, interpreter start-up included. The fixed scan finishes
# in a fraction of a second; the unfixed one needs tens of seconds on the same input.
_CHILD_TIMEOUT_SECONDS = 10.0

# The assertion bound on the scan itself, measured inside the child (start-up excluded).
_MAX_SCAN_SECONDS = 2.0

_CHILD_SCRIPT = (
    "import json, sys, time\n"
    "from cohort.engines.gates import scan_for_secrets\n"
    "text = sys.stdin.buffer.read().decode('ascii')\n"
    "started = time.perf_counter()\n"
    "labels = scan_for_secrets(text)\n"
    "elapsed = time.perf_counter() - started\n"
    "print(json.dumps({'elapsed': elapsed, 'labels': labels}))\n"
)

_FAKE_SECRET_VALUE = "Xy9z-2026-secretvals"


def _scan_in_child_process(text: str) -> dict[str, object]:
    """Run :func:`scan_for_secrets` on ``text`` in a child process and report the outcome.

    Args:
        text: ASCII payload to scan.

    Returns:
        ``{"elapsed": <seconds spent scanning>, "labels": <labels the scan returned>}``.

    Fails the calling test, rather than waiting, if the child does not finish within
    ``_CHILD_TIMEOUT_SECONDS``.
    """
    package_parent = str(Path(gates_module.__file__).resolve().parents[2])
    environment = dict(os.environ)
    environment["PYTHONPATH"] = package_parent
    try:
        completed = subprocess.run(
            [sys.executable, "-c", _CHILD_SCRIPT],
            input=text.encode("ascii"),
            capture_output=True,
            timeout=_CHILD_TIMEOUT_SECONDS,
            env=environment,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(
            f"scan of a {len(text)}-byte payload did not finish within "
            f"{_CHILD_TIMEOUT_SECONDS:.0f}s: the scanner is superlinear on this shape"
        )
    assert completed.returncode == 0, completed.stderr.decode("utf-8", "replace")
    result: dict[str, object] = json.loads(completed.stdout.decode("ascii"))
    return result


def _base64url_blob(size_bytes: int) -> str:
    """A deterministic single-line base64url blob of roughly ``size_bytes`` characters."""
    raw = random.Random(322).randbytes(size_bytes * 3 // 4)
    return base64.urlsafe_b64encode(raw).decode("ascii")


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param("a-" * 32_768, id="hyphen-run-64KB"),
        pytest.param(_base64url_blob(64 * 1024), id="base64url-64KB"),
        pytest.param(_base64url_blob(256 * 1024), id="base64url-256KB"),
    ],
)
def test_scan_is_linear_on_a_single_line_of_hyphenated_identifier_characters(
    payload: str,
) -> None:
    """A long unbroken run of ``[A-Za-z0-9_-]`` with interior hyphens scans in linear time.

    The pre-fix identifier ran to the end of the line from every hyphen boundary, so this
    shape cost O(n^2): 64 KB of ``a-`` needed about a minute. Nothing in it is a credential,
    so the scan must also come back clean.
    """
    result = _scan_in_child_process(payload)

    assert result["labels"] == []
    elapsed = result["elapsed"]
    assert isinstance(elapsed, float)
    assert elapsed < _MAX_SCAN_SECONDS


@pytest.mark.parametrize("separator", ["=", ":", " = ", ": "])
def test_scan_finds_assignments_whose_identifier_is_one_to_sixty_five_characters(
    separator: str,
) -> None:
    """Bounding the identifier must not hide any credential name the bound admits.

    The bound is 65 characters (one start character plus 64), as in the quoted-literal
    rule. Every length from the shortest keyword (``TOKEN``, 5) up to the bound must still
    be recognised, whichever separator spelling joins it to the value. Names too short to
    hold a keyword (1-4 characters) are not credentials by construction.
    """
    keyword = "TOKEN"
    missed: list[int] = []
    for length in range(len(keyword), 66):
        identifier = "a" * (length - len(keyword)) + keyword
        assert len(identifier) == length
        if scan_for_secrets(f"{identifier}{separator}{_FAKE_SECRET_VALUE}") != [
            "generic-assignment:TOKEN"
        ]:
            missed.append(length)

    assert missed == []


@pytest.mark.parametrize(
    "assignment",
    [
        pytest.param(f"my-service-api-token={_FAKE_SECRET_VALUE}", id="hyphenated-name"),
        pytest.param(f"Db-Admin_PASSWORD: {_FAKE_SECRET_VALUE}", id="mixed-separators"),
        pytest.param(f'"client-secret": "{_FAKE_SECRET_VALUE}"', id="quoted-name"),
    ],
)
def test_scan_finds_hyphenated_credential_names(assignment: str) -> None:
    """Interior hyphens inside the bound are part of the identifier, as before."""
    assert [label.split(":")[0] for label in scan_for_secrets(assignment)] == [
        "generic-assignment"
    ]


def test_scan_still_finds_a_credential_at_the_end_of_a_long_hyphenated_line() -> None:
    """A secret assignment is still caught when it trails a very long hyphen run.

    The identifier is cut at the bound, so the name captured is the last 65 characters
    before the separator. The keyword sits at the end of the name, inside that window.
    """
    payload = "a-" * 32_768 + f"DB_PASSWORD={_FAKE_SECRET_VALUE}"

    result = _scan_in_child_process(payload)

    assert result["labels"] == ["generic-assignment:PASSWORD"]


def test_scan_still_finds_a_credential_embedded_between_long_hyphenated_runs() -> None:
    """A secret assignment is still caught with a long hyphen run on both sides of it."""
    payload = (
        "a-" * 16_384 + f"API_KEY={_FAKE_SECRET_VALUE} " + "b-" * 16_384
    )

    result = _scan_in_child_process(payload)

    assert result["labels"] == ["generic-assignment:API_KEY"]
