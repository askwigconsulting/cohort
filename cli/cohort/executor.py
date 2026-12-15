"""The two-pass install executor: preflight → apply | dry-run | reverse.

Guarantees:
- **Atomic refusal** — a read-only preflight classifies every op; if any foreign
  ``dest`` would be clobbered and ``--force`` is unset, nothing is written.
- **Idempotency** — already-satisfied ops are skipped; a re-run applies nothing.
- **Reversibility** — every applied op is recorded (incrementally, fsync'd); a
  reverse replays the manifest LIFO, removing only artifacts still owned by
  Cohort and restoring backups.
- **Apply-time re-check** — each dest is re-classified at write time; one that
  turned foreign since preflight is refused, never clobbered (TOCTOU safety).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import merge
from .install_model import (
    ClassifiedOp,
    CohortPaths,
    Op,
    OpOutcome,
    OpStatus,
    OpType,
)
from .manifest import Manifest, validate_install_id


class ClobberRefused(Exception):
    """Raised when foreign files block an install and ``--force`` is unset."""

    def __init__(self, clobbers: list[ClassifiedOp]) -> None:
        self.clobbers = clobbers
        names = ", ".join(c.op.dest for c in clobbers)
        super().__init__(f"refusing to overwrite pre-existing file(s): {names}")


class DestinationEscapesRoot(Exception):
    """Raised when a write/unlink destination's parent resolves outside the
    declared install root — an ancestor symlink (#276), e.g. ``<repo>/.claude ->
    ~/somewhere``, would otherwise let a compiled artifact or a merged
    ``CLAUDE.md`` block land outside the tree Cohort is supposed to be confined
    to."""

    def __init__(self, dest: Path, root: Path) -> None:
        self.dest = dest
        self.root = root
        super().__init__(
            f"refusing to write/unlink {dest}: an ancestor symlink resolves "
            f"outside the declared install root {root}"
        )


class BackupEscapesRoot(Exception):
    """Raised when a path Cohort would move or delete as backup state resolves outside the
    backups root — a manifest that was edited or committed by someone else (audit r6, M8 /
    #320), or a symlink planted inside ``state/backups``. Refusing keeps a reverse from
    moving or deleting anything that Cohort did not put there."""

    def __init__(self, target: Path, root: Path) -> None:
        self.target = target
        self.root = root
        super().__init__(
            f"refusing to move or delete {target!s}: it does not resolve to a location "
            f"strictly inside the backups directory {root} — the install manifest may have "
            f"been edited or did not come from a local `cohort init`"
        )


class InvalidJSONError(Exception):
    """Raised when a file Cohort must parse as JSON is not valid JSON (O4).

    Surfaces a clean, file-naming refusal instead of letting a bare
    ``json.JSONDecodeError`` traceback escape from a read-only preflight or a
    reverse — e.g. a JSONC comment or trailing comma in the user's existing
    settings file.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        super().__init__(f"existing {path} is not valid JSON — fix or move it")


# --- Hashing ----------------------------------------------------------------


def path_hash(path: Path) -> str:
    """Content hash of a file/dir/symlink. Symlinks hash their *target* string
    (never followed); directories hash sorted (name, child-hash) pairs."""
    h = hashlib.sha256()
    if path.is_symlink():
        h.update(b"L\0")
        h.update(os.readlink(path).encode("utf-8"))
    elif path.is_dir():
        h.update(b"D\0")
        for name in sorted(os.listdir(path)):
            h.update(name.encode("utf-8"))
            h.update(b"\0")
            h.update(path_hash(path / name).encode("ascii"))
    elif path.is_file():
        h.update(b"F\0")
        h.update(path.read_bytes())
    else:
        h.update(b"?\0")
    return h.hexdigest()


def _strip_extended_prefix(target: str) -> str:
    """Windows stores absolute symlink targets as \\\\?\\-prefixed substitute
    names, and ``os.readlink`` surfaces the prefix when it cannot strip it —
    which would make our own link read as foreign. Dropping the ``\\\\?\\``
    prefix is safe for the drive-letter form Cohort's own links use (a no-op on
    any target that lacks it). The ``\\\\?\\UNC\\`` share form is a known gap:
    stripping leaves ``UNC\\server\\share`` which won't equal ``\\\\server\\share``,
    so such a link is treated as foreign and skipped (conservative — never a
    wrong removal; ``do_remove_specialist`` falls back to ``realpath``)."""
    return target[4:] if target.startswith("\\\\?\\") else target


def _symlink_points_to(dest: Path, src: str) -> bool:
    if not dest.is_symlink():
        return False
    return Path(_strip_extended_prefix(os.readlink(dest))) == Path(_strip_extended_prefix(src))


def _assert_dest_under_root(dest: Path, root: Path) -> None:
    """Refuse ``dest`` if its resolved *parent* directory would land outside
    ``root`` (#276) — e.g. an ancestor symlink like ``<repo>/.claude ->
    ~/somewhere`` planted by a hostile checkout.

    Only the parent is checked, never ``dest`` itself: the leaf may legitimately
    be a symlink Cohort placed in link mode (``classify``/``_place``/
    ``_reverse_place_ops`` already own that decision — see ``OpType.LINK``).
    Both the parent and ``root`` are resolved (following any existing symlinks)
    before comparing, so a ``root`` that is itself a symlink — e.g. ``~/.claude``
    pointing at a dotfiles checkout — is honored rather than rejected; only a
    symlink *inside* the tree that diverges from the resolved root is refused.
    A parent that does not exist yet (e.g. a not-yet-created nested directory)
    resolves fine — ``Path.resolve()`` normalizes any not-yet-existing tail
    without touching the filesystem for it.
    """
    resolved_root = root.resolve()
    resolved_parent = dest.parent.resolve()
    if not resolved_parent.is_relative_to(resolved_root):
        raise DestinationEscapesRoot(dest, root)


def _assert_under_backups(target: Path, paths: CohortPaths) -> None:
    """Refuse ``target`` unless it resolves strictly inside ``paths.backups`` (M8).

    Both sides are resolved (following symlinks), so ``..`` segments, an absolute path, a
    sibling that merely shares the ``backups`` prefix, and a symlink planted inside the
    backups tree are all refused. The backups root itself is refused too: nothing Cohort
    records is ever *the* root.
    """
    root = paths.backups.resolve()
    resolved = target.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise BackupEscapesRoot(target, paths.backups)


def assert_backup_ops_contained(ops: list[Op], paths: CohortPaths) -> None:
    """Refuse ``ops`` outright if any backup op's recorded path resolves outside
    ``paths.backups`` (M8). Checked for *all* ops before the first mutation, so a manifest
    carrying one hostile entry is refused whole rather than half-reversed; a dry-run calls
    it too, so the preview refuses exactly what the real run would."""
    for op in ops:
        if op.op == OpType.BACKUP.value:
            _assert_under_backups(Path(op.backup or ""), paths)


def backups_dir_for(paths: CohortPaths, install_id: str) -> Path:
    """The ``backups/<install_id>`` directory a full reverse deletes — validated.

    Raises:
        InvalidInstallIdError: ``install_id`` is not a bare slug.
        BackupEscapesRoot: the directory resolves outside ``paths.backups``.
    """
    target = paths.backups / validate_install_id(install_id)
    _assert_under_backups(target, paths)
    return target


def _load_json(path: Path) -> dict:
    """Parse ``path`` as JSON, converting a decode failure into a clean,
    file-naming :class:`InvalidJSONError` (O4) rather than letting a raw
    ``json.JSONDecodeError`` traceback escape."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise InvalidJSONError(path) from exc


# --- Classification (preflight) --------------------------------------------


def classify(
    op: Op,
    recorded_copy_hashes: dict[str, str],
    recorded_links: Optional[dict[str, str]] = None,
    prior_merge: Optional[dict[str, Op]] = None,
    force: bool = False,
) -> OpStatus:
    """Classify one op against current filesystem state.

    ``force`` only affects merge ops (it re-asserts a diverged/removed block or
    entry — the restore path); clobber/copy classification stays force-agnostic.
    """
    dest = Path(op.dest)
    if op.op == OpType.MKDIR.value:
        if dest.is_dir() and not dest.is_symlink():
            return OpStatus.SATISFIED
        if dest.is_symlink() or dest.exists():
            return OpStatus.CLOBBER  # a non-dir file where a dir is wanted (N1)
        return OpStatus.APPLY
    if op.op == OpType.LINK.value:
        if _symlink_points_to(dest, op.src or ""):
            return OpStatus.SATISFIED
        if dest.is_symlink():
            # A symlink the manifest records as ours is re-pointed in place (no
            # backup) when it is dangling or still points at our prior target —
            # e.g. the source clone moved/renamed. A symlink the user re-pointed
            # to some other live target is treated as foreign (CLOBBER).
            recorded_src = (recorded_links or {}).get(op.dest)
            if recorded_src is not None and (
                not dest.exists() or _symlink_points_to(dest, recorded_src)
            ):
                return OpStatus.APPLY
        if dest.is_symlink() or dest.exists():
            return OpStatus.CLOBBER
        return OpStatus.APPLY
    if op.op == OpType.COPY.value:
        if not dest.exists() and not dest.is_symlink():
            return OpStatus.APPLY
        if not dest.is_symlink() and path_hash(dest) == path_hash(Path(op.src or "")):
            return OpStatus.SATISFIED
        recorded = recorded_copy_hashes.get(op.dest)
        if recorded is not None and not dest.is_symlink() and path_hash(dest) == recorded:
            return OpStatus.APPLY  # our stale copy → overwrite, no backup
        return OpStatus.CLOBBER
    if op.op == OpType.MERGE.value:
        # Merging into a user-owned file is never a clobber; it's satisfied only
        # when re-merging changes nothing AND reports no divergence to warn about.
        plan = _plan_merge(op, (prior_merge or {}).get(op.dest), force)
        return OpStatus.SATISFIED if (not plan["changed"] and plan["skipped"] == 0) else OpStatus.APPLY
    if op.op == OpType.SCAFFOLD.value:
        # Create-if-absent: a team-owned file is never overwritten or clobbered.
        return OpStatus.SATISFIED if dest.exists() else OpStatus.APPLY
    raise ValueError(f"unknown op type: {op.op!r}")


def _plan_merge(op: Op, prior: Optional[Op], force: bool = False) -> dict:
    """Plan a merge op against the current file + the prior recorded identity."""
    dest = Path(op.dest)
    created = not dest.exists()
    if op.strategy == "block":
        text = dest.read_text(encoding="utf-8") if dest.exists() else ""
        desired = Path(op.src).read_text(encoding="utf-8")
        plan = merge.plan_block_merge(text, desired, prior.block_hash if prior else None, force)
        plan["created"] = created
        return plan
    # json — no payload (``src`` None) is a removal-only merge: the compile staged no
    # hooks, so every entry Cohort recorded is dropped (see ``_hookless_merge_ops``).
    fragment = (
        json.loads(Path(op.src).read_text(encoding="utf-8")) if op.src is not None else {"hooks": {}}
    )
    existing = _load_json(dest) if dest.exists() else {}
    new_obj, owned, skipped = merge.merge_hooks(
        existing, fragment, prior.tags if prior else None, force
    )
    return {
        "new_obj": new_obj,
        "changed": new_obj != existing,
        "skipped": skipped,
        "tags": owned,
        "created": created,
    }


def _recorded_copy_hashes(manifest: Optional[Manifest]) -> dict[str, str]:
    if manifest is None:
        return {}
    return {
        o.dest: o.tree_hash
        for o in manifest.ops
        if o.op == OpType.COPY.value and o.tree_hash is not None
    }


def _prior_merge_ops(manifest: Optional[Manifest]) -> dict[str, Op]:
    """The merge op previously recorded per dest (its tags / block_hash)."""
    if manifest is None:
        return {}
    return {o.dest: o for o in manifest.ops if o.op == OpType.MERGE.value}


def _recorded_links(manifest: Optional[Manifest]) -> dict[str, str]:
    """dest → previously recorded link target, for Cohort-owned LINK ops. Lets a
    moved/renamed source self-heal (re-point) instead of refusing as a clobber."""
    if manifest is None:
        return {}
    return {o.dest: (o.src or "") for o in manifest.ops if o.op == OpType.LINK.value}


@dataclass
class Preflight:
    classified: list[ClassifiedOp]
    clobbers: list[ClassifiedOp] = field(default_factory=list)


def preflight(
    plan: list[Op], manifest: Optional[Manifest], force: bool
) -> Preflight:
    """Read-only classification of an entire plan. No filesystem mutation."""
    recorded = _recorded_copy_hashes(manifest)
    recorded_links = _recorded_links(manifest)
    prior_merge = _prior_merge_ops(manifest)
    classified: list[ClassifiedOp] = []
    clobbers: list[ClassifiedOp] = []
    for op in plan:
        status = classify(op, recorded, recorded_links, prior_merge, force)
        c = ClassifiedOp(op=op, status=status)
        if status == OpStatus.CLOBBER and not force:
            clobbers.append(c)
        classified.append(c)
    return Preflight(classified=classified, clobbers=clobbers)


# --- Apply ------------------------------------------------------------------


def _remove_path(p: Path) -> None:
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.is_dir():
        shutil.rmtree(p)


def _backup_path(paths: CohortPaths, install_id: str, dest: Path) -> Path:
    # Mirror the absolute dest under backups/<id>/ (anchor stripped).
    rel = Path(*dest.parts[1:]) if dest.is_absolute() else dest
    return paths.backups / validate_install_id(install_id) / rel


def apply(
    plan: list[Op],
    paths: CohortPaths,
    manifest: Manifest,
    force: bool,
) -> list[OpOutcome]:
    """Apply a preflight-clean plan, recording each op incrementally.

    Re-checks each dest at write time: an op that turned foreign since preflight
    is refused (raises ClobberRefused) rather than clobbered. The partial
    manifest written so far remains valid for a subsequent uninstall.
    """
    recorded = _recorded_copy_hashes(manifest)
    recorded_links = _recorded_links(manifest)
    prior_merge = _prior_merge_ops(manifest)  # snapshot before we mutate the manifest
    outcomes: list[OpOutcome] = []
    for op in plan:
        if op.op == OpType.MERGE.value:
            outcomes.append(_apply_merge(op, paths, manifest, prior_merge.get(op.dest), force))
            continue
        status = classify(op, recorded, recorded_links)
        if status == OpStatus.SATISFIED:
            outcomes.append(OpOutcome(op=op, status="skipped"))
            continue
        dest = Path(op.dest)
        if status == OpStatus.CLOBBER:
            if not force:
                raise ClobberRefused([ClassifiedOp(op=op, status=status)])
            backup_op = _inject_backup(op, paths, manifest, dest)
            outcomes.append(OpOutcome(op=backup_op, status="backup"))
        outcomes.append(_place(op, paths, manifest, recorded))
    return outcomes


def _apply_merge(
    op: Op, paths: CohortPaths, manifest: Manifest, prior: Optional[Op], force: bool = False
) -> OpOutcome:
    """Apply a merge op, honoring divergence on re-merge (decision K).

    A canonical entry the user has edited/removed is left untouched (never
    re-added/overwritten) unless ``force`` re-asserts it; the recorded op carries
    the identity reverse needs. The per-dest merge op is *replaced* in the
    manifest, not appended.
    """
    plan = _plan_merge(op, prior, force)
    dest = Path(op.dest)
    _assert_dest_under_root(dest, paths.home)
    # `created` is sticky: if Cohort created the file at first install, that holds
    # across recompiles even though the file now exists.
    created = prior.created if prior is not None else plan["created"]
    if op.strategy == "block":
        if plan["changed"]:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(plan["new_text"], encoding="utf-8")
        recorded_op = Op(
            op=op.op, ide=op.ide, dest=op.dest, strategy="block",
            created=created, block_hash=plan["block_hash"], preserve=op.preserve,
        )
    else:  # json
        if plan["changed"]:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(merge.dumps_json(plan["new_obj"]), encoding="utf-8")
        recorded_op = Op(
            op=op.op, ide=op.ide, dest=op.dest, strategy="json",
            created=created, tags=plan["tags"], preserve=op.preserve,
        )
    # Replace any prior merge op for this dest so the manifest holds exactly one.
    manifest.ops = [o for o in manifest.ops if not (o.op == OpType.MERGE.value and o.dest == op.dest)]
    manifest.ops.append(recorded_op)
    manifest.persist(paths.manifest)
    status = "applied" if plan["changed"] else "skipped"
    return OpOutcome(op=recorded_op, status=status, diverged=plan["skipped"])


def _inject_backup(op: Op, paths: CohortPaths, manifest: Manifest, dest: Path) -> Op:
    _assert_dest_under_root(dest, paths.home)
    backup_dest = _backup_path(paths, manifest.install_id, dest)
    backup_dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(dest), str(backup_dest))
    backup_op = Op(op=OpType.BACKUP.value, ide=op.ide, dest=str(dest), backup=str(backup_dest))
    manifest.ops.append(backup_op)
    manifest.persist(paths.manifest)
    return backup_op


def _copy_atomic(src: Path, dest: Path) -> None:
    """Copy ``src`` to ``dest`` via a temp sibling + atomic renames (O1).

    Previously ``shutil.copytree``/``copy2`` wrote straight into ``dest``, and
    the manifest only recorded the op after the copy returned — an interrupt
    (Ctrl-C, disk-full) mid-copy left a partial ``dest`` with no manifest op,
    which the next run's ``classify`` sees as a foreign file (hash matches
    neither the source nor any recorded hash) and refuses the whole install as
    a CLOBBER, even without ``--force`` having ever displaced anything.

    Here the slow, interruptible work (building the new tree) happens at a
    temp sibling that is never visible at ``dest``. Swapping it into place is
    then two renames — metadata-only, not content copies, so they are
    effectively instant and atomic regardless of tree size:

    1. rename the old ``dest`` (if any) out of the way,
    2. rename the temp sibling into ``dest``.

    If interrupted anywhere before step 1, ``dest`` is untouched (still its
    prior valid state, or still absent). If interrupted between steps 1 and 2,
    ``dest`` is simply absent (not partial) — the next ``classify`` sees
    "doesn't exist" and returns APPLY, never CLOBBER. Once step 2 completes,
    ``dest`` already hashes equal to ``src``, so ``classify`` reports SATISFIED
    even if the manifest write that follows never happens.
    """
    tmp = dest.with_name(f".{dest.name}.cohort-tmp")
    if tmp.exists() or tmp.is_symlink():
        _remove_path(tmp)  # leftover from a prior interrupted attempt
    try:
        if src.is_dir():
            shutil.copytree(src, tmp, symlinks=True)
        else:
            shutil.copy2(src, tmp)
    except BaseException:
        if tmp.exists() or tmp.is_symlink():
            _remove_path(tmp)
        raise
    old: Optional[Path] = None
    if dest.exists() or dest.is_symlink():
        old = dest.with_name(f".{dest.name}.cohort-old")
        if old.exists() or old.is_symlink():
            _remove_path(old)
        os.replace(dest, old)
    os.replace(tmp, dest)
    if old is not None:
        _remove_path(old)  # best-effort cleanup; dest is already correct either way


def _place(op: Op, paths: CohortPaths, manifest: Manifest, recorded: dict[str, str]) -> OpOutcome:
    dest = Path(op.dest)
    _assert_dest_under_root(dest, paths.home)
    if op.op == OpType.MKDIR.value:
        dest.mkdir()
        recorded_op = Op(op=op.op, ide=op.ide, dest=op.dest, created=True)
    elif op.op == OpType.LINK.value:
        if dest.is_symlink() or dest.exists():
            _remove_path(dest)  # re-point our own (possibly dangling/stale) link in place
        os.symlink(op.src, dest)
        # Keep exactly one LINK op per dest so a re-point doesn't accumulate stale
        # entries (mirrors the MERGE dedup); the dest string is byte-identical between
        # plan and manifest, which is what _recorded_links keys on.
        manifest.ops = [o for o in manifest.ops if not (o.op == OpType.LINK.value and o.dest == op.dest)]
        recorded_op = Op(op=op.op, ide=op.ide, dest=op.dest, src=op.src)
    elif op.op == OpType.COPY.value:
        src = Path(op.src or "")
        _copy_atomic(src, dest)
        recorded_op = Op(op=op.op, ide=op.ide, dest=op.dest, src=op.src, tree_hash=path_hash(dest))
        recorded[op.dest] = recorded_op.tree_hash
    elif op.op == OpType.SCAFFOLD.value:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(Path(op.src).read_bytes())
        recorded_op = Op(
            op=op.op, ide=op.ide, dest=op.dest, created=True, preserve=bool(op.preserve)
        )
    else:
        raise ValueError(f"unknown op type: {op.op!r}")
    manifest.ops.append(recorded_op)
    manifest.persist(paths.manifest)
    return OpOutcome(op=recorded_op, status="applied")


# --- Reverse ----------------------------------------------------------------


@dataclass
class ReverseResult:
    outcomes: list[OpOutcome] = field(default_factory=list)
    skipped: int = 0  # diverged/occupied dests left untouched (ownership check)

    @property
    def removed(self) -> int:
        return sum(1 for o in self.outcomes if o.status == "removed")

    @property
    def restored(self) -> int:
        return sum(1 for o in self.outcomes if o.status == "restored")

    @property
    def dirs_removed(self) -> int:
        return sum(1 for o in self.outcomes if o.status == "dir_removed")


def _reverse_place_ops(
    ops: list[Op], result: ReverseResult, paths: CohortPaths, purge: bool = False
) -> None:
    """Reverse non-mkdir ops LIFO, verifying Cohort ownership before removing.

    ``preserve: true`` ops (team-owned scaffolded content) are skipped unless
    ``purge`` — non-purge deinit never removes ``project_context.md`` etc.

    Every ``dest`` is checked against the declared install root (``paths.home``)
    before any unlink/write below (#276) — an ancestor symlink refuses the op
    on reverse exactly as it does on apply, rather than only guarding the
    forward direction.

    Every recorded backup path must resolve inside ``paths.backups`` (M8), checked up
    front by :func:`assert_backup_ops_contained` before anything is reversed.
    """
    assert_backup_ops_contained(ops, paths)
    for op in reversed(ops):
        if op.op == OpType.MKDIR.value:
            continue
        if op.preserve and not purge:
            result.skipped += 1
            continue
        dest = Path(op.dest)
        _assert_dest_under_root(dest, paths.home)
        if op.op == OpType.SCAFFOLD.value:
            if dest.exists() and not dest.is_dir():
                dest.unlink()
                result.outcomes.append(OpOutcome(op=op, status="removed"))
            continue
        if op.op == OpType.LINK.value:
            # Remove our link only if it still points at our recorded target — live
            # or dangling (e.g. the source moved). ``_symlink_points_to`` compares
            # the readlink target string, not whether it resolves, so a dangling
            # link we recorded is ours to clean up, never left to leak. A link the
            # user re-pointed elsewhere is foreign and must be skipped even while
            # dangling — its *current* target being temporarily unavailable is not
            # our target going away, and deleting it would destroy the user's own
            # re-point, not ours.
            if _symlink_points_to(dest, op.src or ""):
                dest.unlink()
                result.outcomes.append(OpOutcome(op=op, status="removed"))
            else:
                result.skipped += 1
        elif op.op == OpType.COPY.value:
            if (
                not dest.is_symlink()
                and dest.exists()
                and op.tree_hash is not None
                and path_hash(dest) == op.tree_hash
            ):
                _remove_path(dest)
                result.outcomes.append(OpOutcome(op=op, status="removed"))
            else:
                result.skipped += 1
        elif op.op == OpType.BACKUP.value:
            _restore_backup(op, dest, result)
        elif op.op == OpType.MERGE.value:
            _reverse_merge(op, dest, result)


def _backup_alongside(dest: Path) -> Path:
    """Snapshot ``dest``'s current bytes to a sibling ``<name>.bak`` before a
    merge-reverse rewrites or removes it (O2-backup), so a bad block/entry
    removal is recoverable — mirroring the recoverability CLOBBER's apply-time
    backup gives, without reusing ``backups/<install_id>/``: ``reverse_full``
    deletes that whole tree moments later as part of full-uninstall cleanup,
    which would destroy a backup stored there before the user ever saw it.
    Overwrites any stale ``.bak`` left by a prior reverse attempt."""
    backup = dest.with_name(dest.name + ".bak")
    shutil.copy2(dest, backup)
    return backup


def _reverse_merge(op: Op, dest: Path, result: ReverseResult) -> None:
    """Remove Cohort's block / tagged entries, verifying ownership first (B).

    Backs up ``dest`` (see ``_backup_alongside``) before any rewrite/removal.
    """
    if not dest.exists():
        result.skipped += 1
        return
    if op.strategy == "block":
        text = dest.read_text(encoding="utf-8")
        inner = merge.extract_block(text)
        if inner is None or merge.block_hash(inner) != op.block_hash:
            result.skipped += 1  # block gone or user edited inside it
            return
        new_text = merge.remove_block(text)
        if op.created and new_text.strip() == "":
            # Delete-if-only-ours ([L]): the file was purely Cohort's content, so
            # there is nothing of the user's to recover — unlink cleanly, no .bak
            # (a sidecar here would survive `deinit --purge` and litter the dir).
            dest.unlink()
        else:
            _backup_alongside(dest)  # user content survives the rewrite — snapshot it
            dest.write_text(new_text, encoding="utf-8")
        result.outcomes.append(OpOutcome(op=op, status="removed"))
    else:  # json
        existing = _load_json(dest)
        new_obj, removed, skipped = merge.remove_tagged(existing, op.tags or [])
        result.skipped += skipped
        if removed:
            if op.created and not new_obj:
                dest.unlink()  # purely ours → no backup (see block branch)
            else:
                _backup_alongside(dest)
                dest.write_text(merge.dumps_json(new_obj), encoding="utf-8")
            result.outcomes.append(OpOutcome(op=op, status="removed"))


def _restore_backup(op: Op, dest: Path, result: ReverseResult) -> None:
    if dest.exists() or dest.is_symlink():
        result.skipped += 1  # occupied → never overwrite (B)
        return
    backup = Path(op.backup or "")
    if backup.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(backup), str(dest))
        result.outcomes.append(OpOutcome(op=op, status="restored"))
    else:
        result.skipped += 1


def _reverse_created_dirs(
    ops: list[Op], result: ReverseResult, paths: CohortPaths, purge: bool = False
) -> None:
    """rmdir created dirs LIFO, only if empty (never remove a pre-existing dir).

    Guarded against an ancestor symlink (#276) the same way as
    ``_reverse_place_ops``: a directory's resolved parent must stay under the
    declared install root before it is rmdir'd.
    """
    for op in reversed(ops):
        if op.op != OpType.MKDIR.value or not op.created:
            continue
        if op.preserve and not purge:
            continue  # team-owned dir (e.g. sessions/) — keep on non-purge deinit
        d = Path(op.dest)
        _assert_dest_under_root(d, paths.home)
        if d.is_dir() and not d.is_symlink() and not any(d.iterdir()):
            d.rmdir()
            result.outcomes.append(OpOutcome(op=op, status="dir_removed"))
        else:
            result.skipped += 1


def reverse_full(manifest: Manifest, paths: CohortPaths, purge: bool = False) -> ReverseResult:
    """Reverse an entire install and tear down the non-op artifacts (A).

    Order: LIFO-reverse link/copy/backup/merge/scaffold ops → delete backups/<id>/
    → delete the manifest → rmtree staging → rmdir-if-empty the created dirs and the
    home. ``preserve: true`` ops are skipped unless ``purge`` (P4 deinit): non-purge
    keeps team-owned content, so the home is not swept while content remains.

    The ``backups/<install_id>`` target is validated first (a bare slug that resolves inside
    ``paths.backups``), so a hostile manifest is refused before anything is reversed (M8).
    """
    backups_dir = backups_dir_for(paths, manifest.install_id)  # refuse before any mutation
    result = ReverseResult()
    _reverse_place_ops(manifest.ops, result, paths, purge)

    if backups_dir.exists():
        shutil.rmtree(backups_dir)
    if paths.backups.exists() and not any(paths.backups.iterdir()):
        paths.backups.rmdir()
    if paths.manifest.exists():
        paths.manifest.unlink()
    # The last-known-good copy persist() keeps beside the manifest is derived state, so a
    # bare uninstall must take it too — otherwise it strands a lone file and ~/.cohort
    # never becomes empty.
    manifest_backup = paths.manifest.with_suffix(".json.bak")
    if manifest_backup.exists():
        manifest_backup.unlink()
    # Derived staging is a non-op artifact (written by compile, not a recorded
    # mkdir), so it is torn down here so bare uninstall leaves no ~/.cohort.
    if paths.compiled.exists():
        shutil.rmtree(paths.compiled)

    _reverse_created_dirs(manifest.ops, result, paths, purge)
    # Safety sweep: compile pre-creates ~/.cohort (via the staging dir) before
    # install records its mkdir, so the home may not be a recorded created dir.
    # It is unambiguously Cohort's namespace — rmdir it (and state/) if now empty.
    _sweep_empty_dir(paths.state, result)
    _sweep_empty_dir(paths.cohort_home, result)
    return result


def _sweep_empty_dir(d: Path, result: ReverseResult) -> None:
    if d.is_dir() and not d.is_symlink() and not any(d.iterdir()):
        d.rmdir()
        result.outcomes.append(
            OpOutcome(op=Op(OpType.MKDIR.value, "global", str(d), created=True), status="dir_removed")
        )


def reverse_slice(manifest: Manifest, paths: CohortPaths, ide: str) -> ReverseResult:
    """Reverse only one IDE's ops; never touch the shared global home (S4).

    Updates the manifest (drops the IDE and its ops) and persists it.
    """
    result = ReverseResult()
    if ide not in manifest.ides:
        return result  # unrecorded IDE → no-op
    ide_ops = [o for o in manifest.ops if o.ide == ide]
    _reverse_place_ops(ide_ops, result, paths)
    _reverse_created_dirs(ide_ops, result, paths)
    manifest.ides.remove(ide)
    manifest.ops = [o for o in manifest.ops if o.ide != ide]
    manifest.persist(paths.manifest)
    return result
