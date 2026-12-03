"""The build lock shared by every Lake build in a repair worktree, and the agent's scoped build script.

One ``lake build`` runs in a worktree at a time, whoever starts it: the worker's own builds hold the
lock through ``build_lock`` and the agent's ``.tauceti-repair/build`` (written by
``write_build_script`` from the very same ``take_lock``) holds it the same way. The lock is the
directory ``.tauceti-repair/build.lock``, taken atomically by ``mkdir`` with the holder's pid in
``pid`` inside; a waiter polls every 2 s, says so every 30 s, and clears a lock whose holder has died.
Stale recovery rechecks the PID under a sibling ``.reclaim`` flock so two stale
observers cannot remove a newly acquired live lock. That guard file stays in place.

The script takes module names (``TauCeti.Foo.Bar``) or paths (``TauCeti/Foo/Bar.lean``), with
``--dependents`` every module importing them transitively (from the library's ``import`` lines, one
pass, cached in ``.tauceti-repair/imports.json``), and runs ``lake build --iofail`` on them in the
foreground, exiting with Lake's status; no arguments builds the whole library and, when it is green, runs
staging's audits and lints (``repair_audit.helper_checks``, ``--no-audit`` skips them),
exiting 1 on a finding. Lake runs in the offline
``bwrap`` sandbox of CI's required build (``repair_sandbox.sandboxed_lake``), as the worker's own builds do.
"""

from __future__ import annotations

import contextlib
import fcntl
import inspect
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

TOOLS_DIR = ".tauceti-repair"
BUILD_FILE = "build"
LOCK_DIR = "build.lock"


def reclaim_dead_lock(lock: Path, observed_pid: int) -> None:
    """Recheck the holder while serializing stale-directory replacement.

    This sibling file must remain in place: unlinking it could give concurrent
    reclaimers different flock inodes. Lock acquisition still uses atomic mkdir.
    """
    with (lock.parent / (lock.name + ".reclaim")).open("a+b") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        try:
            current_pid = int((lock / "pid").read_text())
            if current_pid != observed_pid:
                return
            os.kill(current_pid, 0)
        except (FileNotFoundError, ValueError):
            return  # Gone, or a replacement has not finished publishing its PID.
        except ProcessLookupError:
            with contextlib.suppress(OSError):
                os.rename(lock, stale := f"{lock}.stale-{os.getpid()}")
                shutil.rmtree(stale, ignore_errors=True)


def take_lock(lock: Path, log=print) -> None:
    """Wait for the lock directory to disappear (poll every 2 s, a line every 30 s; a lock whose holder
    has died is cleared), then take it by ``mkdir`` with our pid inside."""
    waited = 0
    while True:
        with contextlib.suppress(FileExistsError):
            lock.mkdir(parents=True)
            (lock / "pid").write_text(str(os.getpid()))
            return
        try:
            pid = int((lock / "pid").read_text())
            os.kill(pid, 0)  # ProcessLookupError when the holder has died
        except (FileNotFoundError, ValueError):
            pid = 0  # still being taken
        except ProcessLookupError:
            reclaim_dead_lock(lock, pid)
            continue
        if waited % 30 == 0:
            log(f"waiting for {lock.parent.name}/{lock.name} (held by pid {pid or '?'})", flush=True)
        time.sleep(2)
        waited += 2


@contextlib.contextmanager
def build_lock(worktree: Path, log=print):
    """Hold the worktree's build lock around the body, the way the agent's build script does."""
    lock = worktree / TOOLS_DIR / LOCK_DIR
    take_lock(lock, log)
    try:
        yield lock
    finally:
        shutil.rmtree(lock, ignore_errors=True)


def imports(root: Path) -> dict[str, list[str]]:
    cache = root / ".tauceti-repair" / "imports.json"  # module to the modules it imports, one pass, cached
    if cache.exists():
        return json.loads(cache.read_text())
    table = {}
    for path in [*root.glob("*.lean"), *root.glob("[!.]*/**/*.lean")]:  # every .lean outside hidden dirs
        text = path.read_text(errors="replace")
        pattern = r"^[ \t]*(?:public\s+)?(?:meta\s+)?import\s+(?:all\s+)?(\S+)"  # Lean.Parser.Module
        table[str(path.relative_to(root))[:-5].replace("/", ".")] = re.findall(pattern, text, re.M)
    cache.write_text(json.dumps(table))
    return table


BUILD_HEADER = '''"""Build only the named modules, one lake build at a time. Written by the queue's repair worker.

Usage: .tauceti-repair/build [--dependents] [--no-audit] [TauCeti.Foo.Bar | TauCeti/Foo/Bar.lean ...]; no
arguments builds the whole library and, when it is green, runs staging's audits and full-library
lints (tauceti_queue.repair_audit; --no-audit skips them), unless the worker owns full
verification: that mode requires named modules and uses check-findings for diagnostics. Findings go to
.tauceti-repair/errors.jsonl. --dependents adds the modules importing the named ones (from the library's
import lines, cached in .tauceti-repair/imports.json: delete it after changing imports). Builds wait for
and hold the lock directory .tauceti-repair/build.lock (mkdir, pid inside); exits with Lake's status, or 1
for an audit or lint finding. Lake runs offline in the bwrap sandbox of CI's required build
(tauceti_queue.repair_sandbox).
"""
import contextlib, fcntl, json, os, re, shutil, subprocess, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

'''

BUILD_MAIN = """
options = ("--dependents", "--no-audit")
modules = [a[:-5].replace("/", ".") if a.endswith(".lean") else a for a in sys.argv[1:] if a not in options]
scoped = bool(modules)
if WORKER_VERIFIES and not scoped:
    print("full verification is owned by the worker; use check-findings or build <Module.Name>, then return", flush=True)
    sys.exit(2)
if "--dependents" in sys.argv:
    table = imports(ROOT)
    for m in modules:  # grows while iterating: the closure over the reverse import graph
        modules += [d for d, deps in table.items() if m in deps and d not in modules]
take_lock(lock := LOCK)
try:
    from tauceti_queue.repair_publish import build_flags
    flags = ["--iofail"] if scoped else build_flags(ROOT)
    rc = subprocess.run(sandboxed_lake(["lake", "build", *flags, *modules], ROOT), cwd=ROOT).returncode
    if rc == 0 and scoped:
        print("audits: CI's audits and lint run after a whole-library build (no module arguments)", flush=True)
    elif rc == 0 and "--no-audit" not in sys.argv:
        from tauceti_queue.repair_audit import helper_checks

        rc = helper_checks(ROOT)
    sys.exit(rc)
finally:
    shutil.rmtree(lock, ignore_errors=True)
"""


REEXEC_VARIABLE = "TAUCETI_HELPER_REEXEC"


def interpreter_line() -> str:
    """The ``#!`` line of a helper the worker writes for the agent: this worker's own interpreter,
    isolated (``-I``). That is the release's ``.venv/bin/python``, named unresolved so Python finds the
    venv beside it and its site-packages (``tauceti_tools``, which ``tauceti_queue`` imports); a
    system ``python3`` has none of them. The agent runs on the host, where the release is readable."""
    return f"#!{sys.executable} -I\n"


def interpreter_guard() -> str:
    """The helper's first statements: run as ``python3 <helper>`` (the prompts say so), it re-executes
    itself under ``interpreter_line``'s interpreter, once (``REEXEC_VARIABLE``, dropped again at once,
    so nothing the helper starts inherits it)."""
    python = sys.executable
    return (
        "import os as _os, sys as _sys\n\n"
        f"if _os.environ.pop({REEXEC_VARIABLE!r}, None) is None and _sys.prefix != {sys.prefix!r}:\n"
        "    # Not the worker's interpreter, so without its venv's site-packages: run under that one.\n"
        f"    _os.execve({python!r}, [{python!r}, '-I', __file__, *_sys.argv[1:]], "
        f"dict(_os.environ, {REEXEC_VARIABLE}='1'))\n"
    )


def build_script(lock: Path | None = None, *, worker_verifies: bool = False) -> str:
    """The agent's build script: the lock helpers and ``imports`` verbatim, the lock (the worktree's own
    ``.tauceti-repair/build.lock``, or ``lock`` when several worktrees of one repair share one) and the
    main, which runs Lake through ``repair_sandbox.sandboxed_lake`` imported from this checkout of the
    package."""
    sandbox = interpreter_guard() + (
        f"sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})\n"
        "from tauceti_queue.repair_sandbox import sandboxed_lake\n\n"
    )
    where = f"LOCK = Path({str(lock)!r})\n" if lock else 'LOCK = ROOT / ".tauceti-repair" / "build.lock"\n'
    return (
        interpreter_line()
        + BUILD_HEADER
        + sandbox
        + "\n\n".join(inspect.getsource(f) for f in (reclaim_dead_lock, take_lock, imports))
        + "\n"
        + where
        + f"WORKER_VERIFIES = {worker_verifies!r}\n"
        + BUILD_MAIN
    )


def write_build_script(directory: Path, lock: Path | None = None, *, worker_verifies: bool = False) -> Path:
    """Write ``directory/build``, executable, dropping any stale import cache beside it; ``lock`` names
    a lock directory shared with other worktrees (``repair_parallel``) instead of the worktree's own."""
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / BUILD_FILE
    script.write_text(build_script(lock, worker_verifies=worker_verifies))
    script.chmod(0o755)
    (directory / "imports.json").unlink(missing_ok=True)
    return script
