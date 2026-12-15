"""Ctrl-C must stop the ratchet loop and the vendor CLI it spawned (#327, audit r6 M11).

Each scenario runs the code under test in a *separate* Python process, so a SIGINT can be
delivered exactly as a terminal Ctrl-C would deliver it: to Cohort's own process, not to
the vendor CLI (which runs in its own session and never sees the terminal's signal). The
vendor CLI is a fake ``codex`` executable on ``PATH`` that spawns a long-sleeping helper
and records the helper's pid — the helper is what must not outlive the interrupt.

Never runs a real vendor CLI. The subprocess scenarios are POSIX-only: SIGINT delivery and
process groups are what is under test, and Windows has neither in this shape.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

import cohort
from cohort.engines import cli_doer, ratchet

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="SIGINT delivery and process groups are POSIX-only"
)

_COHORT_SRC = str(Path(cohort.__file__).resolve().parents[1])

# The fake vendor CLI: spawn a helper in the same process group (as an agentic CLI does),
# record both pids, then wait on the helper. Both sleep far longer than any test waits.
_FAKE_CODEX = """\
#!{python}
import os, subprocess, sys, time
pid_dir = {pid_dir!r}  # baked in: the doer scrubs the vendor CLI's environment
helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
tmp = os.path.join(pid_dir, "pids.tmp")
with open(tmp, "w") as fh:
    fh.write(f"{{os.getpid()}} {{helper.pid}}\\n")
os.replace(tmp, os.path.join(pid_dir, "pids"))
helper.wait()
"""

_RATCHET_DRIVER = """\
import sys
from pathlib import Path
from cohort.engines import ratchet
ratchet.run_ratchet(
    "gpt", "lower the number", repo_root=Path(sys.argv[1]),
    evaluator_cmd="python read.py", goal="minimize", budget=3, doer_timeout=120,
)
print("LOOP-RETURNED", flush=True)
"""

_DOER_DRIVER = """\
import sys
from pathlib import Path
from cohort.engines import cli_doer
cli_doer.run_codex_doer("make it faster", repo_root=Path(sys.argv[1]), timeout=120)
print("DOER-RETURNED", flush=True)
"""

# The evaluator path has the same shape: it runs in its own session, so Ctrl-C must kill it.
_EVALUATOR_DRIVER = """\
import os, shutil, sys
from pathlib import Path
from cohort.engines import ratchet
ratchet._run_evaluator(
    [shutil.which("codex")], shell=False, cwd=Path(sys.argv[1]),
    env=dict(os.environ), timeout=120,
)
print("EVALUATOR-RETURNED", flush=True)
"""

_READ_PY = 'import os\nprint(open("metric.txt").read() if os.path.exists("metric.txt") else "")\n'


def _init_git_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "metric.txt").write_text("10\n", encoding="utf-8")
    (root / "read.py").write_text(_READ_PY, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t.co", "-c", "user.name=t", "commit", "-q", "-m", "init"],
        cwd=root, check=True, capture_output=True,
    )


def _is_alive(pid: int) -> bool:
    """True if ``pid`` is a running (non-zombie) process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            state = stat.read_text().rsplit(")", 1)[1].split()[0]
        except (OSError, IndexError):
            return False
        return state not in ("Z", "X")
    return True


def _wait_until(predicate, deadline_seconds: float) -> bool:
    deadline = time.monotonic() + deadline_seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def _force_kill(pids: list[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _install_fake_codex(tmp_path: Path) -> tuple[dict[str, str], Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    codex = bin_dir / "codex"
    pid_dir = tmp_path / "pids"
    pid_dir.mkdir()
    codex.write_text(
        _FAKE_CODEX.format(python=sys.executable, pid_dir=str(pid_dir)), encoding="utf-8"
    )
    codex.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(home),
        "PYTHONPATH": _COHORT_SRC,
    }
    return env, pid_dir / "pids"


def _interrupt_while_vendor_runs(tmp_path: Path, driver_source: str) -> tuple[int, str, list[int]]:
    """Run ``driver_source`` against a fresh repo, SIGINT it once the fake CLI is up.

    Returns the driver's exit status, its combined output, and the fake CLI pids that
    were still alive afterwards (all of them are force-killed before returning).
    """
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    env, pid_file = _install_fake_codex(tmp_path)
    driver = tmp_path / "driver.py"
    driver.write_text(driver_source, encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(driver), str(repo)], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    vendor_pids: list[int] = []
    try:
        assert _wait_until(pid_file.exists, 20), "the fake codex never started"
        vendor_pids = [int(p) for p in pid_file.read_text().split()]
        pid_file.unlink()
        proc.send_signal(signal.SIGINT)  # Ctrl-C reaches Cohort, not the vendor's session
        try:
            output, _ = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            output, _ = proc.communicate()
            pytest.fail(f"the interrupted process kept running after SIGINT:\n{output}")
        # A killed helper is reparented and reaped asynchronously; give it a moment.
        _wait_until(lambda: not any(_is_alive(p) for p in vendor_pids), 3)
        return proc.returncode, output, [p for p in vendor_pids if _is_alive(p)]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        respawned = [int(p) for p in pid_file.read_text().split()] if pid_file.exists() else []
        _force_kill(vendor_pids + respawned)


def _assert_interrupted(returncode: int, output: str) -> None:
    # An uncaught KeyboardInterrupt makes CPython exit by re-raising SIGINT on itself.
    assert returncode == -signal.SIGINT, (returncode, output)
    assert "KeyboardInterrupt" in output, output
    assert "RETURNED" not in output, output


@posix_only
def test_ctrl_c_stops_the_ratchet_loop_and_kills_its_vendor_cli(tmp_path: Path) -> None:
    returncode, output, survivors = _interrupt_while_vendor_runs(tmp_path, _RATCHET_DRIVER)

    _assert_interrupted(returncode, output)
    assert survivors == [], f"vendor processes outlived Ctrl-C: {survivors}"


@posix_only
def test_ctrl_c_during_a_one_shot_codex_doer_leaves_no_orphan(tmp_path: Path) -> None:
    returncode, output, survivors = _interrupt_while_vendor_runs(tmp_path, _DOER_DRIVER)

    _assert_interrupted(returncode, output)
    assert survivors == [], f"vendor processes outlived Ctrl-C: {survivors}"


@posix_only
def test_ctrl_c_during_evaluation_kills_the_evaluator_tree(tmp_path: Path) -> None:
    returncode, output, survivors = _interrupt_while_vendor_runs(tmp_path, _EVALUATOR_DRIVER)

    _assert_interrupted(returncode, output)
    assert survivors == [], f"evaluator processes outlived Ctrl-C: {survivors}"


_ESCAPING_CLI = """\
import os, subprocess, sys, time
# A helper that leaves the process group (setsid) but keeps the stdout pipe open: the
# group kill cannot reach it, so only a bounded drain stops Cohort waiting on the pipe.
helper = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True,
)
with open(sys.argv[1], "w") as fh:
    fh.write(str(helper.pid))
time.sleep(120)
"""


@posix_only
def test_vendor_cli_timeout_returns_even_when_a_setsid_helper_holds_the_pipe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli_doer, "_POST_KILL_DRAIN_SECONDS", 1.0, raising=False)
    script = tmp_path / "escaping_cli.py"
    script.write_text(_ESCAPING_CLI, encoding="utf-8")
    helper_pid_file = tmp_path / "helper.pid"
    outcome: dict[str, BaseException] = {}

    def launch() -> None:
        try:
            cli_doer._launch_vendor_cli(
                [sys.executable, str(script), str(helper_pid_file)],
                timeout=1.0, env=dict(os.environ),
            )
        except BaseException as exc:  # noqa: BLE001 - recorded for the assertion
            outcome["raised"] = exc

    worker = threading.Thread(target=launch, daemon=True)
    worker.start()
    try:
        worker.join(timeout=8)
        returned = not worker.is_alive()
    finally:
        if helper_pid_file.exists() and helper_pid_file.read_text().strip():
            _force_kill([int(helper_pid_file.read_text())])
        worker.join(timeout=5)

    assert returned, "the post-kill drain blocked on a pipe held by an escaped helper"
    assert isinstance(outcome.get("raised"), subprocess.TimeoutExpired), outcome


def test_a_keyboard_interrupt_in_the_proposal_phase_ends_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    proposals = {"n": 0}

    def interrupted_doer(engine: str, task: str, worktree: Path, **kwargs: object) -> None:
        proposals["n"] += 1
        raise KeyboardInterrupt

    monkeypatch.setattr(ratchet, "_propose_into_worktree", interrupted_doer)

    with pytest.raises(KeyboardInterrupt):
        ratchet.run_ratchet(
            "gpt", "t", repo_root=repo, evaluator_cmd="python read.py", budget=3,
        )
    assert proposals["n"] == 1  # no further iteration spent budget after Ctrl-C


def test_an_ordinary_proposal_failure_still_lets_the_loop_continue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    proposals = {"n": 0}

    def failing_then_improving_doer(
        engine: str, task: str, worktree: Path, **kwargs: object
    ) -> None:
        proposals["n"] += 1
        if proposals["n"] == 1:
            raise OSError("vendor CLI crashed")
        (worktree / "metric.txt").write_text("4", encoding="utf-8")

    monkeypatch.setattr(ratchet, "_propose_into_worktree", failing_then_improving_doer)

    result = ratchet.run_ratchet(
        "gpt", "t", repo_root=repo, evaluator_cmd="python read.py", budget=2,
    )
    assert proposals["n"] == 2
    assert result.steps[0].kept is False and "OSError" in result.steps[0].note
    assert result.best == 4.0
