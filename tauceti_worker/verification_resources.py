"""Standalone verification resource signalling, also staged into Bubble."""

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

RESOURCE_ERROR = re.compile(
    r"ThreadPoolBuildError|failed to (?:create|spawn) thread|thread constructor failed|pthread_create.*(?:unavailable|EAGAIN)",
    re.I,
)
DEFAULTS = {"LEAN_NUM_THREADS": "4", "RAYON_NUM_THREADS": "1"}
WAIT_ENV = "TAUCETI_BUILD_RESOURCE_WAIT"


def defaults(env):
    for name, value in DEFAULTS.items():
        env.setdefault(name, value)
    return env


def queue_owned(labels):
    return "bors-staging" in {str(x.get("name", "") if isinstance(x, dict) else x).lower() for x in labels or []}


def wait_reason():
    try:
        return json.loads(Path(os.environ[WAIT_ENV]).read_text()).get("reason")
    except (KeyError, OSError, ValueError, TypeError):
        return None


def record_wait(reason):
    if path := os.environ.get(WAIT_ENV):
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(target.name + ".tmp")
        temporary.write_text(json.dumps({"reason": reason, "at": time.time()}))
        os.replace(temporary, target)


def clear_wait():
    if path := os.environ.get(WAIT_ENV):
        with contextlib.suppress(OSError):
            Path(path).unlink(missing_ok=True)


SUMMARY = re.compile(r"^(?:scope: |local-axioms: checked |local-checks: )")

# The agent's shell kills a command at its budget (`BASH_MAX_TIMEOUT_MS`, one hour by default) with
# nothing recorded. The shared checks stop themselves this long before that, as `tauceti-verify`
# does (`verification.own_deadline`; this module is staged standalone, so it cannot import it), and
# exit INCOMPLETE after the summary. Lake keeps what it built, so a rerun continues the build.
DEADLINE_MARGIN_S = 120.0
INCOMPLETE = 124
# At the deadline the checks' process group gets SIGINT (Lake and Python clean up), then SIGKILL.
STOP_GRACE_S = 30.0


def own_deadline(environ=None, now=None):
    """The monotonic time the shared checks stop by, or None without a known budget."""
    environ = os.environ if environ is None else environ
    now = time.monotonic() if now is None else now
    try:
        if environ.get("TAUCETI_VERIFY_DEADLINE_S"):
            return now + float(environ["TAUCETI_VERIFY_DEADLINE_S"])
        if environ.get("BASH_MAX_TIMEOUT_MS"):
            return now + max(60.0, float(environ["BASH_MAX_TIMEOUT_MS"]) / 1000 - DEADLINE_MARGIN_S)
    except ValueError:
        pass
    return None


def _signal_group(child, sig):
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(child.pid, sig)


def _stop_group(child):
    """Interrupt the checks' process group, then kill whatever is left of it."""
    _signal_group(child, signal.SIGINT)
    with contextlib.suppress(subprocess.TimeoutExpired):
        child.wait(timeout=STOP_GRACE_S)
    _signal_group(child, signal.SIGKILL)


@contextlib.contextmanager
def _forward_termination(child):
    """The checks run in their own process group so the deadline can stop all of it; a shell that
    kills this wrapper (SIGTERM, SIGHUP) must still take the group with it."""
    previous = {}

    def forward(sig, frame):
        _signal_group(child, signal.SIGKILL)
        signal.signal(sig, previous.get(sig, signal.SIG_DFL))
        os.kill(os.getpid(), sig)

    try:
        for sig in (signal.SIGTERM, signal.SIGHUP):
            previous[sig] = signal.signal(sig, forward)
    except ValueError:  # Not the main thread: nothing to forward from.
        pass
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def verify_shared(args):
    """Stream the unchanged shared checks, recording resource failure before an agent can retry it.

    Agents usually pipe this through `tail`, which hides both the exit status and the `scope:` and
    `local-axioms:` lines the prompts ask them to quote: those print early and the lint phases push
    them out of the tail. Most rounds then ran the whole verification a second time just to see
    them. So the full output also goes to a log file, and the last lines repeat the summary, the
    exit status and the log's path."""
    if reason := wait_reason():
        print(f"Verification deferred: {reason}; preserve work for the next round.", flush=True)
        print("local-checks: exit 75 (deferred; do not retry this round)", flush=True)
        return 75
    defaults(os.environ)
    command = [
        sys.executable,
        "-c",
        "import sys; from tauceti_tools.templates import run_script; raise SystemExit(run_script('local_checks.py', sys.argv[1:]))",
        *args,
    ]
    deadline = own_deadline()
    descriptor, log_path = tempfile.mkstemp(prefix="tauceti-local-checks-", suffix=".log")
    summary = []
    lock = threading.Lock()
    copying = True
    stopped = False
    with (
        os.fdopen(descriptor, "w", errors="replace") as log,
        subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
            bufsize=1,
            start_new_session=deadline is not None,
        ) as child,
        _forward_termination(child) if deadline is not None else contextlib.nullcontext(),
    ):

        def copy():
            with contextlib.suppress(OSError, ValueError):
                for line in child.stdout:
                    with lock:
                        if not copying:
                            return
                        print(line, end="", flush=True)
                        log.write(line)
                        if SUMMARY.match(line):
                            summary.append(line.rstrip("\n"))
                        if RESOURCE_ERROR.search(line):
                            record_wait("build tool could not create threads; host resource exhaustion")

        # Copy output on a thread so the deadline holds while the checks print nothing.
        reader = threading.Thread(target=copy, daemon=True)
        reader.start()
        try:
            rc = child.wait(timeout=None if deadline is None else max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            stopped = True
            _stop_group(child)
            rc = child.wait()
        # A descendant that left the group could hold the pipe open: do not wait on it for long.
        reader.join(timeout=10 if stopped else None)
        with lock:
            copying = False
    if stopped:
        rc = INCOMPLETE
        print(
            "local-checks: stopped before the agent's command limit; rerun the verification to continue "
            "(Lake keeps what it built, and an incomplete verification is never green)",
            flush=True,
        )
    elif rc == 0:
        clear_wait()
    elif wait_reason():
        rc = 75
    outcome = {0: "passed", 75: "deferred; do not retry this round", INCOMPLETE: "incomplete; rerun to continue"}.get(
        rc, "failed"
    )
    print("--- local-checks summary ---", *summary, sep="\n", flush=True)
    print(f"local-checks: exit {rc} ({outcome}); full output: {log_path}", flush=True)
    return rc
