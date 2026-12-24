"""Standalone verification resource signalling, also staged into Bubble."""

import codecs
import contextlib
import io
import json
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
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
POLL_S = 0.25


def stop_plan(environ=None, now=None):
    """`(deadline, grace)`: the monotonic time the checks are interrupted and how long they then get
    before their group is killed, both inside the shell's budget; None without a known budget."""
    environ = os.environ if environ is None else environ
    now = time.monotonic() if now is None else now
    try:
        if environ.get("TAUCETI_VERIFY_DEADLINE_S"):
            return now + float(environ["TAUCETI_VERIFY_DEADLINE_S"]), STOP_GRACE_S
        if environ.get("BASH_MAX_TIMEOUT_MS"):
            budget = float(environ["BASH_MAX_TIMEOUT_MS"]) / 1000
            spare = min(DEADLINE_MARGIN_S, budget / 2)
            return now + budget - spare, min(STOP_GRACE_S, spare / 3)
    except ValueError:
        pass
    return None


def _signal_group(child, sig):
    # Only while the leader is unreaped: its pid, and so the group id, cannot be reused until then.
    if child.returncode is None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, sig)


def _exited(child):
    """Whether the leader has exited, without reaping it."""
    if not hasattr(os, "waitid"):
        return child.poll() is not None
    try:
        return os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
    except ChildProcessError:
        return True


@contextlib.contextmanager
def _forward_termination(running):
    """The checks run in their own process group so the deadline can stop all of it; a shell that
    terminates this wrapper (SIGTERM, SIGHUP) must still take the group with it."""
    previous = {}

    def forward(sig, frame):
        for child in running:
            _signal_group(child, signal.SIGKILL)
        signal.signal(sig, previous.get(sig, signal.SIG_DFL))
        os.kill(os.getpid(), sig)

    with contextlib.suppress(ValueError):  # Not the main thread: nothing to forward from.
        for sig in (signal.SIGTERM, signal.SIGHUP):
            previous[sig] = signal.signal(sig, forward)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _worker_verification():
    """`tauceti_worker.verification`, or None where only this module is staged (Bubble without the
    helper). The wrapper imports this file as a top-level module, so the package is looked for beside it."""
    here = Path(__file__).resolve().parent
    for location in (here.parent, here):
        if (location / "tauceti_worker" / "verification.py").is_file():
            if str(location) not in sys.path:
                sys.path.insert(0, str(location))
            break
    try:
        from tauceti_worker import verification
    except Exception:  # noqa: BLE001 - without the package there is nothing to prepare with
        return None
    return verification


def refresh_round_cache(args, plan):
    """Before `tauceti-local-checks verify` builds, prepare the round's outputs again if the checkout
    has moved to a newer base, as `tauceti-verify` does (`verification.refresh_round_cache`, with the
    same marker, so a round prepares each newer base once whichever command runs). Returns the outcome
    line for the summary, or None. Only a speed-up: nothing here fails the checks, but a signal still
    stops them."""
    if os.environ.get("TAUCETI_PR_CACHE_INSTALLED") != "1" or not os.environ.get("TAUCETI_PR_CACHE_PREPARED"):
        return None
    if not os.environ.get("TAUCETI_VERIFY_STATE"):
        return None
    base = os.environ.get("TAUCETI_VERIFY_BASE")
    phase = None
    rest = iter(args)
    for arg in rest:
        if arg == "--base":
            base = next(rest, base)
        elif arg.startswith("--base="):
            base = arg.split("=", 1)[1]
        elif phase is None and not arg.startswith("-"):
            phase = arg
    if phase != "verify":  # the only phase that builds; `tauceti-verify` runs the others itself
        return None
    verification = _worker_verification()
    if verification is None:
        return None
    try:
        root = Path(
            subprocess.run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=os.environ.get("TAUCETI_PROJECT_ROOT") or ".",
                capture_output=True,
                text=True,
                check=True,
                stdin=subprocess.DEVNULL,
            ).stdout.strip()
        ).resolve()
        state = Path(os.environ["TAUCETI_VERIFY_STATE"])
        found = verification.refresh_round_cache(
            root,
            state,
            [verification.merge_base(root, "HEAD", base)] if base else [],
            None if plan is None else plan[0] - time.monotonic(),
            state / "verification" / f"local-checks-{os.getpid()}-{int(time.time())}" / "cache",
            lambda message: print(f"local-checks: {message}", flush=True),
        )
    except verification.Incomplete:
        raise
    except Exception as error:  # noqa: BLE001 - a missed speed-up never fails the checks
        return f"local-checks: cache refresh skipped ({type(error).__name__}: {error})"
    if found is None:
        return None
    if "error" in found:
        return f"local-checks: cache refresh for {found['merge_base'][:12]} failed ({found['error']})"
    return f"local-checks: cache refresh prepared {found['merge_base'][:12]} in {found['seconds']:g} s"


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
    plan = stop_plan()  # before the refresh: the shell's budget counts from the command's start
    refreshed = refresh_round_cache(args, plan)
    stop_at, grace = plan or (None, None)
    descriptor, log_path = tempfile.mkstemp(prefix="tauceti-local-checks-", suffix=".log")
    summary = [refreshed] if refreshed else []
    stopped = False
    running = []

    def copy(line):
        print(line, end="", flush=True)
        log.write(line)
        if SUMMARY.match(line):
            summary.append(line.rstrip("\n"))
        if RESOURCE_ERROR.search(line):
            record_wait("build tool could not create threads; host resource exhaustion")

    with (
        os.fdopen(descriptor, "w", errors="replace") as log,
        _forward_termination(running) if plan else contextlib.nullcontext(),
        subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=bool(plan)
        ) as child,
    ):
        running.append(child)
        decoder = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")("replace"), translate=True)
        pending = ""
        eof = False
        try:
            # Read in this thread with select, so the deadline holds while the checks print nothing
            # and a descendant holding the pipe cannot keep the wrapper past it.
            while not (eof and (stop_at is None or _exited(child))):
                now = time.monotonic()
                if stop_at is not None and now >= stop_at:
                    if stopped:
                        break
                    stopped = True
                    _signal_group(child, signal.SIGINT)
                    stop_at = now + grace
                    continue
                wait = None if stop_at is None else stop_at - now
                if eof:
                    time.sleep(min(POLL_S, wait))
                    continue
                if not select.select([child.stdout], [], [], wait)[0]:
                    continue
                chunk = os.read(child.stdout.fileno(), 65536)
                eof = not chunk
                *lines, pending = (pending + decoder.decode(chunk, final=eof)).split("\n")
                for line in lines:
                    copy(line + "\n")
            if pending:
                copy(pending + "\n")
            if stopped:
                _signal_group(child, signal.SIGKILL)
        except BaseException:
            if plan:
                _signal_group(child, signal.SIGKILL)
            raise
        rc = child.wait()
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
