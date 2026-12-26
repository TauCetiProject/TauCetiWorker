"""Standalone verification resource signalling, also staged into Bubble."""

import argparse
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


def _git(root, *args):
    found = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return found.stdout.strip() if found.returncode == 0 else None


def rebased_base(root, pinned):
    """HEAD's merge base with the live base branch, when the checkout has been rebased (or main
    merged in) past ``pinned``, else None.

    The worker pins `TAUCETI_VERIFY_BASE` to main as the round started. An agent that rebases onto
    a main that has since landed more commits would otherwise be scoped against that old commit:
    the diff then holds everything main landed in between (thousands of files), the PR size guard
    fails, and the scope turns full. A checkout still on the pinned base or an older one, or whose
    `origin/<base>` was fetched without a rebase, keeps the pin."""
    if not pinned:
        return None
    pin = _git(root, "rev-parse", "--verify", "--quiet", f"{pinned}^{{commit}}")
    branch = os.environ.get("TAUCETI_BASE_BRANCH", "main")
    live = _git(root, "merge-base", "HEAD", f"origin/{branch}")
    if not pin or not live or live == pin:
        return None
    if _git(root, "merge-base", "--is-ancestor", pin, live) is None:
        return None
    return live


def _project_root():
    found = _git(os.environ.get("TAUCETI_PROJECT_ROOT") or ".", "rev-parse", "--show-toplevel")
    return Path(found).resolve() if found else None


def advance_pinned_base(args):
    """Scope a `tauceti-local-checks` run without `--base` against the rebased checkout's merge base
    instead of the round's pinned one (`rebased_base`). Returns the line to print, or None."""
    if any(arg == "--base" or arg.startswith("--base=") for arg in args):
        return None
    pinned = os.environ.get("TAUCETI_VERIFY_BASE")
    root = _project_root() if pinned else None
    newer = rebased_base(root, pinned) if root else None
    if newer is None:
        return None
    os.environ["TAUCETI_VERIFY_BASE"] = newer
    return (
        f"local-checks: base {newer[:12]}, the checkout's merge base with origin/"
        f"{os.environ.get('TAUCETI_BASE_BRANCH', 'main')} after a rebase (the round started on {pinned[:12]})"
    )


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
STOPPED = (
    "local-checks: stopped before the agent's command limit; rerun the verification to continue "
    "(Lake keeps what it built, and an incomplete verification is never green)"
)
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
            if sys.path[:1] != [str(location)]:
                sys.path.insert(0, str(location))  # this copy's package first, as `tauceti-verify` does
            break
    try:
        from tauceti_worker import verification
    # The package's import also loads the project configuration and exits on a broken one.
    except (Exception, SystemExit):  # noqa: BLE001 - without the package there is nothing to prepare with
        return None
    return verification


def _build_phase_base(args):
    """The `--base` of a `tauceti-local-checks verify` that will build, else None. Parsed as
    `local_checks.py` parses it; help, an unknown option or another phase leaves the build to it."""
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("phase", nargs="?")
    for option in ("--base", "--policy", "--modules", "--lint-modules"):
        parser.add_argument(option)
    parser.add_argument("-h", "--help", action="store_true")
    try:
        parsed, unknown = parser.parse_known_args(args)
    except (argparse.ArgumentError, SystemExit):
        return None
    if parsed.phase != "verify" or parsed.help or unknown:  # only `verify` builds
        return None
    return parsed.base or os.environ.get("TAUCETI_VERIFY_BASE") or ""


def refresh_round_cache(args, plan):
    """Before `tauceti-local-checks verify` builds, prepare the round's outputs again if the checkout
    has moved to a newer base, as `tauceti-verify` does (`verification.refresh_round_cache`, with the
    same marker, so a round prepares each newer base once whichever command runs). Returns the outcome
    line for the summary, or None. Only a speed-up: nothing here fails the checks, but a signal still
    stops them. `tauceti-verify` runs the other phases through this wrapper and refreshes itself."""
    if os.environ.get("TAUCETI_PR_CACHE_INSTALLED") != "1" or not os.environ.get("TAUCETI_PR_CACHE_PREPARED"):
        return None
    if not os.environ.get("TAUCETI_VERIFY_STATE"):
        return None
    base = _build_phase_base(args)
    if base is None:
        return None
    # The package's import may add the project's settings to the environment: the checks get theirs.
    environment = dict(os.environ)
    try:
        return _refresh_round_cache(base, plan)
    finally:
        os.environ.clear()
        os.environ.update(environment)


def _refresh_round_cache(base, plan):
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
    advanced = advance_pinned_base(args)  # before the refresh, which reads the same base
    if advanced:
        print(advanced, flush=True)
    refreshed = refresh_round_cache(args, plan)
    summary = [line for line in (advanced, refreshed) if line]
    if plan and time.monotonic() >= plan[0]:  # the preparation took the whole budget
        print(STOPPED, "--- local-checks summary ---", *summary, sep="\n", flush=True)
        print(f"local-checks: exit {INCOMPLETE} (incomplete; rerun to continue)", flush=True)
        return INCOMPLETE
    stop_at, grace = plan or (None, None)
    descriptor, log_path = tempfile.mkstemp(prefix="tauceti-local-checks-", suffix=".log")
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
        print(STOPPED, flush=True)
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
