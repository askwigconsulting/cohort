"""Tests for the fail-closed external-engine safety gates (RFC 0004).

Every gate blocks on doubt. These tests assert on behaviour — which labels a scan
returns, which paths a footprint check rejects, and the ordering of the preflight —
and on the invariant that a matched secret *value* never leaks into a raised message.
No test performs network I/O.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from cohort.engines.gates import (
    SECRET_ALLOWLIST_PATH,
    EgressBlockedError,
    GateError,
    PathViolationError,
    PayloadTooLargeError,
    SecretFinding,
    SecretFoundError,
    assert_no_secrets,
    assert_paths_allowed,
    assert_payload_within,
    assert_total_wire_bytes,
    check_changed_paths,
    egress_opted_out,
    preflight,
    require_egress_allowed,
    parse_secret_allowlist,
    scan_for_secret_findings,
    scan_for_secrets,
    secret_digest,
    unsuppressed_findings,
)

# A stand-in secret value that must never surface in any label or error message.
_SECRET_VALUE = "sk-live-0123456789abcdefZZ"


# --------------------------------------------------------------------------- #
# 1. Egress opt-out
# --------------------------------------------------------------------------- #


def test_egress_opted_out_via_literal_marker() -> None:
    text = "# Project Context\n\nsome prose\ncohort:egress=deny\nmore prose\n"
    assert egress_opted_out(text) is True


def test_egress_marker_is_case_insensitive_and_whitespace_tolerant() -> None:
    # The directive itself tolerates internal whitespace/case and a little leading
    # indentation, but (per the negation-proof fix below) must still stand alone on
    # its own line.
    text = "Notes below.\n  Cohort : Egress = DENY  \nMore notes.\n"
    assert egress_opted_out(text) is True


def test_egress_deny_marker_indented_four_or_more_spaces_still_trips() -> None:
    # Regression: the marker regex used to allow only 0-3 leading spaces, so a
    # deny marker indented under a list item / fenced block (4+ spaces) silently
    # failed to match -- and since the default is allow, that fails OPEN on an
    # explicit deny. Any amount of leading indentation must still trip it.
    text = "# Project Context\n\n- Policy:\n    cohort:egress=deny\n"
    assert egress_opted_out(text) is True


def test_egress_allow_marker_indented_four_or_more_spaces_still_trips() -> None:
    text = "## Egress\n\nPermitted.\n\n    cohort:egress=allow\n"
    assert egress_opted_out(text) is False


def test_egress_marker_embedded_in_a_sentence_does_not_count() -> None:
    # EGRESS-PROSE regression: the marker text is no longer matched as a whole-file
    # substring -- it must be the entire line, or a sentence that merely *contains*
    # the marker text does not trip it either way.
    text = "Notes: Cohort : Egress = DENY is set here.\n"
    assert egress_opted_out(text) is False


def test_egress_section_denies_by_default_without_allow_marker() -> None:
    # Merely having an '## Egress' section is a deliberate policy statement; absent an
    # explicit allow marker it denies (deny-by-default), whatever the prose says.
    text = (
        "# Project Context\n\n"
        "## Egress\n\n"
        "External engines are restricted for this repo.\n\n"
        "## Other\n"
    )
    assert egress_opted_out(text) is True


def test_egress_section_with_explicit_allow_marker_is_not_opted_out() -> None:
    text = (
        "## Egress\n\n"
        "External engines are permitted for advisory consults.\n"
        "cohort:egress=allow\n"
    )
    assert egress_opted_out(text) is False


def test_egress_section_prose_allow_does_not_fail_open() -> None:
    # The negation trap: a section that says engines are "disabled"/"NOT allowed" must
    # never be misread as permission. Without the structured allow marker it denies.
    for body in (
        "External engines are disabled.\n",
        "External engines are forbidden.\n",
        "External engines are NOT allowed.\n",
        "Egress is turned off.\n",
    ):
        text = f"## Egress\n\n{body}"
        assert egress_opted_out(text) is True, body


def test_egress_prose_mentioning_allow_marker_inside_prohibition_stays_opted_out() -> (
    None
):
    # EGRESS-PROSE: a whole-file substring search for the allow marker used to let a
    # sentence that merely *mentions* the marker text disable the opt-out -- e.g. a
    # prohibition like "do NOT add cohort:egress=allow" contains the literal allow
    # string, so a substring match misread the prohibition as permission. The marker
    # must now be the entire line to count, so this prose is not read as the allow
    # directive, and the '## Egress' section still denies by default.
    text = (
        "# Project Context\n\n"
        "## Egress\n\n"
        "Do NOT add cohort:egress=allow to this file under any circumstance.\n"
    )
    assert egress_opted_out(text) is True


def test_egress_deny_marker_beats_allow_marker() -> None:
    # deny always wins over allow (fail closed) regardless of order.
    assert egress_opted_out("cohort:egress=allow\ncohort:egress=deny\n") is True
    assert egress_opted_out("cohort:egress=deny\ncohort:egress=allow\n") is True


def test_absent_file_or_section_is_not_opted_out() -> None:
    assert egress_opted_out("") is False
    assert egress_opted_out("# Project Context\n\nNothing about egress here.\n") is False


def test_require_egress_allowed_raises_when_opted_out() -> None:
    with pytest.raises(EgressBlockedError):
        require_egress_allowed("cohort:egress=deny")


def test_require_egress_allowed_is_silent_when_allowed() -> None:
    require_egress_allowed("# Project Context\n\nno opt-out marker\n")


# --------------------------------------------------------------------------- #
# 2. Secret scan
# --------------------------------------------------------------------------- #


def test_scan_detects_aws_access_key_id() -> None:
    assert scan_for_secrets("id: AKIAIOSFODNN7EXAMPLE here") == ["aws-access-key-id"]


def test_scan_detects_aws_key_embedded_in_other_text() -> None:
    # An AKIA key with no surrounding whitespace boundary must still be flagged.
    labels = scan_for_secrets("prefixAKIAIOSFODNN7EXAMPLEsuffix")
    assert "aws-access-key-id" in labels


def test_scan_detects_private_key_block() -> None:
    for header in (
        "-----BEGIN PRIVATE KEY-----",
        "-----BEGIN RSA PRIVATE KEY-----",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
    ):
        assert scan_for_secrets(f"{header}\nMIIB...\n") == ["private-key-block"]


def test_scan_detects_bearer_token() -> None:
    assert scan_for_secrets("Authorization: Bearer abcdef0123456789xyz") == [
        "bearer-token"
    ]


def test_scan_ignores_bearer_english_word() -> None:
    # "Bearer" followed by a short ordinary word is not a token.
    assert scan_for_secrets("the Bearer of news") == []


def test_scan_detects_generic_assignment_keywords() -> None:
    assert scan_for_secrets("API_KEY = 'abcdef123456'") == [
        "generic-assignment:API_KEY"
    ]
    assert scan_for_secrets("DATABASE_PASSWORD=hunter2secret") == [
        "generic-assignment:PASSWORD"
    ]
    assert scan_for_secrets("GITHUB_TOKEN: ghp_abcdef123456") == [
        "generic-assignment:TOKEN"
    ]


def test_scan_detects_dotenv_style_sensitive_key() -> None:
    assert scan_for_secrets("MY_SECRET=supersecretvalue") == [
        "generic-assignment:SECRET"
    ]


def test_scan_detects_github_token() -> None:
    labels = scan_for_secrets("classic token ghp_" + "a" * 36 + " in the wild")
    assert labels == ["github-token"]


def test_scan_detects_github_fine_grained_pat() -> None:
    labels = scan_for_secrets("fine-grained github_pat_" + "a" * 30 + " leaked")
    assert labels == ["github-token"]


def test_scan_detects_slack_token() -> None:
    labels = scan_for_secrets("found xoxb-1234567890-abcdefghij in logs")
    assert labels == ["slack-token"]


def test_scan_detects_openai_or_anthropic_api_key() -> None:
    assert scan_for_secrets("leaked sk-ant-" + "a" * 25 + " value") == ["ai-api-key"]
    assert scan_for_secrets("leaked sk-" + "a" * 25 + " value") == ["ai-api-key"]


def test_scan_detects_google_api_key() -> None:
    assert scan_for_secrets("leaked AIza" + "a" * 35 + " value") == ["google-api-key"]


def test_scan_detects_jwt() -> None:
    jwt = (
        "eyJhbGciOiJIUzI1NiJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIn0."
        "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    )
    assert scan_for_secrets(f"the header carries {jwt} in transit") == ["jwt"]


def test_scan_is_linear_on_jwt_prefixes_with_no_dots() -> None:
    """Every ``-eyJ`` is a word boundary, so each one started a candidate that ran to the
    end of the line looking for a dot: 256 KB took seconds, and the egress preflight
    scans every tracked file before every dispatch."""
    import time

    line = "eyJaaaaaaaaaa-" * (262_144 // 14)
    started = time.perf_counter()
    assert scan_for_secrets(line) == []
    assert time.perf_counter() - started < 3.0


# Assembled from parts so this file holds no JWT-shaped literal of its own.
_JWT_HEAD = "eyJ" + "a" * 12
_JWT_CLAIMS = "eyJ" + "b" * 12
_JWT_BODY = ".".join((_JWT_HEAD, "b" * 12, ""))
_JWT_PAIR = ".".join((_JWT_HEAD, _JWT_CLAIMS, ""))


@pytest.mark.parametrize(
    ("text", "matched"),
    [
        (_JWT_BODY + "signature", _JWT_BODY),
        (f"token-{_JWT_BODY}sig", _JWT_BODY),
        (f"x.{_JWT_BODY}sig", _JWT_BODY),
        (f"eyJzz-{_JWT_BODY}", f"eyJzz-{_JWT_BODY}"),
        # A sentence-ending dot after the signature is one token, not two.
        (_JWT_PAIR + "c" * 12 + ".", _JWT_PAIR),
    ],
    ids=["plain", "after-hyphen", "after-dot", "longest-header", "trailing-dot"],
)
def test_jwt_findings_keep_the_digest_a_declared_suppression_names(
    text: str, matched: str
) -> None:
    """Allowlist entries are bound to the matched text, so the matcher must not move it."""
    assert scan_for_secret_findings(text) == [SecretFinding("jwt", secret_digest(matched))]


@pytest.mark.parametrize(
    "text",
    [
        "preyJaaaaaaaaaaaa.bbbbbbbbbbbb.sig",  # no word boundary before eyJ
        "eyJshort.bbbbbbbbbbbb.sig",
        "eyJaaaaaaaaaaaa.short.sig",
        "eyJaaaaaaaaaaaa.bbbbbbbbbbbb",  # no signature dot
    ],
)
def test_jwt_rule_ignores_near_misses(text: str) -> None:
    assert scan_for_secrets(text) == []


def test_scan_detects_connection_string_credential() -> None:
    assert scan_for_secrets("db url is postgres://svc:S3cret@db/prod") == [
        "connection-string-credential"
    ]


def test_scan_catches_previously_missed_vendor_credential_shapes() -> None:
    # F4 regression: an adversarial review found these all passed `scan_for_secrets`
    # silently before the vendor patterns were added.
    assert "connection-string-credential" in scan_for_secrets(
        "postgres://svc:S3cret@db/prod"
    )
    assert "github-token" in scan_for_secrets("ghp_" + "a" * 36)
    assert "ai-api-key" in scan_for_secrets("sk-" + "a" * 25)
    assert "slack-token" in scan_for_secrets("xoxb-1234567890-abcdefghij")
    assert "google-api-key" in scan_for_secrets("AIza" + "a" * 35)


def test_scan_ignores_compiled_regex_naming_a_secret_keyword() -> None:
    # COORD-1: an identifier that merely *names* a secret keyword and is assigned a
    # compiled regex (code, not a credential) must not false-positive.
    text = '_URL_PASSWORD = re.compile(r"://[^:]+:([^@]+)@")\n'
    assert scan_for_secrets(text) == []


def test_scan_still_detects_real_password_assignment() -> None:
    # The converse of the COORD-1 fix: a genuine credential-shaped value assigned to
    # a sensitive identifier must still be flagged.
    assert scan_for_secrets('PASSWORD = "hunter2abc123"') == [
        "generic-assignment:PASSWORD"
    ]


def test_scan_clean_string_returns_empty_list() -> None:
    assert scan_for_secrets("just a normal sentence with no secrets") == []
    # A non-sensitive assignment must not be flagged.
    assert scan_for_secrets("DATABASE_HOST = localhost.internal") == []


def test_scan_returns_sorted_deduped_labels() -> None:
    text = "AKIAIOSFODNN7EXAMPLE and API_KEY=abcdef123 and API_KEY=zzzzzz999"
    labels = scan_for_secrets(text)
    assert labels == sorted(labels)
    assert labels.count("generic-assignment:API_KEY") == 1


def test_secret_value_never_appears_in_exception_message() -> None:
    text = (
        f"API_KEY={_SECRET_VALUE}\n"
        "Bearer tokenvalue0123456789\n"
        "AKIAIOSFODNN7EXAMPLE\n"
    )
    with pytest.raises(SecretFoundError) as excinfo:
        assert_no_secrets(text)
    message = str(excinfo.value)
    assert _SECRET_VALUE not in message
    assert "tokenvalue0123456789" not in message
    assert "AKIAIOSFODNN7EXAMPLE" not in message
    # The non-secret labels are still reported.
    assert "generic-assignment:API_KEY" in message


def test_assert_no_secrets_is_silent_on_clean_text() -> None:
    assert_no_secrets("nothing sensitive here")


# --------------------------------------------------------------------------- #
# 2b. Secret-scan precision — code that merely *names* a secret is not a secret
# --------------------------------------------------------------------------- #


def test_scan_ignores_keyword_argument_forwarded_under_its_own_name() -> None:
    """`max_tokens=max_tokens` passes a variable; no credential appears in the text."""
    assert scan_for_secrets("engine.consult(prompt, max_tokens=max_tokens)") == []
    assert scan_for_secrets("    max_tokens=max_tokens,") == []


def test_scan_ignores_attribute_reference_as_assigned_value() -> None:
    """`token=srv.token` reads an attribute at runtime — the text holds no secret."""
    assert scan_for_secrets('request(srv, "GET", "/api/state", token=srv.token)') == []
    assert scan_for_secrets("api_key=config.credentials.api_key") == []


def test_scan_ignores_type_annotation_on_a_secret_named_identifier() -> None:
    """A name being *typed* is a declaration, not an assignment of a credential."""
    assert scan_for_secrets("def _release(lock_path: Path, token: bytes) -> None:") == []
    assert scan_for_secrets("_SECRET_KEYWORDS: tuple[str, ...] = (") == []
    assert scan_for_secrets("        max_tokens: Optional cap on the response.") == []


def test_scan_still_detects_a_real_credential_in_colon_form() -> None:
    """The annotation exemption must not swallow `GITHUB_TOKEN: ghp_...`."""
    assert scan_for_secrets("GITHUB_TOKEN: ghp_abcdef123456") == [
        "generic-assignment:TOKEN"
    ]


def test_scan_still_detects_a_dotted_password_that_is_not_a_forwarded_name() -> None:
    """Audit regression (r3, critical-path): exempting *any* dotted value silently passed
    `name.surname` passwords, which are structurally identical to `token=srv.token`. The
    exemption requires the final segment to equal the assigned name."""
    assert scan_for_secrets("PASSWORD=jonathan.smith") == [
        "generic-assignment:PASSWORD"
    ]
    assert scan_for_secrets("api_key=acme.prod.key9") == ["generic-assignment:API_KEY"]


def test_scan_still_detects_a_credential_that_merely_starts_with_a_type_name() -> None:
    """Audit regression (r3, critical-path): the annotation exemption matched a *prefix*,
    so any value beginning with a type name plus a word boundary slipped through — and
    YAML, the dominant secrets-config format, uses `:` for every assignment."""
    assert scan_for_secrets("password: Path-2026-Xy9z-secretvals") == [
        "generic-assignment:PASSWORD"
    ]
    assert scan_for_secrets("api_key: int-8f2k1-zzz") == ["generic-assignment:API_KEY"]
    assert scan_for_secrets("db_password: list-of-secrets-here") == [
        "generic-assignment:PASSWORD"
    ]


def test_scan_still_detects_a_bare_word_credential_value() -> None:
    """Only an *exact* self-reference is exempt — an ordinary bare value still trips."""
    assert scan_for_secrets("DATABASE_PASSWORD=hunter2secret") == [
        "generic-assignment:PASSWORD"
    ]


# --------------------------------------------------------------------------- #
# 2c. Declared suppression manifest — digest-bound, never path-bound
# --------------------------------------------------------------------------- #


def _sole_finding(text: str):
    findings = scan_for_secret_findings(text)
    assert len(findings) == 1, findings
    return findings[0]


def test_digest_is_stable_and_never_reveals_the_value() -> None:
    digest = secret_digest(_SECRET_VALUE)
    assert digest == secret_digest(_SECRET_VALUE)
    assert len(digest) == 16
    assert _SECRET_VALUE not in digest


def test_parse_allowlist_reads_entries_and_ignores_comments_and_blanks() -> None:
    text = (
        "# a leading comment\n"
        "\n"
        "0123456789abcdef  tests/fixtures.py  # the AWS documentation example key\n"
        "   fedcba9876543210   src/config.py\n"
    )
    entries = parse_secret_allowlist(text)
    assert len(entries) == 2
    assert all(len(entry.digest) == 16 for entry in entries)
    assert {entry.path for entry in entries} == {"tests/fixtures.py", "src/config.py"}


def test_parse_allowlist_skips_malformed_lines_so_a_typo_never_widens_it() -> None:
    """Fail closed: an unparseable entry suppresses nothing."""
    text = (
        "not-a-digest  tests/fixtures.py\n"       # digest is not 16 hex chars
        "0123456789abcdef\n"                       # path missing entirely
        "0123456789ABCDEF  tests/fixtures.py\n"    # uppercase hex is not the format
        "0123456789abcdef  tests/fixtures.py\n"    # the one good line
    )
    assert len(parse_secret_allowlist(text)) == 1


def test_suppression_clears_the_exact_declared_value() -> None:
    finding = _sole_finding("MY_SECRET=supersecretvalue")
    allowlist = parse_secret_allowlist(f"{finding.digest}  tests/fixtures.py\n")
    assert unsuppressed_findings([finding], "tests/fixtures.py", allowlist) == []


def test_suppression_is_bound_to_its_path_and_does_not_travel() -> None:
    """The same fake value in an *undeclared* file still blocks."""
    finding = _sole_finding("MY_SECRET=supersecretvalue")
    allowlist = parse_secret_allowlist(f"{finding.digest}  tests/fixtures.py\n")
    assert unsuppressed_findings([finding], "src/config.py", allowlist) == [finding]


def test_a_different_secret_in_a_declared_file_still_blocks() -> None:
    """The property a bare path allowlist gives up: exempting a file is not a blind spot."""
    declared = _sole_finding("MY_SECRET=supersecretvalue")
    allowlist = parse_secret_allowlist(f"{declared.digest}  tests/fixtures.py\n")
    intruder = _sole_finding('AWS_SECRET_ACCESS_KEY = "totallyRealKey9876543210"')
    remaining = unsuppressed_findings([intruder], "tests/fixtures.py", allowlist)
    assert remaining == [intruder]


def test_absent_manifest_suppresses_nothing() -> None:
    finding = _sole_finding("MY_SECRET=supersecretvalue")
    assert unsuppressed_findings([finding], "any/path.py", frozenset()) == [finding]


def test_this_repo_clears_its_own_secret_scan() -> None:
    """Dogfooding guard: cohort must stay able to send itself to an external engine.

    This repo is a secret scanner, so its fixtures and its pattern documentation are
    credential-shaped by construction (#233). Every such value must be declared in the
    committed manifest — otherwise `cohort engine review/propose` refuses on cohort
    itself and no cross-vendor review of this repo can run at all. Adding a new
    credential-shaped fixture without declaring it fails here, at the cheap end, instead
    of at dispatch time.
    """
    repo_root = Path(__file__).resolve().parent.parent
    manifest = repo_root / SECRET_ALLOWLIST_PATH
    assert manifest.is_file(), f"{SECRET_ALLOWLIST_PATH} must be committed, not ignored"
    allowlist = parse_secret_allowlist(manifest.read_text(encoding="utf-8"))

    tracked = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()

    blocking: list[str] = []
    for rel in tracked:
        try:
            # latin-1 mirrors the doer's lossless byte->char decode.
            text = (repo_root / rel).read_bytes().decode("latin-1")
        except OSError:
            continue
        for finding in unsuppressed_findings(
            scan_for_secret_findings(text), rel, allowlist
        ):
            blocking.append(f"{finding.digest}  {rel}  # {finding.label}")

    assert not blocking, (
        "tracked files carry undeclared credential-shaped content, which blocks "
        f"external-engine dispatch. If these values are fake, add to {SECRET_ALLOWLIST_PATH}:\n"
        + "\n".join(sorted(blocking))
    )


# --------------------------------------------------------------------------- #
# 3. Path / scope gate
# --------------------------------------------------------------------------- #


def test_path_within_footprint_is_allowed() -> None:
    assert (
        check_changed_paths(
            ["src/app/main.py"], allowed_footprint=["src/"]
        )
        == []
    )


def test_path_outside_footprint_is_blocked() -> None:
    violations = check_changed_paths(
        ["docs/readme.md"], allowed_footprint=["src/"]
    )
    assert violations == ["docs/readme.md: outside-footprint"]


def test_glob_footprint_does_not_span_directory_boundary() -> None:
    # A single-star glob must not silently match across a "/".
    assert check_changed_paths(["src/a.py"], allowed_footprint=["src/*"]) == []
    assert check_changed_paths(
        ["src/sub/a.py"], allowed_footprint=["src/*"]
    ) == ["src/sub/a.py: outside-footprint"]
    # A double-star glob does span boundaries.
    assert check_changed_paths(["src/sub/a.py"], allowed_footprint=["src/**"]) == []


def test_path_traversal_is_normalized_and_blocked() -> None:
    # A "src/.." escape resolves into a sensitive .git path and is caught.
    violations = check_changed_paths(
        ["src/../.git/hooks/pre-commit"], allowed_footprint=["src/"]
    )
    assert len(violations) == 1
    assert "sensitive:" in violations[0]


def test_absolute_and_escaping_paths_are_blocked() -> None:
    violations = check_changed_paths(
        ["/etc/passwd", "../../elsewhere/x.py"], allowed_footprint=["**"]
    )
    assert violations == [
        "/etc/passwd: escapes-repo-root",
        "../../elsewhere/x.py: escapes-repo-root",
    ]


@pytest.mark.parametrize(
    "path, expected_class",
    [
        (".git/config", "git-internal"),
        ("submodule/.git/config", "git-internal"),
        ("path/to/.git/HEAD", "git-internal"),
        ("hooks/pre-push", "git-hook"),
        (".github/workflows/ci.yml", "ci-config"),
        (".gitlab-ci.yml", "ci-config"),
        ("package-lock.json", "lockfile"),
        ("uv.lock", "lockfile"),
        ("vendored/thing.lock", "lockfile"),
        ("setup.py", "build-manifest"),
        ("pyproject.toml", "build-manifest"),
        ("install.sh", "install-script"),
        ("deploy.sh", "install-script"),
        ("src/auth/session.py", "auth-crypto-secret"),
        ("lib/crypto_utils.py", "auth-crypto-secret"),
        ("app/secrets.py", "auth-crypto-secret"),
        (".env", "dotenv"),
        (".env.production", "dotenv"),
    ],
)
def test_sensitive_class_blocked_even_when_nominally_in_footprint(
    path: str, expected_class: str
) -> None:
    # Even with a repo-wide footprint, a sensitive path is blocked with its class.
    violations = check_changed_paths([path], allowed_footprint=["**", "."])
    assert violations == [f"{path}: sensitive:{expected_class}"]


@pytest.mark.parametrize(
    "path",
    [
        ".git./config",  # trailing dot
        ".git /config",  # trailing space
        ".git.. /HEAD",  # mixed trailing dots and space
        "nested/.git./config",
    ],
)
def test_git_segment_with_trailing_dot_or_space_is_still_sensitive(path: str) -> None:
    # Regression: Windows silently strips trailing dots/spaces from a path segment
    # when opening it, so a segment written as ".git." or ".git " opens the very
    # same directory as ".git" on that OS. An exact-match `seg == ".git"` check
    # missed this and misclassified the path as non-sensitive -- dodgeable by
    # anyone who knows the Windows trailing-dot quirk.
    violations = check_changed_paths([path], allowed_footprint=["**", "."])
    assert violations == [f"{path}: sensitive:git-internal"]


@pytest.mark.parametrize(
    "path, expected_class",
    [
        ("scripts/release.sh", "executable-script"),
        ("tools/deploy/setup.bash", "executable-script"),
        ("scripts/provision.ps1", "executable-script"),
        ("Makefile", "executable-script"),
        ("docker/Dockerfile", "executable-script"),
    ],
)
def test_executable_script_is_sensitive_at_any_depth(
    path: str, expected_class: str
) -> None:
    # F6: `.sh` used to classify sensitive only at repo-root depth, so a nested
    # `scripts/release.sh` or a `Makefile`/`Dockerfile` slipped past the gate.
    violations = check_changed_paths([path], allowed_footprint=["**", "."])
    assert violations == [f"{path}: sensitive:{expected_class}"]


def test_explicit_override_allows_a_sensitive_path() -> None:
    # Listing the sensitive path by name is a deliberate, reviewed override.
    assert check_changed_paths([".env"], allowed_footprint=[".env"]) == []
    assert (
        check_changed_paths(
            ["src/auth/session.py"], allowed_footprint=["src/auth/session.py"]
        )
        == []
    )
    assert (
        check_changed_paths(
            [".github/workflows/ci.yml"],
            allowed_footprint=[".github/workflows/**"],
        )
        == []
    )


def test_broad_footprint_does_not_override_sensitivity() -> None:
    # A non-sensitive broad footprint may not launder a sensitive path.
    violations = check_changed_paths(
        ["src/auth.py"], allowed_footprint=["src/"]
    )
    assert violations == ["src/auth.py: sensitive:auth-crypto-secret"]


def test_override_requires_the_same_sensitive_class_as_the_path() -> None:
    # An entry sensitive in one class must not authorize a path sensitive in another.
    # Listing an auth path consents to auth writes, not to writes under its `.git`.
    assert check_changed_paths(
        ["src/auth/.git/config"], allowed_footprint=["src/auth/**"]
    ) == ["src/auth/.git/config: sensitive:git-internal"]
    # The same-class override still works.
    assert check_changed_paths(["src/auth/x.py"], allowed_footprint=["src/auth/**"]) == []


@pytest.mark.parametrize(
    "footprint_dir, path, expected_class",
    [
        ("authors", "authors/.git/config", "git-internal"),
        ("secretariat", "secretariat/.env", "dotenv"),
        ("cryptography", "cryptography/package-lock.json", "lockfile"),
    ],
)
def test_innocuous_directory_name_does_not_launder_a_sensitive_path(
    footprint_dir: str, path: str, expected_class: str
) -> None:
    # A directory whose name merely *starts with* an auth/crypto/secret keyword used to
    # classify as sensitive, which made it a blanket override for every sensitive class
    # beneath it -- so `--footprint authors/**` silently granted `.git` writes.
    violations = check_changed_paths([path], allowed_footprint=[f"{footprint_dir}/**"])
    assert violations == [f"{path}: sensitive:{expected_class}"]


@pytest.mark.parametrize(
    "path", ["authors/list.md", "secretariat/notes.md", "authorship.py"]
)
def test_innocuous_names_are_not_classified_sensitive(path: str) -> None:
    # The converse of the laundering fix: these must not be over-blocked either.
    assert check_changed_paths([path], allowed_footprint=["**"]) == []


@pytest.mark.parametrize(
    "path", ["auth.py", "src/auth_helpers.py", "crypto/keys.py", "app/secrets.py"]
)
def test_genuine_auth_names_are_still_classified_sensitive(path: str) -> None:
    assert check_changed_paths([path], allowed_footprint=["**"]) == [
        f"{path}: sensitive:auth-crypto-secret"
    ]


@pytest.mark.parametrize(
    "path", ["C:\\Windows\\System32\\drivers\\etc\\hosts", "C:/Windows/x", "d:\\x"]
)
def test_windows_drive_absolute_path_escapes_repo_root(path: str) -> None:
    # `_normalize_path` folds "\" to "/", leaving "C:/Windows/x" -- which has no leading
    # "/" and so read as an ordinary relative path. Testable on every platform because
    # the fold is unconditional.
    violations = check_changed_paths([path], allowed_footprint=["**"])
    assert violations == [f"{path}: escapes-repo-root"]


def test_assert_paths_allowed_raises_listing_violations() -> None:
    with pytest.raises(PathViolationError) as excinfo:
        assert_paths_allowed(
            ["docs/x.md", ".env"], allowed_footprint=["src/"]
        )
    message = str(excinfo.value)
    assert "docs/x.md: outside-footprint" in message
    assert ".env: sensitive:dotenv" in message


def test_assert_paths_allowed_is_silent_when_clean() -> None:
    assert_paths_allowed(["src/app.py"], allowed_footprint=["src/"])


# --------------------------------------------------------------------------- #
# 4. Payload bound
# --------------------------------------------------------------------------- #


def test_payload_under_cap_is_allowed() -> None:
    assert_payload_within("x" * 100, max_bytes=200)


def test_payload_over_cap_is_rejected() -> None:
    with pytest.raises(PayloadTooLargeError):
        assert_payload_within("x" * 300, max_bytes=200)


def test_payload_cap_counts_utf8_bytes_not_chars() -> None:
    # A 3-char string of 3-byte code points is 9 bytes, over an 8-byte cap.
    with pytest.raises(PayloadTooLargeError):
        assert_payload_within("一一一", max_bytes=8)


def test_total_wire_bytes_under_cap_is_allowed() -> None:
    # task "abc" (3 bytes) + 90 file bytes = 93, under a 100-byte cap.
    assert_total_wire_bytes(instruction_text="abc", file_bytes=90, max_bytes=100)


def test_total_wire_bytes_over_cap_is_rejected() -> None:
    # task "abc" (3 bytes) + 98 file bytes = 101, just over a 100-byte cap.
    with pytest.raises(PayloadTooLargeError):
        assert_total_wire_bytes(instruction_text="abc", file_bytes=98, max_bytes=100)


def test_total_wire_bytes_counts_task_utf8_bytes_plus_file_bytes() -> None:
    # "一" is 3 UTF-8 bytes; 3 + 6 file bytes = 9, over an 8-byte cap. Proves the task
    # text is counted in bytes (not chars) and summed with the file bytes.
    with pytest.raises(PayloadTooLargeError):
        assert_total_wire_bytes(instruction_text="一", file_bytes=6, max_bytes=8)


def test_total_wire_bytes_message_omits_secrets_reports_counts() -> None:
    # The refusal names only byte counts — never file contents.
    with pytest.raises(PayloadTooLargeError) as excinfo:
        assert_total_wire_bytes(instruction_text="t", file_bytes=1_000, max_bytes=10)
    message = str(excinfo.value)
    assert "1000" in message and "10-byte" in message


# --------------------------------------------------------------------------- #
# 5. Preflight ordering (fail-closed, first failure wins)
# --------------------------------------------------------------------------- #


def test_preflight_blocks_opted_out_repo_before_scanning() -> None:
    # The prompt carries a secret, but egress opt-out must win first.
    with pytest.raises(EgressBlockedError):
        preflight(
            prompt=f"API_KEY={_SECRET_VALUE}",
            project_context_text="cohort:egress=deny",
        )


def test_preflight_rejects_oversized_prompt_before_scanning() -> None:
    # Oversized-and-secret prompt: the payload bound must win over the secret scan.
    with pytest.raises(PayloadTooLargeError):
        preflight(
            prompt=f"API_KEY={_SECRET_VALUE}" + "x" * 500,
            project_context_text="egress allowed",
            max_bytes=20,
        )


def test_preflight_scans_for_secrets_when_egress_and_size_pass() -> None:
    with pytest.raises(SecretFoundError):
        preflight(
            prompt=f"API_KEY={_SECRET_VALUE}",
            project_context_text="egress allowed",
        )


def test_preflight_passes_a_clean_bounded_prompt() -> None:
    preflight(
        prompt="please refactor the parser for clarity",
        project_context_text="# Project Context\n\nno opt-out\n",
    )


def test_gate_errors_share_a_common_base() -> None:
    for exc_type in (
        EgressBlockedError,
        SecretFoundError,
        PathViolationError,
        PayloadTooLargeError,
    ):
        assert issubclass(exc_type, GateError)


def test_a_prose_label_does_not_swallow_the_credential_on_the_next_line() -> None:
    """The separator's whitespace must not cross a newline.

    With `\\s*`, `Repro:` matched the NEXT line's `AWS_SECRET_ACCESS_KEY` as its value —
    identifier "Repro" carries no secret keyword, so no finding was raised, and `finditer`
    had already consumed the real assignment so it was never scanned on its own. A prose
    label above a credential is the most common shape in a bug report or a doc, so this hid
    exactly the case that matters most. Found by `cohort report` filing a public issue that
    the secret gate should have refused.
    """
    body = 'Repro:\n\nAWS_SECRET_ACCESS_KEY = "wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY"\n'
    assert scan_for_secrets(body) == ["generic-assignment:ACCESS_KEY"]


def test_a_label_with_no_credential_under_it_is_still_clean() -> None:
    """The inverse: bounding the whitespace must not start flagging ordinary prose."""
    assert scan_for_secrets("Repro:\n\nrun the thing and watch it fail\n") == []
    assert scan_for_secrets("Steps:\n1. clone\n2. build\n") == []


def test_a_credential_several_lines_below_a_label_is_still_found() -> None:
    """Each line is scanned on its own merits now, whatever precedes it."""
    body = "Notes:\n\nsome prose\n\nmore prose\n\nAPI_KEY = 'abcdef123456'\n"
    assert scan_for_secrets(body) == ["generic-assignment:API_KEY"]


def test_scan_detects_a_quoted_key_in_json_or_yaml_form() -> None:
    """#265: a config dump or API error body quotes the credential's NAME.

    The assignment pattern required the separator to follow the identifier directly, so
    every JSON object and every quoted YAML/TOML key was exempt.
    """
    assert scan_for_secrets('{"password": "Xy9z-Path-2026-secretvals"}') == [
        "generic-assignment:PASSWORD"
    ]
    assert scan_for_secrets("'api_key': Xy9z-Path-2026-secretvals") == [
        "generic-assignment:API_KEY"
    ]


def test_scan_detects_a_credential_glued_to_a_harmless_label_on_the_same_line() -> None:
    """#265: a label's value token swallowed the assignment attached to it.

    ``WARN:`` consumed ``DB_PASSWORD=...`` as its own value; no keyword in ``WARN`` meant
    no finding, and the scan resumed *past* the credential. The 0.17.0 fix bounded the
    whitespace and so only removed the cross-line instance of the same bug.
    """
    for body in (
        "WARN: DB_PASSWORD=Xy9z-Path-2026-secretvals",
        "Repro: `PASSWORD=Xy9z-Path-2026-secretvals`",
        "x=1;PASSWORD=Xy9z-Path-2026-secretvals",
    ):
        assert scan_for_secrets(body) == ["generic-assignment:PASSWORD"], body


def test_scan_finds_every_credential_in_a_chain_of_assignments() -> None:
    """Rescanning from the value start must not stop at the first finding."""
    body = "user=alice;DB_PASSWORD=Xy9z-Path-2026-secretvals;API_KEY=abcdef123456"
    assert scan_for_secrets(body) == [
        "generic-assignment:API_KEY",
        "generic-assignment:PASSWORD",
    ]


def test_scan_stays_clean_on_labelled_prose_and_quoted_names() -> None:
    """The inverse: neither change may start flagging ordinary text."""
    assert scan_for_secrets("WARN: disk almost full, 91% used") == []
    assert scan_for_secrets('{"name": "cohort", "version": "0.17.0"}') == []
    assert scan_for_secrets("x=1;y=2;z=3;total=123456") == []


def test_scan_is_linear_on_a_long_quote_free_separator_dense_line() -> None:
    """#287: the #265 rescan loop was quadratic on a single long quote-free line.

    Resuming at the value start is what finds a glued credential, but with an unbounded
    value token every candidate re-consumed the rest of the line: 64 KB of ``k=v&k=v``
    took a second, 129 KB four seconds, and a vendored minified asset could hang every
    engine dispatch for an hour with no output. Half a megabyte must scan in well under
    a second; the pre-fix loop needed minutes.
    """
    import time

    line = "&".join(f"k{i}=v{i}abcdef" for i in range(512_000 // 12))
    started = time.perf_counter()
    assert scan_for_secrets(line) == []
    assert time.perf_counter() - started < 2.0


def test_scan_still_finds_a_credential_longer_than_the_value_cap() -> None:
    """Bounding the value token must not exempt an oversized credential."""
    assert scan_for_secrets("PASSWORD=" + "Xy9z-Path-2026-secretvals" * 20) == [
        "generic-assignment:PASSWORD"
    ]
    # ...nor one glued behind a long harmless value on the same line.
    glued = "note=" + "a" * 300 + ";DB_PASSWORD=Xy9z-Path-2026-secretvals"
    assert scan_for_secrets(glued) == ["generic-assignment:PASSWORD"]


# --------------------------------------------------------------------------- #
# Residual shapes closed by #289
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "shape, text",
    [
        ("escaped-json", r'{\"password\":\"Xy9z-2026-secretvals\"}'),
        ("escaped-json-env", r'log: "{\"api_key\":\"Xy9z-2026-secretvals\"}"'),
        ("dict-literal", 'PASSWORDS = {"admin": "Xy9z-2026-secretvals"}'),
        ("list-literal", 'TOKENS = ["Xy9z-2026-secretvals"]'),
        ("paren-literal", 'PASSWORD = ("Xy9z-2026-secretvals")'),
        ("f-prefix", 'PASSWORD = f"Xy9z-2026-secretvals"'),
        ("b-prefix", 'PASSWORD = b"Xy9z-2026-secretvals"'),
        ("triple-quoted", 'PASSWORD = """Xy9z-2026-secretvals"""'),
        ("walrus", 'password := "Xy9z-2026-secretvals"'),
        ("yaml-block-scalar", "password: |\n  Xy9z-2026-secretvals\n"),
        ("yaml-folded-scalar", "api_key: >-\n  Xy9z-2026-secretvals\n"),
        ("yaml-block-scalar-crlf", "password: |\r\n  Xy9z-2026-secretvals\r\n"),
    ],
)
def test_a_credential_behind_a_literal_lead_in_is_found(shape: str, text: str) -> None:
    """#289: `_ASSIGNMENT_RE`'s value token must START at the credential, so anything
    between the separator and the literal — a bracket, a string prefix, an escaped quote,
    a newline — hid the value from it. Each of these is an executed miss from audit r5."""
    assert scan_for_secrets(text), f"{shape} was not detected"


def test_a_lowercase_authorization_bearer_header_is_found() -> None:
    """HTTP scheme names are case-insensitive; `_BEARER_RE` was not."""
    assert scan_for_secrets("Authorization: bearer abcdef0123456789xyz") == [
        "bearer-token"
    ]
    assert scan_for_secrets('authorization="BEARER abcdef0123456789xyz"') == [
        "bearer-token"
    ]


def test_a_capitalised_bearer_header_still_raises_exactly_one_finding() -> None:
    """The two bearer rules must not both fire on one token: a second finding would mean
    a declared-fake fixture needed two suppression lines to clear."""
    findings = scan_for_secret_findings("Authorization: Bearer abcdef0123456789xyz")
    assert len(findings) == 1
    assert findings[0].label == "bearer-token"


def test_an_aws_temporary_key_is_found() -> None:
    """STS session keys (`ASIA…`) have AWS's shape and AWS's blast radius."""
    assert scan_for_secrets("ASIAIOSFODNN7EXAMPLE") == ["aws-access-key-id"]
    assert scan_for_secrets("AKIAIOSFODNN7EXAMPLE") == ["aws-access-key-id"]


def test_an_xai_api_key_is_found() -> None:
    """Cohort itself posts to xAI, so a bare `xai-` key is the one most likely to be
    lying in a log on a Cohort user's machine."""
    assert scan_for_secrets("xai-" + "A1b2C3d4E5" * 4) == ["xai-api-key"]


def test_the_new_shapes_do_not_flag_ordinary_prose_or_templates() -> None:
    """The inverse of the above: reading literals must not start flagging documentation.

    Each of these tripped a draft of the #289 patterns, including two taken from this
    repo's own tracked files.
    """
    assert scan_for_secrets("Zoom/Meet URLs are bearer credentials, not identifiers.") == []
    assert scan_for_secrets("tokens: |\n  are described in the section below\n") == []
    assert scan_for_secrets('LINE = f"{digest}  {path}  # a declared fixture"') == []
    assert scan_for_secrets('{"name": "cohort", "keywords": ["agents", "office"]}') == []
    assert scan_for_secrets('password: "Optional[str]"') == []


def test_the_literal_shapes_do_not_reintroduce_the_quadratic_scan() -> None:
    """#287 guard, restated for the #289 patterns: every optional part of them is
    length-bounded, so a failed match backtracks a constant amount."""
    import time

    line = "&".join(f'k{i}="v{i}abcdef"' for i in range(512_000 // 16))
    started = time.perf_counter()
    assert scan_for_secrets(line) == []
    assert time.perf_counter() - started < 2.0
