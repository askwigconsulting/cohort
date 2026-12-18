"""The ``cohort`` Typer application: ``validate``, ``install``, ``uninstall``.

Commands map domain exceptions to the exit triad (0 success · 1 refused/failed ·
2 usage) and reuse the Phase 0 structured-log format.
"""

from __future__ import annotations

import sys


def _force_utf8_io() -> None:
    """Force UTF-8 on stdout/stderr so Cohort's Unicode output (→, …, —) never
    crashes on a legacy Windows console (whose default cp1252 can't encode it).

    Must run before `typer`/`rich` are imported: Rich's Console inspects the
    stream's encoding/terminal capabilities at construction time (which for
    Typer's app-level Console happens at import time, not at command-run
    time), so reconfiguring the stream later — even "early" in a command
    callback or entry point — is too late to change what Rich already
    decided. No-op where the stream can't be reconfigured (e.g. a
    pytest-captured stream).
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="backslashreplace")
            except (ValueError, OSError):
                pass


_force_utf8_io()

import json as _json
import math
import os
import re
import time
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn, Optional

import typer

# Import policy (#295). Every `cohort` hook process pays this module's import cost
# before it runs a line of code, and `~/.claude/settings.json` wires six of them —
# five on SessionStart, `working-capture` on every Stop. So the modules only a
# handful of commands ever touch (`compile`, `install`, `update`, `improve`,
# `dashboard`, `adopt`, `trial`, and their proxies `office_setup`, `roster`,
# `specialists`) are imported inside the command bodies that use them, not here.
# What stays module-level: every name bound before a command runs — the ones the
# suite patches on this module (`find_repo_root`, `engine_xai`), anything an
# `except` clause could reach at module scope, and anything read at decoration
# time (`distill.DEFAULT_DAYS` is a Typer option default, so it must exist when
# the decorator runs). `tests/test_import_time.py` pins both halves.
from . import __version__
from . import report as report_mod
from .executor import BackupEscapesRoot, ClobberRefused
from .install_model import CohortPaths, resolve_mode
from .lint import run_lint
from .logconf import emit_log
from .manifest import ManifestCorruptError
from .project import (
    do_context_refresh,
    do_deinit,
    do_init,
    do_snapshot,
    find_repo_root,
    list_projects,
    session_capture,
    session_recall,
    working_capture,
    working_memory_review,
    working_note,
    staleness_check,
)
from .reports import do_report
from .distill import DEFAULT_DAYS
from .schema import TreeResult, validate_tree
from .source import SourceUnresolved, resolve_source
from .status import do_status
from .engines import ENGINES, UnknownEngineError, describe_registered_engines, get_engine
from .engines import xai as engine_xai
from . import quarantine as _quarantine_help

if TYPE_CHECKING:  # annotation-only; PEP 563 keeps these out of the runtime tree
    from .compile import CompileResult
    from .install import InstallReport, UninstallReport
    from .update import UpdateResult

# Rich's help/error panels draw box-drawing glyphs (a bordered Panel) even
# under NO_COLOR: Typer's own color/markup honor it, but the Panel border
# shape doesn't — rich_utils._print_options_panel/_print_commands_panel
# build that Panel() with no `box=` kwarg, so there is no public knob to
# swap it for rich.box.ASCII without reaching into Typer's internals. The
# documented, non-monkeypatching way to silence the glyphs is to turn Rich
# rendering off outright: rich_markup_mode=None makes Typer's format_help()
# fall back to Click's plain formatter (no glyphs, no color), while a bare
# "rich" (the default when Rich is installed) leaves normal output unchanged.
_RICH_MARKUP_MODE = (
    None if ("NO_COLOR" in os.environ or os.environ.get("TERM", "") == "dumb") else "rich"
)

app = typer.Typer(
    add_completion=False,
    help="Cohort — portable, multi-IDE agentic office harness.",
    no_args_is_help=True,
    rich_markup_mode=_RICH_MARKUP_MODE,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


# NEL + U+2028/U+2029 included alongside ASCII controls (matches roster.py).
_UNTRUSTED_CONTROL = re.compile("[\x00-\x1f\x7f\x85\u2028\u2029]")


def _escape_untrusted(text: str) -> str:
    """Escape control characters in untrusted text (e.g. filenames) before it
    reaches the terminal, so a crafted name can't overwrite or forge output."""
    return _UNTRUSTED_CONTROL.sub(lambda m: repr(m.group())[1:-1], text)


def _global_dry_run(ctx: typer.Context) -> bool:
    """The app-level ``--dry-run`` stored by :func:`main`; False when absent."""
    return bool((ctx.obj or {}).get("dry_run", False))


def _refuse_dry_run(command: str, why: str) -> None:
    """Exit 2 for a command that cannot preview itself under the global ``--dry-run``.

    A command that has no meaningful preview must say so rather than silently proceed —
    the flag's whole promise is "nothing changes" (#267).
    """
    typer.echo(
        f"error: {command} does not support --dry-run ({why}); nothing was done", err=True
    )
    raise typer.Exit(code=2)


@app.callback()
def main(
    ctx: typer.Context,
    version: bool = typer.Option(
        False, "--version", help="Show the Cohort version and exit.",
        is_eager=True, callback=_version_callback,
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Print the file operations a command would perform without making changes.",
    ),
) -> None:
    """Global options shared by every command."""
    ctx.obj = {"dry_run": dry_run}


# --- validate (Phase 0) -----------------------------------------------------


def _print_validate_human(tree: TreeResult) -> None:
    for r in tree.results:
        if r.status == "pass":
            typer.echo(f"OK {r.path}")
        else:
            typer.echo(f"FAIL {r.path}")
            for err in r.errors:
                field = f" field={err.field}" if err.field else ""
                typer.echo(f"  {err.code}{field}: {err.message}")
    s = tree.summary
    typer.echo(f"{s['valid']} valid, {s['invalid']} invalid")


def _report_gates():
    """Local import to match how every other command in this module reaches the gates."""
    from .engines import gates as engine_gates

    return engine_gates


@app.command()
def report(
    ctx: typer.Context,
    title: Optional[str] = typer.Option(None, "--title", help="One-line summary."),
    body_file: Optional[Path] = typer.Option(
        None, "--body-file",
        help="Read the report body from a file (never a shell argument: report text quotes "
             "code, config and output).",
    ),
    from_feedback: Optional[Path] = typer.Option(
        None, "--from-feedback",
        help="File an existing `cohort feedback` entry instead of retyping it.",
    ),
    repo: str = typer.Option(
        report_mod.DEFAULT_UPSTREAM, "--repo", help="Target repo (OWNER/NAME)."
    ),
    no_environment: bool = typer.Option(
        False, "--no-environment", help="Omit the version/OS block."
    ),
    yes: bool = typer.Option(
        False, "--yes", help="Skip the confirmation prompt (for scripted filing)."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """File a ticket upstream about Cohort itself — a bug, a friction, a proposal.

    `feedback` records what you noticed locally; this is how it reaches someone who can act
    on it. Anyone may file; only maintainers integrate, which is what makes an issue the
    right shape for this.

    Filing is egress and effectively irreversible, so the body is secret-scanned, shown, and
    confirmed before anything is sent.
    """
    if from_feedback is None and body_file is None:
        typer.echo("error: give --body-file or --from-feedback", err=True)
        raise typer.Exit(code=2)
    try:
        if from_feedback is not None:
            derived_title, body = report_mod.read_feedback_entry(from_feedback)
            title = title or derived_title
        else:
            body = body_file.read_text(encoding="utf-8")
        if not title:
            typer.echo("error: --title is required with --body-file", err=True)
            raise typer.Exit(code=2)
        draft = report_mod.build_draft(
            title=title, body=body, cohort_version=__version__, repo=repo,
            include_environment=not no_environment,
        )
    except report_mod.ReportError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    except _report_gates().SecretFoundError as exc:
        typer.echo(
            f"error: {exc}\nNothing was filed. A report is public the moment it exists, so "
            "credential-shaped content is refused here exactly as it is for any other egress.",
            err=True,
        )
        raise typer.Exit(code=1)

    if _global_dry_run(ctx):
        # The draft is built and gated above; under --dry-run stop here, before `gh` is
        # so much as probed — filing is the outward, irreversible step being previewed.
        if json_output:
            typer.echo(_json.dumps(
                {"action": "report", "dry_run": True, "repo": draft.repo,
                 "title": draft.title, "preview": draft.preview}, indent=2,
            ))
        else:
            typer.echo(draft.preview)
            typer.echo("")
            typer.echo(
                f"(dry-run) not filed — would open a public issue on {draft.repo} via gh "
                "after confirmation; nothing was sent.",
                err=True,
            )
        raise typer.Exit(code=0)

    gh = report_mod.gh_available()
    if gh is None:
        typer.echo(
            "gh is not installed or not authenticated, so this cannot be filed for you.\n"
            "The report is below — paste it at "
            f"https://github.com/{draft.repo}/issues/new\n",
            err=True,
        )
        typer.echo(draft.preview)
        raise typer.Exit(code=1)

    if not yes:
        typer.echo(draft.preview)
        typer.echo("")
        if not typer.confirm(f"File this as a public issue on {draft.repo}?", default=False):
            typer.echo("Not filed.", err=True)
            raise typer.Exit(code=1)
    try:
        url = report_mod.file_issue(draft, gh=gh)
    except report_mod.ReportError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)

    if json_output:
        typer.echo(_json.dumps({"action": "report", "repo": draft.repo, "url": url}, indent=2))
    else:
        typer.echo(f"Filed: {url}")
    raise typer.Exit(code=0)


@app.command()
def gc(
    ctx: typer.Context,
    days: float = typer.Option(
        7.0, "--days",
        help="Ignore artifacts younger than this. Recent ones are usually still wanted.",
    ),
    keep_transcripts: int = typer.Option(
        50, "--keep-transcripts", min=0,
        help="Always retain this many newest engine transcripts, whatever their age.",
    ),
    all_projects: bool = typer.Option(
        False, "--all-projects",
        help="Sweep every repo in Cohort's registry, not just this one.",
    ),
    include_live: bool = typer.Option(
        False, "--include-live",
        help="Also remove worktrees git still resolves — a diff someone may be reviewing.",
    ),
    scan_deadline: float = typer.Option(
        # Matches `cohort.gc.DEFAULT_SCAN_DEADLINE_SECONDS`. Not imported from `cohort.gc`
        # directly: that module is deferred out of this file's import tree (see
        # tests/test_import_time.py), and a Typer option default is read at decoration
        # time, before the command body's lazy import runs. Kept in sync by
        # test_scan_deadline_default_matches_the_gc_module_default.
        30.0, "--scan-deadline",
        help=(
            "Wall-clock budget in seconds for the scan half of gc (default: 30s). Must be "
            "a finite number > 0. There is deliberately no way to disable the budget from "
            "the CLI — gc.scan() itself accepts an unbounded scan, but this command may run "
            "unattended from a hook or cron, and an unbounded scan there could hang rather "
            "than fail loudly."
        ),
    ),
    apply_: bool = typer.Option(
        False, "--apply", help="Actually remove. Without this, nothing is deleted."
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Reclaim what Cohort left behind: stale proposal worktrees and old transcripts.

    Reports by default and removes only with --apply, because reclaiming is deletion.
    A doer or ratchet run deliberately keeps its worktree so a human can review the diff,
    and nothing ever collected them: 1,592 accumulated over nine days on the author's
    machine and exhausted the temp quota.
    """
    from . import gc as gc_mod
    from .project import find_repo_root

    if not math.isfinite(scan_deadline) or scan_deadline <= 0:
        typer.echo(
            f"error: --scan-deadline must be a finite number > 0 (got {scan_deadline!r})",
            err=True,
        )
        raise typer.Exit(code=2)
    if apply_ and _global_dry_run(ctx):
        typer.echo("(dry-run) --apply disarmed: reporting only, nothing is deleted", err=True)
        apply_ = False
    repo_root = find_repo_root(Path.cwd())
    report = gc_mod.scan(
        repo_root=repo_root,
        all_projects_home=Path.home() if all_projects else None,
        min_age_days=days, keep_transcripts=keep_transcripts,
        scan_deadline_seconds=scan_deadline,
    )
    if apply_:
        gc_mod.reclaim(report, include_live=include_live, repo_root=repo_root)

    safe = [i for i in report.items if i.safe_by_default]
    live = [i for i in report.items if not i.safe_by_default]
    # Report per kind. A single "live_worktrees" count lumped worktrees together with
    # working notes, which are withheld for an entirely different reason — so a reader saw
    # 25 unreclaimable worktrees where there were 9, and diagnosed a leak accordingly.
    # A number that is wrong in the direction of alarm is worse than no number.
    by_kind: dict[str, int] = {}
    for item in report.items:
        key = f"{item.kind}:{'reclaimable' if item.safe_by_default else 'withheld'}"
        by_kind[key] = by_kind.get(key, 0) + 1
    payload = {
        "action": "gc",
        "applied": apply_,
        "reclaimable": len(safe),
        "withheld": len(live),
        "withheld_worktrees": sum(
            1 for i in live if i.kind == "proposal-worktree"
        ),
        "withheld_working_notes": sum(1 for i in live if i.kind == "working-note"),
        "by_kind": by_kind,
        "bytes": report.reclaimable_bytes,
        "removed": [str(p) for p in report.removed],
        "unexamined": report.unexamined,
    }
    if json_output:
        typer.echo(_json.dumps(payload, indent=2))
        raise typer.Exit(code=0)

    if not report.items and not report.unexamined:
        typer.echo("Nothing to reclaim — no stale Cohort artifacts found.")
        raise typer.Exit(code=0)

    if report.items:
        mb = report.reclaimable_bytes / 1_000_000
        if apply_:
            typer.echo(f"Reclaimed {len(report.removed)} item(s), about {mb:.1f} MB.")
        else:
            typer.echo(
                f"Would reclaim {len(safe)} item(s), about {mb:.1f} MB. "
                "Nothing was deleted — re-run with --apply."
            )
        for item in safe[:10]:
            typer.echo(f"  {item.kind:18s} {item.state:5s} {item.age_days:5.1f}d  {item.path}")
        if len(safe) > 10:
            typer.echo(f"  … and {len(safe) - 10} more")
    notes = [i for i in live if i.kind == "working-note"]
    worktrees = [i for i in live if i.kind != "working-note"]
    if worktrees:
        typer.echo(
            f"\nSkipped {len(worktrees)} live worktree(s) — git still resolves them, so a "
            "diff may be under review. Use --include-live to remove those too."
        )
    if notes:
        typer.echo(
            f"\n{len(notes)} working note(s) are staged and unpromoted. These are never "
            "deleted automatically — an unpromoted note may be the only copy of context a "
            "session meant to keep. Promote or discard them from the session that owns them."
        )
    if report.unexamined:
        typer.echo(
            f"\n{report.unexamined} candidate(s) were not examined within the "
            f"{scan_deadline:g}s scan budget — the report above may be incomplete. Re-run "
            "with a larger --scan-deadline to check them."
        )
    raise typer.Exit(code=0)


@app.command()
def validate(
    ctx: typer.Context,
    path: Path = typer.Argument(
        Path("./canonical"),
        help="Directory of canonical artifacts to validate (default: ./canonical).",
    ),
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON instead of human output."
    ),
) -> None:
    """Schema-validate every canonical artifact under PATH (exit 0/1/2)."""
    if not path.exists():
        typer.echo(f"error: path does not exist: {path}", err=True)
        raise typer.Exit(code=2)
    if not path.is_dir():
        typer.echo(f"error: path is not a directory: {path}", err=True)
        raise typer.Exit(code=2)

    start = time.perf_counter()
    tree = validate_tree(path)
    elapsed_ms = int((time.perf_counter() - start) * 1000)

    for r in tree.results:
        emit_log(
            component="validate",
            action="validate_artifact",
            scope=r.scope or "-",
            ide="-",
            artifact=r.name or r.path.name,
            status=r.status,
            duration_ms=elapsed_ms,
        )

    if json_output:
        typer.echo(_json.dumps(tree.to_dict(), indent=2))
    else:
        _print_validate_human(tree)
    raise typer.Exit(code=0 if tree.valid else 1)


@app.command()
def lint(
    json_output: bool = typer.Option(
        False, "--json", help="Emit machine-readable JSON instead of human output."
    ),
) -> None:
    """Check human-facing docs against the canonical filesystem (exit 0/1).

    Guards the drift the golden locks don't: counts stated in prose (e.g. an
    "N-agent roster" line) must match the real number of canonical artifacts.
    """
    repo_root = Path.cwd()
    findings = run_lint(repo_root)
    if json_output:
        typer.echo(
            _json.dumps(
                [{"file": f.file, "line": f.line, "message": f.message} for f in findings],
                indent=2,
            )
        )
    elif findings:
        for f in findings:
            typer.echo(f"{f.file}:{f.line}: {_escape_untrusted(f.message)}", err=True)
        typer.echo(f"lint: {len(findings)} doc-parity issue(s)", err=True)
    else:
        typer.echo("lint: docs match canonical (0 issues)")
    raise typer.Exit(code=1 if findings else 0)


@app.command()
def reference(
    ctx: typer.Context,
    source: Optional[str] = typer.Option(None, "--source", help="Cohort source root (default: auto-resolve)."),
) -> None:
    """Regenerate the quick-reference (docs/quick-reference.html + .pdf) from canonical.

    Run this after adding or renaming a command or skill; a parity test fails CI when the
    committed reference is missing one, so it stays current.
    """
    from . import reference as _ref

    if _global_dry_run(ctx):
        _refuse_dry_run(
            "reference", "it regenerates docs/quick-reference.html and .pdf in place"
        )
    source_path = resolve_source(source)
    html_path, pdf_path = _ref.write_reference(source_path, source_path / "docs")
    typer.echo(f"wrote {html_path}")
    if pdf_path is not None:
        typer.echo(f"wrote {pdf_path}")
    else:
        typer.echo(
            "note: no Chrome found — HTML written but PDF not rendered; install "
            "chromium/google-chrome and re-run to refresh the PDF.",
            err=True,
        )
    raise typer.Exit(code=0)


# --- install / uninstall (Phase 1) -----------------------------------------


def _log_records(component: str, action: str, records, elapsed_ms: int) -> None:
    for r in records:
        emit_log(
            component=component,
            action=action,
            scope="global",
            ide=r.op.ide,
            artifact=r.op.dest,
            status=r.status,
            duration_ms=elapsed_ms,
        )


def _print_install_human(report: InstallReport) -> None:
    for r in report.records:
        src = f" → {r.op.src}" if r.op.src else ""
        typer.echo(f"{r.status:>9}  {r.op.op} {r.op.dest}{src}")
    s = report.summary
    typer.echo(
        f"installed: {', '.join(report.ides) or '-'} · "
        f"applied: {s['applied']} · skipped: {s['skipped']} · backed_up: {s['backed_up']}"
    )


def _print_uninstall_human(report: UninstallReport) -> None:
    if report.nothing:
        typer.echo("nothing installed")
        return
    for r in report.records:
        typer.echo(f"{r.status:>11}  {r.op.op} {r.op.dest}")
    s = report.summary
    typer.echo(
        f"removed: {s['removed']} · restored: {s['restored']} · dirs_removed: {s['dirs_removed']}"
    )


@app.command()
def install(
    ctx: typer.Context,
    ide: Optional[str] = typer.Option(None, "--ide", help="claude,codex,cursor,copilot or all (codex/cursor/copilot experimental)."),
    copy: bool = typer.Option(False, "--copy", help="Materialize copies instead of symlinks."),
    force: bool = typer.Option(False, "--force", help="Back up and replace foreign files at a dest."),
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the plan; change nothing."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Install Cohort's global home and the selected IDE experiences."""
    from .install import CancelledSelection, UsageError, do_install, resolve_selection

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    try:
        selection = resolve_selection(ide)
        source_path = resolve_source(source)
    except CancelledSelection:
        typer.echo("cancelled")
        raise typer.Exit(code=0)
    except (UsageError, SourceUnresolved) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)

    mode = resolve_mode(copy)
    if mode == "copy" and not copy:
        typer.echo(
            "note: Windows detected — placing copies instead of symlinks "
            "(symlinks need Developer Mode/admin).",
            err=True,
        )
    start = time.perf_counter()
    try:
        report = do_install(
            home=Path.home(),
            selection=selection,
            mode=mode,
            force=force,
            source=source_path,
            dry_run=effective_dry_run,
        )
    except ClobberRefused as exc:
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        typer.echo(f"error: {exc}", err=True)
        typer.echo("re-run with --force to back up and replace them.", err=True)
        for c in exc.clobbers:
            emit_log(
                component="install",
                action="install",
                scope="global",
                ide=c.op.ide,
                artifact=c.op.dest,
                status="refused",
                duration_ms=elapsed_ms,
            )
        raise typer.Exit(code=1)

    elapsed_ms = int((time.perf_counter() - start) * 1000)
    _log_records("install", "install", report.records, elapsed_ms)
    if json_output:
        typer.echo(_json.dumps(report.to_dict(), indent=2))
    else:
        _print_install_human(report)
        _warn_divergence(report)
        if report.staging_missing:
            typer.echo(
                f"note: no compiled artifacts for {', '.join(report.staging_missing)}; "
                f"run `cohort recompile` to compile and place them.",
                err=True,
            )
    raise typer.Exit(code=0)


# --- compile / recompile (Phase 2) -----------------------------------------


def _print_compile_human(results: list[CompileResult]) -> None:
    for result in results:
        for sf in result.staged:
            typer.echo(f"  staged  {result.ide}/{sf.staged_rel}")
        typer.echo(f"compiled: {result.ide} · staged: {len(result.staged)}")
        if result.overridden:
            typer.echo(
                f"note: my office overrides: {', '.join(result.overridden)}", err=True
            )
        if result.scope_filtered:
            names = ", ".join(result.scope_filtered)
            typer.echo(
                f"note: not compiled at this tier (wrong scope): {names}. Move the "
                f"artifact to the other tier's canonical, or fix its `scope:`.",
                err=True,
            )


def _resolve_for_compile(ide: Optional[str], source: Optional[str]):
    """Shared selection + source resolution for compile/recompile."""
    from .install import resolve_selection

    selection = resolve_selection(ide)
    source_path = resolve_source(source)
    return selection, source_path


@app.command()
def compile(  # noqa: A001 - matches the user-facing command name
    ctx: typer.Context,
    ide: Optional[str] = typer.Option(None, "--ide", help="claude,codex,cursor,copilot or all (codex/cursor/copilot experimental)."),
    agents: Optional[str] = typer.Option(None, "--agents", help="Agent subset (comma-separated) or 'all'."),
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Render to memory; write no staging."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Render canonical artifacts into staging (no install)."""
    from .compile import CompileError, compile_ide, write_staging
    from .install import CancelledSelection, UsageError
    from .office_setup import SetupError, effective_roster

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    try:
        selection, source_path = _resolve_for_compile(ide, source)
        roster = effective_roster(Path.home(), agents, source_path)
    except CancelledSelection:
        typer.echo("cancelled")
        raise typer.Exit(code=0)
    except (UsageError, SourceUnresolved, SetupError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)

    if agents is not None:
        typer.echo(
            "note: `compile --agents` only shrinks staging; it is not persisted. Run "
            "`cohort recompile --agents ...` (or `cohort setup`) to place and remember a subset.",
            err=True,
        )
    paths = CohortPaths(Path.home())
    only = frozenset(roster) if roster is not None else None
    start = time.perf_counter()
    try:
        overlay = paths.my
        results = [
            compile_ide(source_path, i, scope="global", only_agents=only, overlay=overlay)
            for i in selection
        ]
    except CompileError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    if not effective_dry_run:
        for result in results:
            write_staging(paths, result)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    for result in results:
        emit_log(
            component="compile",
            action="compile",
            scope="global",
            ide=result.ide,
            artifact=str(paths.compiled_ide(result.ide)),
            status="dry-run" if effective_dry_run else "staged",
            duration_ms=elapsed_ms,
        )
    if json_output:
        typer.echo(_json.dumps([r.to_dict() for r in results], indent=2))
    else:
        _print_compile_human(results)
    raise typer.Exit(code=0)


def _project_root_or_exit(command: str) -> Path:
    """The repo a project-writing command acts on; exits 2 when that is ``$HOME``.

    With no ``.git`` above the cwd, ``find_repo_root`` falls back to the cwd itself. From
    ``$HOME`` that "project" is the global install — the same ``.cohort/`` and
    ``.claude/`` — so a project command there acts on the global office, and
    ``deinit --purge`` deletes it along with the personal layer under ``~/.cohort/my``.
    ``init`` has always refused this; every command that writes the project tier must too.
    """
    repo = find_repo_root(Path.cwd())
    if repo.resolve() == Path.home().resolve():
        typer.echo(
            f"error: this is your home directory, not a project repo — its .cohort/ is the "
            f"global install, so `cohort {command}` here would act on it. Run it from inside "
            f"a repo that has run `cohort init`.",
            err=True,
        )
        raise typer.Exit(code=2)
    return repo


def _recompile_project(
    *, global_only_flags: list[str], copy: bool, dry_run: bool, json_output: bool
) -> NoReturn:
    """``recompile --project``: rebuild this repo's project tier from ``.cohort/canonical/``.

    The compiled copies in ``.cohort/compiled/`` (which ``.claude/`` links to) and the
    specialist roster in ``project_context.md`` only follow a hand-edited source once this
    runs. It is the same single writer ``add-specialist`` and ``remove-specialist`` use.
    ``--ide``/``--agents``/``--source``/``--force`` shape the *global* install and are
    refused here rather than silently ignored.
    """
    from .compile import CompileError
    from .install import UsageError, do_install_project

    if global_only_flags:
        typer.echo(
            f"error: {', '.join(global_only_flags)} only apply to the global install; "
            f"--project recompiles this repo's Claude project tier.",
            err=True,
        )
        raise typer.Exit(code=2)
    repo = _project_root_or_exit("recompile --project")
    try:
        report = do_install_project(repo, mode="copy" if copy else None, dry_run=dry_run)
    except UsageError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    except CompileError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except ClobberRefused as exc:
        typer.echo(f"error: {exc}", err=True)
        typer.echo(
            "--force does not apply to the project tier: move the file(s) aside, then re-run.",
            err=True,
        )
        raise typer.Exit(code=1)

    def human(r: dict) -> None:
        if dry_run:
            typer.echo(
                f"recompile --project: (dry-run) would stage {len(r['staged'])} file(s) · "
                f"place {len(r['would_place'])} new · prune {len(r['would_prune'])}; "
                f"nothing written"
            )
        else:
            typer.echo(
                f"recompile --project: compiled {len(r['staged'])} file(s) · "
                f"placed {r['applied']} new · pruned {r.get('pruned', 0)}"
            )

    _emit(report, json_output, human)
    if report.get("scope_filtered"):
        typer.echo(
            f"note: not compiled at the project tier (wrong scope): "
            f"{', '.join(report['scope_filtered'])} — set `scope: project` or move the "
            f"artifact to the global office.",
            err=True,
        )
    _warn_project_doers(report)
    raise typer.Exit(code=0)


@app.command()
def recompile(
    ctx: typer.Context,
    ide: Optional[str] = typer.Option(None, "--ide", help="IDEs to recompile + install (codex/cursor/copilot experimental)."),
    agents: Optional[str] = typer.Option(None, "--agents", help="Agent subset (comma-separated) or 'all'; persists."),
    copy: bool = typer.Option(False, "--copy", help="Materialize copies instead of symlinks."),
    force: bool = typer.Option(False, "--force", help="Back up and replace foreign files at a dest."),
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    project: bool = typer.Option(
        False, "--project",
        help="Recompile this repo's project tier (.cohort/canonical → .claude/) instead of the global install.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Render to a temp + show the plan; write nothing."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Compile canonical → staging, then install (idempotent when unchanged).

    With --project, recompile the current repo's project specialists instead — run it
    after hand-editing `.cohort/canonical/`.
    """
    from .compile import CompileError, compile_ide, planned_dests, write_staging
    from .install import CancelledSelection, UsageError, do_install
    from .office_setup import SetupError, effective_roster, persist_roster

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    if project:
        _recompile_project(
            global_only_flags=[
                flag for flag, given in (
                    ("--ide", ide is not None), ("--agents", agents is not None),
                    ("--source", source is not None), ("--force", force),
                ) if given
            ],
            copy=copy, dry_run=effective_dry_run, json_output=json_output,
        )
    try:
        selection, source_path = _resolve_for_compile(ide, source)
        roster = effective_roster(Path.home(), agents, source_path)
    except CancelledSelection:
        typer.echo("cancelled")
        raise typer.Exit(code=0)
    except (UsageError, SourceUnresolved, SetupError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)

    paths = CohortPaths(Path.home())
    only = frozenset(roster) if roster is not None else None
    try:
        overlay = paths.my
        results = [
            compile_ide(source_path, i, scope="global", only_agents=only, overlay=overlay)
            for i in selection
        ]
    except CompileError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    # dry-run recompile renders without writing staging (so install sees no new
    # staging) and prints the plan it *would* apply.
    if not effective_dry_run:
        for result in results:
            write_staging(paths, result)
    for result in results:
        if result.scope_filtered:
            typer.echo(
                f"note: not compiled at this tier (wrong scope): "
                f"{', '.join(result.scope_filtered)}. Move the artifact to the other "
                f"tier's canonical, or fix its `scope:`.",
                err=True,
            )
            break  # the same set repeats per IDE; say it once
    for result in results:
        if result.overridden:
            typer.echo(
                f"note: my office overrides: {', '.join(result.overridden)}", err=True
            )
            break

    mode = resolve_mode(copy)
    if mode == "copy" and not copy:
        typer.echo(
            "note: Windows detected — placing copies instead of symlinks "
            "(symlinks need Developer Mode/admin).",
            err=True,
        )
    # Prune what this fresh compile no longer produces (a shrunk roster, a
    # deleted-upstream artifact). Dests come from the in-memory results so the
    # dry-run plan shows removals it would otherwise miss (staging isn't written).
    fresh_dests = planned_dests(paths, results)
    fresh_ides = {r.ide for r in results if r.staged}
    start = time.perf_counter()
    try:
        report = do_install(
            home=Path.home(),
            selection=selection,
            mode=mode,
            force=force,
            source=source_path,
            dry_run=effective_dry_run,
            prune_stale=True,
            fresh_dests=fresh_dests,
            fresh_ides=fresh_ides,
            # A dry-run never writes staging, so it plans placements from the fresh
            # in-memory results — otherwise it never shows additions (#319 M5).
            fresh_results=results if effective_dry_run else None,
        )
    except ClobberRefused as exc:
        typer.echo(f"error: {exc}", err=True)
        typer.echo("re-run with --force to back up and replace them.", err=True)
        raise typer.Exit(code=1)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    if not effective_dry_run:
        persist_roster(Path.home(), roster)  # update-recompiles honor the subset
    _log_records("compile", "recompile", report.records, elapsed_ms)
    if json_output:
        typer.echo(_json.dumps(report.to_dict(), indent=2))
    else:
        _print_install_human(report)
        _warn_divergence(report)
    raise typer.Exit(code=0)


@app.command()
def setup(
    ctx: typer.Context,
    ide: Optional[str] = typer.Option(None, "--ide", help="IDEs to install (comma-separated or 'all'; default: all)."),
    agents: Optional[str] = typer.Option(None, "--agents", help="Agent subset (comma-separated) or 'all'."),
    company_url: Optional[str] = typer.Option(None, "--company-url", help="Your org's Cohort repo (shared office upstream)."),
    company_branch: Optional[str] = typer.Option(None, "--company-branch", help="Company repo default branch."),
    copy: bool = typer.Option(False, "--copy", help="Materialize copies instead of symlinks."),
    force: bool = typer.Option(False, "--force", help="Back up and replace foreign files at a dest."),
    non_interactive: bool = typer.Option(False, "--non-interactive", help="Skip the interview; use flags/defaults."),
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Guided first-run interview — company office, IDEs, roster — then compile + install."""
    from .install import UsageError, _isatty as _install_isatty
    from .office_setup import SetupError, do_setup, prompt_setup_inputs

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    try:
        source_path = resolve_source(source)
    except SourceUnresolved as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    flagged = non_interactive or any(v is not None for v in (ide, agents, company_url))
    if not flagged and _install_isatty():
        answers = prompt_setup_inputs(source_path)
        ide, agents = answers["ide"], answers["agents"]
        company_url, company_branch = answers["company_url"], answers["company_branch"]
    try:
        report = do_setup(
            home=Path.home(), source=source_path, ide=ide, agents=agents,
            company_url=company_url, company_branch=company_branch,
            copy=copy, force=force, dry_run=effective_dry_run,
        )
    except (SetupError, UsageError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    except ClobberRefused as exc:
        typer.echo(f"error: {exc}", err=True)
        typer.echo("re-run with --force to back up and replace them.", err=True)
        raise typer.Exit(code=1)
    for warning in report["warnings"]:
        typer.echo(f"warning: {warning}", err=True)
    if json_output:
        typer.echo(_json.dumps(report, indent=2))
    else:
        prefix = "(dry-run) " if report["dry_run"] else ""
        roster = report["roster"]
        roster_text = "full roster" if roster == "all" else f"{len(roster)} agents ({', '.join(roster)})"
        typer.echo(f"setup: {prefix}{', '.join(report['ides'])} · {roster_text}")
        if report["company"]:
            typer.echo(f"setup: company office upstream → {report['company']['url']}")
        summary = report["install"]["summary"]
        removed = f" · removed {summary['removed']}" if summary.get("removed") else ""
        typer.echo(
            f"setup: install applied {summary['applied']} · skipped {summary['skipped']}{removed}"
        )
    raise typer.Exit(code=0)


@app.command()
def relink(
    ctx: typer.Context,
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Re-point a moved/renamed install at the source and recompile installed IDEs."""
    from .update import do_relink

    if _global_dry_run(ctx):
        _refuse_dry_run("relink", "it is a repair that re-points the install and recompiles")
    try:
        source_path = resolve_source(source)
    except SourceUnresolved as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    result = do_relink(source_path, Path.home())
    if json_output:
        typer.echo(_json.dumps(result, indent=2))
    elif result["refused"]:
        typer.echo(f"error: {result['refused']}", err=True)
    elif result["recompiled_ides"]:
        typer.echo(f"Relinked at {source_path}; recompiled: {', '.join(result['recompiled_ides'])}.")
    else:
        typer.echo("No installed IDEs to relink (run `cohort install`).")
    raise typer.Exit(code=1 if result["refused"] else 0)


def _warn_divergence(report: InstallReport) -> None:
    if report.diverged:
        typer.echo(
            f"warning: left {report.diverged} user-edited merge entr"
            f"{'y' if report.diverged == 1 else 'ies'} untouched "
            f"(divergence). Run `cohort recompile --force` to restore Cohort's entries.",
            err=True,
        )


_UPDATE_FAILED = (
    "unavailable", "diverged", "dirty", "unsigned", "pull_failed", "pip_failed",
    "reset_failed", "no_rollback_point", "unknown_ref", "not_earlier",
)


def _printable(line: str) -> str:
    """Drop control/escape bytes so an attacker-influenced upstream commit message
    can't smuggle terminal escape sequences into our output."""
    return "".join(c for c in line if c.isprintable())


def _print_update_human(result: UpdateResult) -> None:
    if result.status == "up_to_date":
        typer.echo(f"Cohort is up to date with {result.upstream}.")
        return
    if result.status in _UPDATE_FAILED:
        typer.echo(f"error: {result.detail}", err=True)
        return
    if result.status == "recompile_refused":
        # The fast-forward (and any pip reinstall) already landed — only re-placing
        # the IDE artifacts is pending. Lead with that so it doesn't read as a
        # total failure, then surface the actionable guidance to stderr.
        pip = " (package reinstalled)" if result.pip_reinstalled else ""
        typer.echo(f"Updated Cohort to {result.target}{pip}.")
        typer.echo(f"warning: {result.detail}", err=True)
        return
    plural = "s" if result.behind != 1 else ""
    head = "Would update" if result.status == "dry_run" else "Updated"
    typer.echo(
        f"{head} Cohort: {result.behind} commit{plural} behind {result.upstream} "
        f"({result.current} → {result.target})."
    )
    if result.commits:
        typer.echo("Incoming commits:")
        for line in result.commits[:15]:
            typer.echo(f"  {_printable(line)}")
        if len(result.commits) > 15:
            typer.echo(f"  … and {len(result.commits) - 15} more")
    if result.changed_files:
        typer.echo(f"Changed files: {len(result.changed_files)}")
    if result.status == "dry_run":
        typer.echo("Dry run — nothing changed. Re-run `cohort update` to apply.")
        return
    if not result.rollback_point_recorded:
        # The update landed, but the undo did not get recorded. Say so now rather than
        # letting `cohort rollback` report "no recorded update" at the moment it is needed.
        typer.echo(
            "⚠ could not write the update history, so a bare `cohort rollback` has no "
            "point to return to. Roll back with an explicit ref instead: "
            f"`cohort rollback --to {result.current or '<previous-sha>'}`.",
            err=True,
        )
    if result.pip_reinstalled:
        typer.echo("Reinstalled the cohort package (pyproject.toml changed).")
    if result.recompiled_ides:
        typer.echo(f"Recompiled: {', '.join(result.recompiled_ides)}")
    else:
        typer.echo("No installed IDEs to recompile (run `cohort install`).")
    # The renderer-staleness warning was machine-only (result.detail, surfaced in
    # --json). Surface it to the human too: a compiler/adapter change means the
    # recompile just run may have used stale logic until a fresh process recompiles.
    if result.status == "updated" and result.detail:
        typer.echo(f"warning: {result.detail}", err=True)


def _print_rollback_human(result: UpdateResult) -> None:
    if result.status == "up_to_date":
        typer.echo(result.detail or "Already at that version.")
        return
    if result.status in _UPDATE_FAILED:
        typer.echo(f"error: {result.detail}", err=True)
        return
    if result.status == "recompile_refused":
        pip = " (package reinstalled)" if result.pip_reinstalled else ""
        typer.echo(f"Rolled Cohort back to {result.target}{pip}.")
        typer.echo(f"warning: {result.detail}", err=True)
        return
    n = len(result.commits)
    head = "Would roll back" if result.status == "dry_run" else "Rolled back"
    typer.echo(
        f"{head} Cohort: {result.current} → {result.target} "
        f"(discards {n} commit{'s' if n != 1 else ''})."
    )
    if result.commits:
        typer.echo("Discarded commits:")
        for line in result.commits[:15]:
            typer.echo(f"  {_printable(line)}")
        if len(result.commits) > 15:
            typer.echo(f"  … and {len(result.commits) - 15} more")
    if result.status == "dry_run":
        typer.echo("Dry run — nothing changed. Re-run `cohort rollback` to apply. "
                   "(A later `cohort update` restores what a rollback discards.)")
        return
    if result.pip_reinstalled:
        typer.echo("Reinstalled the cohort package (pyproject.toml changed).")
    if result.recompiled_ides:
        typer.echo(f"Recompiled: {', '.join(result.recompiled_ides)}")


@app.command()
def rollback(
    ctx: typer.Context,
    to: Optional[str] = typer.Option(
        None, "--to", help="Tag or ref to roll back to (e.g. v0.2.0); "
        "default: the version before the last `cohort update`.",
    ),
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview the rollback; change nothing."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Roll the Cohort clone back to an earlier version and recompile (reversible)."""
    from .update import do_rollback

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    try:
        source_path = resolve_source(source)
    except SourceUnresolved as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)

    start = time.perf_counter()
    result = do_rollback(source_path, Path.home(), to=to, dry_run=effective_dry_run)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    emit_log(
        component="update", action="rollback", scope="global", ide="-",
        artifact=str(source_path), status=result.status, duration_ms=elapsed_ms,
    )
    if json_output:
        typer.echo(_json.dumps(result.to_dict(), indent=2))
    else:
        _print_rollback_human(result)
    raise typer.Exit(code=0 if result.ok else 1)


@app.command()
def update(
    ctx: typer.Context,
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview the update; change nothing."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Update Cohort to the latest upstream and recompile installed IDEs (ff-only)."""
    from .update import do_update

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    try:
        source_path = resolve_source(source)
    except SourceUnresolved as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)

    start = time.perf_counter()
    result = do_update(source_path, Path.home(), dry_run=effective_dry_run)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    emit_log(
        component="update",
        action="update",
        scope="global",
        ide="-",
        artifact=str(source_path),
        status=result.status,
        duration_ms=elapsed_ms,
    )
    if json_output:
        typer.echo(_json.dumps(result.to_dict(), indent=2))
    else:
        _print_update_human(result)
    raise typer.Exit(code=0 if result.ok else 1)


@app.command()
def uninstall(
    ctx: typer.Context,
    ide: Optional[str] = typer.Option(None, "--ide", help="Reverse only these IDEs' ops."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the plan; change nothing."),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Reverse a Cohort install (whole, or a per-IDE slice with --ide)."""
    from .install import UsageError, do_uninstall, parse_ide

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    selection = None
    if ide is not None:
        try:
            selection = parse_ide(ide)
        except UsageError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2)

    start = time.perf_counter()
    report = do_uninstall(home=Path.home(), selection=selection, dry_run=effective_dry_run)
    elapsed_ms = int((time.perf_counter() - start) * 1000)
    _log_records("install", "uninstall", report.records, elapsed_ms)

    if json_output:
        typer.echo(_json.dumps(report.to_dict(), indent=2))
    else:
        _print_uninstall_human(report)
    raise typer.Exit(code=0)


# --- project scope (Phase 4) -----------------------------------------------

context_app = typer.Typer(add_completion=False, help="Project context commands.")
app.add_typer(context_app, name="context")

my_office_app = typer.Typer(add_completion=False, help="Personal-layer (my office) commands.")
app.add_typer(my_office_app, name="my-office")

engine_app = typer.Typer(add_completion=False, help="External-engine (RFC 0004) commands.")
app.add_typer(engine_app, name="engine")

office_app = typer.Typer(
    add_completion=False, help="Office-layer (shared source) quarantine commands."
)
app.add_typer(office_app, name="office")


def _repo_has_egress_provenance(cwd: Path) -> bool:
    """True if ``cwd`` sits inside a repository context — a ``.git`` or ``.cohort``
    ancestor. When neither exists (e.g. a bare ``/tmp`` working dir), there is no repo
    whose ``.cohort/project_context.md`` could carry an egress opt-out, so a piped
    payload's provenance cannot be checked and engine egress must fail closed (F5).

    The home directory's ``.cohort`` does not count. That one is Cohort's own *global
    state* directory (autonomy level, registry, CLI-health markers) and exists on every
    installed machine — counting it made every path under ``$HOME`` look like a repo, so
    the fail-closed guard passed for essentially every directory a user works in. A
    project's ``.cohort`` is repo context; Cohort's own is not.
    """
    cwd = Path(cwd).resolve()
    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):  # no home on this platform/config
        home = None
    for candidate in (cwd, *cwd.parents):
        if (candidate / ".git").exists():
            return True
        if (candidate / ".cohort").exists() and candidate != home:
            return True
    return False


def _guard_engine_egress_provenance(allow_egress: bool) -> None:
    """Fail closed (RFC 0004 F5) when the working directory has no repository context
    to check a piped payload's provenance against; ``--allow-egress`` overrides.

    Inside a real repo behaviour is unchanged (the ``.cohort`` egress opt-out is
    consulted as before). Only the no-repo-context case is refused: run from a bare
    directory, there is no per-repo opt-out to honour and no way to know where the
    piped code came from.

    Residual (documented): stdin provenance is fundamentally unknowable — even inside
    a repo, piped bytes need not originate from that repo. This guard closes only the
    "no repo context at all" hole; it cannot vouch for what a caller feeds to stdin.
    """
    if allow_egress:
        return
    if not _repo_has_egress_provenance(Path.cwd()):
        typer.echo(
            "error: refusing external-engine egress from a directory with no "
            "repository context (no .git or .cohort ancestor). The piped code's "
            "provenance can't be checked against any per-repo egress opt-out. Re-run "
            "inside the repository, or pass --allow-egress to override deliberately.",
            err=True,
        )
        raise typer.Exit(code=1)


def _resolve_engine_model(spec, tier: Optional[str], model: Optional[str]) -> str:
    """Resolve the concrete model id to request for ``spec`` from a ``--tier`` name or
    an explicit ``--model`` override (mutually exclusive). Raises ``typer.Exit(2)`` on
    a conflict or an unknown tier, with a message listing the engine's tiers."""
    if model is not None and tier is not None:
        typer.echo(
            "error: --tier and --model are mutually exclusive; pass one or the other",
            err=True,
        )
        raise typer.Exit(code=2)
    if model is not None:
        return model
    resolved_tier = tier or "flagship"
    try:
        return spec.model_tiers[resolved_tier]
    except KeyError:
        typer.echo(
            f"error: unknown tier {resolved_tier!r} for engine {spec.name!r}; "
            f"available tiers: {', '.join(sorted(spec.model_tiers))}",
            err=True,
        )
        raise typer.Exit(code=2)


def _is_grok_engine(engine: str) -> bool:
    """Whether ``engine`` names Grok (the only engine with a local CLI to prefer here).

    Codex is already CLI-first through its own code path; the CLI-vs-API preference this
    guards is grok-only, so every dispatch check narrows to grok via the registry's alias
    set (``xai`` included). An unknown name is simply not grok."""
    try:
        return get_engine(engine).name == "grok"
    except UnknownEngineError:
        return False


def _warn_if_doer_exited_nonzero(result) -> None:
    """Warn loudly when a write doer produced changes but exited non-zero.

    The read path treats a non-zero exit as a hard failure (``DoerFailedError``); the write
    path cannot, because the engine's partial work is still on disk and still worth
    reviewing. But it must not read as success either: a doer that crashed, was denied by
    its sandbox, or hit a tool error mid-edit leaves a diff that *looks* complete and is
    not (audit r3, M1). Naming it is the difference between "here is a proposal" and "here
    is however far it got before it died".
    """
    if result.returncode == 0:
        return
    typer.echo(
        f"⚠ the engine exited {result.returncode} AFTER writing these files — this diff "
        "may be a partial edit, not a finished change. Review it as unfinished work.",
        err=True,
    )
    tail = (getattr(result, "stdout_tail", "") or "").strip()
    if tail:
        typer.echo(f"  last output: {_display_safe(tail[-300:])}", err=True)


def _run_grok_cli_review_or_fallback(
    task: str,
    *,
    repo_root: Path,
    model: str,
    project_context_text: str,
    api_channel: str,
) -> None:
    """Run the local grok CLI as a repo-read-only reviewer and print its analysis.

    Args:
        api_channel: How the **API** transport would see this repo, for the fallback note —
            e.g. "no local file access" for a prompt-only consult, or "gated read-only repo
            access" for a review. Stated by the caller because it differs per command, and
            a human consenting to a channel switch must not be told the wrong one.

    Repo-read-only means the worktree is discarded so the repo is never modified — grok
    itself still runs write-capable inside the bubblewrap jail; its edits land in the
    throwaway worktree and go with it.

    Shared by ``engine consult`` and ``engine review`` when the grok CLI is preferred over
    the xAI API. Every gate fires inside :func:`cli_doer.run_grok_review` *before* grok is
    invoked; a gate refusal exits non-zero here and is **never** retried against the API —
    a gate failure is a refusal, not a reason to switch channels.

    Two outcomes, and the difference matters:

    * The CLI produced a review — print it and exit 0.
    * The CLI was present but **broken** here (:class:`cli_doer.DoerFailedError`) — print
      why, and **return**, so the caller falls through to the xAI API transport. This is
      the CLI-first/API-fallback rule: a broken channel is a reason to switch, and the
      switch is always announced. Returning (rather than exiting) is the whole point of
      this function's contract, so callers must not assume it terminates.
    """
    from .engines import cli_doer
    from .engines import gates as engine_gates
    from .engines import patch_proposal

    try:
        review = cli_doer.run_grok_review(
            task,
            repo_root=repo_root,
            model=model,
            project_context_text=project_context_text,
        )
    except engine_gates.EgressBlockedError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except engine_gates.SecretFoundError as exc:
        typer.echo(f"error: {exc}. Nothing was sent.", err=True)
        raise typer.Exit(code=1)
    except engine_gates.GateError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except cli_doer.DoerFailedError as exc:
        # Present but broken here — announce the downgrade and let the caller reach the
        # API. Never silent: the two channels differ in what the model can see, so the
        # reader must know which one answered them. The caller supplies that description
        # because it differs per command — `consult` really does send only the prompt,
        # while `review` runs the gated read-only toolbox over this repo.
        typer.echo(
            f"note: the grok CLI failed ({exc}); falling back to "
            f"xAI API-direct ({api_channel})",
            err=True,
        )
        return
    except cli_doer.DoerUnavailableError as exc:
        # The availability check passed but the CLI vanished mid-run — surface it, do not
        # silently fall back to the API.
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    except cli_doer.DoerError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except patch_proposal.ProposalError as exc:
        # worktree creation failed (e.g. a git error) — surface it cleanly, never
        # traceback, and never fall back to the API after starting the CLI path.
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)

    for line in review.analysis.splitlines():
        typer.echo(_display_safe(line))
    raise typer.Exit(code=0)


_LATER_PAYLOADS_UNENUMERABLE = (
    "every later payload is chosen by the model (which files it reads, which tool calls it "
    "makes) and cannot be enumerated here; each read is gated and transcribed at run time"
)


def _engine_dry_run_gates(
    payload: str, project_context_text: str, *, max_bytes: Optional[int]
) -> list[str]:
    """Run the pre-egress gates on ``payload`` exactly as the live path would, for a
    ``--dry-run`` preview, and return one outcome line per gate.

    With ``max_bytes`` this is :func:`gates.preflight` (opt-out → payload bound → secret
    scan), the order the one-shot and agentic API paths use. Without it, it is the doer
    order (opt-out → secret scan; the byte cap is the wire cap applied to the worktree at
    dispatch). A refusal exits 1 with the live command's message, so the preview predicts
    the real outcome instead of a rosier one.
    """
    engine_gates = _report_gates()
    try:
        if max_bytes is None:
            engine_gates.require_egress_allowed(project_context_text)
            engine_gates.assert_no_secrets(payload)
        else:
            engine_gates.preflight(
                prompt=payload, project_context_text=project_context_text, max_bytes=max_bytes
            )
    except engine_gates.EgressBlockedError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except engine_gates.SecretFoundError as exc:
        typer.echo(f"error: {exc}. Nothing was sent.", err=True)
        raise typer.Exit(code=1)
    except engine_gates.GateError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    lines = ["egress opt-out → not opted out"]
    if max_bytes is not None:
        lines.append(f"payload bound → {len(payload.encode('utf-8'))} bytes ≤ {max_bytes}")
    lines.append("secret scan → clean")
    return lines


def _print_engine_dry_run(
    command: str,
    *,
    gates: list[str],
    facts: list[tuple[str, str]],
    later_payloads: Optional[str],
) -> None:
    """Print an engine command's ``--dry-run`` preview — gate outcomes, limits and the
    PROSPECTIVE egress — and exit 0. Nothing is sent, launched or written."""
    typer.echo(
        f"(dry-run) engine {command} — gates run; nothing sent, no subprocess launched, "
        "no socket opened, nothing written"
    )
    for line in gates:
        typer.echo(f"  gate: {line}")
    for label, value in facts:
        typer.echo(f"  {label}: {value}")
    if later_payloads:
        typer.echo(f"  later payloads: {later_payloads}")
    raise typer.Exit(code=0)


def _payload_origin(path: Optional[Path], flag: str, text: str) -> str:
    """Describe where a prompt/task came from and how big it is, for the preview."""
    origin = f"{flag} {path}" if path is not None else "stdin"
    return f"{origin} ({len(text.encode('utf-8'))} bytes)"


def _doer_availability_note(engine: str) -> str:
    """Whether the vendor CLI a doer needs is on PATH — the same probes the live dispatch
    makes (``shutil.which`` only), so the preview predicts a DoerUnavailableError."""
    import shutil

    from .engines import cli_doer

    if engine.strip().lower() in cli_doer._GROK_ENGINE_ALIASES:
        available = cli_doer._grok_cli_available()
        what = "grok CLI + bwrap"
    else:
        available = shutil.which("codex") is not None
        what = "codex CLI"
    if available:
        return f"{what} found on PATH"
    return f"{what} NOT found on PATH — a live run would exit 2 before any egress"


def _grok_channel_note(engine: str) -> str:
    """Which channel a grok call would take — decided by the same probes the live path
    uses (``shutil.which`` only; no subprocess)."""
    from .engines import cli_doer

    if not _is_grok_engine(engine):
        return "xAI API-direct"
    if cli_doer.cli_known_broken("grok"):
        return "xAI API-direct (the local grok CLI failed recently and is skipped)"
    if cli_doer._grok_cli_available():
        return (
            "local grok CLI under bubblewrap — it also reads the tracked files of a fresh "
            f"worktree, bounded by the {cli_doer._DEFAULT_MAX_WIRE_BYTES}-byte wire cap"
        )
    return "xAI API-direct (grok CLI/bwrap not found)"


def _consult_channel_note(engine: str, spec, timeout: Optional[float]) -> str:
    """Which channel a consult would take, decided by transport: the codex CLI (and
    whether bubblewrap will jail it) or the xAI path via :func:`_grok_channel_note`."""
    from .engines import codex_cli

    if spec.transport != codex_cli.TRANSPORT:
        return _grok_channel_note(engine)
    jail = (
        "inside a bubblewrap jail (nothing of this repo or your home mounted)"
        if codex_cli.jailed()
        else "UNJAILED — bwrap not found, so codex can read any file you can"
    )
    return (
        "codex CLI — `codex exec --sandbox read-only` in an empty scratch working root, "
        f"the prompt on stdin, {jail}"
    )


def _consult_limits_note(spec, max_tokens: int, timeout: Optional[float]) -> str:
    """The limits a consult would run under; ``--max-tokens`` is not a codex CLI cap."""
    from .engines import codex_cli

    if spec.transport == codex_cli.TRANSPORT:
        budget = codex_cli.CONSULT_TIMEOUT_SECONDS if timeout is None else timeout
        return f"--timeout {budget:g}s (--max-tokens does not apply to the codex CLI)"
    when = "default (scales with --max-tokens)" if timeout is None else f"{timeout:g}s"
    return f"--max-tokens {max_tokens}, --timeout {when}"


def _run_codex_consult(prompt: str, *, model: Optional[str], timeout: Optional[float]) -> None:
    """Run the already-gated ``prompt`` through the codex CLI transport and print the reply.

    Exit 2 when the CLI is not installed (setup missing — the recovery steps are in the
    message), 1 when it ran and failed or timed out, 0 with the reply on stdout. The
    reply is engine-controlled and untrusted, so each line is escaped before it reaches
    the terminal, exactly as the xAI path does.
    """
    from .engines import codex_cli

    budget = codex_cli.CONSULT_TIMEOUT_SECONDS if timeout is None else timeout
    if codex_cli.available() and codex_cli.jailed():
        typer.echo(
            f"note: consulting codex inside a bubblewrap jail — read-only sandbox, empty "
            f"scratch root, ephemeral HOME holding only ~/.codex; nothing of this repo or "
            f"your home is mounted (up to {budget:g}s)",
            err=True,
        )
    elif codex_cli.available():
        typer.echo(
            "note: bubblewrap (bwrap) not found — codex runs UNJAILED: its read-only "
            "sandbox blocks writes and network for the commands it runs, but it can read "
            "any file you can and send it. The prompt is gated; the reads are not. "
            f"Install bwrap to jail it (up to {budget:g}s)",
            err=True,
        )
    try:
        text = codex_cli.consult(prompt, model=model, timeout=budget)
    except codex_cli.CodexUnavailableError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    except codex_cli.ConsultError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    for line in text.splitlines():
        typer.echo(_display_safe(line))
    raise typer.Exit(code=0)


@engine_app.command("consult")
def engine_consult(
    ctx: typer.Context,
    engine: str = typer.Argument(..., help="Registered engine name or alias (e.g. 'gpt', 'grok')."),
    prompt_file: Optional[Path] = typer.Option(
        None,
        "--prompt-file",
        help="Path to a file holding the prompt. Omit to read the prompt from stdin.",
    ),
    tier: Optional[str] = typer.Option(
        None,
        "--tier",
        help="Model tier to request; defaults to 'flagship'. Tiers vary by engine — "
        "pass an unknown one to list this engine's. "
        "Mutually exclusive with --model.",
    ),
    model: Optional[str] = typer.Option(
        None,
        "--model",
        help="Explicit model id, overriding the tier. Mutually exclusive with --tier.",
    ),
    allow_egress: bool = typer.Option(
        False,
        "--allow-egress",
        help="Permit egress when run outside any repo context (no .git/.cohort "
        "ancestor), where a piped payload's provenance can't be checked (F5).",
    ),
    max_tokens: int = typer.Option(
        4096,
        "--max-tokens",
        help="Cap on the engine's response length (bounds cost).",
    ),
    timeout: Optional[float] = typer.Option(
        None, "--timeout",
        help="Per-attempt timeout in seconds. Default scales with --max-tokens, so a "
             "bigger answer is given longer to arrive.",
    ),
) -> None:
    """Consult an external engine (advisory only) and print its reply to stdout.

    The prompt is read from ``--prompt-file`` or piped stdin — NEVER accepted as a
    positional shell argument — so it can't leak via shell history, quoting, or the
    process list. The response is capped by ``--max-tokens`` to bound cost. ``--tier``
    (flagship|cheap) or an explicit ``--model`` selects which model answers.
    """
    from .engines import codex_cli

    try:
        spec = get_engine(engine)
    except UnknownEngineError:
        typer.echo(
            f"error: unknown engine {engine!r}; registered engines: "
            f"{describe_registered_engines()}",
            err=True,
        )
        raise typer.Exit(code=2)

    if "consult" not in spec.roles:
        typer.echo(
            f"error: engine {engine!r} is not registered for the 'consult' role",
            err=True,
        )
        raise typer.Exit(code=2)

    # Model selection is a transport property: the codex CLI picks its own default
    # flagship (no tiers to downgrade through), the API engines resolve a tier to an id.
    if spec.transport == codex_cli.TRANSPORT:
        try:
            chosen_model = codex_cli.resolve_model(tier, model)
        except codex_cli.ConsultError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2)
    else:
        chosen_model = _resolve_engine_model(spec, tier, model)

    if prompt_file is not None:
        try:
            prompt = prompt_file.read_text(encoding="utf-8")
        except OSError as exc:
            typer.echo(f"error: could not read --prompt-file {prompt_file}: {exc}", err=True)
            raise typer.Exit(code=2)
    elif not sys.stdin.isatty():
        prompt = sys.stdin.read()
    else:
        typer.echo(
            "error: no prompt given — pass --prompt-file PATH or pipe the prompt to "
            "stdin (the prompt is never accepted as a shell argument)",
            err=True,
        )
        raise typer.Exit(code=2)

    if not prompt.strip():
        typer.echo("error: prompt is empty", err=True)
        raise typer.Exit(code=2)

    # F5 fail-closed provenance: outside any repo context there is no per-repo opt-out
    # to honour and no way to check where the piped code came from — refuse unless
    # --allow-egress is passed. Inside a real repo this is a no-op.
    _guard_engine_egress_provenance(allow_egress)

    # Gate the outbound prompt the same way `engine propose` does. Without this the
    # per-repo egress opt-out and the secret scan exist only as prose in the compiled
    # `/consult-grok` command — an instruction to a model, not a control. RFC 0004 §5
    # is explicit that enforcement moves from prose to code, and does not scope that
    # to the patch path; consult is the higher-traffic one.
    from .engines import gates as engine_gates

    repo_root = find_repo_root(Path.cwd())
    context_path = repo_root / ".cohort" / "project_context.md"
    project_context_text = (
        context_path.read_text(encoding="utf-8") if context_path.is_file() else ""
    )

    if _global_dry_run(ctx):
        _print_engine_dry_run(
            "consult",
            gates=_engine_dry_run_gates(prompt, project_context_text, max_bytes=200_000),
            facts=[
                ("engine", f"{engine} · model {chosen_model}"),
                ("channel", _consult_channel_note(engine, spec, timeout)),
                ("would send", f"the prompt from {_payload_origin(prompt_file, '--prompt-file', prompt)}"),
                ("limits", _consult_limits_note(spec, max_tokens, timeout)),
            ],
            later_payloads=None,
        )

    try:
        engine_gates.preflight(
            prompt=prompt,
            project_context_text=project_context_text,
        )
    except engine_gates.EgressBlockedError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except engine_gates.SecretFoundError as exc:
        typer.echo(f"error: {exc}. Nothing was sent.", err=True)
        raise typer.Exit(code=1)
    except engine_gates.GateError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)

    # Dispatch by transport, never by name. The codex CLI owns its wire (and its
    # sandbox); everything below this line is the xAI chat/completions transport, with
    # the grok-CLI preference layered on top of it.
    if spec.transport == codex_cli.TRANSPORT:
        _run_codex_consult(prompt, model=chosen_model, timeout=timeout)

    # Prefer the local grok CLI (real, worktree-scoped file access under bubblewrap) over
    # the xAI API-direct path, which sees only this prompt. grok-only — other engines stay
    # on their current path. A gate refusal inside run_grok_review exits, never falls back.
    from .engines import cli_doer

    _grok_cli_broken = cli_doer.cli_known_broken("grok") if _is_grok_engine(engine) else None
    if _grok_cli_broken:
        # Skip a launch we already know ends at the vendor. Announced, and short-lived, so
        # a CLI fixed upstream is retried soon rather than being written off permanently.
        typer.echo(
            f"note: skipping the local grok CLI — it failed recently ({_grok_cli_broken}). "
            "Using xAI API-direct. Retried automatically within a few hours.",
            err=True,
        )
    if _is_grok_engine(engine) and not _grok_cli_broken and cli_doer._grok_cli_available():
        typer.echo(
            "note: using the local grok CLI (bubblewrap-sandboxed, worktree-isolated)",
            err=True,
        )
        # Returns only when the CLI was present but broken; it has already explained the
        # downgrade, so fall through to the API without claiming the CLI was missing.
        _run_grok_cli_review_or_fallback(
            prompt,
            repo_root=repo_root,
            model=chosen_model,
            project_context_text=project_context_text,
            api_channel="no local file access",  # consult sends only the prompt
        )
    elif _is_grok_engine(engine) and not _grok_cli_broken:
        typer.echo(
            "note: grok CLI/bwrap not found — using xAI API-direct (no local file access)",
            err=True,
        )

    try:
        text = engine_xai.consult(
            prompt, model=chosen_model, max_tokens=max_tokens, timeout=timeout
        )
    except engine_xai.EngineAuthError:
        typer.echo(
            "error: GROK_API_KEY is unset or was rejected by xAI; export a developer "
            "key from https://console.x.ai and retry",
            err=True,
        )
        raise typer.Exit(code=1)
    except engine_xai.EnginePayloadError as exc:
        typer.echo(f"error: {exc} — trim the prompt/context and retry", err=True)
        raise typer.Exit(code=1)
    except engine_xai.EngineUnavailableError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)

    # The reply is engine-controlled and untrusted: escape it per line before it
    # reaches the terminal, exactly as `engine propose` does. Raw echo would let a
    # reply containing ANSI/OSC sequences rewrite prior output and spoof the very
    # result a human is about to act on.
    for line in text.splitlines():
        typer.echo(_display_safe(line))
    raise typer.Exit(code=0)


def _next_transcript_path(repo_root: Path, override: Optional[Path]) -> Path:
    """Resolve the JSONL transcript path for an ``engine review`` run.

    An explicit ``override`` wins. Otherwise the next zero-padded index in the
    ``.cohort/engine-transcripts`` directory is chosen — deterministic (no wall-clock),
    so a caller/test controls the name and successive runs never collide.

    The slot is **reserved atomically** (``O_CREAT | O_EXCL``) rather than merely computed.
    Scanning for the highest index and returning ``highest + 1`` is a check-then-act race:
    two concurrent reviews both see the same highest, both pick the same name, and the
    second silently overwrites the first (audit r3, M6 — observed for real, five parallel
    reviews produced four transcripts). These files are the record of what was sent to a
    vendor, so losing one loses the evidence exactly when the fan-out is widest.

    An empty reserved file left behind by a run that then fails is the deliberate
    trade: a stray empty transcript is recoverable, a silently overwritten one is not.
    """
    if override is not None:
        return override
    tdir = repo_root / ".cohort" / "engine-transcripts"
    tdir.mkdir(parents=True, exist_ok=True)
    highest = 0
    for existing in tdir.glob("*.jsonl"):
        if existing.stem.isdigit():
            highest = max(highest, int(existing.stem))
    candidate = highest + 1
    while True:
        path = tdir / f"{candidate:04d}.jsonl"
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            return path
        except FileExistsError:
            # Another run took this slot between our scan and our create; step past it.
            candidate += 1
        except OSError:
            # Cannot reserve (read-only dir, permissions). Fall back to the computed name
            # rather than failing the review over its transcript.
            return path


@engine_app.command("review")
def engine_review(
    ctx: typer.Context,
    engine: str = typer.Argument(..., help="Registered engine name (e.g. 'grok')."),
    task_file: Optional[Path] = typer.Option(
        None,
        "--task-file",
        help="Path to a file holding the review task. Omit to read the task from stdin.",
    ),
    tier: Optional[str] = typer.Option(
        None,
        "--tier",
        help="Model tier; defaults to 'flagship'. Tiers vary by engine — pass an "
        "unknown one to list this engine's. Mutually exclusive with --model.",
    ),
    model: Optional[str] = typer.Option(
        None,
        "--model",
        help="Explicit model id, overriding the tier. Mutually exclusive with --tier.",
    ),
    allow_egress: bool = typer.Option(
        False,
        "--allow-egress",
        help="Permit egress when run outside any repo context (no .git/.cohort "
        "ancestor), where a piped payload's provenance can't be checked (F5).",
    ),
    max_tokens: int = typer.Option(
        4096, "--max-tokens", help="Cap on each response's length (bounds cost)."
    ),
    max_iterations: int = typer.Option(
        24, "--max-iterations", help="Hard cap on read-only tool-calling rounds."
    ),
    transcript: Optional[Path] = typer.Option(
        None,
        "--transcript",
        help="Write the JSONL transcript here (default: the next index under "
        ".cohort/engine-transcripts/).",
    ),
) -> None:
    """Have an external engine EXPLORE this repo through read-only tools and report.

    Unlike ``consult`` (one-shot, Claude packages the context), ``review`` gives the
    engine a bounded, read-only tool loop rooted at the repo — its toolbox is the
    egress gate, refusing sensitive paths and secret-bearing content. The task is read
    from ``--task-file`` or piped stdin (never a shell argument), the outbound task is
    run through the same egress opt-out + secret scan as ``consult``, and every tool
    call is recorded to an inspectable JSONL transcript.
    """
    from .engines import gates as engine_gates
    from .engines import xai_agentic

    try:
        spec = get_engine(engine)
    except UnknownEngineError:
        typer.echo(
            f"error: unknown engine {engine!r}; registered engines: "
            f"{', '.join(sorted(ENGINES))}",
            err=True,
        )
        raise typer.Exit(code=2)

    if "review" not in spec.roles:
        typer.echo(
            f"error: engine {engine!r} is not registered for the 'review' role",
            err=True,
        )
        raise typer.Exit(code=2)

    chosen_model = _resolve_engine_model(spec, tier, model)

    if task_file is not None:
        try:
            task = task_file.read_text(encoding="utf-8")
        except OSError as exc:
            typer.echo(f"error: could not read --task-file {task_file}: {exc}", err=True)
            raise typer.Exit(code=2)
    elif not sys.stdin.isatty():
        task = sys.stdin.read()
    else:
        typer.echo(
            "error: no task given — pass --task-file PATH or pipe the task to stdin "
            "(the task is never accepted as a shell argument)",
            err=True,
        )
        raise typer.Exit(code=2)

    if not task.strip():
        typer.echo("error: task is empty", err=True)
        raise typer.Exit(code=2)

    # F5 fail-closed provenance (see consult): refuse egress with no repo context.
    _guard_engine_egress_provenance(allow_egress)

    repo_root = find_repo_root(Path.cwd())
    context_path = repo_root / ".cohort" / "project_context.md"
    project_context_text = (
        context_path.read_text(encoding="utf-8") if context_path.is_file() else ""
    )

    if _global_dry_run(ctx):
        transcript_note = (
            str(transcript) if transcript is not None
            else f"next index under {repo_root / '.cohort' / 'engine-transcripts'}"
        )
        _print_engine_dry_run(
            "review",
            gates=_engine_dry_run_gates(task, project_context_text, max_bytes=200_000),
            facts=[
                ("engine", f"{engine} · model {chosen_model}"),
                ("channel", _grok_channel_note(engine)),
                ("would send first", f"the task from {_payload_origin(task_file, '--task-file', task)}"),
                ("limits", f"--max-iterations {max_iterations}, --max-tokens {max_tokens}"),
                ("transcript", f"{transcript_note} (would be written; not created now)"),
            ],
            later_payloads=_LATER_PAYLOADS_UNENUMERABLE,
        )

    try:
        engine_gates.preflight(
            prompt=task,
            project_context_text=project_context_text,
        )
    except engine_gates.EgressBlockedError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except engine_gates.SecretFoundError as exc:
        typer.echo(f"error: {exc}. Nothing was sent.", err=True)
        raise typer.Exit(code=1)
    except engine_gates.GateError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)

    # Prefer the local grok CLI (real, worktree-scoped file access under bubblewrap) over
    # the xAI API-direct agentic loop. grok-only — other engines stay on run_agentic. A
    # gate refusal inside run_grok_review exits, never falls back to the API.
    from .engines import cli_doer

    _grok_cli_broken = cli_doer.cli_known_broken("grok") if _is_grok_engine(engine) else None
    if _grok_cli_broken:
        # Skip a launch we already know ends at the vendor. Announced, and short-lived, so
        # a CLI fixed upstream is retried soon rather than being written off permanently.
        typer.echo(
            f"note: skipping the local grok CLI — it failed recently ({_grok_cli_broken}). "
            "Using xAI API-direct. Retried automatically within a few hours.",
            err=True,
        )
    if _is_grok_engine(engine) and not _grok_cli_broken and cli_doer._grok_cli_available():
        typer.echo(
            "note: using the local grok CLI (bubblewrap-sandboxed, worktree-isolated)",
            err=True,
        )
        # Returns only when the CLI was present but broken; it has already explained the
        # downgrade, so fall through to the API without claiming the CLI was missing.
        _run_grok_cli_review_or_fallback(
            task,
            repo_root=repo_root,
            model=chosen_model,
            project_context_text=project_context_text,
            # review's API path runs the read-only toolbox over this repo — file contents
            # DO reach xAI, gated per read. Saying "no local file access" here was false.
            api_channel="gated read-only repo access, not worktree-scoped",
        )
    elif _is_grok_engine(engine) and not _grok_cli_broken:
        typer.echo(
            "note: grok CLI/bwrap not found — using xAI API-direct (gated read-only repo "
            "access, not worktree-scoped)",
            err=True,
        )

    transcript_path = _next_transcript_path(repo_root, transcript)
    try:
        outcome = xai_agentic.run_agentic(
            task,
            root=repo_root,
            model=chosen_model,
            engine_name=engine,
            max_iterations=max_iterations,
            max_tokens=max_tokens,
            transcript_path=transcript_path,
        )
    except engine_xai.EngineAuthError:
        typer.echo(
            "error: GROK_API_KEY is unset or was rejected by xAI; export a developer "
            "key from https://console.x.ai and retry",
            err=True,
        )
        raise typer.Exit(code=1)
    except engine_xai.EngineUnavailableError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except engine_xai.EngineError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)

    # The final answer is engine-controlled and untrusted: escape each line before it
    # reaches the terminal, exactly as consult does.
    for line in outcome.text.splitlines():
        typer.echo(_display_safe(line))
    typer.echo(f"transcript: {transcript_path}")
    typer.echo(f"stopped_reason: {outcome.stopped_reason}")
    raise typer.Exit(code=0)


def _display_safe(text: str) -> str:
    """Render engine-controlled ``text`` safe to echo to a terminal.

    An external engine's reply (a patch summary, a proposed path) is untrusted; echoing
    it raw would let embedded ANSI/control sequences rewrite the reviewer's terminal.
    Replace every non-printable character with a visible escape (e.g. ``\\x1b``) while
    leaving ordinary printable text — including spaces — untouched. Callers that render
    multi-line output split into lines first, then sanitize each line.
    """
    return "".join(ch if ch.isprintable() or ch == " " else repr(ch)[1:-1] for ch in text)


@engine_app.command("propose")
def engine_propose(
    ctx: typer.Context,
    engine: str = typer.Argument(..., help="Registered engine name trusted for patches (e.g. 'grok')."),
    task_file: Optional[Path] = typer.Option(
        None,
        "--task-file",
        help="Path to a file holding the task description. Omit to read the task from stdin.",
    ),
    footprint: list[str] = typer.Option(
        [],
        "--footprint",
        help="Repo-relative path/glob the patch may touch (repeatable; required).",
    ),
    max_tokens: int = typer.Option(
        4096,
        "--max-tokens",
        help="Cap on the engine's response length (bounds cost).",
    ),
    agentic: bool = typer.Option(
        False,
        "--agentic",
        help="Let the engine EXPLORE the repo read-only (gated per read, transcript "
        "recorded) to gather its own context before proposing, instead of a bundle.",
    ),
    max_iterations: int = typer.Option(
        24,
        "--max-iterations",
        help="With --agentic: cap on read-only tool rounds before the engine must "
        "propose.",
    ),
) -> None:
    """Ask an external engine to propose a patch, staged in an isolated worktree.

    The engine only returns text; Cohort parses it, gates the proposed paths/content,
    and applies it inside a throwaway git worktree — never in this repo's working tree
    and never committed. The task is read from ``--task-file`` or stdin (never a shell
    argument), and ``--footprint`` is required so there is no unbounded write scope.

    With ``--agentic`` the engine first explores the repo through the read-only tools
    (each read egress-gated, the whole exploration recorded to a transcript) to gather
    its own context, then proposes — the same gates and worktree isolation apply.
    """
    from .engines import patch_proposal
    from .engines import gates as engine_gates
    from .engines.patch import PatchError

    try:
        spec = get_engine(engine)
    except UnknownEngineError:
        typer.echo(
            f"error: unknown engine {engine!r}; registered engines: "
            f"{', '.join(sorted(ENGINES))}",
            err=True,
        )
        raise typer.Exit(code=2)

    cleaned_footprint = [entry.strip() for entry in footprint if entry.strip()]
    if not cleaned_footprint:
        typer.echo(
            "error: at least one --footprint is required (an empty footprint would "
            "grant unbounded write scope)",
            err=True,
        )
        raise typer.Exit(code=2)

    if task_file is not None:
        try:
            task = task_file.read_text(encoding="utf-8")
        except OSError as exc:
            typer.echo(f"error: could not read --task-file {task_file}: {exc}", err=True)
            raise typer.Exit(code=2)
    elif not sys.stdin.isatty():
        task = sys.stdin.read()
    else:
        typer.echo(
            "error: no task given — pass --task-file PATH or pipe the task to stdin "
            "(the task is never accepted as a shell argument)",
            err=True,
        )
        raise typer.Exit(code=2)

    if not task.strip():
        typer.echo("error: task is empty", err=True)
        raise typer.Exit(code=2)

    repo_root = find_repo_root(Path.cwd())
    context_path = repo_root / ".cohort" / "project_context.md"
    project_context_text = (
        context_path.read_text(encoding="utf-8") if context_path.is_file() else ""
    )

    if _global_dry_run(ctx):
        if "patch_proposal" not in spec.roles:
            typer.echo(
                f"error: engine {engine!r} is not registered for the 'patch_proposal' role",
                err=True,
            )
            raise typer.Exit(code=1)
        # Gate the SAME assembled instruction the live path sends (task + conventions +
        # footprint + the JSON contract), not just the raw task.
        if agentic:
            outbound = patch_proposal._assemble_agentic_task(
                task, cleaned_footprint, project_context_text
            )
        else:
            outbound = patch_proposal._assemble_prompt(
                task, allowed_footprint=cleaned_footprint,
                project_context_text=project_context_text,
            )
        _print_engine_dry_run(
            "propose" + (" --agentic" if agentic else ""),
            gates=_engine_dry_run_gates(outbound, project_context_text, max_bytes=200_000),
            facts=[
                ("engine", engine),
                ("channel", _grok_channel_note(engine)),
                ("footprint", ", ".join(cleaned_footprint)),
                ("would send", "the assembled patch prompt — task from "
                               f"{_payload_origin(task_file, '--task-file', task)} + conventions "
                               f"+ footprint + the JSON contract, {len(outbound.encode('utf-8'))} "
                               "bytes total"),
                ("limits", f"--max-tokens {max_tokens}"
                           + (f", --max-iterations {max_iterations}" if agentic else "")),
                ("worktree", "no worktree is created by a dry-run (live: created only after "
                             "the gated reply is parsed; never this working tree)"),
            ],
            later_payloads=_LATER_PAYLOADS_UNENUMERABLE if agentic else None,
        )

    # Prefer the local grok CLI: it edits a bubblewrap-sandboxed worktree directly (real
    # file access), and Cohort emits that worktree's diff as the proposal — reviewed like
    # any propose output, never auto-applied. grok-only; a gate refusal exits, never falls
    # back to the API. Other engines stay on the API-direct patch_proposal path below.
    from .engines import cli_doer
    from .engines import patch_proposal

    _grok_cli_broken = cli_doer.cli_known_broken("grok") if _is_grok_engine(engine) else None
    if _grok_cli_broken:
        # Skip a launch we already know ends at the vendor. Announced, and short-lived, so
        # a CLI fixed upstream is retried soon rather than being written off permanently.
        typer.echo(
            f"note: skipping the local grok CLI — it failed recently ({_grok_cli_broken}). "
            "Using xAI API-direct. Retried automatically within a few hours.",
            err=True,
        )
    if _is_grok_engine(engine) and not _grok_cli_broken and cli_doer._grok_cli_available():
        typer.echo(
            "note: using the local grok CLI (bubblewrap-sandboxed, worktree-isolated)",
            err=True,
        )
        try:
            result = cli_doer.run_grok_doer(
                task,
                repo_root=repo_root,
                footprint=cleaned_footprint,
                project_context_text=project_context_text,
            )
        except engine_gates.EgressBlockedError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=1)
        except engine_gates.SecretFoundError as exc:
            typer.echo(f"error: {exc}. Nothing was applied.", err=True)
            raise typer.Exit(code=1)
        except engine_gates.GateError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=1)
        except cli_doer.DoerUnavailableError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2)
        except cli_doer.DoerError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=1)
        except patch_proposal.ProposalError as exc:
            # worktree creation failed (e.g. a git error) — surface it cleanly, never
            # traceback, and never fall back to the API after starting the CLI path.
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=1)

        if not result.changed_files:
            typer.echo(
                f"the grok CLI proposed no changes (exit {result.returncode}).", err=True
            )
            typer.echo(f"worktree: {result.worktree}")
            raise typer.Exit(code=1)
        _warn_if_doer_exited_nonzero(result)
        for path in result.changed_files:
            typer.echo(f"  changed: {_display_safe(path)}")
        typer.echo(f"worktree: {result.worktree}")
        if result.footprint_violations:
            # Match the API propose path's strict --footprint semantics: a scope violation
            # is a REJECTION, not an advisory note. Nothing was applied (grok's writes are
            # confined to the throwaway worktree); the worktree is left only for inspection.
            # Exit non-zero so the proposal is treated as failed regardless of which channel
            # (CLI vs API) produced it — the preference must not silently weaken --footprint.
            typer.echo(
                "footprint violations (grok edited paths outside the declared scope):",
                err=True,
            )
            for violation in result.footprint_violations:
                typer.echo(f"  ! {_display_safe(violation)}", err=True)
            typer.echo(
                "REJECTED: the proposal edited paths outside --footprint; treat it as "
                "failed (the API path rejects the same violation). Nothing was applied.",
                err=True,
            )
            raise typer.Exit(code=1)
        typer.echo(
            "review the proposed diff in the worktree, run the tests, then integrate — "
            "nothing was committed, nothing was auto-applied, and this repo's working "
            "tree is unchanged.",
            err=True,
        )
        raise typer.Exit(code=0)
    if _is_grok_engine(engine) and not _grok_cli_broken:
        # --agentic runs the read-only toolbox over this repo, so file contents DO reach
        # xAI (gated per read); the one-shot path sends only the packaged task. Naming the
        # wrong one here misdescribes the egress at the moment the human consents to it.
        typer.echo(
            "note: grok CLI/bwrap not found — using xAI API-direct ("
            + ("gated read-only repo access" if agentic else "no local file access")
            + ")",
            err=True,
        )

    try:
        if agentic:
            transcript = _next_transcript_path(repo_root, None)
            outcome = patch_proposal.propose_patch_agentic(
                engine,
                task,
                repo_root=repo_root,
                allowed_footprint=cleaned_footprint,
                project_context_text=project_context_text,
                max_iterations=max_iterations,
                max_tokens=max_tokens,
                transcript_path=transcript,
            )
            typer.echo(f"exploration transcript: {transcript}", err=True)
        else:
            outcome = patch_proposal.propose_patch(
                engine,
                task,
                repo_root=repo_root,
                allowed_footprint=cleaned_footprint,
                project_context_text=project_context_text,
                max_tokens=max_tokens,
            )
    except engine_gates.EgressBlockedError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except engine_gates.PathViolationError as exc:
        typer.echo(
            f"error: the proposed patch was rejected — {exc}. Nothing was applied.",
            err=True,
        )
        raise typer.Exit(code=1)
    except engine_gates.SecretFoundError as exc:
        typer.echo(f"error: {exc}. Nothing was applied.", err=True)
        raise typer.Exit(code=1)
    except engine_gates.GateError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except engine_xai.EngineAuthError:
        typer.echo(
            "error: GROK_API_KEY is unset or was rejected by xAI; export a developer "
            "key from https://console.x.ai and retry",
            err=True,
        )
        raise typer.Exit(code=1)
    except engine_xai.EngineError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except PatchError as exc:
        typer.echo(f"error: could not use the engine's proposal — {exc}", err=True)
        raise typer.Exit(code=1)
    except patch_proposal.ProposalError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)

    # The summary, proposed paths, and commit subject all originate in the engine's
    # (untrusted) reply; escape control characters before echoing so an embedded ANSI
    # sequence cannot manipulate the reviewer's terminal.
    typer.echo(f"summary: {_display_safe(outcome.summary)}")
    for path in outcome.manifest.changed:
        typer.echo(f"  changed: {_display_safe(path)}")
    for path in outcome.manifest.created:
        typer.echo(f"  created: {_display_safe(path)}")
    if outcome.risk_labels:
        typer.echo(f"risk: {', '.join(outcome.risk_labels)}")
    typer.echo(f"worktree: {outcome.worktree}")
    typer.echo("suggested commit message:")
    for line in outcome.suggested_commit_message.splitlines():
        typer.echo(f"  {_display_safe(line)}")
    typer.echo(
        "review the change in the worktree, run the tests, then merge — "
        "nothing was committed and this repo's working tree is unchanged.",
        err=True,
    )
    raise typer.Exit(code=0)


@engine_app.command("work")
def engine_work(
    ctx: typer.Context,
    engine: str = typer.Argument(..., help="Engine with a sandboxed CLI doer ('gpt' via its own sandbox, 'grok' via a bubblewrap jail)."),
    task_file: Optional[Path] = typer.Option(
        None, "--task-file", help="Path to the task. Omit to read from stdin.",
    ),
    footprint: list[str] = typer.Option(
        [], "--footprint", help="Repo-relative path/glob the change should stay within (repeatable; advisory — reported, not enforced by the sandbox).",
    ),
    model: Optional[str] = typer.Option(None, "--model", help="Model id override for the CLI."),
    allow_egress: bool = typer.Option(
        False, "--allow-egress", help="Permit the doer when run from a directory with no repository context (see engine consult).",
    ),
) -> None:
    """Dispatch a vendor's own agentic CLI as a WRITE doer, confined to a throwaway worktree.

    The CLI edits files directly (and may run its own tests) inside its OS sandbox, which
    is pinned to a fresh detached worktree — never this repo's working tree. The task is
    read from ``--task-file`` or stdin (never a shell argument) and egress-gated first.
    Nothing is committed or merged: review the diff in the worktree and integrate it, or
    discard the worktree. Codex (ChatGPT) is confined by its own sandbox; Grok is confined
    by a Cohort-imposed bubblewrap jail (requires ``bwrap``; without it grok is refused
    with a pointer to ``engine propose --agentic`` rather than run unsandboxed).
    """
    from .engines import cli_doer

    if task_file is not None:
        try:
            task = task_file.read_text(encoding="utf-8")
        except OSError as exc:
            typer.echo(f"error: could not read --task-file {task_file}: {exc}", err=True)
            raise typer.Exit(code=2)
    elif not sys.stdin.isatty():
        task = sys.stdin.read()
    else:
        typer.echo(
            "error: no task given — pass --task-file PATH or pipe the task to stdin "
            "(the task is never accepted as a shell argument)",
            err=True,
        )
        raise typer.Exit(code=2)
    if not task.strip():
        typer.echo("error: task is empty", err=True)
        raise typer.Exit(code=2)

    _guard_engine_egress_provenance(allow_egress)
    repo_root = find_repo_root(Path.cwd())
    context_path = repo_root / ".cohort" / "project_context.md"
    project_context_text = (
        context_path.read_text(encoding="utf-8") if context_path.is_file() else ""
    )
    cleaned_footprint = [e.strip() for e in footprint if e.strip()] or None

    if _global_dry_run(ctx):
        doer_name = engine.strip().lower()
        if doer_name in cli_doer._CODEX_ENGINE_ALIASES:
            doer = "codex CLI (confined by its own sandbox)"
        elif doer_name in cli_doer._GROK_ENGINE_ALIASES:
            doer = "grok CLI (confined by a bubblewrap jail)"
        else:
            typer.echo(f"error: no CLI doer for engine {engine!r}", err=True)
            raise typer.Exit(code=2)
        _print_engine_dry_run(
            "work",
            gates=_engine_dry_run_gates(task, project_context_text, max_bytes=None),
            facts=[
                ("doer", doer + (f" · model {model}" if model else "")),
                ("availability", _doer_availability_note(engine)),
                ("would expose", f"the task from {_payload_origin(task_file, '--task-file', task)} "
                                 "+ every tracked file of a fresh worktree at HEAD (the CLI reads "
                                 "and sends them), measured against the "
                                 f"{cli_doer._DEFAULT_MAX_WIRE_BYTES}-byte wire cap and "
                                 "secret-scanned at dispatch"),
                ("footprint (advisory)", ", ".join(cleaned_footprint) if cleaned_footprint else "(none)"),
                ("limits", f"doer timeout {cli_doer._DOER_TIMEOUT_SECONDS:g}s"),
                ("worktree", "no worktree is created by a dry-run (live: a detached worktree, "
                             "never this working tree)"),
            ],
            later_payloads=_LATER_PAYLOADS_UNENUMERABLE,
        )

    from .engines import gates as engine_gates
    try:
        result = cli_doer.run_doer(
            engine,
            task,
            repo_root=repo_root,
            model=model,
            footprint=cleaned_footprint,
            project_context_text=project_context_text,
        )
    except cli_doer.DoerUnavailableError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    except engine_gates.EgressBlockedError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except engine_gates.SecretFoundError as exc:
        typer.echo(f"error: {exc}. Nothing was sent.", err=True)
        raise typer.Exit(code=1)
    except cli_doer.DoerError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)

    if not result.changed_files:
        typer.echo(f"the doer made no changes (exit {result.returncode}).", err=True)
        typer.echo(f"worktree: {result.worktree}")
        raise typer.Exit(code=1)

    _warn_if_doer_exited_nonzero(result)

    for path in result.changed_files:
        typer.echo(f"  changed: {_display_safe(path)}")
    if result.footprint_violations:
        typer.echo("footprint violations (the doer edited paths outside the declared scope):", err=True)
        for v in result.footprint_violations:
            typer.echo(f"  ! {_display_safe(v)}", err=True)
    typer.echo(f"worktree: {result.worktree}")
    typer.echo(
        "review the diff in the worktree, run the tests, then integrate — nothing was "
        "committed and this repo's working tree is unchanged.",
        err=True,
    )
    raise typer.Exit(code=0)


@engine_app.command("ratchet")
def engine_ratchet(
    ctx: typer.Context,
    engine: str = typer.Argument(..., help="Proposing doer: 'gpt' (Codex) or 'grok' (agentic patch)."),
    evaluator: str = typer.Option(..., "--evaluator", help="Shell command, run in the worktree, that prints the objective number (e.g. 'pytest -q 2>&1 | tail -1')."),
    task_file: Optional[Path] = typer.Option(None, "--task-file", help="Path to the optimization task. Omit to read from stdin."),
    metric_regex: Optional[str] = typer.Option(None, "--metric-regex", help="Capture the metric with group 1 (default: last number in the output)."),
    goal: str = typer.Option("minimize", "--goal", help="'minimize' (default) or 'maximize' the metric."),
    budget: int = typer.Option(10, "--budget", help="Hard cap on iterations."),
    footprint: list[str] = typer.Option([], "--footprint", help="Scope for the change (repeatable)."),
    model: Optional[str] = typer.Option(None, "--model", help="Model id override for the doer."),
    allow_egress: bool = typer.Option(False, "--allow-egress", help="Permit the doer from a directory with no repo context."),
) -> None:
    """Climb a metric autonomously in a throwaway worktree, keeping only real gains.

    A metric-gated optimization loop (Karpathy's AutoResearch, adapted): each iteration a
    gated doer proposes one change in the worktree, ``--evaluator`` measures it, and the
    change is committed if the metric improved or reverted if not — up to ``--budget``
    iterations. Nothing touches this repo's working tree; review the staircase and the
    worktree, then merge via PR. The evaluator runs engine-written code, so it is confined (bubblewrap where available) — see /ratchet.
    """
    from .engines import ratchet
    from .engines import gates as engine_gates
    from .engines import cli_doer

    if task_file is not None:
        try:
            task = task_file.read_text(encoding="utf-8")
        except OSError as exc:
            typer.echo(f"error: could not read --task-file {task_file}: {exc}", err=True)
            raise typer.Exit(code=2)
    elif not sys.stdin.isatty():
        task = sys.stdin.read()
    else:
        typer.echo("error: no task given — pass --task-file PATH or pipe it to stdin", err=True)
        raise typer.Exit(code=2)

    _guard_engine_egress_provenance(allow_egress)
    repo_root = find_repo_root(Path.cwd())
    context_path = repo_root / ".cohort" / "project_context.md"
    project_context_text = (
        context_path.read_text(encoding="utf-8") if context_path.is_file() else ""
    )
    cleaned_footprint = [e.strip() for e in footprint if e.strip()] or None

    if _global_dry_run(ctx):
        doer_name = engine.strip().lower()
        if not task.strip():
            typer.echo("error: task is empty", err=True)
            raise typer.Exit(code=1)
        from .engines import UnknownEngineError, get_engine

        try:
            get_engine(doer_name)
        except UnknownEngineError:
            typer.echo(f"error: unknown ratchet engine {engine!r} (use 'gpt' or 'grok')", err=True)
            raise typer.Exit(code=1)
        _print_engine_dry_run(
            "ratchet",
            gates=_engine_dry_run_gates(task, project_context_text, max_bytes=None),
            facts=[
                ("doer", engine + (f" · model {model}" if model else "")),
                ("availability", _doer_availability_note(engine)),
                ("evaluator", f"{evaluator!r} (not run; live it runs in the worktree each iteration)"),
                ("budget", f"{budget} iterations · goal: {goal}"
                           + (f" · metric regex {metric_regex!r}" if metric_regex else "")),
                ("would expose first", f"the task from {_payload_origin(task_file, '--task-file', task)}"
                                       " + the tracked files of a fresh worktree at HEAD, measured "
                                       f"against the {cli_doer._DEFAULT_MAX_WIRE_BYTES}-byte wire cap "
                                       "at dispatch"),
                ("footprint", ", ".join(cleaned_footprint) if cleaned_footprint else "(none)"),
                ("limits", f"doer timeout {cli_doer._DOER_TIMEOUT_SECONDS:g}s per iteration"),
                ("worktree", "no worktree is created by a dry-run (live: one detached worktree "
                             "for the whole climb, never this working tree)"),
            ],
            later_payloads="each iteration re-dispatches the doer against the evolving worktree; "
                           + _LATER_PAYLOADS_UNENUMERABLE,
        )

    try:
        result = ratchet.run_ratchet(
            engine, task, repo_root=repo_root, evaluator_cmd=evaluator,
            metric_regex=metric_regex, goal=goal, budget=budget,
            footprint=cleaned_footprint, model=model,
            project_context_text=project_context_text,
        )
    except cli_doer.DoerUnavailableError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    except engine_gates.EgressBlockedError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except engine_gates.SecretFoundError as exc:
        typer.echo(f"error: {exc}. Nothing was sent.", err=True)
        raise typer.Exit(code=1)
    except ratchet.RatchetError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except engine_gates.GateError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)

    # The staircase.
    typer.echo(f"baseline: {result.baseline}  →  best: {result.best}  ({result.goal})")
    kept = sum(1 for s in result.steps if s.kept)
    typer.echo(f"{kept}/{len(result.steps)} iterations improved the metric")
    for s in result.steps:
        mark = "✓ keep" if s.kept else "· revert"
        typer.echo(f"  i{s.iteration}: {s.metric}  {mark}  ({_display_safe(s.note)})")
    typer.echo(f"ledger: {result.ledger_path}")
    typer.echo(f"worktree: {result.worktree}")
    if result.improved:
        typer.echo(
            "review the accumulated diff in the worktree and merge via PR — nothing "
            "touched this repo's working tree.",
            err=True,
        )
    else:
        typer.echo("no improvement found within the budget; the worktree can be discarded.", err=True)
    raise typer.Exit(code=0 if result.improved else 1)


@my_office_app.command("sync")
def my_office_sync(
    ctx: typer.Context,
    remote: Optional[str] = typer.Option(
        None, "--remote", help="Set the Git remote URL to sync my office to/from (once)."
    ),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Sync my office (~/.cohort/my) with its Git remote, then recompile.

    Backs the personal layer with a Git repo so your agents/skills/settings follow
    you across machines. Fast-forwards from the remote first (refuses a diverged
    history), commits your local changes on top, pushes, and recompiles so anything
    pulled is placed. The personal layer is pushed wholesale — don't store secrets
    in ~/.cohort/my.
    """
    from .myoffice import MySyncError, do_my_sync

    effective_dry_run = dry_run or _global_dry_run(ctx)
    try:
        report = do_my_sync(Path.home(), remote=remote, dry_run=effective_dry_run)
    except MySyncError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)

    def human(r: dict) -> None:
        if r.get("dry_run"):
            typer.echo(f"my-office sync (dry-run) → remote {r.get('remote') or '(none set)'}")
            return
        bits = []
        if r.get("pulled"):
            bits.append("pulled")
        if r.get("pushed"):
            bits.append("pushed")
        typer.echo(f"my-office sync: {', '.join(bits) or 'up to date'} · {r['remote']}"
                   + (" · recompiled" if r.get("recompiled") else ""))
        if r.get("recompile_failed"):
            # The sync itself succeeded, but nothing pulled was placed — say so, because
            # an empty `recompiled` otherwise reads exactly like "nothing installed".
            typer.echo(
                "  ⚠ the sync succeeded but placing the pulled artifacts into your IDEs "
                f"failed ({r['recompile_failed']}). Your IDE files are STALE — run "
                "`cohort recompile` (or `cohort relink` if the install moved) to place them.",
                err=True,
            )
        if r.get("quarantine_state_unreadable"):
            typer.echo(
                f"  ⚠ quarantine state is unreadable — every pulled "
                f"{_quarantine_help.gated_kinds_phrase()} is withheld. Run `cohort "
                "my-office review` to repair and see what is held."
            )
        held = r.get("quarantined") or []
        if held:
            typer.echo(
                f"  ⚠ withheld {len(held)} pulled artifact(s) pending review: "
                + ", ".join(held)
                + "\n    They will NOT activate until you run `cohort my-office review` "
                "and `cohort my-office approve`."
            )

    _emit(report, json_output, human)
    # The remote is current but the IDE files are stale: that is a failure a script must
    # see, not a green exit with a warning it never reads (#270).
    raise typer.Exit(code=1 if report.get("recompile_failed") else 0)


@my_office_app.command("review")
def my_office_review(
    json_output: bool = typer.Option(False, "--json"),
    reset: bool = typer.Option(
        False, "--reset",
        help="Rebuild the pending list from disk, fail closed: every gated artifact in "
        "~/.cohort/my/canonical is withheld until approved. The repair for an unreadable "
        "quarantine store.",
    ),
) -> None:
    """List pulled-but-unreviewed artifacts held back by the quarantine (#107).

    ``my-office sync`` withholds {kinds} a pull introduced — each is an
    auto-activating sink (a hook runs on IDE events, a memory loads into every
    session, a skill's/agent's description auto-loads too and is model-invocable
    or -spawnable), so on a shared remote they are all prompt-injection risks.
    They stay withheld from *every* recompile until you review the file in
    ~/.cohort/my/canonical and run ``my-office approve``.
    """
    from . import quarantine
    from .install_model import CohortPaths

    paths = CohortPaths.for_global(Path.home())
    if reset:
        pending = quarantine.reset_pending(paths.state, paths.my)
    else:
        try:
            pending = quarantine.reconcile(paths.state, paths.my)  # prune stale, then list
        except quarantine.QuarantineStateError as exc:
            typer.echo(
                f"error: {exc}\nThe quarantine state is unreadable, so every pulled "
                f"{quarantine.gated_kinds_phrase()} stays withheld. Run `cohort my-office "
                "review --reset` to rebuild it from disk (every gated artifact in "
                "~/.cohort/my/canonical becomes pending), then approve what you have reviewed.",
                err=True,
            )
            raise typer.Exit(code=1)
    report = {
        "action": "my-office-review", "reset": reset,
        "pending": [a.to_dict() for a in pending],
    }

    def human(r: dict) -> None:
        items = r["pending"]
        if r["reset"]:
            typer.echo(
                f"my-office review: rebuilt the quarantine from disk — {len(items)} gated "
                "artifact(s) now pending (withheld from every recompile until approved)."
            )
        elif not items:
            typer.echo("my-office review: nothing pending — no pulled artifacts awaiting approval.")
        else:
            typer.echo(
                f"my-office review: {len(items)} pulled artifact(s) awaiting approval "
                "(withheld from every recompile until approved):"
            )
        if not items:
            return
        for a in items:
            typer.echo(f"  • {a['kind']} {a['name']}  ({a['content_hash'][:12]}…)")
        typer.echo(
            "Review each file in ~/.cohort/my/canonical, then "
            "`cohort my-office approve <name>` (or --all)."
        )

    _emit(report, json_output, human)
    raise typer.Exit(code=0)


# #300 item 2: the docstring above names every GATED_KINDS entry — single-sourced
# here rather than hand-listed, so a future gated kind is reflected in `--help`
# without a separate text edit.
my_office_review.__doc__ = my_office_review.__doc__.format(
    kinds=_quarantine_help.gated_kinds_phrase(plural=True)
)


@my_office_app.command("approve")
def my_office_approve(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(
        None,
        help="The artifact name to approve. If one name has two pending records with "
        "different content, select one with 'name@hashprefix'.",
    ),
    approve_all: bool = typer.Option(False, "--all", help="Approve every pending artifact."),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Clear the quarantine for reviewed artifacts, then recompile so they activate.

    Approve pins nothing forever: it clears the exact bytes you reviewed. If the same
    name is later pulled with different content, it is quarantined afresh — and if that
    leaves two pending records under one name, approving the bare name is refused;
    disambiguate with ``name@hashprefix`` (the prefix shown by ``my-office review``).
    """
    from . import quarantine
    from .install_model import CohortPaths
    from .myoffice import _RecompileFailed, _recompile_if_installed

    if not approve_all and not name:
        typer.echo("error: give an artifact name, or pass --all", err=True)
        raise typer.Exit(code=1)

    dry_run = _global_dry_run(ctx)
    paths = CohortPaths.for_global(Path.home())
    try:
        cleared = quarantine.approve(
            paths.state, [name] if name else [], approve_all=approve_all, dry_run=dry_run
        )
    except quarantine.AmbiguousApprovalError as exc:
        # A bare name maps to >1 pending hash; approving would guess which bytes were
        # reviewed (and clear an unreviewed record sharing the name). Print the message
        # (it lists the pending hashes) and exit non-zero cleanly — never a traceback.
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except quarantine.QuarantineStateError as exc:
        typer.echo(
            f"error: {exc}\nRefusing to approve against unreadable state. Delete the "
            "file to reset, then re-sync to re-record what is pending.",
            err=True,
        )
        raise typer.Exit(code=1)
    if dry_run:
        _emit_approve_dry_run("my-office approve", cleared, json_output)
    recompiled: object = False
    recompile_failed: Optional[str] = None
    if cleared:
        try:
            recompiled = _recompile_if_installed(Path.home())
        except _RecompileFailed as exc:
            # Approval already happened; report the placement failure rather than
            # reporting an approval that quietly did not reach the IDEs.
            recompile_failed = str(exc)
    report = {"action": "my-office-approve", "dry_run": False, "approved": cleared,
              "recompiled": recompiled, "recompile_failed": recompile_failed}

    def human(r: dict) -> None:
        if not r["approved"]:
            typer.echo("my-office approve: nothing matched (already approved, or wrong name?).")
            return
        typer.echo(
            "my-office approve: cleared " + ", ".join(r["approved"])
            + (" · recompiled" if r["recompiled"]
               else " — run `cohort recompile` to place them.")
        )

    _emit(report, json_output, human)
    raise typer.Exit(code=0)


def _emit_approve_dry_run(command: str, would_clear: list[str], json_output: bool) -> None:
    """Report what an approve would release under ``--dry-run`` and exit 0.

    ``would_clear`` came from the same selector the live approve uses (so an ambiguous
    name already refused above); nothing was saved and no recompile runs.
    """
    report = {"action": command.replace(" ", "-"), "dry_run": True, "would_approve": would_clear}

    def human(r: dict) -> None:
        if not r["would_approve"]:
            typer.echo(f"(dry-run) {command}: nothing matched (already approved, or wrong name?).")
            return
        typer.echo(
            f"(dry-run) {command}: would clear " + ", ".join(r["would_approve"])
            + " and recompile so they activate — nothing changed."
        )

    _emit(report, json_output, human)
    raise typer.Exit(code=0)


@office_app.command("review")
def office_review(
    json_output: bool = typer.Option(False, "--json"),
    reset: bool = typer.Option(
        False, "--reset",
        help="Rebuild the pending list from the office source, fail closed: every gated "
        "office artifact the trusted baseline does not vouch for is withheld until "
        "approved (with no readable baseline, every one of them). The repair for an "
        "unreadable office quarantine store.",
    ),
    withhold_all: bool = typer.Option(
        False, "--all",
        help="With --reset: withhold every gated office artifact regardless of the "
        "trusted baseline. Use it when the baseline itself may be over-trusting (a "
        "pre-fix Cohort folded pulled identities into it before review).",
    ),
) -> None:
    """List office-layer artifacts an update pull held back for review (F3).

    ``cohort update`` fast-forwards the shared office source. On a shared office remote
    an update pull can introduce an auto-activating gated artifact (hook/memory/skill/
    agent) a recompile would otherwise place with no review. Those are withheld from
    every recompile until you review the file in the office source's canonical/ and run
    ``cohort office approve``.
    """
    from . import quarantine
    from .install_model import CohortPaths
    from .source import resolve_source_lenient

    paths = CohortPaths.for_global(Path.home())
    if withhold_all and not reset:
        typer.echo("error: --all only applies with --reset", err=True)
        raise typer.Exit(code=1)
    baseline_trusted: Optional[bool] = None
    if reset:
        # The same resolution the recompile uses, so the rebuilt store gates exactly
        # the tree that will be placed — never a different clone.
        source = resolve_source_lenient(Path.home())
        if source is None:
            typer.echo(
                "error: cannot rebuild the office quarantine — the office source could "
                "not be resolved (set COHORT_SOURCE or pass through `cohort install`).",
                err=True,
            )
            raise typer.Exit(code=1)
        outcome = quarantine.reset_office_pending(
            paths.state, source, ignore_baseline=withhold_all
        )
        keys = {a.key for a in outcome.pending}
        baseline_trusted = outcome.baseline_trusted
    else:
        try:
            keys = quarantine.office_pending_keys(paths.state)
        except quarantine.QuarantineStateError as exc:
            typer.echo(
                f"error: {exc}\nThe office quarantine state is unreadable, so every "
                "update-pulled office artifact stays withheld. Run `cohort office review "
                "--reset` to rebuild it from the office source, then approve what you "
                "have reviewed.",
                err=True,
            )
            raise typer.Exit(code=1)
    report = {
        "action": "office-review",
        "reset": reset,
        "withhold_all": withhold_all,
        "baseline_trusted": baseline_trusted,
        "pending": [
            {"kind": k, "name": n, "content_hash": h} for (k, n, h) in sorted(keys)
        ],
    }

    def human(r: dict) -> None:
        items = r["pending"]
        if r["reset"] and r["withhold_all"]:
            typer.echo(
                f"office review: rebuilt the office quarantine ignoring the baseline — "
                f"{len(items)} gated artifact(s) withheld until approved."
            )
        elif r["reset"] and not r["baseline_trusted"]:
            typer.echo(
                "office review: no trusted baseline found; rebuilt the office quarantine "
                f"from the source — {len(items)} gated artifact(s) withheld until "
                "approved. Approve what you recognise."
            )
        elif r["reset"]:
            typer.echo(
                f"office review: rebuilt the office quarantine from the source — "
                f"{len(items)} gated artifact(s) not in the trusted baseline now pending "
                "(withheld from every recompile until approved).\n"
                "  Identities a pre-fix Cohort already folded into the baseline before "
                "review cannot be told from trusted ones; run `cohort office review "
                "--reset --all` to withhold every gated office artifact instead."
            )
        elif not items:
            typer.echo(
                "office review: nothing pending — no update-pulled office artifacts "
                "awaiting approval."
            )
        else:
            typer.echo(
                f"office review: {len(items)} office artifact(s) awaiting approval "
                "(withheld from every recompile until approved):"
            )
        if not items:
            return
        for a in items:
            typer.echo(f"  • {a['kind']} {a['name']}  ({a['content_hash'][:12]}…)")
        typer.echo(
            "Review each file in the office source's canonical/, then "
            "`cohort office approve <name>` (or --all)."
        )

    _emit(report, json_output, human)
    raise typer.Exit(code=0)


@office_app.command("approve")
def office_approve(
    ctx: typer.Context,
    name: Optional[str] = typer.Argument(
        None,
        help="Office artifact name to approve. If one name has two pending records "
        "with different content, select one with 'name@hashprefix'.",
    ),
    approve_all: bool = typer.Option(False, "--all", help="Approve every pending office artifact."),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Clear the office-layer quarantine for reviewed artifacts, then recompile.

    The office analogue of ``my-office approve``: same content-addressed semantics, so
    a bare name matching two distinct pending hashes is refused (disambiguate with
    ``name@hashprefix``).
    """
    from . import quarantine
    from .install_model import CohortPaths
    from .myoffice import _RecompileFailed, _recompile_if_installed

    if not approve_all and not name:
        typer.echo("error: give an artifact name, or pass --all", err=True)
        raise typer.Exit(code=1)

    dry_run = _global_dry_run(ctx)
    paths = CohortPaths.for_global(Path.home())
    try:
        cleared = quarantine.approve_office(
            paths.state, [name] if name else [], approve_all=approve_all, dry_run=dry_run
        )
    except quarantine.AmbiguousApprovalError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except quarantine.QuarantineStateError as exc:
        typer.echo(
            f"error: {exc}\nRefusing to approve against unreadable state. Delete the "
            "file to reset, then re-run `cohort update` to re-record what is pending.",
            err=True,
        )
        raise typer.Exit(code=1)
    if dry_run:
        _emit_approve_dry_run("office approve", cleared, json_output)
    recompiled: object = False
    recompile_failed: Optional[str] = None
    if cleared:
        try:
            recompiled = _recompile_if_installed(Path.home())
        except _RecompileFailed as exc:
            # Approval already happened; report the placement failure rather than
            # reporting an approval that quietly did not reach the IDEs.
            recompile_failed = str(exc)
    report = {"action": "office-approve", "dry_run": False, "approved": cleared,
              "recompiled": recompiled, "recompile_failed": recompile_failed}

    def human(r: dict) -> None:
        if not r["approved"]:
            typer.echo("office approve: nothing matched (already approved, or wrong name?).")
            return
        typer.echo(
            "office approve: cleared " + ", ".join(r["approved"])
            + (" · recompiled" if r["recompiled"]
               else " — run `cohort recompile` to place them.")
        )

    _emit(report, json_output, human)
    raise typer.Exit(code=0)


def _emit(report: dict, json_output: bool, human) -> None:
    if json_output:
        typer.echo(_json.dumps(report, indent=2))
    else:
        human(report)


@app.command()
def init(
    ctx: typer.Context,
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    force: bool = typer.Option(False, "--force", help="Restore Cohort blocks the user removed/edited."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the plan; change nothing."),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Scaffold the project home and wire the context into Claude memory."""
    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    try:
        source_path = resolve_source(source)
    except SourceUnresolved as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    repo = find_repo_root(Path.cwd())
    if repo == Path.home():
        # $HOME's .cohort is the global office home; a project init here would
        # rewire the global CLAUDE.md managed block with the project import.
        typer.echo(
            "error: refusing to init the home directory as a Cohort project "
            "(it is the global office's home) — run init inside a repository",
            err=True,
        )
        raise typer.Exit(code=2)
    report = do_init(
        repo, source_path, effective_dry_run, force, home=Path.home()
    )
    if "error" in report:
        typer.echo(f"error: {report['error']}", err=True)
        raise typer.Exit(code=1)

    def human(r: dict) -> None:
        for op in r["ops"]:
            typer.echo(f"{op['status']:>8}  {op['op']} {op['dest']}")
        s = r["summary"]
        typer.echo(f"init: applied {s['applied']} · skipped {s['skipped']}")
        if not r.get("dry_run"):
            typer.echo(
                "project office ready: .cohort/project_context.md is now loaded into this "
                "repo's Claude memory; the global roster is unchanged. Next: /project-setup "
                "(in your IDE) or `cohort add-specialist`."
            )

    _emit(report, json_output, human)
    if report.get("diverged"):
        typer.echo(
            "warning: a Cohort-managed block (e.g. the Claude @import wiring) was "
            "edited or removed; left as-is. Run `cohort init --force` to restore it.",
            err=True,
        )
    raise typer.Exit(code=0)


@app.command()
def snapshot(
    ctx: typer.Context,
    dry_run: bool = typer.Option(False, "--dry-run"),
    refresh_index: bool = typer.Option(False, "--refresh-index", help="Also regenerate the index."),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Write a dated session snapshot (one unique file; conflict-free)."""
    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    report = do_snapshot(find_repo_root(Path.cwd()), effective_dry_run, refresh_index)
    if "error" in report:
        typer.echo(f"error: {report['error']}", err=True)
        raise typer.Exit(code=1)
    _emit(report, json_output, lambda r: typer.echo(
        f"snapshot: {'(dry-run) ' if r['dry_run'] else ''}sessions/{r['file']}"))
    raise typer.Exit(code=0)


@context_app.command("refresh")
def context_refresh(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", help="Restore a user-removed/edited index block."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Regenerate the managed Recent-sessions index in project_context.md."""
    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    report = do_context_refresh(find_repo_root(Path.cwd()), effective_dry_run, force)
    if "error" in report:
        typer.echo(f"error: {report['error']}", err=True)
        raise typer.Exit(code=1)
    _emit(report, json_output, lambda r: typer.echo(
        f"context refresh: {'changed' if r.get('changed') else 'no change'}"))
    if report.get("diverged"):
        typer.echo(
            "warning: the managed Recent-sessions block was edited or removed; left "
            "as-is. Run `cohort context refresh --force` to restore it.",
            err=True,
        )
    raise typer.Exit(code=0)


@app.command()
def deinit(
    ctx: typer.Context,
    purge: bool = typer.Option(False, "--purge", help="Also remove git-tracked content."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Reverse the project install (preserving team content unless --purge)."""
    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    report = do_deinit(_project_root_or_exit("deinit"), purge, effective_dry_run, home=Path.home())

    def human(r: dict) -> None:
        if r.get("nothing"):
            typer.echo("nothing to deinit")
            return
        if r["dry_run"]:
            for op in r["ops"]:
                typer.echo(f"{op['action']:>6}  {op['op']} {op['dest']}")
            return
        s = r["summary"]
        typer.echo(
            f"deinit{' --purge' if r['purge'] else ''}: removed {s['removed']} · "
            f"restored {s['restored']} · preserved {s['preserved']}"
        )

    _emit(report, json_output, human)
    raise typer.Exit(code=0)


@app.command()
def projects(json_output: bool = typer.Option(False, "--json")) -> None:
    """List the Cohort projects on this machine (every repo you've `cohort init`ed)."""
    items = list_projects(Path.home())
    if json_output:
        typer.echo(_json.dumps({"projects": items}, indent=2))
        raise typer.Exit(code=0)
    if not items:
        typer.echo("No Cohort projects registered yet — run `cohort init` in a repository.")
        raise typer.Exit(code=0)
    for it in items:
        wiring = "" if it["wiring"] == "present" else f" · wiring {it['wiring']}"
        typer.echo(f"  {it['name']}  ({it['specialists']} specialist"
                   f"{'s' if it['specialists'] != 1 else ''}{wiring})  {it['path']}")
    raise typer.Exit(code=0)


def _resolve_layer_alias(primary: str, alias: Optional[str]) -> str:
    """Reconcile a canonical ``--to``/``--layer`` option with its hidden alias
    (#300 item 3: the two flags name the same "my|office[|project]" domain
    across commands — kept as aliases rather than renamed, since the flag names
    are public API). The alias wins only when the caller actually passed it;
    otherwise the canonical option's own value (default or explicit) is used
    unchanged, so downstream domain validation still reports the same message
    shape regardless of which spelling was used.
    """
    return alias if alias is not None else primary


def _echo_layer_note(report: dict) -> None:
    """Say where an authored artifact landed and how to choose the other layer."""
    if report.get("dry_run"):
        return
    if report.get("layer") == "my":
        typer.echo(
            "added to my office (~/.cohort/my) — updates and proposals never touch it; "
            "use `--to office` to author into the shared clone instead.",
            err=True,
        )
        if report.get("first_my_write"):
            typer.echo(
                "note: my office is not version-controlled — `git init ~/.cohort/my` "
                "if you want history/backup.",
                err=True,
            )
    elif report.get("layer") == "office":
        typer.echo(
            "added to the office layer (the shared source clone) — commit it, or open "
            "a PR on your company fork so the whole org benefits.",
            err=True,
        )


@app.command("add-agent")
def add_agent(
    ctx: typer.Context,
    name: Optional[str] = typer.Option(None, "--name", help="Agent slug (kebab-case)."),
    display_name: Optional[str] = typer.Option(None, "--display-name"),
    department: Optional[str] = typer.Option(None, "--department"),
    topology: str = typer.Option("specialist", "--topology", help="specialist | generalist"),
    description: Optional[str] = typer.Option(None, "--description"),
    to: str = typer.Option(
        "my", "--to",
        help="my (default: the personal layer, ~/.cohort/my) | office (the shared clone).",
    ),
    layer: Optional[str] = typer.Option(None, "--layer", hidden=True, help="Alias for --to."),
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Author a new agent into the global roster (my office by default), then recompile."""
    from .roster import AddAgentError, do_add_agent, prompt_add_agent_inputs

    to = _resolve_layer_alias(to, layer)
    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    try:
        source_path = resolve_source(source)
    except SourceUnresolved as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    if name is None:
        inputs = prompt_add_agent_inputs()
    else:
        inputs = {
            "name": name, "display_name": display_name or name,
            "department": department or "General", "topology": topology,
            "description": description or f"{display_name or name} advisor.",
        }
    try:
        report = do_add_agent(
            source_path, Path.home(), inputs["name"], inputs["display_name"],
            inputs["department"], inputs["topology"], inputs["description"], effective_dry_run,
            to=to,
        )
    except AddAgentError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    _emit(report, json_output, lambda r: typer.echo(
        f"add-agent: {'(dry-run) ' if r['dry_run'] else ''}{r['name']} → {r['path']}"))
    _echo_layer_note(report)
    raise typer.Exit(code=0)


@app.command("adopt")
def adopt(
    ctx: typer.Context,
    path: str = typer.Argument(
        ..., help="A native Claude agent/command .md file, OR a whole .claude/agents/ directory."
    ),
    to: str = typer.Option(
        "my", "--to", help="Where to import: 'my' (your office, advisory) or 'project' (this repo)."
    ),
    description: Optional[str] = typer.Option(
        None, "--description", help="Single file: required if the file's frontmatter has none."
    ),
    department: Optional[str] = typer.Option(None, "--department", help="Agents only; default: Imported."),
    display_name: Optional[str] = typer.Option(None, "--display-name", help="Single file, --to my only."),
    advisory_only: bool = typer.Option(
        False, "--advisory-only", help="Skip write-capable (doer) agents instead of importing them."
    ),
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Bring pre-existing native Claude agents/commands into the office.

    A single file OR a whole `.claude/agents/` directory. `--to project` imports
    into this repo's project tier, PRESERVING write-capable "doer" agents (tools
    kept); `--to my` (default) imports into your office, where the advisory-only
    safety invariant applies (a doer is imported read-only and flagged). Originals
    are backed up under ~/.cohort/state/adopt-backups/, never deleted.
    """
    from .adopt import AdoptError, do_adopt

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    if to not in ("my", "project"):
        typer.echo("error: --to must be my|project", err=True)
        raise typer.Exit(code=2)

    # Single loose file → my, with no import-only flags: the classic single-file
    # adopt (keeps its precise message + backup path). Everything else — a
    # directory, or --to project, or --advisory-only — goes through the importer.
    single = Path(path).expanduser().is_file()
    if single and to == "my" and not advisory_only:
        try:
            source_path = resolve_source(source)
            report = do_adopt(
                Path.home(), source_path, Path(path),
                description=description, department=department, display_name=display_name,
                dry_run=effective_dry_run,
            )
        except SourceUnresolved as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2)
        except AdoptError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=1)
        _emit(report, json_output, lambda r: typer.echo(
            f"adopt: {'(dry-run) ' if r['dry_run'] else ''}{r['kind']} {r['name']} → {r['path']}"))
        if report.get("advisory_enforced"):
            typer.echo(
                "note: adopted agents are advisory read-only in your office (a synced tier); "
                "use `--to project` to keep a write-capable agent as a project doer.", err=True)
        raise typer.Exit(code=0)

    from .adopt import do_import_agents
    try:
        # source is only needed to recompile the global tier (--to my)
        source_path = resolve_source(source) if to == "my" else Path.cwd()
        report = do_import_agents(
            Path.home(), source_path, Path(path),
            to=to, department=department, advisory_only=advisory_only, dry_run=effective_dry_run,
        )
    except SourceUnresolved as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    except AdoptError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    if json_output:
        typer.echo(_json.dumps(report))
        raise typer.Exit(code=0)
    pre = "(dry-run) " if report["dry_run"] else ""
    where = "this project" if to == "project" else "your office"
    typer.echo(f"import: {pre}{len(report['imported'])} agent(s) → {where}")
    for a in report["imported"]:
        kind = "doer" if a.get("as_doer") or a.get("was_doer") else "advisory"
        typer.echo(f"  - {a['name']} ({kind})")
    for s in report.get("skipped", []):
        typer.echo(f"  - {s['name']}: {s['reason']}", err=True)
    if report.get("doers_downgraded"):
        typer.echo(
            f"note: {', '.join(report['doers_downgraded'])} had write tools but were imported "
            "read-only (your office is a synced, advisory-only tier). Use `--to project` to keep "
            "them as doers.", err=True)
    _warn_project_doers(report)  # loud disclosure of placed write-capable agents
    raise typer.Exit(code=0)


@app.command()
def personalize(
    ctx: typer.Context,
    kind: str = typer.Argument(..., help="agent | command | memory | hook | skill"),
    name: str = typer.Argument(..., help="The office artifact to copy into my office."),
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Copy an office artifact into my office as a deliberate override, then recompile.

    The copy carries the override marker, so it replaces the office version at
    compile time; `cohort status` flags it if the office version later changes
    (stale) or disappears (dangling).
    """
    from .roster import PersonalizeError, do_personalize

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    try:
        source_path = resolve_source(source)
    except SourceUnresolved as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    try:
        report = do_personalize(source_path, Path.home(), kind, name, effective_dry_run)
    except PersonalizeError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    _emit(report, json_output, lambda r: typer.echo(
        f"personalize: {'(dry-run) ' if r['dry_run'] else ''}{r['kind']} {r['name']} → {r['path']}"))
    if not report.get("dry_run"):
        typer.echo(
            "your copy now overrides the office version — edit it, then `cohort recompile`. "
            "status will flag it if the office version changes or disappears.",
            err=True,
        )
    if report.get("first_my_write"):
        typer.echo(
            "note: my office is not version-controlled — `git init ~/.cohort/my` "
            "if you want history/backup.",
            err=True,
        )
    raise typer.Exit(code=0)


@app.command("try")
def try_agent(
    ctx: typer.Context,
    agent: str = typer.Argument(
        ..., help="Agent name (office roster or my office) or a path to a draft .md file."
    ),
    place: bool = typer.Option(
        False, "--place",
        help="Also install it as a trial project specialist in the current repo "
        "(project agents override the global roster) so you can invoke it live.",
    ),
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Preview a compiled agent (the exact system prompt Claude loads) before installing it."""
    from .trial import TryError, do_try

    try:
        source_path = resolve_source(source)
    except SourceUnresolved as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    repo = find_repo_root(Path.cwd()) if place else None
    try:
        report = do_try(
            source_path, Path.home(), agent, place=place, repo=repo,
            dry_run=_global_dry_run(ctx),
        )
    except TryError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)

    if json_output:
        typer.echo(_json.dumps(report, indent=2))
        raise typer.Exit(code=0)
    layer = {"office": "the office roster", "my": "my office", "file": "a draft file"}[report["layer"]]
    typer.echo(f"── {report['name']} (from {layer}) ───────────────")
    typer.echo(report["rendered"].rstrip("\n"))
    typer.echo("─────────────────────────────────────────────")
    typer.echo(f"read-only tools: {report['tools']}", err=True)
    if report.get("placed"):
        typer.echo(
            f"sandboxed as a project specialist → {report['placed']}. Invoke it in this "
            f"repo's Claude session; keep it with `cohort add-agent`, or drop it with "
            f"`cohort remove-specialist {report['name']}`.",
            err=True,
        )
    elif report.get("would_place"):
        typer.echo(
            f"(dry-run) would sandbox as a project specialist → {report['would_place']} "
            "and recompile the project; nothing installed.",
            err=True,
        )
    else:
        typer.echo(
            "preview only — nothing installed. Add it for real with `cohort add-agent` "
            "(global/my office) or `--place` to sandbox it in this repo.",
            err=True,
        )
    raise typer.Exit(code=0)


@app.command("add-memory")
def add_memory(
    ctx: typer.Context,
    name: Optional[str] = typer.Option(None, "--name", help="Memory slug (kebab-case)."),
    description: Optional[str] = typer.Option(None, "--description"),
    display_name: Optional[str] = typer.Option(None, "--display-name", help="Corpus heading."),
    priority: str = typer.Option("normal", "--priority", help="low | normal | high (corpus order)."),
    body_file: Optional[str] = typer.Option(
        None, "--body-file", help="Markdown file supplying the memory body (replaces the template)."
    ),
    to: str = typer.Option(
        "my", "--to",
        help="my (default: the personal layer, ~/.cohort/my) | office (the shared clone) | "
             "project (this repo — travels with it).",
    ),
    layer: Optional[str] = typer.Option(None, "--layer", hidden=True, help="Alias for --to."),
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Author a new memory (compiled into a session's corpus), then recompile.

    `--to project` writes it into this repo, where it loads in every session here
    and travels with the repo — commit it and everyone who clones gets it.
    """
    from .roster import AddMemoryError, do_add_memory

    to = _resolve_layer_alias(to, layer)
    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    try:
        source_path = resolve_source(source)
    except SourceUnresolved as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    if name is None or description is None:
        typer.echo("error: --name and --description are required", err=True)
        raise typer.Exit(code=2)
    body = None
    if body_file is not None:
        body_path = Path(body_file)
        if not body_path.is_file():
            typer.echo(f"error: --body-file not found: {body_file}", err=True)
            raise typer.Exit(code=2)
        body = body_path.read_text(encoding="utf-8")
    try:
        report = do_add_memory(
            source_path, Path.home(), name, description,
            priority=priority, display_name=display_name, body=body,
            dry_run=effective_dry_run, to=to,
            repo=_project_root_or_exit("add-memory --to project") if to == "project" else None,
        )
    except AddMemoryError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    _emit(report, json_output, lambda r: typer.echo(
        f"add-memory: {'(dry-run) ' if r['dry_run'] else ''}{r['name']} → {r['path']}"))
    _echo_layer_note(report)
    _echo_project_memory_note(report)
    raise typer.Exit(code=0)


def _echo_project_memory_note(report: dict) -> None:
    """Disclose what a project memory implies, and its git state.

    A project memory loads into every session in the repo **and travels with the
    repo**. Whether that is acceptable is the user's call, so this reports the
    state and never blocks: tracked means changes are reviewable (history, PRs);
    untracked or no-git means there is no audit trail (#182).
    """
    if report.get("layer") != "project" or report.get("dry_run"):
        return
    git = report.get("git") or {}
    typer.echo(
        "note: a project memory loads in every session in this repo and travels with it — "
        "commit it and everyone who clones gets these standing instructions.",
        err=True,
    )
    if not git.get("git"):
        typer.echo("      git: not a git repo — no audit trail for changes to it.", err=True)
    elif not git.get("tracked"):
        typer.echo(
            "      git: untracked — not shared yet, and changes aren't reviewable; "
            "`git add` it to put changes under review.",
            err=True,
        )
    elif git.get("dirty"):
        typer.echo("      git: tracked, with uncommitted changes.", err=True)
    else:
        typer.echo("      git: tracked — changes are reviewable in history/PRs.", err=True)


def _read_body_file(body_file: Optional[str]) -> Optional[str]:
    if body_file is None:
        return None
    p = Path(body_file)
    if not p.is_file():
        typer.echo(f"error: --body-file not found: {body_file}", err=True)
        raise typer.Exit(code=2)
    return p.read_text(encoding="utf-8")


def _run_authoring(kind: str, call, json_output: bool) -> None:
    from .roster import AuthoringError

    try:
        report = call()
    except (AuthoringError, SourceUnresolved) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1 if isinstance(exc, AuthoringError) else 2)
    _emit(report, json_output, lambda r: typer.echo(
        f"add-{kind}: {'(dry-run) ' if r['dry_run'] else ''}{r['name']} → {r['path']}"))
    _echo_layer_note(report)
    raise typer.Exit(code=0)


@app.command("add-skill")
def add_skill(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Skill slug (kebab-case)."),
    description: str = typer.Option(..., "--description"),
    display_name: Optional[str] = typer.Option(None, "--display-name"),
    triggers: Optional[str] = typer.Option(None, "--triggers", help="Comma-separated trigger phrases."),
    body_file: Optional[str] = typer.Option(None, "--body-file"),
    to: str = typer.Option("my", "--to", help="my (default) | office (the shared clone)."),
    layer: Optional[str] = typer.Option(None, "--layer", hidden=True, help="Alias for --to."),
    source: Optional[str] = typer.Option(None, "--source"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Author a skill into my office (default) or the shared office, then recompile."""
    from .roster import do_add_skill

    to = _resolve_layer_alias(to, layer)
    trig = [t.strip() for t in triggers.split(",") if t.strip()] if triggers else None
    body = _read_body_file(body_file)
    effective_dry_run = dry_run or _global_dry_run(ctx)
    _run_authoring("skill", lambda: do_add_skill(
        resolve_source(source), Path.home(), name, description,
        display_name=display_name, triggers=trig, body=body, to=to, dry_run=effective_dry_run,
    ), json_output)


@app.command("add-command")
def add_command(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Command slug (kebab-case)."),
    description: str = typer.Option(..., "--description"),
    invocation: Optional[str] = typer.Option(None, "--invocation", help="Slash name (default: the slug)."),
    body_file: Optional[str] = typer.Option(None, "--body-file"),
    to: str = typer.Option("my", "--to", help="my (default) | office (the shared clone)."),
    layer: Optional[str] = typer.Option(None, "--layer", hidden=True, help="Alias for --to."),
    source: Optional[str] = typer.Option(None, "--source"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Author a slash command (always dry_run-safe) into my office or the shared office."""
    from .roster import do_add_command

    to = _resolve_layer_alias(to, layer)
    body = _read_body_file(body_file)
    effective_dry_run = dry_run or _global_dry_run(ctx)
    _run_authoring("command", lambda: do_add_command(
        resolve_source(source), Path.home(), name, description,
        invocation=invocation, body=body, to=to, dry_run=effective_dry_run,
    ), json_output)


@app.command("add-hook")
def add_hook(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Hook slug (kebab-case)."),
    description: str = typer.Option(..., "--description"),
    event: str = typer.Option(..., "--event", help="session_start | session_end | pre_write | "
                              "post_write | pre_command | post_command | on_stale"),
    action: str = typer.Option(..., "--action", help="The command the hook runs."),
    matcher: Optional[str] = typer.Option(None, "--matcher"),
    body_file: Optional[str] = typer.Option(None, "--body-file"),
    to: str = typer.Option("my", "--to", help="my (default) | office (the shared clone)."),
    layer: Optional[str] = typer.Option(None, "--layer", hidden=True, help="Alias for --to."),
    source: Optional[str] = typer.Option(None, "--source"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Author a hook into my office or the shared office, then recompile."""
    from .roster import do_add_hook

    to = _resolve_layer_alias(to, layer)
    body = _read_body_file(body_file)
    effective_dry_run = dry_run or _global_dry_run(ctx)
    _run_authoring("hook", lambda: do_add_hook(
        resolve_source(source), Path.home(), name, description, event, action,
        matcher=matcher, body=body, to=to, dry_run=effective_dry_run,
    ), json_output)


@app.command()
def edit(
    ctx: typer.Context,
    kind: str = typer.Argument(..., help="agent | skill | command | hook | memory"),
    name: str = typer.Argument(..., help="The artifact to edit."),
    body_file: Optional[str] = typer.Option(None, "--body-file", help="New body (markdown)."),
    description: Optional[str] = typer.Option(None, "--description", help="New description."),
    layer: str = typer.Option("my", "--layer", help="my (default) | office (edits the shared clone)."),
    to: Optional[str] = typer.Option(None, "--to", hidden=True, help="Alias for --layer."),
    source: Optional[str] = typer.Option(None, "--source"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Edit a global artifact's body/description in place, then recompile.

    Round-trips the existing frontmatter (keeps hand-added keys and a personalized
    copy's override markers). Editing `--layer office` rewrites the shared clone.
    """
    from .roster import EditError, do_edit

    layer = _resolve_layer_alias(layer, to)
    body = _read_body_file(body_file)
    effective_dry_run = dry_run or _global_dry_run(ctx)
    try:
        report = do_edit(
            resolve_source(source), Path.home(), kind, name,
            body=body, description=description, layer=layer, dry_run=effective_dry_run,
        )
    except EditError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    except SourceUnresolved as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    _emit(report, json_output, lambda r: typer.echo(
        f"edit: {'(dry-run) ' if r['dry_run'] else ''}{r['kind']} {r['name']} → {r['path']}"))
    if not report.get("dry_run") and report.get("layer") == "office":
        typer.echo("edited the office layer (the shared clone) — commit it or open a PR.", err=True)
    raise typer.Exit(code=0)


@app.command()
def dashboard(
    port: int = typer.Option(8787, "--port", help="Localhost port to serve on."),
    no_open: bool = typer.Option(False, "--no-open", help="Do not open the browser."),
) -> None:
    """Serve the local office dashboard (loopback-only; Ctrl-C to stop)."""
    from .dashboard import do_dashboard

    try:
        server = do_dashboard(Path.home(), Path.cwd(), port, open_browser=not no_open)
    except OSError as exc:
        typer.echo(f"error: could not bind 127.0.0.1:{port} ({exc.strerror}); try --port", err=True)
        raise typer.Exit(code=1)
    # The URL's fragment is the per-launch token; this line and the browser launch
    # are the only places it is handed out (a bare GET / serves none, #293).
    typer.echo(f"cohort dashboard: {server.url} (Ctrl-C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        typer.echo("cohort dashboard: stopped")
    finally:
        server.shutdown()
        server.server_close()
    raise typer.Exit(code=0)


def _status_diagnostics(report: dict) -> list[str]:
    """Every ``!`` diagnostic ``status`` prints for ``report``, as short tags.

    This is the exit-code predicate: an empty list is a healthy install. Derived from the
    report, not from what was printed, so ``--json`` (which prints nothing human) carries
    the same verdict as ``ok`` (#270).
    """
    g = report["global"]
    found: list[str] = []
    src = g.get("source", {})
    if src.get("linked") and not src.get("ok"):
        found.append("source-link-broken")
    found.extend(f"override-{o['state']}:{o['name']}" for o in g.get("overrides", []))
    found.extend(f"office-local-only:{f}" for f in g.get("office_local_only", []))
    found.extend(f"unmanaged:{f['path']}" for f in g.get("unmanaged", []))
    project = report.get("project", {})
    found.extend(f"shadowed:{s}" for s in project.get("shadowed", []))
    found.extend(f"legacy-agent:{s}" for s in project.get("legacy_agents", []))
    wiring = project.get("wiring", {})
    if "restore" in wiring:
        found.append(f"wiring-{wiring['state']}")
    return found


@app.command()
def status(json_output: bool = typer.Option(False, "--json")) -> None:
    """Read-only aggregate of the install (global + project).

    Exits 1 when any ``!`` diagnostic fired (broken source link, stale/dangling override,
    unmanaged or local-only file, shadowing or legacy specialist, missing wiring), so a
    script or an installing agent cannot read a broken install as healthy; ``--json``
    carries the same verdict as ``ok``.
    """
    report = do_status(Path.home(), Path.cwd())
    diagnostics = _status_diagnostics(report)
    report["ok"] = not diagnostics

    def human(r: dict) -> None:
        g = r["global"]
        typer.echo(f"IDEs: {', '.join(g['ides']) or '-'}")
        typer.echo(f"Roster: {g['roster']['count']} agents")
        if g["roster"].get("my"):
            typer.echo(f"  my office: {', '.join(g['roster']['my'])}")
        for layer in ("office", "my", "project"):
            counts = r.get("inventory", {}).get(layer)
            if counts:
                parts = ", ".join(f"{n} {k}{'s' if n != 1 else ''}" for k, n in sorted(counts.items()))
                typer.echo(f"  {layer}: {parts}")
        srcs = r.get("sources", {})
        labels = [("office", "office ←", srcs.get("office")),
                  ("my", "my office ←", srcs.get("my")),
                  ("project", "project ←", srcs.get("project"))]
        shown = [(lbl, val) for _, lbl, val in labels if val]
        if shown:
            typer.echo("Sources:")
            for lbl, val in shown:
                typer.echo(f"  {lbl} {val}")
            if srcs.get("my") is None:
                typer.echo("  my office ← (local only — `cohort my-office sync --remote <url>` to back it up)")
        src = g.get("source", {})
        if src.get("linked") and not src.get("ok"):
            typer.echo(
                f"  ! source link is broken (moved/deleted clone) — run "
                f"`{src.get('restore', 'cohort relink')}`",
                err=True,
            )
        for o in g.get("overrides", []):
            if o["state"] == "dangling":
                typer.echo(
                    f"  ! override {o['name']} is dangling — its office counterpart is gone "
                    f"(renamed/removed upstream?); consider retiring or renaming your copy",
                    err=True,
                )
            else:
                typer.echo(
                    f"  ! override {o['name']} is stale — the office version changed since "
                    f"you personalized; compare and re-personalize if you want the update",
                    err=True,
                )
        for f in g.get("office_local_only", []):
            typer.echo(
                f"  ! local-only in the office clone: {f} — personal? move it to "
                f"~/.cohort/my/ (or PR it to your org's fork)",
                err=True,
            )
        for f in g.get("unmanaged", []):
            # untrusted filename → escape control chars so it can't forge or
            # overwrite terminal output (CR/ESC injection)
            shown = _escape_untrusted(f["path"])
            hint = (
                f" — `cohort adopt {shown}`" if f.get("adoptable")
                else " (nested; not directly adoptable)"
            )
            typer.echo(
                f"  ! unmanaged: {shown} (invisible to the office directory){hint}",
                err=True,
            )
        if "project" in r:
            p = r["project"]
            typer.echo(f"Project: {p['repo']}")
            specs = p.get("specialists", [])
            typer.echo(f"  specialists: {', '.join(specs) or '-'}")
            for s in p.get("shadowed", []):
                typer.echo(f"    ! {s} shadows a global agent (project wins in this repo)")
            for s in p.get("legacy_agents", []):
                typer.echo(
                    f"    ! {s} is in the legacy .cohort/agents/ (no longer compiled) — run "
                    f"`git mv .cohort/agents/{s}.md .cohort/canonical/agents/{s}.md`",
                    err=True,
                )
            st = p["staleness"]
            typer.echo(f"  staleness: {'STALE' if st['stale'] else 'fresh'} (>{st['threshold_hours']:g}h)")
            w = p["wiring"]
            if "restore" in w:
                typer.echo(f"  ! wiring: {w['state']} — run `{w['restore']}`", err=True)
            else:
                typer.echo(f"  wiring: {w['state']}")

    _emit(report, json_output, human)
    raise typer.Exit(code=1 if diagnostics else 0)


def _run_report(period, since, until, dry_run, json_output, ctx) -> None:
    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    report = do_report(find_repo_root(Path.cwd()), period, since, until, effective_dry_run)
    if "error" in report:
        typer.echo(f"error: {report['error']}", err=True)
        raise typer.Exit(code=1)
    if dry_run or report.get("dry_run"):
        typer.echo(report.get("body", "")) if not json_output else typer.echo(_json.dumps(report, indent=2))
    else:
        _emit(report, json_output, lambda r: typer.echo(f"{period}-report: .cohort/reports/{r['file']}"))
    raise typer.Exit(code=0)


@app.command("weekly-report")
def weekly_report(
    ctx: typer.Context,
    since: Optional[str] = typer.Option(None, "--since"),
    until: Optional[str] = typer.Option(None, "--until"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Generate a trailing-7-day report."""
    _run_report("weekly", since, until, dry_run, json_output, ctx)


@app.command("monthly-report")
def monthly_report(
    ctx: typer.Context,
    since: Optional[str] = typer.Option(None, "--since"),
    until: Optional[str] = typer.Option(None, "--until"),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Generate a trailing-30-day report."""
    _run_report("monthly", since, until, dry_run, json_output, ctx)


def _warn_project_doers(report: dict) -> None:
    """Loudly disclose write-capable ("doer") agents a project install placed —
    a Bash/Edit-capable agent appearing on clone is materially louder than a
    passive file, so it must never be a silent surprise."""
    doers = report.get("doers") or []
    if not doers:
        return
    typer.echo(
        f"warning: this project defines {len(doers)} write-capable agent(s) "
        "(advisory: false) — they can modify files/run commands when invoked:",
        err=True,
    )
    for d in doers:
        tools = ", ".join(d.get("tools") or []) or "(none)"
        bash = "  ⚠ includes Bash (arbitrary execution)" if d.get("bash") else ""
        typer.echo(f"  - {d['name']}: {tools}{bash}", err=True)


@app.command("add-specialist")
def add_specialist(
    ctx: typer.Context,
    name: Optional[str] = typer.Option(None, "--name", help="Specialist slug (kebab-case)."),
    display_name: Optional[str] = typer.Option(None, "--display-name"),
    department: Optional[str] = typer.Option(None, "--department"),
    description: Optional[str] = typer.Option(None, "--description"),
    body_file: Optional[str] = typer.Option(
        None, "--body-file", help="Markdown file supplying the agent body (replaces the template)."
    ),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Add a project-isolated specialist to the current repo (requires `cohort init`)."""
    from .specialists import (
        AddSpecialistError,
        do_add_specialist,
        prompt_add_specialist_inputs,
    )

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    repo = _project_root_or_exit("add-specialist")  # before any prompt or write
    if name is None:
        inputs = prompt_add_specialist_inputs()
    else:
        inputs = {
            "name": name, "display_name": display_name or name,
            "department": department or "Project",
            "description": description or f"{display_name or name} (project specialist).",
        }
    body = None
    if body_file is not None:
        body_path = Path(body_file)
        if not body_path.is_file():
            typer.echo(f"error: --body-file not found: {body_file}", err=True)
            raise typer.Exit(code=2)
        body = body_path.read_text(encoding="utf-8")
    try:
        report = do_add_specialist(
            repo, Path.home(), inputs["name"], inputs["display_name"],
            inputs["department"], inputs["description"], effective_dry_run, body=body,
        )
    except AddSpecialistError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    _emit(report, json_output, lambda r: typer.echo(
        f"add-specialist: {'(dry-run) ' if r['dry_run'] else ''}{r['name']} → {r['path']}"))
    if report.get("shadow"):
        typer.echo(
            f"warning: {report['name']} shares a name with a global roster agent; the project "
            f"specialist takes precedence over the global one in this repo.",
            err=True,
        )
    if report.get("scope_filtered"):
        typer.echo(
            f"note: not compiled at the project tier (wrong scope): "
            f"{', '.join(report['scope_filtered'])} — set `scope: project` or move the "
            f"artifact to the global office.",
            err=True,
        )
    _warn_project_doers(report)
    raise typer.Exit(code=0)


@app.command("remove-specialist")
def remove_specialist(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="The project specialist to remove."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Remove (prune) a project specialist: source, compiled output, and manifest records."""
    from .specialists import RemoveSpecialistError, do_remove_specialist

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    try:
        report = do_remove_specialist(
            _project_root_or_exit("remove-specialist"), Path.home(), name, effective_dry_run
        )
    except RemoveSpecialistError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    _emit(report, json_output, lambda r: typer.echo(
        f"remove-specialist: {'(dry-run) ' if r['dry_run'] else ''}{r['name']} ({r['path']})"))
    if report.get("unshadows"):
        typer.echo(
            f"note: the global roster agent {report['name']!r} is no longer shadowed in this repo.",
            err=True,
        )
    raise typer.Exit(code=0)


@app.command()
def promote(
    ctx: typer.Context,
    specialist: str = typer.Argument(..., help="The project specialist to lift up a level."),
    to: str = typer.Option(
        "my", "--to",
        help="my (default: direct copy into your personal layer) | office (a human-gated "
        "proposal for the shared roster — consumed by submit-proposals).",
    ),
    layer: Optional[str] = typer.Option(None, "--layer", hidden=True, help="Alias for --to."),
    source: Optional[str] = typer.Option(None, "--source", help="Path to the Cohort source repo."),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Lift a project specialist to my office (direct) or propose it for the shared office."""
    from .specialists import PromoteError, do_promote

    to = _resolve_layer_alias(to, layer)
    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    source_path = None
    if to == "my":
        try:
            source_path = resolve_source(source)
        except SourceUnresolved as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2)
    try:
        report = do_promote(
            find_repo_root(Path.cwd()), Path.home(), specialist, effective_dry_run,
            to=to, source=source_path,
        )
    except PromoteError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)

    def human(r: dict) -> None:
        if r["to"] == "office":
            typer.echo(
                f"promote: {'(dry-run) ' if r['dry_run'] else ''}proposal staged at "
                f"{r['proposal']} (human-reviewed; no direct global write)"
            )
        else:
            typer.echo(
                f"promote: {'(dry-run) ' if r['dry_run'] else ''}{r['name']} → {r['path']} "
                f"(my office — the project copy remains and still wins inside its repo)"
            )

    _emit(report, json_output, human)
    raise typer.Exit(code=0)


@app.command()
def feedback(
    ctx: typer.Context,
    rating: str = typer.Option(..., "--rating", help="up | down"),
    agent: Optional[str] = typer.Option(None, "--agent", help="Agent the feedback is about."),
    command: Optional[str] = typer.Option(None, "--command", help="Command the feedback is about."),
    note: str = typer.Option("", "--note", help="Free-text note."),
    note_file: Optional[Path] = typer.Option(
        None, "--note-file",
        help="Read the note body from a file. Mutually exclusive with --note. Use this for "
             "anything structured: a shell string turns backticks, $ and quotes into "
             "hazards, exactly as --prompt-file avoids for engine payloads.",
    ),
    area: Optional[str] = typer.Option(
        None, "--area",
        help="Subject when the feedback is neither agent- nor command-scoped "
             "(e.g. working-memory, egress, engines).",
    ),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Record one feedback entry (conflict-free file) for the Steward to learn from."""
    from .improve import FeedbackError, do_feedback

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    if note and note_file:
        typer.echo("error: --note and --note-file are mutually exclusive", err=True)
        raise typer.Exit(code=2)
    if note_file is not None:
        try:
            note = note_file.read_text(encoding="utf-8")
        except OSError as exc:
            typer.echo(f"error: could not read --note-file: {exc}", err=True)
            raise typer.Exit(code=2)
    try:
        report = do_feedback(
            find_repo_root(Path.cwd()), rating, agent, command, note, effective_dry_run,
            area=area,
        )
    except FeedbackError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    _emit(report, json_output, lambda r: typer.echo(
        f"feedback: {'(dry-run) ' if r['dry_run'] else ''}feedback/{r['file']}"))
    raise typer.Exit(code=0)


@app.command("propose-improvement")
def propose_improvement(
    ctx: typer.Context,
    body_file: Optional[str] = typer.Option(
        None, "--body-file",
        help="Markdown draft (e.g. Steward-written) that becomes the proposal's rationale, "
        "replacing the deterministic summary.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Synthesize a structured improvement proposal from feedback + sessions (deterministic core)."""
    from .improve import FeedbackError, do_propose_improvement, validate_enrichment_body

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    enrich = None
    if body_file is not None:
        body_path = Path(body_file)
        if not body_path.is_file():
            typer.echo(f"error: --body-file not found: {body_file}", err=True)
            raise typer.Exit(code=2)
        draft = body_path.read_text(encoding="utf-8")

        def enrich(ev: dict, _draft: str = draft) -> str:
            # The Steward's in-IDE draft, delivered through the existing enrichment
            # seam; the deterministic evidence sections still frame it.
            return _draft

    try:
        if body_file is not None:
            validate_enrichment_body(draft)
        report = do_propose_improvement(
            find_repo_root(Path.cwd()), effective_dry_run, enrich=enrich
        )
    except FeedbackError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1)
    if report.get("dry_run"):
        typer.echo(report["body"]) if not json_output else typer.echo(_json.dumps(report, indent=2))
    else:
        flag = "yes" if report.get("upstream_candidate") else "no"
        _emit(report, json_output, lambda r: typer.echo(
            f"propose-improvement: proposals/{r['file']} (upstream candidate: {flag})"
        ))
    raise typer.Exit(code=0)


@app.command()
def distill(
    ctx: typer.Context,
    days: int = typer.Option(
        DEFAULT_DAYS, "--days",
        help="Look back this many days over sessions/ + feedback/ (not --since; "
        "--since means an ISO date in weekly-report/monthly-report).",
    ),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Compound recent sessions + feedback into a provenance-cited addition to
    project_context.md — shown as a diff, appended only on explicit confirm.

    sessions/ and feedback/ are git-tracked and contributor-writable, therefore
    untrusted input; the confirm diff is the security gate — review provenance before
    approving. Deterministic (no LLM, no network); never invoked from a hook.
    """
    from .distill import do_distill

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)

    def _confirm(diff: str) -> bool:
        # The diff is the review gate; print it (already control-char-escaped) to
        # stderr so stdout stays clean for --json, then prompt. The diff header
        # names the target (project_context.md).
        typer.echo(diff, err=True)
        return typer.confirm("Append this distilled section?")

    report = do_distill(
        find_repo_root(Path.cwd()), days, effective_dry_run,
        confirm=None if effective_dry_run else _confirm,
    )
    if "error" in report:
        typer.echo(f"error: {report['error']}", err=True)
        raise typer.Exit(code=1)
    if report.get("empty"):
        _emit(report, json_output, lambda r: typer.echo(
            f"distill: no sessions or feedback in the last {r['days']} days — "
            "nothing to distill."))
        raise typer.Exit(code=0)
    if report.get("dry_run"):
        typer.echo(_json.dumps(report, indent=2)) if json_output else typer.echo(report["diff"])
        raise typer.Exit(code=0)

    def human(r: dict) -> None:
        target = r.get("target", "project_context.md")
        if r.get("applied"):
            typer.echo(f"distill: appended '{r['header']}' to {target}")
        else:
            typer.echo(f"distill: declined — {target} unchanged.")

    _emit(report, json_output, human)
    raise typer.Exit(code=0)


@app.command("submit-proposals")
def submit_proposals(
    ctx: typer.Context,
    source: Optional[str] = typer.Option(None, "--source", help="Cohort source repo (PR target)."),
    repo: Optional[str] = typer.Option(
        None, "--repo",
        help="GitHub repo (OWNER/NAME) to open the PR against, e.g. your fork. "
        "If you cloned Cohort and lack push access to the upstream, fork it first "
        "and pass your fork here. (Not used with --upstream.)",
    ),
    upstream: bool = typer.Option(
        False, "--upstream",
        help="Submit only upstream-candidate proposals to the upstream Cohort repo "
        "(resolved from [update] upstream_remote), each sanitized of project markers.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Open a draft PR per proposal against the source repo (human reviews + merges)."""
    from .improve import do_submit_proposals

    effective_dry_run = dry_run or ctx.obj.get("dry_run", False)
    if upstream and repo:
        typer.echo(
            "error: --upstream resolves the target from upstream_remote; --repo is not used with it. "
            "To submit from a fork, set [update] upstream_remote to your fork remote.",
            err=True,
        )
        raise typer.Exit(code=2)
    try:
        source_path = resolve_source(source)
    except SourceUnresolved as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    report = do_submit_proposals(
        find_repo_root(Path.cwd()), source_path, effective_dry_run,
        target_repo=repo, home=Path.home(), upstream=upstream,
    )

    def human(r: dict) -> None:
        if r.get("degraded"):
            typer.echo(
                r.get("detail")
                or "note: gh/remote unavailable — proposals left as files in .cohort/proposals/ "
                "for manual PR creation.",
                err=True,
            )
        skipped_why = "not an upstream candidate / already submitted" if upstream else "already submitted"
        typer.echo(
            f"submit-proposals:{' (upstream)' if upstream else ''} "
            f"{'(dry-run) ' if r.get('dry_run') else ''}"
            f"submitted {len(r['submitted'])} · skipped {len(r['skipped'])} ({skipped_why})"
        )
        if r.get("redacted"):
            typer.echo(
                f"sanitized {len(r['redacted'])} project marker(s) before upstreaming; "
                "review the rendered PR body before publishing.",
                err=True,
            )

    _emit(report, json_output, human)
    raise typer.Exit(code=0)


@app.command("staleness-check", hidden=True)
def staleness_check_cmd() -> None:
    """Internal: the session_start staleness hook target. Always exits 0."""
    try:
        message = staleness_check(Path.cwd())
        if message:
            typer.echo(message, err=True)
    except Exception:  # noqa: BLE001 - a staleness check must never break session start
        pass
    raise typer.Exit(code=0)


@app.command("session-capture", hidden=True)
def session_capture_cmd(ctx: typer.Context) -> None:
    """Internal: the session_end capture hook target (opt-in per repo). Always exits 0
    (the hook never passes ``--dry-run``; under it, refuses with 2 rather than write)."""
    if _global_dry_run(ctx):
        _refuse_dry_run("session-capture", "a hook target that writes a session record")
    try:
        written = session_capture(Path.cwd())
        if written:
            typer.echo(f"cohort: session captured → {written}", err=True)
    except Exception:  # noqa: BLE001 - a capture must never break session end
        pass
    raise typer.Exit(code=0)


COMPACT_RECALL_TEXT = """\
Context was just compacted. Before resuming the task, commit the critical parts of
the pre-compaction session to durable memory now: (1) decisions made and why;
(2) in-flight work state — branches, PRs, pending approvals, unfinished steps;
(3) unresolved questions and the user's directives stated this session. Write to
your persistent memory directory, and offer `cohort snapshot` for repo-shared
context. Skip anything already recorded; keep it to the facts a fresh session
would need."""


@app.command("compact-recall", hidden=True)
def compact_recall_cmd() -> None:
    """Internal: the post_compact hook target. Prints the memory-commit instruction
    to stdout, which the IDE injects into the model's context right after
    compaction. Print-only — writes nothing. Always exits 0."""
    try:
        review = working_memory_review(Path.cwd())
    except Exception:  # noqa: BLE001 - recall must never break
        review = ""
    typer.echo(COMPACT_RECALL_TEXT + review)
    raise typer.Exit(code=0)


@app.command("session-recall", hidden=True)
def session_recall_cmd(ctx: typer.Context) -> None:
    """Internal: the session_start hook target (non-compact sources). If a fresh
    auto session record hasn't been surfaced yet, prints a one-time recall nudge
    into the new session's context to promote its context into durable memory.
    Print-only aside from a machine-local marker. Always exits 0 (the hook never
    passes ``--dry-run``; under it, refuses with 2 rather than write the marker)."""
    if _global_dry_run(ctx):
        _refuse_dry_run("session-recall", "a hook target that writes a recall marker")
    try:
        source = ""
        raw = "" if sys.stdin.isatty() else sys.stdin.read()
        if raw.strip():
            try:
                source = str(_json.loads(raw).get("source", ""))
            except (ValueError, TypeError):
                source = ""
        text = session_recall(Path.cwd(), source) or ""
        # compact-recall owns the compact source (record + working-memory review both).
        review = "" if source == "compact" else working_memory_review(Path.cwd())
        out = (text + review).strip()
        if out:
            typer.echo(out)
    except Exception:  # noqa: BLE001 - recall must never break session start
        pass
    raise typer.Exit(code=0)


@app.command("working-note", hidden=True)
def working_note_cmd(
    ctx: typer.Context, text: str = typer.Argument(..., help="the note to stage")
) -> None:
    """Stage a disposable working-memory note mid-session (model-invoked at a task
    milestone). Consolidated into durable memory at the next compaction/start. Always
    exits 0 (under the global ``--dry-run`` it refuses with 2 rather than write)."""
    if _global_dry_run(ctx):
        _refuse_dry_run("working-note", "it stages a working-memory note")
    try:
        written = working_note(Path.cwd(), text)
        if written:
            typer.echo(f"cohort: working note staged → {written}", err=True)
    except Exception:  # noqa: BLE001 - a note must never break the turn
        pass
    raise typer.Exit(code=0)


@app.command("working-capture", hidden=True)
def working_capture_cmd(ctx: typer.Context) -> None:
    """Internal: the Stop hook backstop. Stages a mechanical working-memory record when
    the turn changed the tree (deduped, opt-out via auto_capture). Always exits 0 (the
    hook never passes ``--dry-run``; under it, refuses with 2 rather than write)."""
    if _global_dry_run(ctx):
        _refuse_dry_run("working-capture", "a hook target that stages a working-memory record")
    try:
        working_capture(Path.cwd())
    except Exception:  # noqa: BLE001 - the backstop must never break the turn
        pass
    raise typer.Exit(code=0)


@app.command("autonomy")
def autonomy_cmd(
    ctx: typer.Context,
    level: Optional[str] = typer.Argument(
        None, help="Set the level (paired | guided | supervised | autopilot). Omit to show."
    ),
) -> None:
    """Show or set the machine-local supervision level — how often Cohort stops to ask.

    The level tunes discretionary friction only; it never lowers the fixed safety floor
    (human merge, the code gates, foreign-diff verification, the hard-limits). Stored
    per-machine (never synced), so a pulled config cannot raise it. Fail-closed."""
    from . import autonomy

    home = Path.home()
    if level is None:
        current = autonomy.read_autonomy_level(home)
        typer.echo(f"autonomy: {current} — {autonomy.describe(current)}")
        raise typer.Exit(code=0)
    if _global_dry_run(ctx):
        normalized = level.strip().lower()
        if normalized not in autonomy.LEVELS:
            typer.echo(
                f"error: unknown autonomy level {level!r}; choose one of "
                f"{', '.join(autonomy.LEVELS)}",
                err=True,
            )
            raise typer.Exit(code=2)
        typer.echo(
            f"(dry-run) would set autonomy to {normalized} — {autonomy.describe(normalized)}; "
            "nothing written"
        )
        raise typer.Exit(code=0)
    try:
        normalized = autonomy.set_autonomy_level(home, level)
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2)
    typer.echo(f"autonomy set to {normalized} — {autonomy.describe(normalized)}")
    raise typer.Exit(code=0)


@app.command("autonomy-recall", hidden=True)
def autonomy_recall_cmd() -> None:
    """Internal: the session_start hook target. Prints the current supervision level
    into the session so the coordinator honors it, with a reminder that the safety floor
    is not on the dial. Print-only. Always exits 0."""
    from . import autonomy

    level = autonomy.read_autonomy_level(Path.home())
    typer.echo(
        f"Supervision level: {level} — {autonomy.describe(level)}. This tunes how often to "
        "stop and ask, over cheaply-reversible steps only. It does NOT lower the fixed "
        "floor: the human PR-merge gate, the code egress/secret/footprint gates, "
        "verification of every foreign diff, and the operational hard-limits hold at every "
        "level — and confirm-for-irreversible/outward/destructive stays stop-and-ask "
        "regardless. Even 'autopilot' means run up to the PR, then stop for human merge."
    )
    raise typer.Exit(code=0)


@app.command("update-check", hidden=True)
def update_check_cmd(ctx: typer.Context) -> None:
    """Internal: the session_start update-advisory hook target. Always exits 0 (the hook
    never passes ``--dry-run``; under it, refuses with 2 rather than fetch and stamp)."""
    from .update import do_update_check

    if _global_dry_run(ctx):
        _refuse_dry_run("update-check", "it fetches upstream and stamps the daily marker")
    try:
        message = do_update_check(Path.home())
        if message:
            typer.echo(message, err=True)
    except Exception:  # noqa: BLE001 - an advisory must never break a session
        pass
    raise typer.Exit(code=0)


def run() -> None:
    """Console-script entry point.

    A manifest Cohort cannot trust is a refusal any command that reads one can raise, so
    it is reported here once, as an error rather than a traceback.
    """
    try:
        app()
    except (ManifestCorruptError, BackupEscapesRoot) as exc:
        typer.echo(f"error: {exc}", err=True)
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    run()
