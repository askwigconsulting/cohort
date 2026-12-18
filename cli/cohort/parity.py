"""Parity check (P7-T3) — coverage, not byte-diff.

Parity is defined at the IR level (robust to structurally different IDEs): for
each canonical kind with artifacts targeting an IDE, that kind must either be
**rendered** by the IDE's renderer or be a **declared gap** in
``adapters/<ide>/parity-gaps.toml``. The check fails on an **undeclared** gap
(accidental loss) and on a **stale** declaration (a gapped kind the renderer now
renders). Claude is the reference coverage set, never a byte comparator.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .ir import IRArtifact, build_ir
from .loader import load_artifact
from .schema import discover_artifacts, validate_frontmatter

# kinds that have no IDE target by design (project-scope context layer, Phase 4)
_NON_IDE_KINDS = frozenset({"context"})


def adapters_dir() -> Path:
    """Where per-IDE parity-gaps.toml live (source tree, git-tracked, reviewed)."""
    import os

    override = os.environ.get("COHORT_ADAPTERS_DIR")
    return Path(override) if override else Path(__file__).resolve().parents[2] / "adapters"


# ``[[gaps]]`` with optional spaces inside the brackets (a comment is cut off before it).
_GAPS_HEADER_RE = re.compile(r"\[\[[ \t]*gaps[ \t]*\]\]")


def _parse_gaps_toml_minimal(text: str) -> list[dict[str, str]]:
    """A minimal ``[[gaps]]`` array-of-tables reader for Python 3.10 (no
    ``tomllib``). Understands exactly the repeated ``[[gaps]]`` block +
    quoted ``key = "value"`` shape ``parity-gaps.toml`` files use. Never a
    general TOML parser — the caller treats any surprise as fail-safe (no
    declared gaps), and this is deliberately a *different* minimal parser
    from ``project.py``'s (that one only handles flat ``[table]`` sections,
    not repeated ``[[array]]`` tables, and would silently misparse this
    file's shape)."""
    gaps: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith("["):
            # Any other header ends the gap before it: its keys are not that gap's.
            current = None
            if _GAPS_HEADER_RE.fullmatch(line):
                current = {}
                gaps.append(current)
            continue
        if current is None:
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        value = value.strip()
        if value.startswith('"') and value.endswith('"'):
            value = value[1:-1]
        current[key.strip()] = value
    return gaps


def load_gaps(ide: str) -> dict[str, str]:
    """Declared {kind: reason} gaps for an IDE (empty if no file). Uses
    ``tomllib`` where available (3.11+); on 3.10 a minimal fallback parser
    reads the ``[[gaps]]`` array-of-tables shape these files use."""
    path = adapters_dir() / ide / "parity-gaps.toml"
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8")
    try:
        import tomllib
    except ModuleNotFoundError:  # Python 3.10
        try:
            gaps = _parse_gaps_toml_minimal(text)
        except Exception:  # noqa: BLE001 - malformed file, fail safe to no gaps
            gaps = []
        return {g["kind"]: g.get("reason", "") for g in gaps if "kind" in g}
    data = tomllib.loads(text)
    return {g["kind"]: g.get("reason", "") for g in data.get("gaps", [])}


@dataclass
class ParityResult:
    ide: str
    covered: set = field(default_factory=set)
    declared_gaps: dict = field(default_factory=dict)
    undeclared: set = field(default_factory=set)  # kinds present but neither rendered nor declared
    stale: set = field(default_factory=set)  # declared gaps the renderer actually renders

    @property
    def ok(self) -> bool:
        return not self.undeclared and not self.stale

    def to_dict(self) -> dict:
        return {
            "ide": self.ide,
            "ok": self.ok,
            "covered": sorted(self.covered),
            "declared_gaps": self.declared_gaps,
            "undeclared": sorted(self.undeclared),
            "stale": sorted(self.stale),
        }


def load_canonical_irs(source: Path) -> list[IRArtifact]:
    """Every valid canonical artifact as an IR, parsed once.

    The IDE-independent half of :func:`check_parity`: discovery, load, validation and
    IR build depend only on ``source``, while the ``targets_ide``/kind filtering below
    is the only per-IDE part. A caller checking several IDEs (the dashboard's
    per-poll aggregate) does this once and hands the result to each check instead of
    re-reading all of ``canonical/`` per IDE. Artifacts that fail to load or validate
    are skipped, exactly as the per-IDE check skipped them."""
    irs: list[IRArtifact] = []
    for p in discover_artifacts(source / "canonical"):
        loaded = load_artifact(p)
        if loaded.load_error is not None:
            continue
        if validate_frontmatter(loaded.frontmatter, p.stem):
            continue
        irs.append(build_ir(loaded.frontmatter, loaded.body, p))
    return irs


def check_parity(
    source: Path, ide: str, renderers: dict, *, irs: list[IRArtifact] | None = None
) -> ParityResult:
    """Coverage parity for one IDE against the canonical IR set.

    ``irs`` supplies an already-parsed canonical set (from :func:`load_canonical_irs`)
    so a multi-IDE caller pays one parse instead of one per IDE; omitted, the set is
    parsed here and the call is self-contained as before."""
    renderer = renderers[ide]
    supported = set(renderer.supported_kinds)
    gaps = load_gaps(ide)

    if irs is None:
        irs = load_canonical_irs(source)
    kinds_present = {
        ir.kind for ir in irs if ir.targets_ide(ide) and ir.kind not in _NON_IDE_KINDS
    }

    covered = {k for k in kinds_present if k in supported}
    undeclared = {k for k in kinds_present if k not in supported and k not in gaps}
    stale = {k for k in gaps if k in supported}  # declared gap that actually renders now
    return ParityResult(
        ide=ide, covered=covered, declared_gaps=gaps, undeclared=undeclared, stale=stale
    )
