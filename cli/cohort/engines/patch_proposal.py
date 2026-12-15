"""The ``patch_proposal`` loop — RFC 0004 Phase 3.

This module wires the already-built pieces (:mod:`cohort.engines.xai` transport,
:mod:`cohort.engines.patch` parse/apply, :mod:`cohort.engines.gates` fail-closed
gates, and the :mod:`cohort.engines` registry) into a single, safe control flow that
lets an external engine (e.g. Grok) *propose* a code change without ever being trusted
to make one.

The invariant this loop enforces, in order:

1. The engine must be **registered for the ``patch_proposal`` role** — an engine
   trusted only to *consult* may not propose edits.
2. Every safety gate on the **outbound** prompt runs *before any network call*
   (egress opt-out → payload bound → secret scan). A gate failure fails closed: the
   engine is never called and no worktree is created.
3. The engine's reply is **untrusted text**. Cohort — never the engine — parses it,
   re-gates the proposed paths (footprint + sensitive-class) and the proposed content
   (secret backstop), and only then applies it.
4. Writes land in an **isolated, detached git worktree**, never in ``repo_root``'s
   working tree. On success the worktree is left in place for a human/coordinator to
   review and merge; on *any* failure it is cleaned up. Nothing is ever committed here
   and ``repo_root``'s branch is never touched.

The engine's authorship is recorded, not hidden: the suggested commit message carries
a ``Co-Authored-By`` trailer attributing the change to the foreign engine.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from cohort import gitutil
from cohort.engines import EngineSpec, get_engine
from cohort.engines import gates, local_records, patch
from cohort.engines import xai, xai_agentic
from cohort.engines.patch import PatchResult, PatchProposal

# Worktree plumbing is local and fast; past this it is stalled (a held index.lock, an NFS
# hang), not slow. These sit on a path the user waits on, so they must terminate.
_GIT_TIMEOUT_SECONDS: float = 30.0

# A proposal that rewrites a large number of files is not blocked, but it is flagged:
# a wide blast radius warrants closer human review before merge.
_MANY_FILES_THRESHOLD: int = 10

# Attribution trailer for a foreign-engine-authored change. The engine produced the
# text; Cohort applied it — so the change is co-authored, never silently absorbed.
_COAUTHOR_TRAILER: str = "Co-Authored-By: Grok (xAI) via Cohort <noreply@x.ai>"


class ProposalError(Exception):
    """A loop-level failure: a bad/unauthorised engine role, or a git worktree failure.

    Component failures (:class:`~cohort.engines.gates.GateError`,
    :class:`~cohort.engines.patch.PatchError`,
    :class:`~cohort.engines.xai.EngineError`) are *not* wrapped in this — they
    propagate as-is so the CLI can map each to its own message and exit code.
    """


class WorktreeGitTamperedError(ProposalError):
    """An engine worktree's ``.git`` is not the pointer Cohort pinned when it created it.

    Raised instead of running git: whatever replaced ``.git`` chose the config (and so the
    commands) any git that *discovers* its repository from that directory would run.
    """


# Config forced onto every host-side git call against an engine worktree. Each key names a
# command git would otherwise run on the repository's say-so: the fsmonitor hook (queried
# by ``add``, ``status``, ``ls-files``, ``diff``…), the hook directory, and the ssh
# transport. An empty value disables fsmonitor and sshCommand on every git version (a
# literal ``false`` was executed as a hook path before git 2.36).
_HARDENED_GIT_CONFIG: tuple[str, ...] = (
    "core.fsmonitor=",
    "core.hooksPath=/dev/null",
    "core.sshCommand=",
)

# The only host variables a hardened git inherits: enough to find the binary, the user's
# own (trusted) global config, a temp dir and a locale — plus what a Windows process needs
# to start. Every ``GIT_*`` redirection (``GIT_DIR``, ``GIT_INDEX_FILE``,
# ``GIT_CONFIG_*``, ``GIT_EXTERNAL_DIFF``…) and every host secret is dropped by omission.
_HARDENED_GIT_ENV_PASSTHROUGH: tuple[str, ...] = (
    "PATH", "HOME", "XDG_CONFIG_HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT",
)

_GITDIR_POINTER_PREFIX = b"gitdir: "


@dataclass(frozen=True)
class _PinnedGitDir:
    """A worktree's git dir as resolved while the worktree was still trusted, and the
    exact bytes of the ``.git`` pointer file that named it."""

    git_dir: Path
    pointer: bytes


# Keyed by the worktree's absolute path. Process-local on purpose: a pin is only worth
# anything if it was taken before an engine could write the worktree, and that ordering
# is only knowable within the process that created it.
_PINNED_GIT_DIRS: dict[str, _PinnedGitDir] = {}


def _pin_key(worktree: Path) -> str:
    return os.path.normcase(os.path.abspath(worktree))


def _read_dot_git_pointer(worktree: Path) -> bytes:
    """The bytes of ``<worktree>/.git`` if it is a regular file (never following a link).

    Raises:
        WorktreeGitTamperedError: ``.git`` is missing, a directory, a symlink, or
            unreadable.
    """
    dot_git = worktree / ".git"
    try:
        if not stat.S_ISREG(dot_git.lstat().st_mode):
            raise WorktreeGitTamperedError(
                f"{dot_git} is not a linked-worktree pointer file; refusing to run git "
                f"against {worktree}. Do not run git inside it — delete the directory."
            )
        return dot_git.read_bytes()
    except OSError as exc:
        raise WorktreeGitTamperedError(
            f"{dot_git} is missing or unreadable; refusing to run git against {worktree}"
        ) from exc


def pin_worktree_git_dir(worktree: Path) -> None:
    """Record where ``worktree``'s real git dir is, from its ``.git`` pointer as it stands
    *now* — so call this before any engine can write the worktree.

    :func:`_create_worktree` does, for every engine worktree. Every later host-side git
    call (:func:`hardened_git_argv`) names this git dir explicitly instead of letting git
    discover one from the worktree, and refuses if the pointer has changed since.

    Only a linked worktree is accepted, and only one whose git dir lies outside the work
    tree: a git dir the engine can write (an ordinary ``.git`` directory) carries config
    the engine can edit in place, so there is nothing trustworthy to pin.

    Raises:
        WorktreeGitTamperedError: ``.git`` is not a pointer file, or points inside the
            worktree or at something that is not a directory.
    """
    pointer = _read_dot_git_pointer(worktree)
    if not pointer.startswith(_GITDIR_POINTER_PREFIX):
        raise WorktreeGitTamperedError(
            f"{worktree / '.git'} is not a 'gitdir:' pointer; refusing to run git "
            f"against {worktree}"
        )
    target = Path(os.fsdecode(pointer[len(_GITDIR_POINTER_PREFIX):].strip()))
    git_dir = Path(os.path.abspath(target if target.is_absolute() else worktree / target))
    if not git_dir.is_dir() or git_dir.resolve().is_relative_to(worktree.resolve()):
        raise WorktreeGitTamperedError(
            f"{worktree / '.git'} points at {git_dir}, which is not a git dir outside the "
            f"work tree; refusing to run git against {worktree}"
        )
    _PINNED_GIT_DIRS[_pin_key(worktree)] = _PinnedGitDir(git_dir=git_dir, pointer=pointer)


def hardened_git_argv(worktree: Path, *args: str) -> list[str]:
    """The argv for one host-side git call against an engine-touched worktree.

    The single place the three host callers (the CLI doers, the ratchet's keep/revert, and
    tracked-file listing) get their command from, so they cannot drift apart. Two layers,
    because an engine may have had the whole worktree to itself:

    * **the repository is pinned, not discovered** — ``--git-dir`` is the git dir recorded
      by :func:`pin_worktree_git_dir` before the engine ran (it lives under the main
      repository, which no jail mounts) and ``--work-tree`` is the worktree, so nothing
      the engine left at ``<worktree>/.git`` is ever opened as a repository;
    * **no config-named command runs** — :data:`_HARDENED_GIT_CONFIG` switches off
      fsmonitor, hooks and the ssh command even where the pinned repository's own config
      sets them.

    Pair it with :func:`hardened_git_env`. A worktree seen here for the first time is
    pinned on the spot, under the same rules; every production worktree was already
    pinned at creation.

    Raises:
        WorktreeGitTamperedError: ``<worktree>/.git`` is no longer the pinned pointer.
            Git is not run: the worktree is otherwise handed to a human to review, and
            plain git run inside it would execute whatever the replacement configured.
    """
    key = _pin_key(worktree)
    if key not in _PINNED_GIT_DIRS:
        pin_worktree_git_dir(worktree)
    pinned = _PINNED_GIT_DIRS[key]
    if _read_dot_git_pointer(worktree) != pinned.pointer:
        raise WorktreeGitTamperedError(
            f"{worktree / '.git'} was replaced after the worktree was created — an engine "
            "can do that to make git run a command of its choosing. Nothing was run. Do "
            f"not run git inside {worktree}; delete the directory instead."
        )
    argv = ["git", "-C", str(worktree), "--git-dir", str(pinned.git_dir),
            "--work-tree", str(worktree)]
    for setting in _HARDENED_GIT_CONFIG:
        argv += ["-c", setting]
    return [*argv, *args]


def hardened_git_env() -> dict[str, str]:
    """The environment for a :func:`hardened_git_argv` call: an allow-list of host
    variables plus :data:`gitutil.GIT_ENV` (non-interactive, safe transports only) —
    never ``os.environ``, whose ``GIT_*`` variables can re-point or re-configure git and
    whose secrets a transport or helper could read."""
    env = {
        name: os.environ[name] for name in _HARDENED_GIT_ENV_PASSTHROUGH if name in os.environ
    }
    return {**env, **gitutil.GIT_ENV}


@dataclass(frozen=True)
class ProposalOutcome:
    """The result of a successful proposal, left staged in an isolated worktree.

    Attributes:
        worktree: Path to the detached git worktree holding the applied change. The
            caller inspects/tests it, then a human reviews and merges; the loop never
            commits it. It must be cleaned up (``git worktree remove``) once done.
        manifest: What :func:`cohort.engines.patch.apply_patch` changed and created.
        summary: The engine's one-line description of the change.
        risk_labels: Non-blocking review flags (secret backstop labels — expected
            empty after the pre-apply gate — plus a wide-blast-radius note).
        suggested_commit_message: A subject line from ``summary`` plus a
            ``Co-Authored-By`` trailer attributing the foreign-engine authorship.
    """

    worktree: Path
    manifest: PatchResult
    summary: str
    risk_labels: list[str]
    suggested_commit_message: str


def _assemble_prompt(
    task: str, *, allowed_footprint: list[str], project_context_text: str
) -> str:
    """Build the outbound prompt instructing the engine to return the JSON patch only.

    The prompt states the task, the repo conventions and declared footprint, and the
    locked wire contract — paths are repo-relative and must stay inside the footprint,
    ``search`` must be an exact unique substring, and the reply must be JSON only.
    """
    footprint_lines = "\n".join(f"  - {entry}" for entry in allowed_footprint)
    context_section = (
        f"Repository conventions and context:\n{project_context_text.strip()}\n\n"
        if project_context_text.strip()
        else ""
    )
    return (
        "You are proposing a code change for a repository. You do not have write "
        "access; you only return a structured patch that the repository's own tooling "
        "will review and apply.\n\n"
        f"Task:\n{task.strip()}\n\n"
        f"{context_section}"
        "You may only touch files inside this declared footprint (paths are "
        "repo-relative):\n"
        f"{footprint_lines}\n\n"
        "Return ONLY a single JSON object matching exactly this contract — no prose, "
        "no markdown fence, nothing else:\n"
        '{"summary":"...","edits":[{"path":"...","search":"<exact existing '
        'substring>","replace":"..."}],"new_files":[{"path":"...","content":"..."}]}\n\n'
        "Rules:\n"
        "- Every 'path' is repo-relative and MUST stay within the declared footprint.\n"
        "- Each 'search' MUST be an exact substring that occurs exactly once in the "
        "current file; do not guess line numbers or emit a unified diff.\n"
        "- 'edits' and 'new_files' may each be empty or omitted.\n"
        "- Do not introduce secrets, API keys, or credentials.\n"
        "- Return JSON only."
    )


def _repo_root_git() -> list[str]:
    """``git`` plus the hardening config, for worktree plumbing run from the main
    repository (trusted — no jail mounts it) about a worktree an engine may have rewritten."""
    argv = ["git"]
    for setting in _HARDENED_GIT_CONFIG:
        argv += ["-c", setting]
    return argv


def cleanup_worktree(repo_root: Path, worktree: Path) -> None:
    """Best-effort removal of a detached worktree created by :func:`propose_patch`.

    Used on every failure path (and by the caller once a successful outcome has been
    reviewed). Never raises: a cleanup failure must not mask the original error that
    triggered it. Removes the git worktree registration and the temp directory, then
    prunes any stale administrative entry.

    Args:
        repo_root: The repository the worktree was created from (the git command's
            working directory).
        worktree: The worktree directory to remove.
    """
    _PINNED_GIT_DIRS.pop(_pin_key(worktree), None)
    try:
        subprocess.run(
            [*_repo_root_git(), "worktree", "remove", "--force", str(worktree)],
            cwd=repo_root,
            capture_output=True,
            check=False,
            env=hardened_git_env(),
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    # Remove the temp parent even if `git worktree remove` failed or was a no-op.
    parent = worktree.parent
    try:
        if parent.name.startswith("cohort-proposal-") and parent.exists():
            shutil.rmtree(parent, ignore_errors=True)
    except OSError:
        pass
    try:
        subprocess.run(
            [*_repo_root_git(), "worktree", "prune"],
            cwd=repo_root,
            capture_output=True,
            check=False,
            env=hardened_git_env(),
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _create_worktree(repo_root: Path) -> Path:
    """Create a fresh detached worktree off ``repo_root`` at HEAD in a temp dir, with
    Cohort's own local records excluded from the checkout.

    The single creation point for every engine worktree — one-shot and agentic propose,
    the ratchet, and the CLI doers — so the exclusion (#275, #306) cannot be reached by
    one path and missed by another, and the doer gates that follow measure and scan
    exactly what an engine can read. See :func:`local_records.exclude_local_records` for
    what is excluded, how, and the residual it does not close.

    Returns the worktree path; the caller owns its lifecycle. Raises
    :class:`ProposalError` if git fails (e.g. ``repo_root`` is not a git repository or has
    no commits yet) or the records could not be excluded, so a git failure is surfaced as
    a loop-level error rather than a raw ``CalledProcessError``. A worktree whose records
    could not be excluded is removed before raising — never handed back.
    """
    parent = Path(tempfile.mkdtemp(prefix="cohort-proposal-"))
    worktree = parent / "worktree"
    try:
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(worktree), "HEAD"],
            cwd=repo_root,
            check=True,
            capture_output=True,
            timeout=_GIT_TIMEOUT_SECONDS,
        )
    except (subprocess.CalledProcessError, subprocess.SubprocessError, OSError) as exc:
        # The mkdtemp parent has no worktree registered, so a plain rmtree suffices.
        shutil.rmtree(parent, ignore_errors=True)
        raise ProposalError(
            f"could not create an isolated git worktree from {repo_root} "
            "(is it a git repository with at least one commit?)"
        ) from exc
    try:
        # Pin the real git dir NOW, while the worktree holds only what git put there:
        # every later host git call names it explicitly (see hardened_git_argv, #317).
        pin_worktree_git_dir(worktree)
        local_records.exclude_local_records(worktree)
    except (subprocess.SubprocessError, OSError) as exc:
        cleanup_worktree(repo_root, worktree)
        raise ProposalError(
            "could not exclude Cohort's local records from the isolated worktree; "
            "refusing to hand an engine a checkout that may still hold them"
        ) from exc
    except BaseException:
        # An interrupt mid-exclusion must not leak a registered worktree either.
        cleanup_worktree(repo_root, worktree)
        raise
    return worktree


def _risk_labels(proposal: PatchProposal, manifest: PatchResult) -> list[str]:
    """Compute non-blocking review flags for a successfully applied proposal.

    Combines any secret-backstop labels found in the proposed content (expected empty,
    because the pre-apply gate would have blocked them) with a wide-blast-radius note
    when the change touches many files.
    """
    labels: list[str] = []
    concatenated = "\n".join(
        [e.replace for e in proposal.edits] + [f.content for f in proposal.new_files]
    )
    labels.extend(gates.scan_for_secrets(concatenated))
    touched = len(manifest.changed) + len(manifest.created)
    if touched > _MANY_FILES_THRESHOLD:
        labels.append(f"touches-many-files:{touched}")
    return labels


def _suggested_commit_message(summary: str) -> str:
    """Build a commit message: a subject from ``summary`` plus the attribution trailer.

    The subject is the first line of ``summary`` (whitespace-trimmed); the foreign
    authorship is recorded in a ``Co-Authored-By`` trailer separated by a blank line.
    """
    subject = summary.strip().splitlines()[0].strip() if summary.strip() else "Apply proposed change"
    return f"{subject}\n\n{_COAUTHOR_TRAILER}"


def propose_patch(
    engine_name: str,
    task: str,
    *,
    repo_root: Path,
    allowed_footprint: list[str],
    project_context_text: str,
    model: str | None = None,
    max_tokens: int = 4096,
    max_prompt_bytes: int = 200_000,
) -> ProposalOutcome:
    """Ask an external engine to propose a patch, and stage it safely in a worktree.

    The full loop, fail-closed at every step:

    1. Confirm ``engine_name`` is registered and trusted with the ``patch_proposal``
       role (else :class:`ProposalError`).
    2. Assemble the outbound prompt (task + conventions + the locked JSON contract).
    3. Run the pre-egress gates on that prompt *before any network call*; a gate error
       propagates and the engine is never called.
    4. Create an isolated detached git worktree off ``repo_root`` at HEAD.
    5. Call the engine. On any :class:`~cohort.engines.xai.EngineError`, clean up and
       re-raise.
    6. Parse the reply. On :class:`~cohort.engines.patch.PatchParseError`, clean up and
       re-raise.
    7. Re-gate the proposed *paths* (footprint + sensitive class) and *content*
       (secret backstop). On a gate error, clean up and re-raise.
    8. Apply the patch inside the worktree. On
       :class:`~cohort.engines.patch.PatchApplyError`, clean up and re-raise.
    9. Return a :class:`ProposalOutcome`. The change is left applied-but-uncommitted in
       the worktree; ``repo_root``'s working tree and branch are untouched.

    Args:
        engine_name: Registry key of the engine to ask (e.g. ``"grok"``).
        task: The change to request, in natural language.
        repo_root: The repository to branch the worktree from (must be a git repo).
        allowed_footprint: Repo-relative path prefixes/globs the patch may touch; an
            empty footprint is rejected here with :class:`ProposalError` (a write
            scope must be declared — no unbounded or no-op proposals).
        project_context_text: The repo's project-context file text (egress policy +
            conventions surfaced to the engine).
        model: Optional model id override; defaults to the engine's flagship.
        max_tokens: Cap on the engine's response length (bounds cost).
        max_prompt_bytes: Hard UTF-8 byte cap on the outbound prompt.

    Returns:
        A :class:`ProposalOutcome` whose ``worktree`` holds the applied change.

    Raises:
        ProposalError: unknown/unauthorised engine, an empty footprint, or a git
            worktree failure.
        GateError: any pre-egress or post-parse gate blocked (fail closed).
        EngineError: the engine call failed.
        PatchError: the reply could not be parsed or applied.
    """
    spec = _require_patch_proposal_engine(engine_name)

    # Enforce the non-empty-footprint invariant here, not only in the CLI: any caller
    # (a future orchestrator included) must declare a write scope. An empty footprint
    # would otherwise silently reduce to "block every path" — safe, but a no-op patch
    # would then report success against an empty worktree, which is misleading.
    if not any(entry.strip() for entry in allowed_footprint):
        raise ProposalError(
            "allowed_footprint is empty; refusing to propose with no declared write "
            "scope (pass at least one repo-relative path or glob)"
        )

    prompt = _assemble_prompt(
        task,
        allowed_footprint=allowed_footprint,
        project_context_text=project_context_text,
    )

    # Gate the outbound prompt BEFORE any network I/O or worktree creation. A gate
    # error propagates here — the engine is never called and no worktree exists.
    gates.preflight(
        prompt=prompt,
        project_context_text=project_context_text,
        max_bytes=max_prompt_bytes,
    )

    # The network call, the parse, and the path/secret gates all run BEFORE the worktree
    # exists. Creating it earlier would hold a registered worktree open across the whole
    # engine round-trip — up to two 60s attempts plus a 30s Retry-After sleep — where a
    # Ctrl-C leaks it onto disk and into `.git/worktrees/`. Nothing below needs a
    # worktree until `apply_patch`, so the leak window shrinks to the apply itself.
    text = xai.consult(
        prompt,
        model=model,
        max_tokens=max_tokens,
        max_prompt_bytes=max_prompt_bytes,
    )
    proposal = patch.parse_patch(text)
    return _gate_and_apply(proposal, repo_root, allowed_footprint)


def _gate_and_apply(
    proposal: PatchProposal, repo_root: Path, allowed_footprint: list[str]
) -> "ProposalOutcome":
    """Re-gate a parsed proposal and apply it in an isolated worktree.

    The single trusted write path, shared by the one-shot :func:`propose_patch` and the
    agentic :func:`propose_patch_agentic`: however the engine produced the patch, it is
    re-gated here (footprint + sensitive class on the paths, secret backstop on the
    content) and applied only inside a detached worktree — ``repo_root``'s working tree
    is never touched, and the worktree is cleaned up on *any* failure.
    """
    proposed_paths = [e.path for e in proposal.edits] + [
        f.path for f in proposal.new_files
    ]
    gates.assert_paths_allowed(proposed_paths, allowed_footprint=allowed_footprint)
    gates.assert_no_secrets(
        "\n".join(
            [e.replace for e in proposal.edits]
            + [f.content for f in proposal.new_files]
        )
    )

    worktree = _create_worktree(repo_root)
    try:
        manifest = patch.apply_patch(proposal, worktree)
    except BaseException:
        # Deliberately BaseException, not PatchApplyError: a KeyboardInterrupt or any
        # unanticipated stdlib error must still clean up. A leaked worktree pollutes the
        # user's real repo until they run `git worktree prune`.
        cleanup_worktree(repo_root, worktree)
        raise

    # Success: leave the worktree in place for review/merge. Never commit here.
    return ProposalOutcome(
        worktree=worktree,
        manifest=manifest,
        summary=proposal.summary,
        risk_labels=_risk_labels(proposal, manifest),
        suggested_commit_message=_suggested_commit_message(proposal.summary),
    )


def _require_patch_proposal_engine(engine_name: str) -> EngineSpec:
    """Return the engine spec, or raise :class:`ProposalError` if it may not propose.

    An unregistered engine, or one whose ``roles`` does not include
    ``"patch_proposal"``, is a loop-level failure — the engine is not trusted with
    this role.
    """
    try:
        spec = get_engine(engine_name)
    except KeyError as exc:
        raise ProposalError(f"unknown engine {engine_name!r}") from exc
    if "patch_proposal" not in spec.roles:
        raise ProposalError(
            f"engine {engine_name!r} is not trusted with the 'patch_proposal' role"
        )
    return spec


def _assemble_agentic_task(
    task: str, allowed_footprint: list[str], project_context_text: str
) -> str:
    """Instruction for the agentic proposer: explore read-only, then emit the patch.

    Same JSON wire contract as :func:`_assemble_prompt`, but the engine gathers its own
    context through the read-only tools first rather than reading a packaged bundle."""
    footprint_lines = "\n".join(f"  - {entry}" for entry in allowed_footprint)
    context_section = (
        f"Repository conventions and context:\n{project_context_text.strip()}\n\n"
        if project_context_text.strip()
        else ""
    )
    return (
        "You are proposing a code change for a repository. FIRST explore the repository "
        "with the read-only tools (list_dir, read_file, grep, find_files) to understand "
        "the code you are about to change — verify what exists before you propose an "
        "edit. You have no write access; you only return a structured patch that the "
        "repository's own tooling reviews and applies.\n\n"
        f"Task:\n{task.strip()}\n\n"
        f"{context_section}"
        "You may only touch files inside this declared footprint (paths are "
        "repo-relative):\n"
        f"{footprint_lines}\n\n"
        "When you have gathered enough context, STOP calling tools and give a FINAL "
        "answer that is ONLY a single JSON object matching exactly this contract — no "
        "prose, no markdown fence, nothing else:\n"
        '{"summary":"...","edits":[{"path":"...","search":"<exact existing '
        'substring>","replace":"..."}],"new_files":[{"path":"...","content":"..."}]}\n\n'
        "Rules:\n"
        "- Every 'path' is repo-relative and MUST stay within the declared footprint.\n"
        "- Each 'search' MUST be an exact substring that occurs exactly once in the "
        "current file (read the file first to be sure); do not guess or emit a diff.\n"
        "- 'edits' and 'new_files' may each be empty or omitted.\n"
        "- Do not introduce secrets, API keys, or credentials.\n"
        "- Your final message must be JSON only."
    )


def propose_patch_agentic(
    engine_name: str,
    task: str,
    *,
    repo_root: Path,
    allowed_footprint: list[str],
    project_context_text: str = "",
    model: str | None = None,
    max_iterations: int = 24,
    max_tokens: int = 4096,
    max_prompt_bytes: int = 200_000,
    transcript_path: Path | None = None,
) -> ProposalOutcome:
    """Like :func:`propose_patch`, but the engine EXPLORES the repo read-only to gather
    its own context, then proposes the patch — instead of working from a packaged bundle.

    The trust boundary is unchanged. The assembled agentic instruction — the outbound
    payload, which embeds the task and the repo's project_context — faces the **same
    pre-egress gates the one-shot path runs, before any network call**: egress opt-out →
    payload byte-bound → secret scan (via :func:`gates.preflight`, fail-closed, first
    failure wins). Exploration is then read-only and egress-gated per read (a sensitive
    path or secret-bearing file is refused, its bytes never returned) and recorded to
    ``transcript_path`` for audit. The proposed patch is finally parsed, re-gated
    (footprint + sensitive class + secret backstop), and applied only inside an isolated
    worktree by the same :func:`_gate_and_apply` the one-shot path uses — ``repo_root``'s
    working tree is never touched, nothing is committed, and the change still faces the
    coordinator's verification and the human PR review.

    Args:
        max_prompt_bytes: Hard UTF-8 byte cap on the outbound agentic instruction,
            mirroring the one-shot :func:`propose_patch` bound (default 200,000).

    Raises:
        ProposalError: unknown/unauthorised engine, empty footprint, or the loop hit a
            bound (iterations/output) before producing a final patch.
        EgressBlockedError: the repo opted out of external-engine egress.
        PayloadTooLargeError: the assembled instruction exceeds ``max_prompt_bytes``.
        SecretFoundError: the task or project_context contains credential-shaped content.
        GateError: a proposed path or content was blocked (fail closed).
        EngineError / PatchError: the engine failed, or its patch could not be
            parsed/applied.
    """
    spec = _require_patch_proposal_engine(engine_name)
    if not any(entry.strip() for entry in allowed_footprint):
        raise ProposalError(
            "allowed_footprint is empty; refusing to propose with no declared write "
            "scope (pass at least one repo-relative path or glob)"
        )

    # Gate the OUTBOUND agentic instruction before any network I/O, exactly as the
    # one-shot propose_patch gates its prompt: egress opt-out → payload bound → secret
    # scan, fail-closed with the first failure winning (gates.preflight enforces this
    # order). The instruction embeds the task AND the repo's project_context, so both
    # are byte-bounded and secret-scanned here — not just the egress opt-out. Without
    # this, a secret in the task or context would be POSTed to the engine unscanned,
    # breaking the module invariant. The per-read gate inside the loop separately covers
    # each file the engine chooses to read during exploration.
    instruction = _assemble_agentic_task(task, allowed_footprint, project_context_text)
    gates.preflight(
        prompt=instruction,
        project_context_text=project_context_text,
        max_bytes=max_prompt_bytes,
    )

    result = xai_agentic.run_agentic(
        instruction,
        root=repo_root,
        model=model or spec.model_tiers.get("flagship") or spec.model_tiers.get("cheap"),
        engine_name=engine_name,
        max_iterations=max_iterations,
        max_tokens=max_tokens,
        transcript_path=transcript_path,
    )
    if result.stopped_reason != "final":
        raise ProposalError(
            f"the engine did not produce a patch (stopped: {result.stopped_reason} "
            f"after {result.iterations} tool rounds) — retry with a narrower task or a "
            "higher iteration budget"
        )
    proposal = patch.parse_patch(result.text)
    return _gate_and_apply(proposal, repo_root, allowed_footprint)
