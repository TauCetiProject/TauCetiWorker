"""Host-wide slots for whole-environment verification phases (decision 390, 15 Dec 2026).

The full `lake build`, the module-system audit and the style and environment lint each load the
whole library: hundreds of MiB of `lake` job graph and thousands of memory-mapped .oleans. On
tauchonki about 45 fix rounds ran them at once; the workers' memory slice filled, the .olean page
cache was evicted, Lean re-read the oleans from disk at 4 to 5 GB/s and no round finished for hours.

At most `TAUCETI_VERIFY_CONCURRENCY` (default 6) of these phases run at once per host; other
verifications wait for a slot. `0` turns the limit off; anything else that is not a positive
integer means the default. A slot is an exclusive `flock` on one of N files in a directory every
worker of the host shares, so the kernel frees it when its holder exits, however it exits. The file
descriptor is close-on-exec: a build tool left running after its verifier died cannot keep it.

A wait prints a progress line every PROGRESS_S seconds. Inside an agent's shell, whose budget kills
a command at `BASH_MAX_TIMEOUT_MS`, the wait gives up once less than MIN_RUN_S would remain before
the verifier's own deadline, with a message telling the agent that nothing ran and to rerun the
command. Without a known budget it waits until a slot is free.

This module is stdlib-only: Bubble stages it beside `verification_resources.py`.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import random
import stat
import sys
import time
from pathlib import Path

LIMIT_ENV = "TAUCETI_VERIFY_CONCURRENCY"
DIRECTORY_ENV = "TAUCETI_VERIFY_SLOTS_DIR"
# Set in the environment of a slot holder's children, so the shared checks a verifier runs do not
# wait for a second slot (and cannot deadlock against their own parent).
HELD_ENV = "TAUCETI_VERIFY_SLOT_HELD"
DEFAULT_LIMIT = 6
PROGRESS_S = 60.0
# Poll for a free slot every POLL_S seconds, jittered so waiters do not retry in step.
POLL_S = 2.0
# A wait inside a known shell budget stops this long before the verifier's own deadline: a slot
# taken later would only start work the deadline stops again, and the rerun would wait anew.
MIN_RUN_S = 900.0
# The `tauceti-local-checks` phases that load the whole environment (TauCetiTools local_checks.py).
SHARED_HEAVY_PHASES = frozenset({"verify", "test", "lint", "module-system", "style", "environment"})


class Busy(Exception):
    """Every slot stayed busy until the wait had to give up."""


def limit(env=None) -> int:
    """The host's slot count, or 0 when the limit is off."""
    env = os.environ if env is None else env
    try:
        value = int(env.get(LIMIT_ENV, "").strip())
    except ValueError:
        return DEFAULT_LIMIT
    if value == 0:
        return 0
    return value if value > 0 else DEFAULT_LIMIT


def _machine_key() -> str:
    # The same host identity as verification.machine_key, without importing the package.
    for name in ("/proc/sys/kernel/random/boot_id", "/etc/machine-id"):
        try:
            value = Path(name).read_text().strip()
        except OSError:
            continue
        return hashlib.sha256(json.dumps(value).encode()).hexdigest()[:24]
    import platform

    return hashlib.sha256(json.dumps(platform.node()).encode()).hexdigest()[:24]


def directory(env=None) -> Path:
    """The slot files' directory: `TAUCETI_VERIFY_SLOTS_DIR`, else `slots/` in the verification
    cache directory every worker of the host (and Bubble, which mounts it) already shares."""
    env = os.environ if env is None else env
    if value := env.get(DIRECTORY_ENV):
        return Path(value)
    cache = env.get("TAUCETI_VERIFY_CACHE_DIR") or f"/tmp/tauceti-verification-{os.getuid()}-{_machine_key()}"
    return Path(cache) / "slots"


def shell_deadline(env=None, now=None, *, margin):
    """The monotonic time a verification stops by, or None without a known budget:
    `TAUCETI_VERIFY_DEADLINE_S` seconds, else `margin` seconds before the agent shell's
    `BASH_MAX_TIMEOUT_MS` (at least a minute)."""
    env = os.environ if env is None else env
    now = time.monotonic() if now is None else now
    try:
        if env.get("TAUCETI_VERIFY_DEADLINE_S"):
            return now + float(env["TAUCETI_VERIFY_DEADLINE_S"])
        if env.get("BASH_MAX_TIMEOUT_MS"):
            return now + max(60.0, float(env["BASH_MAX_TIMEOUT_MS"]) / 1000 - margin)
    except ValueError:
        pass
    return None


class Slot:
    """One held slot. `release` frees it; so does the holder's exit."""

    def __init__(self, fd: int, index: int, path: Path):
        self.fd, self.index, self.path = fd, index, path

    def release(self) -> None:
        if self.fd is not None:
            with contextlib.suppress(OSError):
                os.close(self.fd)
            self.fd = None


def _prepare(root: Path) -> None:
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise OSError(f"unsafe verification slot directory: {root}")


def _try(root: Path, count: int, what: str):
    """Take the first free slot, recording who holds it. Returns (slot or None, holder notes)."""
    held = []
    for index in range(count):
        path = root / f"slot-{index}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            with contextlib.suppress(OSError, ValueError):
                note = json.loads(os.pread(fd, 4096, 0) or b"{}")
                if isinstance(note, dict):
                    held.append(note)
            os.close(fd)
            continue
        except BaseException:
            os.close(fd)
            raise
        note = dict(
            pid=os.getpid(),
            worker=os.environ.get("TAUCETI_WORKER_ID", ""),
            what=what,
            since=time.time(),
        )
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
            os.pwrite(fd, json.dumps(note, sort_keys=True).encode(), 0)
        return Slot(fd, index, path), held
    return None, held


def _describe(held, now) -> str:
    parts = []
    for note in held:
        since = note.get("since")
        age = f" {max(0, now - since) / 60:.0f} min" if isinstance(since, (int, float)) else ""
        who = " ".join(str(x) for x in (note.get("worker"), note.get("what")) if x)
        parts.append(f"{who or 'pid ' + str(note.get('pid'))}{age}")
    return "; ".join(parts)


def acquire(what: str, *, deadline=None, progress=None, env=None, waiting=None):
    """Hold one of the host's slots for `what` (a phase name), waiting for one if all are busy.

    Returns None without waiting when the limit is off, when a parent verifier already holds a slot
    for this process tree, or when the slot directory is unusable (the limit must never stop
    verification by itself). Raises Busy when a wait inside a known shell budget has to give up.
    `deadline` is the verifier's own monotonic deadline; `waiting(message)` is called once when the
    wait starts.
    """
    env = os.environ if env is None else env
    progress = progress or (lambda line: print(line, file=sys.stderr, flush=True))
    count = limit(env)
    if count == 0 or env.get(HELD_ENV):
        return None
    root = directory(env)
    try:
        _prepare(root)
        slot, held = _try(root, count, what)
    except OSError as error:
        progress(f"verification slots unavailable ({error}); {what} runs without the host limit")
        return None
    if slot is not None:
        return slot
    started = time.monotonic()
    give_up = None if deadline is None else deadline - MIN_RUN_S
    progress(
        f"{what}: all {count} host verification slots are busy ({_describe(held, time.time())}); waiting for one. "
        f"At most {count} whole-environment phases run at once on this host ({LIMIT_ENV})."
    )
    if waiting is not None:
        waiting(f"waiting for one of {count} host verification slots")
    last = started
    while True:
        now = time.monotonic()
        if give_up is not None and now >= give_up:
            raise Busy(
                f"{what}: all {count} host verification slots stayed busy for {(now - started) / 60:.0f} min, "
                "and too little of this command's time limit is left to start. Nothing was checked and "
                "this is not a failure of your change: rerun the same verification command to wait again."
            )
        if now - last >= PROGRESS_S:
            last = now
            left = "" if give_up is None else f"; gives up in {(give_up - now) / 60:.0f} min if none frees"
            progress(
                f"{what}: still waiting for a host verification slot, {(now - started) / 60:.0f} min so far "
                f"({_describe(held, time.time())}){left}"
            )
        pause = POLL_S * random.uniform(0.5, 1.5)
        if give_up is not None:
            pause = max(0.0, min(pause, give_up - now))
        time.sleep(pause)
        if give_up is not None and time.monotonic() >= give_up:
            continue  # a late wake-up takes no slot: the check at the top gives up
        try:
            slot, held = _try(root, count, what)
        except OSError as error:
            progress(f"verification slots unavailable ({error}); {what} runs without the host limit")
            return None
        if slot is not None:
            progress(
                f"{what}: took host verification slot {slot.index} after {(time.monotonic() - started) / 60:.1f} min"
            )
            return slot
