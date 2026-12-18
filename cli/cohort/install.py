"""``install`` / ``uninstall`` orchestration: selection, plan, reports.

Builds the global-home op set (per-IDE adapter ops are empty in Phase 1) and
hands it to the executor. Exceptions carry the intended exit code; the CLI maps
them.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional, TextIO

from .executor import (
    ClobberRefused,
    Preflight,
    ReverseResult,
    _reverse_place_ops,
    apply,
    assert_backup_ops_contained,
    backups_dir_for,
    path_hash,
    preflight,
    reverse_full,
    reverse_slice,
)
from .install_model import (
    GLOBAL_IDE,
    IDE_VALUES,
    IDES,
    ClassifiedOp,
    CohortPaths,
    Op,
    OpOutcome,
    OpStatus,
    OpType,
    resolve_mode,
)
from .manifest import Manifest, load_manifest, manifest_lock, new_install_id, now_iso

if TYPE_CHECKING:
    from .compile import CompileResult


class UsageError(Exception):
    """A usage error → exit 2."""


class CancelledSelection(Exception):
    """The interactive picker was cancelled → exit 0 no-op."""


# --- IDE selection ----------------------------------------------------------


def parse_ide(value: str) -> list[str]:
    """Parse a ``--ide`` value into a deduped IDE list; ``all`` expands."""
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if not parts:
        raise UsageError("empty --ide selection")
    out: list[str] = []
    for p in parts:
        if p not in IDE_VALUES:
            raise UsageError(f"unknown ide {p!r}; choose from {', '.join(IDE_VALUES)}")
        targets = IDES if p == "all" else (p,)
        for ide in targets:
            if ide not in out:
                out.append(ide)
    return out


def _isatty() -> bool:
    """Whether both stdin and stdout are TTYs (patchable in tests)."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def prompt_ide_selection(
    stdin: Optional[TextIO] = None, stdout: Optional[TextIO] = None
) -> Optional[list[str]]:
    """Minimal numbered stdin picker (no dependency).

    Protocol (F): numbers (space/comma separated) + Enter selects; an empty line
    confirms an empty selection (returns ``[]`` → exit 2); ``q`` or EOF cancels
    (returns ``None`` → exit 0).
    """
    sin = stdin or sys.stdin
    sout = stdout or sys.stdout
    print("Select IDEs to install:", file=sout)
    for i, ide in enumerate(IDES, 1):
        label = ide if ide == "claude" else f"{ide} (experimental)"
        print(f"  {i}) {label}", file=sout)
    print("Enter numbers (space/comma separated); empty = none; q = cancel:", file=sout)
    line = sin.readline()
    if line == "":  # EOF
        return None
    stripped = line.strip()
    if stripped.lower() == "q":
        return None
    if stripped == "":
        return []
    selected: list[str] = []
    for token in re.split(r"[ ,]+", stripped):
        if not token:
            continue
        if not token.isdigit() or not (1 <= int(token) <= len(IDES)):
            raise UsageError(f"invalid selection {token!r}")
        ide = IDES[int(token) - 1]
        if ide not in selected:
            selected.append(ide)
    return selected


def resolve_selection(value: Optional[str]) -> list[str]:
    """Resolve the effective IDE selection from the flag, picker, or TTY policy."""
    if value is not None:
        return parse_ide(value)
    if _isatty():
        result = prompt_ide_selection()
        if result is None:
            raise CancelledSelection()
        if not result:
            raise UsageError("no IDEs selected")
        return result
    raise UsageError("specify --ide (no interactive terminal)")


def merge_ides(existing: list[str], new: list[str]) -> list[str]:
    """Additive merge, deduped, first-seen order preserved."""
    out = list(existing)
    for ide in new:
        if ide not in out:
            out.append(ide)
    return out


# --- Plan building ----------------------------------------------------------


def build_global_plan(paths: CohortPaths, source: Path, mode: str) -> list[Op]:
    """The global-home ops every install produces (decision M5)."""
    place_op = OpType.COPY.value if mode == "copy" else OpType.LINK.value
    canonical_src = str((source / "canonical").resolve())
    return [
        Op(op=OpType.MKDIR.value, ide=GLOBAL_IDE, dest=str(paths.cohort_home)),
        Op(op=OpType.MKDIR.value, ide=GLOBAL_IDE, dest=str(paths.state)),
        Op(op=place_op, ide=GLOBAL_IDE, dest=str(paths.canonical), src=canonical_src),
    ]


def adapter_ops(ides: list[str], paths: CohortPaths, source: Path, mode: str) -> list[Op]:
    """Per-IDE ops placing each IDE's *staged* files (Phase 2).

    Reads existing staging only — ``install`` never compiles. A selected IDE with
    no staging contributes nothing (the caller surfaces a "run recompile" hint).
    """
    from .compile import scan_staging_ops

    ops: list[Op] = []
    for ide in ides:
        ops += scan_staging_ops(paths, ide, mode)
    return ops


def _rebase(path: Optional[str], old_root: Path, new_root: Path) -> Optional[str]:
    """``path`` moved from under ``old_root`` to the same place under ``new_root``."""
    if path is None:
        return None
    return str(new_root / Path(path).relative_to(old_root))


def _preflight_fresh(
    paths: CohortPaths,
    results: list[CompileResult],
    mode: str,
    manifest: Optional[Manifest],
    force: bool,
    leading_ops: Sequence[Op] = (),
) -> Preflight:
    """Preflight the ops in-memory compile ``results`` would place — without staging them.

    A real recompile writes staging and then plans from it; doing that before the
    clobber check would already change what link-mode placements serve (#319). Here
    each result is rendered into a throwaway staging tree under the system temp dir
    and scanned exactly as ``scan_staging_ops`` scans the real one, so the plan is the
    one the real run builds after ``write_staging``. Dests and LINK srcs are rebased
    onto ``paths`` (a link is classified by its target path); COPY/MERGE ops keep
    reading their *content* from the throwaway tree, because the real staging still
    holds the previous compile. The returned classification names the real staging
    srcs. ``leading_ops`` (e.g. the global canonical ops) are classified first, as-is.
    """
    from .compile import scan_staging_ops  # lazy: avoid import cycle

    real_ops: list[Op] = []
    content_ops: list[Op] = []
    with tempfile.TemporaryDirectory(prefix="cohort-plan-") as tmp:
        shadow = CohortPaths(Path(tmp))
        for result in results:
            root = shadow.compiled_ide(result.ide)
            root.mkdir(parents=True)
            for sf in result.staged:
                staged = root / sf.staged_rel
                staged.parent.mkdir(parents=True, exist_ok=True)
                staged.write_bytes(sf.content)
            for op in scan_staging_ops(shadow, result.ide, mode):
                real = replace(
                    op,
                    dest=_rebase(op.dest, shadow.base, paths.base),
                    src=_rebase(op.src, shadow.compiled, paths.compiled),
                )
                real_ops.append(real)
                reads_content = op.op in (OpType.COPY.value, OpType.MERGE.value)
                content_ops.append(replace(real, src=op.src) if reads_content else real)
        pf = preflight(list(leading_ops) + content_ops, manifest, force)
    lead = len(leading_ops)
    classified = pf.classified[:lead] + [
        ClassifiedOp(op=real, status=c.status, reason=c.reason)
        for real, c in zip(real_ops, pf.classified[lead:])
    ]
    clobbers = [] if force else [c for c in classified if c.status == OpStatus.CLOBBER]
    return Preflight(classified=classified, clobbers=clobbers)


def _existing_global_mode(existing, paths: CohortPaths) -> Optional[str]:
    """The op type already recorded for the shared canonical artifact, if any."""
    if existing is None:
        return None
    for o in existing.ops:
        if o.ide == GLOBAL_IDE and o.dest == str(paths.canonical) and o.op in (
            OpType.LINK.value,
            OpType.COPY.value,
        ):
            return "copy" if o.op == OpType.COPY.value else "link"
    return None


# --- Reports ----------------------------------------------------------------


@dataclass
class OpRecord:
    op: Op
    status: str

    def to_dict(self) -> dict[str, Any]:
        d = self.op.to_dict()
        d["status"] = self.status
        return d


@dataclass
class InstallReport:
    mode: str
    ides: list[str]
    records: list[OpRecord]
    install_id: Optional[str]
    dry_run: bool
    staging_missing: list[str] = field(default_factory=list)
    diverged: int = 0  # merge entries left untouched (user-edited) — skip+warn

    @property
    def summary(self) -> dict[str, int]:
        return {
            "applied": sum(1 for r in self.records if r.status == "applied"),
            "skipped": sum(1 for r in self.records if r.status == "skipped"),
            "backed_up": sum(1 for r in self.records if r.status == "backup"),
            "removed": sum(1 for r in self.records if r.status in ("removed", "restored")),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": "install",
            "mode": self.mode,
            "ides": list(self.ides),
            "install_id": self.install_id,
            "ops": [r.to_dict() for r in self.records],
            "summary": self.summary,
            "staging_missing": list(self.staging_missing),
            "diverged": self.diverged,
        }


@dataclass
class UninstallReport:
    ides: list[str]
    records: list[OpRecord]
    dry_run: bool
    nothing: bool = False

    @property
    def summary(self) -> dict[str, int]:
        return {
            "removed": sum(1 for r in self.records if r.status == "removed"),
            "restored": sum(1 for r in self.records if r.status == "restored"),
            "dirs_removed": sum(1 for r in self.records if r.status == "dir_removed"),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": "uninstall",
            "ides": list(self.ides),
            "ops": [r.to_dict() for r in self.records],
            "summary": self.summary,
        }


def _classified_to_records(pf: Preflight, force: bool) -> list[OpRecord]:
    records: list[OpRecord] = []
    for c in pf.classified:
        if c.status == OpStatus.SATISFIED:
            records.append(OpRecord(c.op, "skipped"))
        elif c.status == OpStatus.APPLY:
            records.append(OpRecord(c.op, "applied"))
        else:  # CLOBBER under --force (refusal already raised otherwise)
            records.append(OpRecord(c.op, "backup"))
            records.append(OpRecord(c.op, "applied"))
    return records


def _outcomes_to_records(outcomes: list[OpOutcome]) -> list[OpRecord]:
    return [OpRecord(o.op, o.status) for o in outcomes]


# --- install ----------------------------------------------------------------


def do_install(
    home: Path,
    selection: list[str],
    mode: str,
    force: bool,
    source: Path,
    dry_run: bool,
    prune_stale: bool = False,
    fresh_dests: Optional[set[str]] = None,
    fresh_ides: Optional[set[str]] = None,
    fresh_results: Optional[list[CompileResult]] = None,
) -> InstallReport:
    """Plan and (unless dry-run) apply an install. Raises ClobberRefused/exit 1.

    ``prune_stale`` (only the compile-then-install callers — ``recompile`` /
    ``setup`` — pass it) removes artifacts an IDE placed before but that the
    fresh compile no longer produces: an agent dropped from a tailored roster,
    or a canonical file deleted upstream. Plain ``install`` never prunes, so a
    partial/missing staging can never be read as "everything left the office".
    ``fresh_dests`` is the authoritative post-compile dest set (from the caller's
    in-memory results, so a dry-run plans correctly without writing staging);
    ``fresh_ides`` limits pruning to IDEs that actually recompiled to non-empty
    output, so a compile that yields nothing for an IDE never wipes it.
    ``fresh_results`` (dry-run only) are the caller's in-memory compile results: the
    dry-run plans the IDE placements from them instead of from the on-disk staging a
    dry-run never rewrites, so it lists the additions the real run would make (#319).
    """
    paths = CohortPaths(home)
    # #215: the load→apply→persist cycle below must be one atomic unit against a
    # concurrent ``cohort`` writer — a stale read would drop the other process's op
    # records, leaving a placed file with no reversal entry (the reversibility
    # invariant breaks). Hold the manifest lock across the whole cycle, but only
    # once ``state/`` exists: a fresh ``cohort init`` creates ``state/`` mid-apply,
    # so ``<manifest>.lock`` has no parent dir to be created in yet, and init is a
    # single bootstrap process where the race can't arise (the deliberate
    # (a)-bootstrap gap ``manifest_lock`` documents). ``state/`` present ⇒ racy (b).
    guard = manifest_lock(paths.manifest) if paths.manifest.parent.exists() else nullcontext()
    with guard:
        return _do_install(
            paths, selection, mode, force, source, dry_run, prune_stale, fresh_dests, fresh_ides,
            fresh_results,
        )


def _do_install(
    paths: CohortPaths,
    selection: list[str],
    mode: str,
    force: bool,
    source: Path,
    dry_run: bool,
    prune_stale: bool,
    fresh_dests: Optional[set[str]],
    fresh_ides: Optional[set[str]],
    fresh_results: Optional[list[CompileResult]],
) -> InstallReport:
    """The ``do_install`` cycle body. The caller owns the manifest lock (see
    ``do_install``), so this must never re-acquire it — ``manifest_lock`` is not
    reentrant, and a second acquisition on the same path would self-deadlock."""
    existing = load_manifest(paths.manifest)
    # The shared global home's mode is fixed by the first install; a later --copy
    # applies to new per-IDE ops and never re-flips the shared canonical (decision
    # J, the natural consequence of S2: per-op type governs, mode is informational;
    # a mode conversion is a deliberate uninstall+reinstall, not an add-IDE side
    # effect).
    global_mode = _existing_global_mode(existing, paths) or mode
    global_plan = build_global_plan(paths, source, global_mode)
    plan_from_results = dry_run and fresh_results is not None
    plan: list[Op] = []  # only the real (staging-backed) path applies a plan
    if plan_from_results:
        pf = _preflight_fresh(paths, fresh_results or [], mode, existing, force, global_plan)
    else:
        plan = global_plan + adapter_ops(selection, paths, source, mode)
        if prune_stale:
            plan += _hookless_merge_ops(existing, plan, fresh_ides or set(selection))
        pf = preflight(plan, existing, force)
    if pf.clobbers and not force:
        raise ClobberRefused(pf.clobbers)

    merged = merge_ides(existing.ides if existing else [], selection)
    # A recompile stages every selected IDE before it installs, so a dry-run planned
    # from its results has no missing staging to report.
    staging_missing = [] if plan_from_results else [
        ide for ide in selection if not paths.compiled_ide(ide).exists()
    ]
    planned = fresh_dests if fresh_dests is not None else {c.op.dest for c in pf.classified}
    stale = (
        _stale_placed_ops(existing, planned, fresh_ides or set(selection), paths)
        if prune_stale else []
    )
    if dry_run:
        return InstallReport(
            mode=mode,
            ides=merged,
            records=_classified_to_records(pf, force)
            + [OpRecord(o, "removed") for o in stale],
            install_id=None,
            dry_run=True,
            staging_missing=staging_missing,
        )

    if existing is not None:
        manifest = existing
        manifest.mode = mode
        manifest.ides = merged
    else:
        manifest = Manifest(
            install_id=new_install_id(), created_at=now_iso(), mode=mode, ides=merged, ops=[]
        )
    outcomes = apply(plan, paths, manifest, force)
    outcomes += _remove_stale_placed(stale, manifest, paths)
    manifest.persist(paths.manifest)  # ensure ides/mode update lands even if all skipped
    return InstallReport(
        mode=mode,
        ides=merged,
        records=_outcomes_to_records(outcomes),
        install_id=manifest.install_id,
        dry_run=False,
        staging_missing=staging_missing,
        diverged=sum(o.diverged for o in outcomes),
    )


def _stale_placed_ops(
    existing: Optional[Manifest], planned: set[str], prune_ides: set[str], paths: CohortPaths
) -> list[Op]:
    """Recorded placement ops (and their paired backups) an IDE no longer produces.

    Returns the ops in manifest order so a LIFO reverse removes each placed
    link/copy and *then* restores any ``--force`` backup parked at that dest —
    the same restore path a slice uninstall takes. Only LINK/COPY ops whose src
    points into ``compiled/`` are candidates (the shared canonical link and merges
    are never staged placements), and only for IDEs in ``prune_ides`` (those that
    recompiled to real output). Backup ops for a stale dest are pulled in so the
    user's displaced original is not stranded.
    """
    if existing is None:
        return []
    staged_root = str(paths.compiled) + os.sep
    stale_dests = {
        o.dest
        for o in existing.ops
        if o.ide in prune_ides
        and o.op in (OpType.LINK.value, OpType.COPY.value)
        and o.dest not in planned
        and (o.src or "").startswith(staged_root)
    }
    if not stale_dests:
        return []
    return [
        o
        for o in existing.ops
        if o.dest in stale_dests
        and o.op in (OpType.LINK.value, OpType.COPY.value, OpType.BACKUP.value)
    ]


def _hookless_merge_ops(existing: Optional[Manifest], plan: list[Op], prune_ides: set[str]) -> list[Op]:
    """Removal-only merge ops for key-merged files (``settings.json``) whose fresh
    compile staged no hook fragment but where Cohort still owns entries (#329).

    A compile that withholds (or drops) every hook stages no payload, so no merge op
    is planned and the hooks merged earlier would keep running. Each returned op has
    no ``src``: the executor merges an empty fragment, removing only the entries
    whose content hash the manifest recorded — user-authored hooks stay. Limited to
    ``prune_ides`` (IDEs that recompiled to real output), like stale placements.
    """
    if existing is None:
        return []
    planned_merges = {o.dest for o in plan if o.op == OpType.MERGE.value}
    return [
        Op(OpType.MERGE.value, o.ide, o.dest, strategy="json")
        for o in existing.ops
        if o.op == OpType.MERGE.value
        and o.strategy == "json"
        and o.tags
        and o.ide in prune_ides
        and o.dest not in planned_merges
    ]


def _remove_stale_placed(stale: list[Op], manifest: Manifest, paths: CohortPaths) -> list[OpOutcome]:
    """Reverse the stale slice (ownership-checked, LIFO) and drop only the ops it
    actually acted on. An op whose reversal was *skipped* (a user re-pointed link
    or edited copy failed the ownership check) stays in the manifest so Cohort
    keeps tracking it — never silently forgotten."""
    if not stale:
        return []
    result = ReverseResult()
    _reverse_place_ops(stale, result, paths, purge=True)
    acted = {id(o.op) for o in result.outcomes}  # removed/restored ops only
    manifest.ops = [o for o in manifest.ops if id(o) not in acted]
    return result.outcomes


def do_install_project(
    repo: Path, mode: Optional[str] = None, dry_run: bool = False
) -> dict[str, Any]:
    """Compile ``<repo>/.cohort/canonical/`` at *project* scope and place it into
    ``<repo>/.claude/`` via the project manifest — reversible, and isolated from the
    global office (the executor's base is the repo, never ``$HOME``).

    With ``dry_run`` the tier is rendered in memory only and run through the same
    preflight and prune planning as a real run: nothing is staged, placed, pruned or
    refreshed, a foreign file at a destination raises the same ``ClobberRefused``, and
    the report lists ``would_place`` / ``would_prune`` dests (#319).

    Claude-only for now (the project tier hardcodes claude, like ``add-specialist``).
    ``project_tier=True`` disables office-directory injection (no project
    generalist) and the CLAUDE.md memory merge — that managed block is owned by
    ``cohort init`` (the ``@import`` of ``project_context.md``). Mirrors
    ``do_install``'s discipline: preflight-refuse before any mutation (staging
    included — in link mode a rebuilt staging tree is already live), and prune
    placements the fresh compile no longer produces. A *missing* ``canonical/``
    never wipes the tier (nothing is compiled, staged or pruned) and an unreadable
    one is refused; a present, fully read ``canonical/`` is authoritative even when
    it compiles to nothing, so hand-deleting the last specialist prunes it. Refuses
    to run while unmigrated pre-unification sources sit in ``.cohort/agents/``:
    rebuilding staging without compiling them would dangle their placed links.
    """
    from .compile import (  # lazy: avoid import cycle
        compile_ide,
        planned_dests,
        scan_staging_ops,
        write_staging,
    )

    ppaths = CohortPaths.for_project(repo)
    if not ppaths.manifest.exists():
        raise UsageError("not a Cohort project; run `cohort init` first")
    legacy = sorted((ppaths.cohort_home / "agents").glob("*.md"))
    if legacy:
        names = ", ".join(p.stem for p in legacy)
        raise UsageError(
            f"unmigrated project specialists in .cohort/agents/ ({names}) — run "
            f"`git mv .cohort/agents/<name>.md .cohort/canonical/agents/<name>.md` first"
        )
    canonical = ppaths.cohort_home / "canonical"
    if not canonical.exists():
        if dry_run:
            return {"action": "project-recompile", "dry_run": True, "ide": "claude",
                    "staged": [], "would_place": [], "would_prune": []}
        return {"action": "project-recompile", "ide": "claude", "staged": [], "applied": 0}
    _assert_source_readable(canonical)

    ide = "claude"
    mode = mode or resolve_mode(False)  # Windows-safe default (copy without symlink rights)
    result = compile_ide(ppaths.cohort_home, ide, scope="project", project_tier=True)
    fresh_dests = planned_dests(ppaths, [result])
    if dry_run:
        manifest = load_manifest(ppaths.manifest)
        pf = _preflight_fresh(ppaths, [result], mode, manifest, force=False)
        if pf.clobbers:
            raise ClobberRefused(pf.clobbers)
        stale = _stale_placed_ops(manifest, fresh_dests, {ide}, ppaths)
        return {
            "action": "project-recompile",
            "dry_run": True,
            "ide": ide,
            "staged": [s.staged_rel for s in result.staged],
            "would_place": [c.op.dest for c in pf.classified if c.status == OpStatus.APPLY],
            "would_prune": [
                o.dest for o in stale if o.op in (OpType.LINK.value, OpType.COPY.value)
            ],
            "scope_filtered": result.scope_filtered,
            "doers": _project_doers(ppaths),
        }
    # Preflight BEFORE staging (#319 M1): link-mode placements serve the staging tree,
    # so rebuilding it ahead of a refusal would already publish the new content.
    with manifest_lock(ppaths.manifest):
        pf = _preflight_fresh(ppaths, [result], mode, load_manifest(ppaths.manifest), force=False)
    if pf.clobbers:
        raise ClobberRefused(pf.clobbers)
    write_staging(ppaths, result)
    plan = scan_staging_ops(ppaths, ide, mode)
    # #215: guard the load→apply→persist cycle so a concurrent project recompile
    # can't lose op records (a placed file with no reversal entry). ``state/`` exists
    # here (the ``manifest.exists()`` check above raised otherwise), so this is
    # always the racy (b) path. The lock is released before the ``refresh_*`` calls
    # below, which each take it themselves — it is not reentrant. The preflight is
    # re-run under the lock: it is the authority (a file may have appeared since).
    with manifest_lock(ppaths.manifest):
        manifest = load_manifest(ppaths.manifest)
        pf = preflight(plan, manifest, force=False)
        if pf.clobbers:
            raise ClobberRefused(pf.clobbers)
        stale = _stale_placed_ops(manifest, fresh_dests, {ide}, ppaths)
        outcomes = apply(plan, ppaths, manifest, force=False)
        stale_outcomes = _remove_stale_placed(stale, manifest, ppaths)
        manifest.persist(ppaths.manifest)
    # Keep the project-context specialist roster in step with what's placed (#24),
    # so ChiefOfStaff — which reads the always-@imported project context — routes
    # to the current set.
    from .adapters.claude import CORPUS_REL  # lazy: avoid import cycle
    from .project import refresh_claude_imports, refresh_project_context

    refresh_project_context(ppaths)
    # Wire (or unwire) the project memory corpus @import in the repo's CLAUDE.md so
    # a project memory actually loads. Keyed off whether this compile produced the
    # corpus, so removing the last memory reverts the block to the context-only form.
    has_memory = any(sf.staged_rel == CORPUS_REL for sf in result.staged)
    refresh_claude_imports(ppaths, repo, has_memory)
    return {
        "action": "project-recompile",
        "ide": ide,
        "staged": [s.staged_rel for s in result.staged],
        "applied": sum(1 for o in outcomes if o.status == "applied"),
        "pruned": sum(1 for o in stale_outcomes if o.status == "removed"),
        "scope_filtered": result.scope_filtered,
        # Disclosure: which placed agents are write-capable "doers". A doer placed
        # on a teammate's clone is a materially louder thing than a passive file —
        # surface it (and flag Bash, arbitrary execution) so it's never a surprise.
        "doers": _project_doers(ppaths),
    }


def _assert_source_readable(root: Path) -> None:
    """Refuse a source tree that cannot be fully listed.

    Discovery walks ``root`` with ``os.walk``, which silently skips a directory it
    cannot read — an unreadable ``agents/`` would compile to nothing and the recompile
    would then prune (and unstage) every placed specialist. Unreadable is not
    "deliberately emptied", so it is a compile error instead (#319 M3).
    """
    from .compile import CompileError  # lazy: avoid import cycle

    def refuse(err: OSError) -> None:
        raise CompileError(f"cannot read the project source {err.filename}: {err.strerror}")

    if not root.is_dir():
        raise CompileError(f"cannot read the project source {root}: not a directory")
    for _ in os.walk(root, onerror=refuse):
        pass


def _project_doers(ppaths: CohortPaths) -> list[dict[str, Any]]:
    """Placed project agents that are doers (advisory: false), with their tools —
    for a loud install-time disclosure. Bash (arbitrary execution) is flagged."""
    from .loader import load_artifact  # lazy: avoid import cycle

    doers = []
    agents_dir = ppaths.cohort_home / "canonical" / "agents"
    for src in sorted(agents_dir.glob("*.md")):
        fm = load_artifact(src).frontmatter or {}
        if fm.get("advisory") is False:
            tools = [str(t) for t in fm.get("tools", []) if isinstance(t, str)]
            doers.append({
                "name": src.stem,
                "tools": tools,
                "bash": any(t.lower() == "bash" for t in tools),
            })
    return doers


# --- uninstall --------------------------------------------------------------


def _simulate_reverse(
    manifest: Manifest, paths: CohortPaths, selection: Optional[list[str]]
) -> list[OpRecord]:
    """Read-only preview of a reverse (for --dry-run); mutates nothing."""
    from .executor import _symlink_points_to  # local import: preview-only helper

    if selection:
        ops = [o for o in manifest.ops if o.ide in selection and o.ide in manifest.ides]
        full = False
    else:
        ops = list(manifest.ops)
        full = True

    # Refuse exactly what the real reverse refuses, before listing any of it (M8).
    if full:
        backups_dir_for(paths, manifest.install_id)
    assert_backup_ops_contained(ops, paths)

    removed: set[Path] = set()
    records: list[OpRecord] = []
    for op in reversed([o for o in ops if o.op != OpType.MKDIR.value]):
        dest = Path(op.dest)
        if op.op == OpType.LINK.value:
            owned = _symlink_points_to(dest, op.src or "")
            records.append(OpRecord(op, "removed" if owned else "skipped"))
            if owned:
                removed.add(dest)
        elif op.op == OpType.COPY.value:
            owned = (
                not dest.is_symlink()
                and dest.exists()
                and op.tree_hash is not None
                and path_hash(dest) == op.tree_hash
            )
            records.append(OpRecord(op, "removed" if owned else "skipped"))
            if owned:
                removed.add(dest)
        elif op.op == OpType.BACKUP.value:
            free = (not (dest.exists() or dest.is_symlink())) or dest in removed
            ok = free and Path(op.backup or "").exists()
            records.append(OpRecord(op, "restored" if ok else "skipped"))
        elif op.op == OpType.MERGE.value:
            records.append(OpRecord(op, "removed" if _merge_reversible(op) else "skipped"))

    if full:
        # Full teardown deletes these outside the op model before rmdir'ing state/.
        removed.add(paths.manifest)
        removed.add(paths.backups / manifest.install_id)
        removed.add(paths.backups)
    for op in reversed([o for o in ops if o.op == OpType.MKDIR.value and o.created]):
        d = Path(op.dest)
        if d.is_dir():
            remaining = set(d.iterdir()) - removed
            empty = not remaining
            records.append(OpRecord(op, "dir_removed" if empty else "skipped"))
            if empty:
                removed.add(d)
        else:
            records.append(OpRecord(op, "skipped"))
    return records


def _merge_reversible(op: Op) -> bool:
    """Read-only check: would a reverse of this merge op remove anything?"""
    import json as _j

    from . import merge as _m

    dest = Path(op.dest)
    if not dest.exists():
        return False
    if op.strategy == "block":
        inner = _m.extract_block(dest.read_text(encoding="utf-8"))
        return inner is not None and _m.block_hash(inner) == op.block_hash
    existing = _j.loads(dest.read_text(encoding="utf-8"))
    _new, removed, _skipped = _m.remove_tagged(existing, op.tags or [])
    return removed > 0


def do_uninstall(
    home: Path, selection: Optional[list[str]], dry_run: bool
) -> UninstallReport:
    """Reverse an install (whole or per-IDE slice)."""
    paths = CohortPaths(home)
    manifest = load_manifest(paths.manifest)
    if manifest is None:
        return UninstallReport(ides=[], records=[], dry_run=dry_run, nothing=True)

    if dry_run:
        return UninstallReport(
            ides=selection or list(manifest.ides),
            records=_simulate_reverse(manifest, paths, selection),
            dry_run=True,
        )

    if selection:
        # #215: guard the slice reverse's load→mutate→persist cycle so a concurrent
        # recompile can't lose the ops removed here (or vice-versa). Re-read the
        # manifest under the lock so the mutation starts from the current state. The
        # full-uninstall path below is deliberately NOT locked: ``reverse_full`` tears
        # down ``state/`` itself, and the in-``state/`` ``<manifest>.lock`` would keep
        # that dir from being swept clean.
        with manifest_lock(paths.manifest):
            manifest = load_manifest(paths.manifest)
            if manifest is None:  # torn down under us between the load above and here
                return UninstallReport(ides=selection, records=[], dry_run=False, nothing=True)
            outcomes: list[OpOutcome] = []
            for ide in selection:
                outcomes += reverse_slice(manifest, paths, ide).outcomes
        return UninstallReport(
            ides=selection, records=_outcomes_to_records(outcomes), dry_run=False
        )

    affected = list(manifest.ides)
    result = reverse_full(manifest, paths)
    return UninstallReport(
        ides=affected, records=_outcomes_to_records(result.outcomes), dry_run=False
    )
