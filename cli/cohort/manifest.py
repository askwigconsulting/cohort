"""The install manifest — the source of truth a reverse replays.

Persisted incrementally and fsync'd after every applied op (P1-T1 C), so a
crashed or partially-applied install is still fully reversible.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from .filelock import file_lock
from .install_model import Op


def new_install_id() -> str:
    """Generate a fresh install id (patchable in tests for determinism)."""
    return uuid.uuid4().hex[:12]


# A bare slug: what :func:`new_install_id` emits (12 hex chars) plus the hyphen and underscore
# the hand-written ids in older manifests and tests use. No separator, dot, colon or NUL can
# appear, so the id can never be absolute, drive-qualified, UNC, or climb out with ``..``.
_INSTALL_ID_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


class InvalidInstallIdError(ValueError):
    """An ``install_id`` is not a bare slug, so it cannot safely name a directory.

    The id is joined onto ``state/backups`` and the result is ``rmtree``'d on a full
    reverse. ``Path`` joining lets an absolute id replace the base entirely and ``..`` climb
    out of it, so an id read from a manifest a hostile repository committed could point a
    delete at any directory the user owns (audit r6, M8 / #320).
    """


def validate_install_id(install_id: object) -> str:
    """Return ``install_id`` unchanged if it is a bare slug, else raise.

    Raises:
        InvalidInstallIdError: not a string, empty, longer than 64 characters, or containing
            anything but ``[A-Za-z0-9_-]`` (so no path separator, ``.``, ``:`` or NUL).
    """
    if not isinstance(install_id, str) or _INSTALL_ID_SLUG.fullmatch(install_id) is None:
        raise InvalidInstallIdError(
            f"install_id {install_id!r} is not a bare slug (1-64 characters of "
            f"letters, digits, '-' and '_')"
        )
    return install_id


def now_iso() -> str:
    """Current UTC timestamp in ISO-8601 (patchable in tests)."""
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Manifest:
    """Records an install: identity, mode, selected IDEs, and applied ops.

    ``mode`` is informational (the most-recent install's mode); per-op ``op``
    type governs reversal, never ``mode`` (decision S2).
    """

    install_id: str
    created_at: str
    mode: str
    ides: list[str] = field(default_factory=list)
    ops: list[Op] = field(default_factory=list)
    roster: Optional[list[str]] = None  # tailored agent subset; None = full roster

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "install_id": self.install_id,
            "created_at": self.created_at,
            "mode": self.mode,
            "ides": list(self.ides),
            "ops": [op.to_dict() for op in self.ops],
        }
        if self.roster is not None:
            out["roster"] = list(self.roster)
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Manifest":
        roster = data.get("roster")
        return cls(
            install_id=validate_install_id(data["install_id"]),
            created_at=data["created_at"],
            mode=data.get("mode", "link"),
            ides=list(data.get("ides", [])),
            ops=[Op.from_dict(o) for o in data.get("ops", [])],
            roster=list(roster) if roster is not None else None,
        )

    def persist(self, path: Path) -> None:
        """Atomically write the manifest and fsync it (and its directory).

        Skips silently if the parent ``state/`` dir does not exist yet — during
        apply the first mkdir ops create it, after which every op flushes.
        """
        if not path.parent.exists():
            return
        # Keep the last known-good manifest beside the live one. `os.replace` already
        # rules out a torn write, but it cannot help with schema drift, a hand-edit, or
        # filesystem damage — and this file is what a `reverse` replays, so losing it
        # strands every placed artifact with no record of what to undo (audit r3, H3).
        # Best-effort: a failed backup must never block the write it protects.
        if path.exists():
            try:
                shutil.copy2(path, path.with_suffix(".json.bak"))
            except OSError:
                pass
        tmp = path.with_suffix(".json.tmp")
        payload = json.dumps(self.to_dict(), indent=2)
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        # Directory fsync is a POSIX durability step; it's a no-op concept on
        # Windows (os.open on a directory fails there), so skip it on nt.
        if os.name != "nt":
            dir_fd = os.open(str(path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)


class ManifestCorruptError(Exception):
    """The manifest exists but cannot be parsed. Callers must fail closed.

    Deliberately distinct from "absent" (which is a legitimate state — nothing installed
    yet, and :func:`load_manifest` returns None for it). A manifest that exists but is
    unreadable means Cohort no longer knows what it placed, so guessing is the one thing
    it must not do: a wrong guess writes or reverses the wrong files.
    """


def load_manifest(path: Path) -> Optional[Manifest]:
    """Load a manifest from ``path``, or None if it does not exist.

    Raises:
        ManifestCorruptError: the file exists but is not a readable manifest — invalid
            JSON, truncated, or missing required keys. Previously this surfaced as a raw
            ``JSONDecodeError``/``KeyError`` traceback out of whichever command happened
            to touch it (audit r3, H3); it is now a typed, fail-closed error that names
            the file and the recovery, including the ``.json.bak`` written beside it. Also
            raised, with its own message, when ``install_id`` is not a bare slug — a manifest
            Cohort never wrote must not pick which directory a reverse deletes (audit r6, M8).
    """
    if not path.exists():
        return None
    try:
        return Manifest.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except InvalidInstallIdError as exc:
        raise ManifestCorruptError(
            f"{path} has an unsafe install_id: {exc}. Cohort never writes one, so the file "
            f"was edited or did not come from a local `cohort init` — if it is tracked in "
            f"git (`git ls-files .cohort/state`) it arrived with the repository. Cohort "
            f"refuses to read it rather than risk deleting the wrong directory; inspect it "
            f"and remove it by hand, then re-run `cohort init`."
        ) from exc
    except (ValueError, KeyError, TypeError, OSError, UnicodeDecodeError) as exc:
        backup = path.with_suffix(".json.bak")
        recovery = (
            f"a previous version is at {backup}, so `cp {backup} {path}` may restore it"
            if backup.exists()
            else "no .json.bak was found beside it"
        )
        raise ManifestCorruptError(
            f"{path} exists but could not be read as a manifest "
            f"({type(exc).__name__}). Cohort will not guess what it placed, so this "
            f"refuses rather than risk writing or reversing the wrong files. "
            f"Recovery: {recovery}; otherwise re-run `cohort init --force` to rebuild "
            f"the install record."
        ) from exc


@contextmanager
def manifest_lock(manifest_path: Path) -> Iterator[None]:
    """Serialize a ``load_manifest`` → mutate → :meth:`Manifest.persist` cycle on
    the manifest at ``manifest_path`` across concurrent ``cohort`` processes.

    ``persist`` writes atomically (tmp + ``os.replace``), so a concurrent write
    can never *corrupt* the file — but two processes that each load, mutate, and
    persist can still lose one update (last writer wins). This lock closes that
    window. It wraps the *whole* cycle, so ``persist`` itself must not also
    acquire it (the lock is not reentrant); callers hold this around the read and
    the write together.

    The manifest's parent (``state/``) must already exist, so this guards
    *post-install* read-modify-writes (recompile, context refresh) — where
    concurrent writers actually meet. The initial ``cohort init`` creates
    ``state/`` mid-apply and is a single bootstrap step, so it is not wrapped
    here; the registry write it performs is serialized by its own lock.
    """
    with file_lock(manifest_path):
        yield
