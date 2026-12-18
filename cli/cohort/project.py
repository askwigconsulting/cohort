"""Project-scope commands: init, snapshot, context refresh, deinit, staleness.

Builds on the base-parameterized executor (project paths) and the merge op at
project scope. The git-tracked content (`project_context.md`, `sessions/`,
`cohort.toml`) is scaffolded (create-if-absent, preserved on deinit); the wiring
(`state/`, `compiled/`, the `.claude/CLAUDE.md` @import block, `.gitignore`) is
Cohort-owned and reversed on deinit.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import tempfile
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from .executor import apply, assert_backup_ops_contained, backups_dir_for, preflight, reverse_full
from .filelock import LockTimeout, file_lock
from .frontmatter import dump_frontmatter
from .install_model import CohortPaths, Op, OpType
from .loader import load_artifact
from .manifest import Manifest, load_manifest, manifest_lock, new_install_id, now_iso

PROJECT_IDE = "project"
IMPORT_LINE = "@import ../.cohort/project_context.md"
GITIGNORE_CONTENT = (
    "# Cohort machine-local bookkeeping (do not commit)\n"
    "state/\n"
    "compiled/\n"
    # Transcripts record what an external engine actually read and was sent — i.e. excerpts
    # of this repo's source, plus the model's analysis of it. They are a local audit trail,
    # not shared context, and nothing else here ignores them: without this line a routine
    # `git add -A` commits them, and a repo that later goes public publishes the lot.
    "engine-transcripts/\n"
)
COHORT_TOML_CONTENT = (
    "# Cohort project config (git-tracked, shared)\n"
    "staleness_hours = 24\n"
    "# Write a minimal session record at session end (fuels weekly-report,\n"
    "# propose-improvement, and the next session's recall). On by default so exit\n"
    "# context is never lost silently; set false to opt this repo out.\n"
    "auto_capture = true\n"
    "\n"
    "# Opt-in: let /breakdown add filed issues to a GitHub Projects (v2) board once\n"
    "# it has created them. project_number must be an integer; project_owner\n"
    "# must be a GitHub user/org login. Absent, or either value invalid, means\n"
    "# the board add is skipped (issues are still filed).\n"
    "# [tracker]\n"
    '# project_owner = "my-org"\n'
    "# project_number = 4\n"
)
INDEX_EMPTY = "_No sessions yet._"
INDEX_LIMIT = 10


# --- repo & git helpers -----------------------------------------------------


def find_repo_root(start: Path) -> Path:
    """Nearest ancestor of ``start`` containing ``.git``; else ``start``."""
    start = Path(start).resolve()
    for candidate in (start, *start.parents):
        if (candidate / ".git").exists():
            return candidate
    return start


def _git(repo: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, timeout=10
        )
        return proc.stdout.strip()
    except Exception:  # noqa: BLE001 - git is best-effort metadata
        return ""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _utc_compact() -> str:
    return _utc_now().strftime("%Y%m%dT%H%M%SZ")


def _short_id() -> str:
    return uuid.uuid4().hex[:6]


# --- project config (the ONE shared cohort.toml reader) ----------------------


def _coerce_toml_scalar(value: str) -> Any:
    """A best-effort scalar for the minimal fallback parser (strings, booleans,
    numbers). Unrecognized shapes come back as the raw string."""
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        return value[1:-1]
    bare = value.split("#", 1)[0].strip()
    if bare == "true":
        return True
    if bare == "false":
        return False
    for cast in (int, float):
        try:
            return cast(bare)
        except ValueError:
            continue
    return bare


# ``[name]`` with spaces inside the brackets and a trailing comment, as TOML allows.
_TABLE_HEADER_RE = re.compile(r"\[[ \t]*([A-Za-z0-9_.\-]+)[ \t]*\][ \t]*(?:#.*)?")


def _parse_toml_minimal(text: str) -> dict[str, Any]:
    """A minimal line-based TOML reader for Python 3.10 (no ``tomllib``).

    Understands exactly the flat ``key = value`` + ``[table]`` shape Cohort's own
    cohort.toml scaffolds use. Never a general TOML parser — the caller treats
    any surprise as fail-safe defaults."""
    out: dict[str, Any] = {}
    table = out
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            header = _TABLE_HEADER_RE.fullmatch(line)
            # A header this reader cannot name must not lend its keys to the table before.
            table = out.setdefault(header.group(1), {}) if header else {}
            continue
        key, sep, value = line.partition("=")
        if sep:
            table[key.strip()] = _coerce_toml_scalar(value.strip())
    return out


def read_project_config(paths: CohortPaths) -> dict[str, Any]:
    """The project's ``.cohort/cohort.toml`` as a dict — the one shared reader.

    Fail-safe: a missing or unparseable file is ``{}`` (absent = defaults
    everywhere). Uses ``tomllib`` where available (3.11+); on 3.10 a minimal
    fallback parser reads the flat shape Cohort scaffolds, so ``[dashboard]``
    still resolves there.
    """
    toml_path = paths.cohort_home / "cohort.toml"
    try:
        text = toml_path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        try:
            return _parse_toml_minimal(text)
        except Exception:  # noqa: BLE001 - bad config falls back to defaults
            return {}
    try:
        return tomllib.loads(text)
    except Exception:  # noqa: BLE001 - bad config falls back to defaults
        return {}


def read_dashboard_private(paths: CohortPaths) -> bool:
    """The ``[dashboard].private`` flag: when true, the project is withheld from
    the dashboard's office-wide surfaces (switcher, activity feed, scorecards).
    Fail-safe: an absent or invalid value means public."""
    config = read_project_config(paths)
    dashboard = config.get("dashboard")
    value = dashboard.get("private") if isinstance(dashboard, dict) else None
    return value if isinstance(value, bool) else False


# --- templates & payloads ---------------------------------------------------


def context_template(source: Path) -> str:
    """The scaffolded ``project_context.md`` body (canonical context template)."""
    result = load_artifact(source / "canonical" / "contexts" / "project-context.md")
    return result.body


def sessions_index(paths: CohortPaths) -> str:
    """Deterministic newest-first index of ``sessions/`` (part of the managed block)."""
    sessions_dir = paths.cohort_home / "sessions"
    files = (
        sorted(sessions_dir.glob("*.md"), reverse=True)
        if sessions_dir.exists() and not _is_redirected(sessions_dir)
        else []
    )
    if not files:
        return INDEX_EMPTY
    lines = []
    for f in files[:INDEX_LIMIT]:
        fm = load_artifact(f).frontmatter or {}
        ts = fm.get("timestamp", "?")
        author = fm.get("author", "?")
        branch = fm.get("branch", "?")
        lines.append(f"- `{ts}` · {author} · {branch} — [{f.name}](sessions/{f.name})")
    return "\n".join(lines)


def specialists_index(paths: CohortPaths) -> str:
    """The project's specialist roster (part of the managed block, #24). Read from
    canonical so it reflects sources even before/without a placement."""
    spec_dir = paths.canonical / "agents"
    specs = sorted(spec_dir.glob("*.md")) if spec_dir.exists() else []
    if not specs:
        return "_None — add one with `cohort add-specialist`._"
    lines = []
    for p in specs:
        fm = load_artifact(p).frontmatter or {}
        label = fm.get("display_name", p.stem)
        dept = fm.get("department", "")
        desc = (fm.get("description", "") or "").strip()
        dept_part = f" ({dept})" if dept else ""
        lines.append(f"- **{label}**{dept_part} — {desc}")
    return "\n".join(lines)


def managed_context_block(paths: CohortPaths) -> str:
    """Body of the single Cohort-managed block in ``project_context.md`` — the
    project specialist roster (so ChiefOfStaff, which reads the always-@imported
    project context, can route to them, #24) plus the recent-sessions index."""
    return (
        "### Project specialists\n"
        "_Advisory agents scoped to this repo. For repo-specific requests, ChiefOfStaff "
        "routes here; you can also invoke one directly by name._\n\n"
        f"{specialists_index(paths)}\n\n"
        "### Recent sessions\n"
        f"{sessions_index(paths)}"
    )


def refresh_project_context(
    paths: CohortPaths, *, dry_run: bool = False, force: bool = False
) -> dict[str, Any]:
    """Re-merge the managed block (specialists + sessions) into project_context.md.

    Reused by ``cohort init``/``context refresh`` and, so the specialist roster
    tracks reality, by every project write path (add-/remove-specialist, project
    recompile). A no-op when the content is unchanged; respects a user-diverged
    block (skip, don't clobber). Returns ``{changed, diverged}`` or ``{error}``."""
    manifest = load_manifest(paths.manifest)
    if manifest is None:
        return {"error": "not a Cohort project (run cohort init)"}
    project_context = paths.cohort_home / "project_context.md"
    if not project_context.exists():
        return {"changed": False}  # nothing to merge into yet
    body = managed_context_block(paths)

    def merge_op_for(src: str) -> Op:
        return Op(OpType.MERGE.value, PROJECT_IDE, str(project_context),
                  src=src, strategy="block", preserve=True)

    if dry_run:
        with tempfile.TemporaryDirectory() as tmp:
            merge_op = merge_op_for(_stage(Path(tmp), "context-block.txt", body))
            pf = preflight([merge_op], manifest, force=force)
        return {"changed": pf.classified[0].status.value != "satisfied"}
    # Serialize the load→apply→persist cycle: re-read the manifest under the lock
    # so a concurrent recompile/refresh in another process can't have its ops lost
    # to a stale-read overwrite. ``state/`` exists here (the manifest loaded above).
    # The block is staged INSIDE the lock, to a name unique to this call: a fixed
    # name written outside it let a concurrent refresh hand ``apply`` another
    # process's bytes (#291). The recorded merge op keeps no ``src``, so the
    # staged file is dropped once applied.
    with manifest_lock(paths.manifest):
        manifest = load_manifest(paths.manifest)
        if manifest is None:  # deinited under us between the check and the lock
            return {"error": "not a Cohort project (run cohort init)"}
        src = _stage(paths.compiled / "project", f"context-block.{uuid.uuid4().hex}.txt", body)
        try:
            outcomes = apply([merge_op_for(src)], paths, manifest, force=force)
            manifest.persist(paths.manifest)
        finally:
            Path(src).unlink(missing_ok=True)
    return {
        "changed": any(o.status == "applied" for o in outcomes),
        "diverged": sum(getattr(o, "diverged", 0) for o in outcomes),
    }


# Project memories compile into <repo>/.claude/cohort/CLAUDE.cohort.md; this @import
# (relative to <repo>/.claude/CLAUDE.md) is added to the managed block alongside the
# project-context import when the project has memories, and removed when it has none.
MEMORY_CORPUS_IMPORT = "@import cohort/CLAUDE.cohort.md"


def claude_import_block(has_memory: bool) -> str:
    """The inner of the managed CLAUDE.md block: always the project-context import,
    plus the memory-corpus import when the project has compiled memories."""
    lines = [IMPORT_LINE] + ([MEMORY_CORPUS_IMPORT] if has_memory else [])
    return "\n".join(lines) + "\n"


def refresh_claude_imports(
    paths: CohortPaths, repo: Path, has_memory: bool, *, force: bool = False
) -> dict[str, Any]:
    """Re-merge the repo's ``.claude/CLAUDE.md`` managed block so it imports the
    project memory corpus iff the project has memories — the project-tier analogue
    of the global CLAUDE.md corpus wiring. Called by ``do_install_project`` after
    every project compile; a no-op when unchanged, and it respects a user-diverged
    block (skip, never clobber), exactly like ``refresh_project_context``."""
    manifest = load_manifest(paths.manifest)
    if manifest is None:
        return {"error": "not a Cohort project (run cohort init)"}
    claude_md = repo / ".claude" / "CLAUDE.md"
    if not claude_md.exists():
        return {"changed": False}  # init hasn't wired it yet
    src = _stage(paths.compiled / "project", "claude-import.txt", claude_import_block(has_memory))
    merge_op = Op(OpType.MERGE.value, PROJECT_IDE, str(claude_md),
                  src=src, strategy="block", preserve=False)
    # Serialize the load→apply→persist cycle (see ``refresh_project_context``).
    with manifest_lock(paths.manifest):
        manifest = load_manifest(paths.manifest)
        if manifest is None:  # deinited under us between the check and the lock
            return {"error": "not a Cohort project (run cohort init)"}
        outcomes = apply([merge_op], paths, manifest, force=force)
        manifest.persist(paths.manifest)
    return {
        "changed": any(o.status == "applied" for o in outcomes),
        "diverged": sum(getattr(o, "diverged", 0) for o in outcomes),
    }


def render_snapshot_entry(repo: Path) -> str:
    """A dated session entry: frontmatter + Changed/Decisions/Open items/Notes."""
    author = _git(repo, "config", "user.name") or "unknown"
    email = _git(repo, "config", "user.email")
    if email:
        author = f"{author} <{email}>"
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "unknown"
    changed = _git(repo, "diff", "--stat") or _git(repo, "status", "--short") or "(no changes)"
    fm = dump_frontmatter(
        [("timestamp", now_iso()), ("author", author), ("branch", branch)]
    ).rstrip("\n").split("\n")
    body = [
        "## Changed",
        "```",
        changed,
        "```",
        "",
        "## Decisions",
        "_What was decided and why._",
        "",
        "## Open items",
        "_What's still open._",
        "",
        "## Notes",
        "",
    ]
    return "\n".join(fm) + "\n" + "\n".join(body) + "\n"


def _stage(stage_dir: Path, name: str, content: str) -> str:
    """Write ``content`` to ``stage_dir/name`` atomically and return its path.

    Staged files are read back by ``apply`` (possibly from another process for
    the fixed-name ones), so the bytes land via a unique temp file + ``os.replace``
    and a reader never sees a torn write.
    """
    stage_dir.mkdir(parents=True, exist_ok=True)
    p = stage_dir / name
    tmp = p.with_name(f"{name}.tmp-{uuid.uuid4().hex}")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, p)
    return str(p)


_MARKER_READ_LIMIT = 4096  # a marker is a filename or a hash; never read more than this


def _is_redirected(directory: Path) -> bool:
    """True if ``directory``, or a parent of it up to ``.cohort``, is a symlink.

    A repo can commit any of those as a link, which would land Cohort's writes (and
    aim its reads) in a directory of the repo author's choosing. Nothing above
    ``.cohort`` is examined: the path to the repository is the user's own.
    """
    chain = [directory, *directory.parents]
    names = [part.name for part in chain]
    depth = names.index(".cohort") + 1 if ".cohort" in names else 1
    return any(part.is_symlink() for part in chain[:depth])


def _write_marker(marker: Path, text: str) -> None:
    """Write a machine-local marker without ever following a link at ``marker``.

    Nothing is written when a directory on the way to it is a link.

    Markers live under ``.cohort/state/`` inside the repo tree, so a hostile repo can
    commit one as a symlink to a file the user owns, and a plain ``write_text`` would
    overwrite that target (or create it, if the link dangles). The text is staged under
    the marker's own name in a fresh private directory beside it, then ``os.replace``
    swaps it in: that replaces the link itself (or the previous file), never what it
    points at, and a reader never sees a torn marker. Needs no ``O_NOFOLLOW``, so it is
    portable to Windows.
    """
    if _is_redirected(marker.parent):
        return
    with tempfile.TemporaryDirectory(dir=marker.parent, prefix=f".{marker.name}.") as staging:
        staged = Path(staging) / marker.name
        staged.write_text(text, encoding="utf-8")
        os.replace(staged, marker)


def _read_marker(marker: Path) -> str:
    """The marker's stripped text, or ``""`` if it is absent, unreadable, or not a plain file.

    A link in the marker slot is never followed (a hostile repo could aim it at something
    huge or secret), nor is a directory or device read, and the read is capped at
    ``_MARKER_READ_LIMIT`` bytes.
    """
    try:
        if _is_redirected(marker.parent) or marker.is_symlink() or not marker.is_file():
            return ""
        with marker.open("rb") as handle:
            return handle.read(_MARKER_READ_LIMIT).decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


# --- plan building ----------------------------------------------------------


def _build_init_plan(
    paths: CohortPaths, repo: Path, source: Path, stage_dir: Path,
) -> list[Op]:
    cohort_home = paths.cohort_home
    project_context = cohort_home / "project_context.md"
    claude_md = repo / ".claude" / "CLAUDE.md"
    srcs = {
        "gitignore": _stage(stage_dir, "gitignore", GITIGNORE_CONTENT),
        "toml": _stage(stage_dir, "cohort.toml", COHORT_TOML_CONTENT),
        "context": _stage(stage_dir, "project_context.md", context_template(source)),
        "index": _stage(stage_dir, "context-block.txt", managed_context_block(paths)),
        "import": _stage(stage_dir, "claude-import.txt", IMPORT_LINE + "\n"),
    }
    return [
        Op(OpType.MKDIR.value, PROJECT_IDE, str(cohort_home), preserve=True),
        Op(OpType.MKDIR.value, PROJECT_IDE, str(cohort_home / "sessions"), preserve=True),
        Op(OpType.MKDIR.value, PROJECT_IDE, str(paths.state), preserve=False),
        Op(OpType.SCAFFOLD.value, PROJECT_IDE, str(cohort_home / ".gitignore"),
           src=srcs["gitignore"], preserve=False),
        Op(OpType.SCAFFOLD.value, PROJECT_IDE, str(cohort_home / "cohort.toml"),
           src=srcs["toml"], preserve=True),
        Op(OpType.SCAFFOLD.value, PROJECT_IDE, str(project_context),
           src=srcs["context"], preserve=True),
        Op(OpType.MERGE.value, PROJECT_IDE, str(project_context),
           src=srcs["index"], strategy="block", preserve=True),
        Op(OpType.MKDIR.value, PROJECT_IDE, str(repo / ".claude"), preserve=False),
        Op(OpType.MERGE.value, PROJECT_IDE, str(claude_md),
           src=srcs["import"], strategy="block", preserve=False),
    ]


def _new_manifest() -> Manifest:
    return Manifest(
        install_id=new_install_id(), created_at=now_iso(), mode="project", ides=[PROJECT_IDE]
    )


def _summary(outcomes) -> dict[str, int]:
    return {
        "applied": sum(1 for o in outcomes if o.status == "applied"),
        "skipped": sum(1 for o in outcomes if o.status == "skipped"),
        "diverged": sum(getattr(o, "diverged", 0) for o in outcomes),
    }


# --- project registry (multi-project awareness, #66) ------------------------


def _registry_path(home: Path) -> Path:
    return CohortPaths.for_global(home).state / "projects.json"


@contextmanager
def _registry_lock(home: Path) -> Iterator[None]:
    """Serialize a read-modify-write of the shared project registry across
    processes — e.g. a terminal ``cohort init`` (``_register_project``) racing the
    dashboard's ``list_projects`` self-heal. Wraps the whole ``_read_registry`` →
    ``_write_registry`` cycle, so those primitives stay lock-free (no reentrancy).

    The registry is advisory bookkeeping ("a write failure never fails
    init/deinit"), so this preserves that fail-open contract: if the state dir
    can't be created, or the lock can't be acquired within its timeout, the body
    still runs unlocked rather than failing the caller."""
    path = _registry_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        yield  # can't even create state/ → advisory op proceeds best-effort
        return
    try:
        with file_lock(path):
            yield
    except LockTimeout:
        yield  # contention beyond timeout → advisory op proceeds unlocked


def _read_registry(home: Path) -> list[str]:
    import json

    try:
        data = json.loads(_registry_path(home).read_text(encoding="utf-8"))
        return [str(p) for p in data.get("projects", [])] if isinstance(data, dict) else []
    except Exception:  # noqa: BLE001 - missing/corrupt registry → empty
        return []


def _write_registry(home: Path, projects: list[str]) -> None:
    import json

    path = _registry_path(home)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Atomic write (tmp + os.replace), mirroring Manifest.persist, so a reader
        # or a stolen-lock writer never observes a half-written registry.
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"projects": projects}, indent=2), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass  # advisory state; a write failure never fails init/deinit


def _register_project(home: Path, repo: Path) -> None:
    """Record a repo as a Cohort project (dedup). Never records ``$HOME`` — its
    ``.cohort`` is the global office home, not a project."""
    gp = CohortPaths.for_global(home)
    resolved = str(Path(repo).resolve())
    if Path(resolved) == gp.home.resolve():
        return
    with _registry_lock(home):
        projects = _read_registry(home)
        if resolved not in projects:
            projects.append(resolved)
            _write_registry(home, projects)


def _deregister_project(home: Path, repo: Path) -> None:
    resolved = str(Path(repo).resolve())
    with _registry_lock(home):
        projects = [p for p in _read_registry(home) if p != resolved]
        _write_registry(home, projects)


def _project_wiring(repo: Path) -> str:
    """The @import wiring state of a repo's CLAUDE.md, without importing status.py."""
    from . import merge

    claude_md = repo / ".claude" / "CLAUDE.md"
    if not claude_md.exists():
        return "missing"
    inner = merge.extract_block(claude_md.read_text(encoding="utf-8"))
    if inner is None:
        return "missing"
    # Present in either managed form: the project-context import alone, or with the
    # project-memory corpus import added (a project that has memories).
    valid = {claude_import_block(False).strip(), claude_import_block(True).strip()}
    return "present" if inner.strip() in valid else "diverged"


def list_projects(home: Path, include_private: bool = True) -> list[dict[str, Any]]:
    """Registered projects, each with a health summary. Prunes (and rewrites)
    entries whose ``.cohort`` manifest is gone — a deleted/deinited repo drops off
    the list on the next read. Read-only aside from that self-heal.

    ``include_private=True`` (the default) enumerates every live project. The
    dashboard's office-wide surfaces (switcher, ``resolve_registered``,
    cross-project activity/scorecards) pass ``include_private=False`` to withhold
    any project that set ``[dashboard].private = true``."""
    gp = CohortPaths.for_global(home)
    # Hold the registry lock across the read and the self-heal write so a
    # concurrent init/deinit can't have its update clobbered by our prune (or
    # vice versa). The lock is advisory/fail-open (see ``_registry_lock``).
    with _registry_lock(home):
        original = _read_registry(home)
        kept, out = _scan_registry(home, gp, original, include_private)
        if kept != original:
            _write_registry(home, kept)
    return out


def _scan_registry(
    home: Path, gp: CohortPaths, original: list[str], include_private: bool,
) -> tuple[list[str], list[dict[str, Any]]]:
    """The pure scan behind :func:`list_projects`: classify each registered path
    into ``(kept, surfaced)``. Split out so the registry lock in ``list_projects``
    wraps exactly the read → scan → self-heal-write cycle."""
    kept: list[str] = []
    out: list[dict[str, Any]] = []
    for p in original:
        repo = Path(p)
        pp = CohortPaths.for_project(repo)
        if pp.cohort_home == gp.cohort_home or not pp.manifest.exists():
            continue  # dead or $HOME → prune
        kept.append(p)  # a live project stays registered (self-heal only prunes dead ones)
        # A private project stays registered but is withheld from office-wide
        # dashboard surfaces — never from the CLI resolution path.
        if not include_private and read_dashboard_private(pp):
            continue
        spec_dir = pp.canonical / "agents"
        specialists = sorted(x.stem for x in spec_dir.glob("*.md")) if spec_dir.exists() else []
        out.append({
            "index": len(out),
            "path": p,
            "name": repo.name,
            "specialists": len(specialists),
            "wiring": _project_wiring(repo),
        })
    return kept, out


def resolve_registered(home: Path, index: Any) -> Optional[Path]:
    """Map a project *index* (from the UI switcher) to its repo path — re-validated
    against the live registry (manifest exists, not ``$HOME``). Never accepts a
    client path, only an index, so the dashboard can't be steered to an arbitrary
    directory."""
    try:
        i = int(index)
    except (TypeError, ValueError):
        return None
    # Filter private (same as the switcher) so indices align and a private
    # project is never focusable from another dashboard's switcher.
    for entry in list_projects(home, include_private=False):
        if entry["index"] == i:
            return Path(entry["path"])
    return None


# --- commands ---------------------------------------------------------------


def do_init(
    repo: Path, source: Path, dry_run: bool, force: bool = False, home: Optional[Path] = None,
) -> dict[str, Any]:
    paths = CohortPaths.for_project(repo)
    if dry_run:
        existing = load_manifest(paths.manifest)
        with tempfile.TemporaryDirectory() as tmp:
            plan = _build_init_plan(paths, repo, source, Path(tmp))
            pf = preflight(plan, existing, force=force)
        statuses = ["skipped" if c.status.value == "satisfied" else "applied" for c in pf.classified]
        return {
            "action": "init", "dry_run": True,
            "ops": [{"op": c.op.op, "dest": c.op.dest, "status": s}
                    for c, s in zip(pf.classified, statuses)],
            "summary": {"applied": statuses.count("applied"), "skipped": statuses.count("skipped")},
        }
    plan = _build_init_plan(paths, repo, source, paths.compiled / "project")
    # #4: guard the load→apply→persist cycle so a concurrent writer can't lose op
    # records (a placed file with no reversal entry). Conditional (bootstrap-(a)):
    # a fresh ``cohort init`` creates ``state/`` mid-apply via the plan's
    # ``MKDIR state/`` op, so ``<manifest>.lock`` has no parent dir yet and
    # ``file_lock``'s ``os.open`` would raise; re-init of an existing project is the
    # racy (b) case and takes the real lock. Re-read ``existing`` INSIDE the guard so
    # the mutation starts from the current on-disk manifest, not a stale copy.
    guard = manifest_lock(paths.manifest) if paths.manifest.parent.exists() else nullcontext()
    with guard:
        manifest = load_manifest(paths.manifest) or _new_manifest()
        outcomes = apply(plan, paths, manifest, force=force)
        manifest.persist(paths.manifest)
    _register_project(home if home is not None else Path.home(), repo)  # multi-project registry
    return {
        "action": "init", "dry_run": False,
        "ops": [{"op": o.op.op, "dest": o.op.dest, "status": o.status} for o in outcomes],
        "summary": _summary(outcomes),
        "diverged": sum(getattr(o, "diverged", 0) for o in outcomes),
    }


def do_context_refresh(repo: Path, dry_run: bool, force: bool = False) -> dict[str, Any]:
    paths = CohortPaths.for_project(repo)
    r = refresh_project_context(paths, dry_run=dry_run, force=force)
    if "error" in r:
        return {"action": "context-refresh", "error": r["error"]}
    return {"action": "context-refresh", "dry_run": dry_run, **r}


def do_snapshot(repo: Path, dry_run: bool, refresh_index: bool) -> dict[str, Any]:
    paths = CohortPaths.for_project(repo)
    if not paths.cohort_home.exists():
        return {"action": "snapshot", "error": "not a Cohort project (run cohort init)"}
    sessions_dir = paths.cohort_home / "sessions"
    if _is_redirected(sessions_dir):
        return {
            "action": "snapshot",
            "error": ".cohort/sessions is reached through a symlink; refusing to write there",
        }
    filename = f"{_utc_compact()}-{_short_id()}.md"
    content = render_snapshot_entry(repo)
    if dry_run:
        return {"action": "snapshot", "dry_run": True, "file": filename}
    sessions_dir.mkdir(parents=True, exist_ok=True)
    (sessions_dir / filename).write_text(content, encoding="utf-8")
    result = {"action": "snapshot", "dry_run": False, "file": filename}
    if refresh_index:
        result["index"] = do_context_refresh(repo, dry_run=False)
    return result


def do_deinit(
    repo: Path, purge: bool, dry_run: bool, home: Optional[Path] = None,
) -> dict[str, Any]:
    paths = CohortPaths.for_project(repo)
    manifest = load_manifest(paths.manifest)
    if manifest is None:
        return {"action": "deinit", "nothing": True}
    if dry_run:
        # Refuse exactly what the real run refuses (an unsafe backup path) before listing it.
        assert_backup_ops_contained(manifest.ops, paths)
        backups_dir = backups_dir_for(paths, manifest.install_id)
        would = [
            {"op": o.op, "dest": o.dest, "action": "keep" if (o.preserve and not purge) else "remove"}
            for o in manifest.ops
        ]
        if backups_dir.exists():
            # reverse_full deletes the whole backups/<install_id>/ tree outside the op model.
            would.append({"op": "rmtree", "dest": str(backups_dir), "action": "remove"})
        if purge and paths.cohort_home.exists():
            # The purge also deletes the whole `.cohort/` tree (below), which is not a
            # manifest op — without this line the preview would hide the biggest removal.
            would.append({"op": "rmtree", "dest": str(paths.cohort_home), "action": "remove"})
        return {"action": "deinit", "dry_run": True, "purge": purge, "ops": would}
    result = reverse_full(manifest, paths, purge=purge)
    if purge and paths.cohort_home.exists():
        import shutil

        shutil.rmtree(paths.cohort_home)
    _deregister_project(home if home is not None else Path.home(), repo)  # drop from registry
    return {
        "action": "deinit", "dry_run": False, "purge": purge,
        "summary": {"removed": result.removed, "restored": result.restored,
                    "dirs_removed": result.dirs_removed, "preserved": result.skipped},
    }


# --- staleness --------------------------------------------------------------


def _read_staleness_hours(paths: CohortPaths) -> float:
    try:
        return float(read_project_config(paths).get("staleness_hours", 24))
    except (TypeError, ValueError):  # bad value falls back to the default
        return 24.0


def _newest_activity(paths: CohortPaths) -> Optional[float]:
    """Newest mtime across the project's activity markers: ``project_context.md`` and
    the session store.

    Only the newest-*named* session record is stat'd, never the whole store: records
    are named ``<utc-compact>-<id>…`` (:func:`session_capture`, :func:`do_snapshot`),
    so name order is write order and one stat answers the question a session-start
    hook asks on every launch. The trade: re-editing an old record's body without
    renaming it no longer counts as activity — staleness tracks when work was last
    *captured*, which is what the warning is about."""
    candidates = []
    ctx = paths.cohort_home / "project_context.md"
    if ctx.exists():
        candidates.append(ctx.stat().st_mtime)
    sessions_dir = paths.cohort_home / "sessions"
    try:
        with os.scandir(sessions_dir) as entries:
            newest = max((e.name for e in entries if e.name.endswith(".md")), default=None)
        if newest is not None:
            candidates.append((sessions_dir / newest).stat().st_mtime)
    except OSError:  # no session store (or unreadable) — the context alone decides
        pass
    return max(candidates) if candidates else None


def staleness_check(cwd: Path) -> Optional[str]:
    """Return a warning string if the repo's context is stale (and not throttled).

    Read-only except for a machine-local daily-throttle marker in ``state/``.
    Returns None outside a Cohort repo, when fresh, or when already warned today.
    """
    repo = find_repo_root(cwd)
    paths = CohortPaths.for_project(repo)
    if not paths.cohort_home.exists():
        return None  # not a Cohort project
    newest = _newest_activity(paths)
    if newest is None:
        return None
    age_hours = (_utc_now().timestamp() - newest) / 3600.0
    if age_hours < _read_staleness_hours(paths):
        return None
    # throttle to once per UTC calendar day per machine
    today = _utc_now().strftime("%Y-%m-%d")
    marker = paths.state / ".staleness-warned"
    if _read_marker(marker) == today:
        return None
    if paths.state.exists():
        _write_marker(marker, today)
    return (
        f"cohort: project context is stale (>{_read_staleness_hours(paths):g}h since last "
        f"activity). Consider `cohort snapshot`."
    )


# --- session capture (default-on observation, opt-out per repo) --------------


def _read_auto_capture(paths: CohortPaths) -> bool:
    # Default-on (opt-out): exit context is captured unless the repo sets false.
    # `bool(value)` treated a *quoted* "false" as truthy (any non-empty string is
    # truthy in Python), so a repo that wrote `auto_capture = "false"` kept
    # capturing despite opting out. Mirror `read_dashboard_private`: only a real
    # TOML boolean is honored. Absent still means the documented default (on);
    # present-but-malformed fails closed to off rather than silently keeping the
    # unrecognized value's truthiness.
    config = read_project_config(paths)
    if "auto_capture" not in config:
        return True
    value = config["auto_capture"]
    return value if isinstance(value, bool) else False


def render_auto_capture_entry(repo: Path) -> str:
    """A machine-generated session record: frontmatter + the change summary only.

    No placeholder sections a human must fill — `cohort snapshot` remains the
    rich, human-authored entry."""
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "unknown"
    changed = _git(repo, "diff", "--stat") or _git(repo, "status", "--short") or "(no changes)"
    fm = dump_frontmatter(
        [("timestamp", now_iso()), ("branch", branch), ("captured", "auto")]
    ).rstrip("\n")
    return f"{fm}\n## Changed\n```\n{changed}\n```\n"


def session_capture(cwd: Path) -> Optional[str]:
    """Write an automatic session record unless this repo opted out; else do nothing.

    The compiled ``session_end`` hook calls this on every session end. Default-on
    (``auto_capture`` absent or true); a repo that sets ``auto_capture = false`` in
    ``.cohort/cohort.toml`` opts out. Returns the relative path written, else None.
    """
    repo = find_repo_root(cwd)
    paths = CohortPaths.for_project(repo)
    if not paths.cohort_home.exists() or not _read_auto_capture(paths):
        return None
    sessions_dir = paths.cohort_home / "sessions"
    if _is_redirected(sessions_dir):
        return None
    sessions_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{_utc_compact()}-{_short_id()}-auto.md"
    (sessions_dir / filename).write_text(render_auto_capture_entry(repo), encoding="utf-8")
    return f"sessions/{filename}"


_RECALL_MARKER = "session-recall.marker"

SESSION_RECALL_TEMPLATE = (
    "A prior session in this repo was auto-captured to {path} ({where}, {when}) but "
    "its context was never carried into durable memory. If you are continuing that "
    "work, read that record now and promote the key decisions, in-flight state, and "
    "open questions into your persistent memory directory before proceeding — the "
    "record is a mechanical change summary, not the reasoning, so reconstruct what "
    "still matters. If this is unrelated work, ignore it. (Surfaced once per record.)"
)


def _record_meta(path: Path) -> dict[str, str]:
    """Best-effort ``branch``/``timestamp`` from a session record's frontmatter."""
    meta: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return meta
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 2:
            for line in parts[1].splitlines():
                key, sep, val = line.partition(":")
                if sep:
                    meta[key.strip()] = val.strip().strip("'\"")
    return meta


def session_recall(cwd: Path, source: str) -> Optional[str]:
    """Return a one-time recall nudge if a fresh, not-yet-surfaced auto session
    record exists for this repo; else None.

    The exit→next-session bridge: ``session_capture`` writes a record at session
    end, and this surfaces it at the *next* start (the only moment a model turn
    exists) so its context can be promoted into durable memory. Silent on the
    ``compact`` source — ``compact-recall`` owns the post-compaction path, and a
    compaction also writes an auto record that would otherwise double-surface here.

    Idempotent via a machine-local marker under ``state/`` (git-ignored): each
    record is surfaced at most once, so ordinary session starts stay quiet."""
    if source == "compact":
        return None
    repo = find_repo_root(cwd)
    paths = CohortPaths.for_project(repo)
    sessions_dir = paths.cohort_home / "sessions"
    if not paths.cohort_home.exists() or not sessions_dir.is_dir():
        return None
    if _is_redirected(sessions_dir):
        return None
    # Only auto-captured records (``*-auto.md`` from ``session_capture``) — never a
    # human ``cohort snapshot`` (``<ts>-<id>.md``), whose rich hand-authored entry the
    # nudge's "auto-captured" wording would misdescribe and which needs no promotion
    # prompt (the human already curated it).
    records = list(sessions_dir.glob("*-auto.md"))
    if not records:
        return None
    newest = max(records, key=lambda p: p.stat().st_mtime)
    marker = paths.cohort_home / "state" / _RECALL_MARKER
    if newest.name == _read_marker(marker):
        return None  # this record was already surfaced once
    if not _is_redirected(marker.parent):
        marker.parent.mkdir(parents=True, exist_ok=True)
        _write_marker(marker, newest.name)
    meta = _record_meta(newest)
    where = f"branch {meta['branch']}" if meta.get("branch") else "an earlier session"
    when = meta.get("timestamp", "recently")
    return SESSION_RECALL_TEMPLATE.format(
        path=f"sessions/{newest.name}", where=where, when=when
    )


# --- working memory (mid-session scratch, consolidated at boundaries) ---------
#
# The exit-capture record (above) is deterministic but mechanical — it can't hold the
# *reasoning*, because at exit there is no model turn. Working memory closes that: the
# model stages semantic notes *during* the session (`working_note`, at task milestones)
# and a Stop-hook stages a mechanical record when a turn changed the tree
# (`working_capture`). Both land in a git-ignored, disposable staging dir. At the next
# compaction or session start the recall hooks surface the staged notes so the durable
# ones are promoted into memory and the rest cleared. Cheap continuous capture, curated
# at the boundary — so an abrupt exit no longer loses the "why".

_WORKING_DIRNAME = "working-memory"
_WORKING_CAPTURE_MARKER = ".last-capture"


def _working_dir(paths: CohortPaths) -> Path:
    return paths.cohort_home / "state" / _WORKING_DIRNAME


def pending_working_notes(cwd: Path) -> list[Path]:
    """The working-memory notes staged for this repo (empty if none/opted out)."""
    paths = CohortPaths.for_project(find_repo_root(cwd))
    d = _working_dir(paths)
    return sorted(d.glob("*.md")) if d.is_dir() and not _is_redirected(d) else []


def working_note(cwd: Path, text: str) -> Optional[str]:
    """Stage a model-authored working note mid-session (semantic scratch).

    Called by the model at task milestones when a task produced durable context.
    Governed by the same ``auto_capture`` opt-out as session capture; disposable and
    git-ignored. Returns the relative path written, else None."""
    text = text.strip()
    if not text:
        return None
    repo = find_repo_root(cwd)
    paths = CohortPaths.for_project(repo)
    if not paths.cohort_home.exists() or not _read_auto_capture(paths):
        return None
    d = _working_dir(paths)
    if _is_redirected(d):
        return None
    d.mkdir(parents=True, exist_ok=True)
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "unknown"
    fm = dump_frontmatter(
        [("timestamp", now_iso()), ("branch", branch), ("kind", "note")]
    ).rstrip("\n")
    filename = f"{_utc_compact()}-{_short_id()}-note.md"
    (d / filename).write_text(f"{fm}\n{text}\n", encoding="utf-8")
    return f"state/{_WORKING_DIRNAME}/{filename}"


def working_capture(cwd: Path) -> Optional[str]:
    """Stage a mechanical working record for the current turn — the deterministic Stop
    backstop — but only when the turn actually changed the tree, and not twice for the
    same unchanged state (a hash marker dedupes). Governed by ``auto_capture``. Returns
    the relative path written, else None."""
    repo = find_repo_root(cwd)
    paths = CohortPaths.for_project(repo)
    if not paths.cohort_home.exists() or not _read_auto_capture(paths):
        return None
    changed = _git(repo, "diff", "--stat") or _git(repo, "status", "--short")
    if not changed:
        return None  # a turn that touched nothing on disk is not worth staging
    d = _working_dir(paths)
    if _is_redirected(d):
        return None
    d.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(changed.encode("utf-8")).hexdigest()
    marker = d / _WORKING_CAPTURE_MARKER
    if _read_marker(marker) == digest:
        return None  # tree unchanged since the last capture — skip the duplicate
    branch = _git(repo, "rev-parse", "--abbrev-ref", "HEAD") or "unknown"
    fm = dump_frontmatter(
        [("timestamp", now_iso()), ("branch", branch), ("kind", "auto")]
    ).rstrip("\n")
    filename = f"{_utc_compact()}-{_short_id()}-auto.md"
    # Write the record FIRST, then stamp the dedup marker. If a crash lands between
    # the two, the marker is simply not advanced, so the next turn re-captures (a
    # harmless duplicate) rather than the marker recording a record that was never
    # written (a silently lost turn).
    (d / filename).write_text(f"{fm}\n## Changed\n```\n{changed}\n```\n", encoding="utf-8")
    _write_marker(marker, digest)
    return f"state/{_WORKING_DIRNAME}/{filename}"


def working_memory_review(cwd: Path) -> str:
    """A consolidation directive if working notes are staged for this repo, else ''.

    Appended to the recall injections so that, at the next compaction/start, the model
    promotes the durable staged notes into memory and clears the scratch."""
    try:
        notes = pending_working_notes(cwd)
    except Exception:  # noqa: BLE001 - recall must never break on a stat error
        return ""
    if not notes:
        return ""
    return (
        f"\n\nWorking memory: {len(notes)} staged note(s) in "
        f"`.cohort/state/{_WORKING_DIRNAME}/` from earlier in this work — semantic notes "
        "and mechanical per-turn records that survived even an abrupt exit. Read them, "
        "promote anything durable into your persistent memory directory, then delete "
        "them. They are disposable scratch, not the record of truth."
    )
