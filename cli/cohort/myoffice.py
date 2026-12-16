"""`cohort my-office sync` — back the personal layer with a Git repo (#101).

The office tier already points back to a shared repo (the `[update]` upstream)
and a project's settings travel with its consuming repo, but *my office*
(`~/.cohort/my`) is a plain directory — so personal agents/skills/settings don't
follow you across machines. This makes it a Git repo with a configured remote
and syncs it (fast-forward pull → commit local → push — reconcile *before*
committing so a fresh machine adopts the shared history), then recompiles so
anything pulled is placed. All git is non-interactive and hard-timeout'd (gitutil).
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

from . import quarantine
from .gitutil import GIT_ENV, GIT_TIMEOUT
from .install_model import CohortPaths
from .manifest import now_iso

_BRANCH = "main"

# Passwords embedded in a remote URL (https://user:token@host) must never be
# echoed back to the terminal or a --json blob. Redact the password, keep the
# username. scp-style git@host:path has no "://" and is left untouched.
_URL_PASSWORD = re.compile(r"(://[^/@:]+):[^/@]*@")

# A real personal-layer .gitignore: the layer holds settings/hooks, so exclude
# the common credential-bearing files rather than sweeping them to the remote.
_GITIGNORE = (
    "# Cohort personal layer — synced across your machines via `cohort my-office sync`.\n"
    "# Never sync secrets: exclude common credential-bearing files.\n"
    ".env\n.env.*\n*.pem\n*.key\n*.p12\nid_rsa*\nid_ed25519*\n.netrc\n"
    "credentials.json\n*.credentials\n*_token\n*.token\n"
)


def _redact_url(url: Optional[str]) -> Optional[str]:
    """A remote URL safe to display: any embedded password is masked."""
    return _URL_PASSWORD.sub(r"\1:***@", url) if url else url


class MySyncError(Exception):
    """A refused ``cohort my-office sync`` (no remote, diverged, git failure)."""


def _git(cwd: Path, *args: str, timeout: int = GIT_TIMEOUT) -> tuple[Optional[int], str]:
    try:
        # credential.helper='' and the ext::/fd:: transport ban now live in the
        # shared GIT_ENV (gitutil), so a crafted remote URL can't be a code path
        # and no caller drifts by forgetting the -c flags.
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True, text=True, timeout=timeout, env={**os.environ, **GIT_ENV},
        )
        return proc.returncode, proc.stdout.strip()
    except Exception:  # noqa: BLE001 - offline, timeout, git absent
        return None, ""


def my_remote(home: Path) -> Optional[str]:
    """The configured personal-layer sync remote URL, or None."""
    my = CohortPaths.for_global(home).my
    if not (my / ".git").exists():
        return None
    rc, url = _git(my, "remote", "get-url", "origin")
    return url or None if rc == 0 else None


def _ensure_repo(my: Path) -> None:
    my.mkdir(parents=True, exist_ok=True)
    if not (my / ".git").exists():
        _git(my, "init", "-q", "-b", _BRANCH)
        # NB: no bootstrap commit here. A local commit made before the first
        # fetch orphans the branch from the remote's history, so a second
        # machine could never fast-forward-adopt the shared office. The
        # .gitignore is written in do_my_sync *after* reconciling with origin.
    # Author identity fallback, applied every sync (not only on fresh init): a
    # pre-existing ~/.cohort/my repo with no configured identity would otherwise
    # fail the commit — silently, since _git swallows it — and never push.
    if _git(my, "config", "user.email")[1] == "":
        _git(my, "config", "user.email", "cohort@localhost")
    if _git(my, "config", "user.name")[1] == "":
        _git(my, "config", "user.name", "Cohort")


def _record_pulled_gated(
    my: Path, state_dir: Path, *, before: str, after: str, unborn: bool
) -> list[quarantine.QuarantinedArtifact]:
    """Quarantine the gated artifacts a pull introduced or changed (#107).

    The window is the pull itself (``before..after``); local authoring is committed
    *after* the merge, so it is never in this delta and never quarantined —
    distinguishing pulled content from the user's own without git archaeology. A
    fresh adopt (unborn branch) quarantines every gated artifact in the adopted
    history. Fail closed: if the diff cannot be computed, quarantine *every* gated
    artifact present rather than risk activating an unreviewed one.

    Gated-ness is decided by frontmatter ``kind`` (via ``quarantine``), NOT by the
    on-disk directory — the compiler classifies by ``kind``, so a hook misfiled in
    ``canonical/agents/`` still renders and must still be gated. The delta is the
    diff intersected with what the compiler's own discovery admits, so the two
    sides can never disagree on what exists. Identity is the on-disk file's content
    hash, so approving pins the exact bytes.

    Symlinks fail closed (#285). The diff is scoped to the ``canonical`` pathspec, but
    a link under it reads bytes from outside that pathspec — a co-writer can change
    them in a later push the delta never sees. A linked entry is refused by
    discovery outright; a linked ancestor (the root or a kind directory) is followed,
    so while one exists — or the pull itself touches any link — every gated artifact
    present is recorded, not just the delta, and changed bytes get a fresh record.
    """
    # Persist the record even if nothing is installed yet: a later install's first
    # recompile must still withhold this pull, not silently activate it.
    state_dir.mkdir(parents=True, exist_ok=True)
    canonical = my / "canonical"
    everything = quarantine.all_gated_in(canonical)
    if unborn or not before or quarantine.has_symlinked_layout(canonical):
        gated = everything
    else:
        rc, out = _git(my, "diff", "--name-only", "-z", before, after, "--", "canonical")
        changed = {my / rel for rel in out.split("\x00") if rel}
        if rc != 0 or any(p.is_symlink() for p in changed):
            gated = everything  # a git hiccup or a link must not activate a pulled sink
        else:
            gated = [item for item in everything if item[2] in changed]
    items = [
        quarantine.QuarantinedArtifact(kind, name, quarantine.content_hash(path), now_iso())
        for kind, name, path in gated
    ]
    return quarantine.add_pending(state_dir, items)


def _undo_unrecorded_pull(my: Path, *, before: str, unborn: bool, cause: Exception) -> None:
    """Fail closed when a pull's gated artifacts could not be recorded: always raises.

    An unrecorded pull left on disk would be placed by the next recompile, and a re-run
    sync would measure an empty range and never record it. So rewind the fast-forward
    (``reset --merge`` keeps the user's own uncommitted and untracked files, and refuses
    rather than overwrite them); the re-run then pulls the same commits again and records
    them. An adopted (unborn) history has no commit to rewind to, so the user is sent to
    the fail-closed rebuild of the pending store instead."""
    reason = f"{type(cause).__name__}: {cause}"
    kinds = quarantine.gated_kinds_phrase(plural=True)
    if not unborn and _git(my, "reset", "-q", "--merge", before)[0] == 0:
        raise MySyncError(
            f"could not record the pulled {kinds} for review ({reason}); the pull "
            "was undone and nothing was placed — fix the cause, then re-run sync"
        ) from cause
    raise MySyncError(
        f"could not record the pulled {kinds} for review ({reason}) — before any "
        "recompile, run `cohort my-office review --reset` to hold everything pulled"
    ) from cause


def do_my_sync(
    home: Path, *, remote: Optional[str] = None, dry_run: bool = False,
) -> dict[str, Any]:
    """Sync ``~/.cohort/my`` with its Git remote and recompile.

    With ``remote``, (re)configures the sync remote first. Fetches and
    fast-forwards from the remote *before* committing local changes (so a fresh
    machine's unborn branch adopts the shared history; a diverged one is refused
    to reconcile by hand), commits local changes on top, pushes, then recompiles
    the office so anything pulled is placed.

    Whole-office caveat: the personal layer is pushed wholesale, so don't store
    secrets in ``~/.cohort/my`` — a default ``.gitignore`` excludes the common
    credential files but can't catch a token pasted into an agent/memory body."""
    my = CohortPaths.for_global(home).my
    if dry_run:
        return {"action": "my-sync", "dry_run": True,
                "remote": _redact_url(remote or my_remote(home)),
                "plan": ["ensure git repo", "set remote" if remote else "use remote",
                         "fetch + ff-pull", "commit local", "push", "recompile"]}
    _ensure_repo(my)
    if remote:
        _git(my, "remote", "remove", "origin")  # idempotent: ignore "no such remote"
        rc, _ = _git(my, "remote", "add", "origin", "--", remote)
        if rc != 0:
            raise MySyncError(f"could not set remote to {_redact_url(remote)}")
    url = my_remote(home)
    if not url:
        raise MySyncError("no sync remote configured — run `cohort my-office sync --remote <url>`")
    safe_url = _redact_url(url)

    # Reconcile with the remote BEFORE committing anything local, so a fresh
    # machine (whose branch is still unborn) fast-forward-adopts the shared
    # history instead of colliding with it. Local personal files stay untracked
    # across the merge and are committed on top afterwards.
    #
    # A failed fetch is FATAL, never a silent fall-through: on a fresh machine,
    # falling through would commit an orphan root on the unborn branch that no
    # later sync could ever fast-forward — one network blip would wedge it into
    # "diverged" forever. Distinguish this from an empty-but-reachable remote
    # (fetch succeeds, just has no `main` yet), which legitimately proceeds.
    if _git(my, "fetch", "--quiet", "--", "origin", timeout=30)[0] != 0:
        raise MySyncError(
            f"could not reach sync remote {safe_url} — check the URL, network, or access"
        )
    pulled = False
    pull_before: Optional[str] = None  # None → no origin/main, no pull attempted
    pull_after = ""
    pull_unborn = False
    # Only fast-forward: a diverged personal history is the user's to reconcile.
    if _git(my, "rev-parse", "--verify", f"origin/{_BRANCH}")[0] == 0:
        unborn = _git(my, "rev-parse", "--verify", "HEAD")[0] != 0
        before = "" if unborn else _git(my, "rev-parse", "HEAD")[1]
        rc, _ = _git(my, "merge", "--ff-only", "--", f"origin/{_BRANCH}", timeout=30)
        if rc != 0:
            if unborn:
                raise MySyncError(
                    "a personal file conflicts with one already in your synced "
                    f"office — move it aside in {my} and re-run sync"
                )
            raise MySyncError(
                "my office has diverged from its remote — reconcile "
                f"{my} by hand (git pull --rebase), then re-run sync"
            )
        pull_after = _git(my, "rev-parse", "HEAD")[1]
        pull_before, pull_unborn = before, unborn
        pulled = before != pull_after

    # Quarantine any gated (hook/memory/skill/agent) artifact this pull introduced NOW,
    # right after the merge put it on disk and before anything below can fail (#318). A
    # push rejected later used to skip the record, and the next sync's own before..after
    # range is empty, so the pulled hook was never recorded and a recompile placed it.
    # Recorded here, the recompile below — or any later one — withholds it (#107). No
    # pull attempted (no origin/main yet) → nothing to record.
    newly_quarantined: list[quarantine.QuarantinedArtifact] = []
    state_unreadable = False
    if pull_before is not None:
        try:
            newly_quarantined = _record_pulled_gated(
                my, CohortPaths.for_global(home).state,
                before=pull_before, after=pull_after, unborn=pull_unborn,
            )
        except quarantine.QuarantineStateError:
            # Existing state is corrupt; we can't append. Safe: the recompile below
            # reads the same corrupt file and fails closed (withholds every gated
            # artifact), so nothing pulled activates. Signal it so the user is told
            # to run `my-office review` rather than seeing an empty quarantine list.
            state_unreadable = True
        except Exception as exc:  # noqa: BLE001 - any unrecorded pull must not stay on disk
            _undo_unrecorded_pull(my, before=pull_before, unborn=pull_unborn, cause=exc)

    # A real .gitignore (secret-excluding) only if the reconciled office lacks one.
    gitignore = my / ".gitignore"
    if not gitignore.exists():
        gitignore.write_text(_GITIGNORE, encoding="utf-8")

    # Commit local changes on top of the reconciled history (no-op commit is skipped).
    _git(my, "add", "-A")
    _git(my, "commit", "-q", "-m", "cohort: sync my office")  # ignores "nothing to commit"

    # A failed push is FATAL too: a non-fast-forward rejection (the remote
    # advanced between our fetch and push) or an auth/network failure must not
    # read as success. Re-running fetches the advancing commit and retries; what
    # this sync pulled is already recorded above, so the re-run loses nothing.
    if _git(my, "push", "--quiet", "-u", "origin", _BRANCH, timeout=30)[0] != 0:
        raise MySyncError(
            f"push to {safe_url} failed — the remote may have advanced; re-run sync, "
            "or check access (anything pulled is already held for `cohort my-office review`)"
        )
    pushed = True

    # The sync itself has succeeded by here (fetch and push both raise on failure), so a
    # recompile failure must not undo it — but it must be *reported*. `recompiled: []`
    # alone is ambiguous: it also means "nothing installed" (audit r3, H2).
    recompile_failed: str | None = None
    try:
        recompiled = _recompile_if_installed(home)
    except _RecompileFailed as exc:
        recompiled = []
        recompile_failed = str(exc)
    # We only reach here past a successful fetch and push (both raise on failure).
    return {"action": "my-sync", "dry_run": False, "remote": safe_url,
            "fetched": True, "pulled": pulled, "pushed": pushed, "recompiled": recompiled,
            "recompile_failed": recompile_failed,
            "quarantined": [f"{a.kind} {a.name}" for a in newly_quarantined],
            "quarantine_state_unreadable": state_unreadable}


def _recompile_if_installed(home: Path) -> list[str]:
    """Recompile + reinstall every IDE the manifest actually records, so a pulled
    personal artifact is placed for each one the user installed — never just
    Claude, and never an IDE that was never selected (GS2). Returns the list of
    IDE names recompiled; empty (falsy, same as the old bare ``False``) when
    nothing is installed, the source can't be resolved, or the recompile hiccups
    — a sync already succeeded, so this best-effort tail must not fail it."""
    from .manifest import load_manifest
    from .roster import recompile_global_ides
    from .source import resolve_source_lenient

    paths = CohortPaths.for_global(home)
    manifest = load_manifest(paths.manifest)
    if manifest is None or not manifest.ides:
        return []
    source = resolve_source_lenient(home)
    if source is None:
        return []
    try:
        recompile_global_ides(home, source, manifest.ides)
        return list(manifest.ides)
    except Exception as exc:  # noqa: BLE001 - sync succeeded; a recompile hiccup isn't fatal
        # Report the failure rather than returning the same empty list that means "nothing
        # was installed". Swallowing it left the remote layer current, the local IDE
        # artifacts stale, and the exit code green (audit r3, H2) — the caller cannot tell
        # "nothing to place" from "placing broke" if both look like [].
        raise _RecompileFailed(f"{type(exc).__name__}: {exc}") from exc


class _RecompileFailed(Exception):
    """The post-sync IDE recompile failed. Reported, never silently swallowed."""
