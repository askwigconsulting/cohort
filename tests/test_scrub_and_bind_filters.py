"""Two small confinement filters that had no test of their own (#328, TST-6 / TST-7).

* **TST-6** — the vendor-CLI environment scrub drops a passthrough ``*_URL`` variable
  whose authority carries userinfo (credentials before an ``@`` in the authority), so a credential embedded
  in an endpoint override never reaches the untrusted CLI.
* **TST-7** — the codex jail strips every read-only bind that comes from the real home
  out of the base (grok) jail it is built from, so a user-local grok install under
  ``~/.local`` is never mounted into a codex consult.

Pure argv/dict logic: no bubblewrap, no vendor CLI, no network.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cohort.engines import cli_doer, codex_cli

_CREDENTIAL = "s3cr3t-pass"


# --- TST-6: URL-credential drop in the env scrub -------------------------------------


@pytest.mark.parametrize(
    ("name", "passthrough"),
    [
        ("GROK_BASE_URL", cli_doer._GROK_ENV_PASSTHROUGH),
        ("OPENAI_BASE_URL", cli_doer._CODEX_ENV_PASSTHROUGH),
    ],
)
@pytest.mark.parametrize(
    "url",
    [
        f"https://user:{_CREDENTIAL}@llm-gateway.example/v1",
        f"https://{_CREDENTIAL}@llm-gateway.example",
        f"http://user:{_CREDENTIAL}@10.0.0.5:8443/api",
    ],
)
def test_scrub_drops_an_endpoint_url_that_embeds_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, passthrough: tuple[str, ...], url: str
) -> None:
    monkeypatch.setenv(name, url)

    env = cli_doer._scrubbed_env(home=tmp_path / "home", passthrough=passthrough)

    assert name not in env
    assert not any(_CREDENTIAL in value for value in env.values())


@pytest.mark.parametrize(
    "url",
    [
        "https://llm-gateway.example/v1",
        "https://llm-gateway.example:8443/v1",
        "https://llm-gateway.example/v1/@team",  # an `@` in the path is not userinfo
    ],
)
def test_scrub_keeps_an_endpoint_url_without_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, url: str
) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", url)

    env = cli_doer._scrubbed_env(home=tmp_path / "home", passthrough=cli_doer._CODEX_ENV_PASSTHROUGH)

    assert env["OPENAI_BASE_URL"] == url


def test_scrub_url_filter_does_not_drop_a_non_url_passthrough_containing_an_at_sign(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Only *_URL names are parsed as URLs; a key value that happens to hold an `@` rides.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test@value")

    env = cli_doer._scrubbed_env(home=tmp_path / "home", passthrough=cli_doer._CODEX_ENV_PASSTHROUGH)

    assert env["OPENAI_API_KEY"] == "sk-test@value"


# --- TST-7: the codex jail's under-home bind filter ----------------------------------


def _ro_binds(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, tok in enumerate(argv) if tok == "--ro-bind"]


@pytest.fixture()
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Path.home() on Windows
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex-home"))  # absent → not bound
    monkeypatch.setattr(cli_doer, "_bwrap", lambda: "/usr/bin/bwrap")
    return home


def test_codex_jail_drops_the_base_jails_read_only_binds_from_the_real_home(
    fake_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A user-local grok (``~/.local``) bound into the base jail never reaches codex's jail."""
    grok_launcher_dir = fake_home / ".local" / "bin"
    grok_package_root = fake_home / ".local" / "lib" / "node_modules"
    outside_home = tmp_path / "opt" / "grok" / "bin"
    sibling_of_home = tmp_path / "home2" / "bin"  # shares the home's name as a prefix only

    def vendor_binds(name: str) -> list[str]:
        if name != "grok":
            return []
        binds: list[str] = []
        for path in (grok_launcher_dir, grok_package_root, outside_home, sibling_of_home):
            binds += ["--ro-bind", str(path), str(path)]
        return binds

    monkeypatch.setattr(cli_doer, "_vendor_binary_binds", vendor_binds)
    scratch = tmp_path / "scratch"
    sandbox_home = tmp_path / "sandbox-home"

    argv = codex_cli.jail_argv(scratch, sandbox_home, ["codex", "exec", "-"])

    ro_binds = _ro_binds(argv)
    assert not any(Path(src).is_relative_to(fake_home) for src in ro_binds), ro_binds
    # The filter is scoped to the real home, not to everything a vendor bind adds.
    assert str(outside_home) in ro_binds
    assert str(sibling_of_home) in ro_binds
    # The jail itself is intact: the inner command follows the separator unchanged.
    assert argv[argv.index("--") + 1:] == ["codex", "exec", "-"]
    assert argv[argv.index("--chdir") + 1] == str(scratch)
