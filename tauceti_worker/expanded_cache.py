"""Expand CI archives once, retaining private Lake metadata and native hash invalidation.

Only the host's fresh `lake cache get` manifest is published, never an agent's outputs.
Cooperative same-user workers share read-only files; this is not a security boundary.
Entry locks cover publication/hydration/eviction, not paid rounds. Lake's ordinary
read-only artifact hard links keep hydrated files alive independently of pool GC.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import fcntl
import hashlib
import itertools
import json
import math
import os
import pwd
import re
import resource
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

from .config import log
from .paths import HERE
from .runtime_status import read_json

HASH = re.compile(r"[0-9a-f]{16}")
ARTIFACT = re.compile(r"[0-9a-f]{16}\.(?:ltar|olean(?:\.server|\.private)?|ilean|ir(?:\.sig)?|c|bc)")
SCHEMA = "2026-02-25"


class Unavailable(RuntimeError):
    """Shared preparation failed; continuing would leave this round with private copies."""


class SharedLinkUnavailable(Unavailable):
    """A hard link into or out of the pool failed. Copying instead would duplicate the bytes."""


class CorruptArchive(ValueError):
    def __init__(self, name):
        self.name = name
        super().__init__(f"CI archive hash mismatch: {name}")


def root(env=None):
    env = os.environ if env is None else env
    return Path(
        env.get("TAUCETI_BUILD_CACHE_ROOT") or (Path(pwd.getpwuid(os.getuid()).pw_dir) / ".cache/tauceti/builds")
    )


LEASE = ".release.lock"
USER_RECORD = "build-pool.json"


def lease_path(pool):
    """The pool's admission lease: beside the pool, not in it (`cache_storage.initialize` would
    take any extra name in an unowned pool for foreign data, and a round may run before the pool
    exists). A symlinked ancestor resolves to the same file."""
    pool = Path(os.path.abspath(pool))
    return pool.with_name(pool.name + LEASE)


class Lease:
    """Held flocks on the admission lease's files (`lease`), released by ``close``."""

    def __init__(self):
        self.fds = []

    def close(self):
        while self.fds:
            with contextlib.suppress(OSError):
                os.close(self.fds.pop())


def lease(pool, *, exclusive=False, wait=0.0):
    """The pool's admission lease, which the caller closes. Its users (rounds, between-rounds
    relinks, automatic collectors) hold it shared; `retention.release_pool` holds it exclusively
    while it deletes, so none of them starts meanwhile. Two files: one beside the pool, there
    before the pool is, and, once the pool is owned, `locks/release.lock` inside it, the same
    file however the pool is reached (a bind mount of the pool alone, say). Raises
    BlockingIOError if not granted within ``wait`` seconds, OSError if a file cannot be made."""
    pool = Path(os.path.abspath(pool))
    paths = [lease_path(pool)]
    if (pool / "owner.json").is_file() and not pool.is_symlink():
        paths.append(pool / "locks" / "release.lock")
    held = Lease()
    deadline = time.monotonic() + wait
    try:
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
            held.fds.append(fd)
            while True:
                try:
                    fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
        return held
    except BaseException:
        held.close()
        raise


def lease_unavailable(error):
    """Whether a lease ``error`` is the path's, which a release meets too (and then refuses),
    rather than this process's (descriptors exhausted, say), which only this user would miss."""
    return isinstance(error, OSError) and error.errno in (
        errno.EACCES,
        errno.EPERM,
        errno.EROFS,
        errno.ENOENT,
        errno.ENOTDIR,
    )


def record_user(state, pool):
    """Record in a worker's state directory which pool its rounds use, so `retention.release_pool`
    deletes only the private build trees of workers of the pool it releases."""
    from .runtime_status import atomic_json

    info = os.stat(pool)
    value = dict(pool=os.path.abspath(pool), device=info.st_dev, inode=info.st_ino)
    if read_json(Path(state) / USER_RECORD) != value:
        atomic_json(Path(state) / USER_RECORD, value)


def uses(state, pool):
    """Whether a worker's recorded pool (`record_user`) is the directory ``pool``: by the inode
    its round used, which its recorded path must still name."""
    record = read_json(Path(state) / USER_RECORD)
    recorded = record.get("pool")
    if not isinstance(recorded, str) or not recorded:
        return False
    try:
        mine, theirs = os.stat(pool), os.stat(recorded)
    except OSError:
        return False
    # The inode the round used, and the one its path names now: a retargeted alias is no member.
    return (mine.st_dev, mine.st_ino) == (theirs.st_dev, theirs.st_ino) == (record.get("device"), record.get("inode"))


def lock_path(pool, key):
    namespace = "entry" if HASH.fullmatch(key) else key.split("-", 1)[0]
    return pool / "locks" / (namespace + "-" + hashlib.sha256(key.encode()).hexdigest()[:3] + ".lock")


@contextlib.contextmanager
def locked_all(pool, keys, *, deadline, shared=False):
    """Hold the exclusive locks of many keys: each shard once, in one global order.

    Keys share 4096 shards, so one batch often maps two keys to one shard; taking that shard
    twice through two descriptors would wait on itself, and unordered batches can form cycles.
    """
    with contextlib.ExitStack() as stack:
        for path in sorted({lock_path(pool, key) for key in keys}):
            stack.enter_context(_flock(path, deadline=deadline, shared=shared))
        yield


@contextlib.contextmanager
def _flock(path, *, deadline, shared=False):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a+") as stream:
        while True:
            try:
                fcntl.flock(stream, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if deadline is None or time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)
        yield


FETCH_TURN_SECONDS = 30 * 60  # longer than the largest fetch seen (155k archives, 13 min)
SHARED_DOWNLOADS = "shared-archives.json"  # in a download directory: archives other rounds may seed


@contextlib.contextmanager
def fetch_turn(pool, *, seconds=None):
    """Hold the host's one TauCeti fetch turn, waiting for a round that holds it.

    Two rounds fetching at once each download every archive neither has seeded into its own
    download directory: on 23 Dec 2026 two rounds released together fetched 78,909 identical
    archives side by side. Taking turns, the later round seeds from the earlier one's download
    directory and the maps it published, and Lake downloads only what is still missing. The turn
    covers seeding through publication of the revision maps, not expansion, which entry locks
    already share. A dead holder's turn ends with its process; a holder still fetching after
    `FETCH_TURN_SECONDS` is passed by, and the waiter fetches beside it as it would without turns.
    """
    path = lock_path(pool, "fetch-turn")
    seconds = FETCH_TURN_SECONDS if seconds is None else seconds
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(_flock(path, deadline=None))
        except BlockingIOError:
            log("expanded cache: another round is fetching TauCeti archives; waiting to reuse its download")
            try:
                stack.enter_context(_flock(path, deadline=time.monotonic() + seconds))
            except BlockingIOError:
                log(f"expanded cache: that fetch still runs after {seconds:.0f}s; fetching beside it")
        yield


@contextlib.contextmanager
def locked(pool, key, *, readonly=False, deadline=None):
    """Exclusive entry lock; with a monotonic `deadline`, wait for it instead of failing at once."""
    directory = pool / "locks"
    path = lock_path(pool, key)
    if readonly and not path.exists():
        yield
        return
    if not readonly:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("r" if readonly else "a+") as stream:
        while True:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if deadline is None or time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)
        yield


def atomic_json(path, value):
    # These are disposable cache indexes, not accounting/source records. Atomic rename
    # protects readers; fsync per module would serialize tens of thousands of writes.
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
            temporary = Path(out.name)
            json.dump(value, out)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)  # A failed write (ENOSPC) leaves no partial file.


HYDRATIONS = "hydrations"  # in the pool: one locked record per hydration under way
HYDRATED = "hydrated.json"  # in the pool: when the last hydration that completed began


@contextlib.contextmanager
def _hydration_metadata(pool):
    """The short pool lock over hydration records: taking a record's prior completion and making
    the record visible, publishing a completion and removing the record, and the collector's
    snapshot of both. Never held while a hydration runs. Best effort: without it, records still
    work, and a race only makes the collector keep more."""
    stream = None
    try:
        directory = pool / HYDRATIONS
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        stream = (directory / ".lock").open("a+")
        fcntl.flock(stream, fcntl.LOCK_EX)
    except OSError as error:
        log(f"expanded cache: hydration records unlocked: {error}")
    try:
        yield
    finally:
        if stream is not None:
            stream.close()


@contextlib.contextmanager
def hydrating(pool):
    """Record a hydration under way and, once it completes, when it began.

    The pool collector keeps the build last hydrated in full and whatever a hydration under way
    may reuse (`cache_storage.collect`): a slow hydration's first batches must not make the
    collector take the previous complete build for an old one, nor may a later completion (another
    round's build), so the record carries the completion before it began (``after``). The record
    is held under an exclusive flock and is visible only once locked, so one whose lock is free is
    a dead hydration's. Recording is best effort: a hydration never fails for want of its record."""
    directory = pool / HYDRATIONS
    started = time.time()
    stream = temporary = path = None
    with _hydration_metadata(pool):
        before = read_json(pool / HYDRATED).get("started_at")
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, temporary = tempfile.mkstemp(dir=directory, prefix=".pending-", suffix=".json")
            stream = os.fdopen(fd, "w")
            fcntl.flock(stream, fcntl.LOCK_EX)
            json.dump(dict(started_at=started, after=before if _number(before) else None, pid=os.getpid()), stream)
            stream.flush()
            path = directory / Path(temporary).name.removeprefix(".pending-")
            os.replace(temporary, path)
        except OSError as error:
            log(f"expanded cache: hydration under way not recorded: {error}")
    completed = False
    try:
        yield
        completed = True
    finally:
        with _hydration_metadata(pool):
            if completed:
                last = read_json(pool / HYDRATED).get("started_at")
                if not _number(last) or last <= started:
                    try:
                        atomic_json(pool / HYDRATED, dict(started_at=started, finished_at=time.time()))
                    except OSError as error:
                        log(f"expanded cache: completed hydration not recorded: {error}")
            with contextlib.suppress(OSError):
                for name in (temporary, path):
                    if name is not None:
                        Path(name).unlink(missing_ok=True)
        if stream is not None:
            with contextlib.suppress(OSError):  # a buffered write that failed (ENOSPC) fails again
                stream.close()


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def hydrations(pool, *, prune=True):
    """(when the last completed hydration began or None, when each hydration under way began and
    when the completion before it began, whether one under way has no such completion), read in
    one snapshot under the records' lock.

    A record whose lock is free is a dead hydration's: ``prune`` deletes it, and a temporary
    record never renamed into place once it is a day old."""
    active, unpinned = [], False
    directory = pool / HYDRATIONS
    with _hydration_metadata(pool) if directory.is_dir() else contextlib.nullcontext():
        last = read_json(pool / HYDRATED).get("started_at")
        for path in directory.glob("*.json") if directory.is_dir() and not directory.is_symlink() else ():
            try:
                if path.name.startswith("."):
                    if prune and time.time() - path.lstat().st_mtime > 86400:
                        path.unlink(missing_ok=True)
                    continue
                with path.open() as stream:
                    try:
                        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError:
                        record = json.loads(stream.read() or "{}")
                        if _number(record.get("started_at")):
                            active.append(record["started_at"])
                            if _number(record.get("after")):
                                active.append(record["after"])
                            else:
                                unpinned = True
                        continue
                    if prune:
                        path.unlink(missing_ok=True)
            except (OSError, ValueError, AttributeError):
                continue
    return (last if _number(last) else None), active, unpinned


class LinkDeferred(Unavailable):
    """A payload's source may still be written: spreading it now could spread later writes."""


def link(source, target, guard=None):
    """Hard-link, never copy: a copy would be a second private instance of shared bytes.

    A vanished source stays `FileNotFoundError` (a GC race the caller may treat as a miss).
    It only creates a new name (an existing target is kept). Build-output payloads pass a
    `canonical_store.Guard`, so a source open for writing, or changed since inspected, is never
    spread (`LinkDeferred`); seeded downloads and revision maps (metadata) pass none.

    A guard scans `/proc` once and an expansion keeps it for minutes, while other rounds finish
    writing and publish the very entries this round then hydrates. So a source refused as busy
    is checked once more against a fresh scan, still against the fingerprint first inspected:
    a source that changed is refused at once.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if guard is not None:
            before = source.lstat()
            if not guard.link(source, before, target, recent_ok=True):
                if not guard.busy(before):
                    raise LinkDeferred(f"{source} is in use or changed; not linking it into {target}")
                guard.rescan()
                if not guard.link(source, before, target, recent_ok=True):
                    raise LinkDeferred(f"{source} is in use or changed; not linking it into {target}")
            return
        os.link(source, target)
    except (FileExistsError, FileNotFoundError) as error:
        if isinstance(error, FileNotFoundError):
            raise
    except OSError as error:
        raise SharedLinkUnavailable(f"cannot hard-link {source} -> {target}: {error}") from error


TOOL_ATTEMPTS = 3
RETRY_TOOLS = contextvars.ContextVar("expanded_cache_retry_tools", default=False)


def run_tool(run, command, *, timeout, reset=None, **options):
    """Run one short toolchain helper; during `expand`, retry an expired deadline with a doubled one.

    These helpers (`lean --print-prefix`, the hash helper, `leantar`) normally finish within seconds.
    A host that was paused or is paging (a VM snapshot, a ballooned guest) can run past a deadline
    with nothing wrong, and failing expansion then throws away the hydration already done.
    `subprocess.run` kills the expired child, so a retry is safe; `reset` clears partial output
    first. Only expansion opts in (see `expand`): the canonical store's relinking budgets its own
    time. A helper that keeps expiring still fails, after the sum of the doubled deadlines.
    """
    attempts = TOOL_ATTEMPTS if RETRY_TOOLS.get() else 1
    for attempt in range(attempts):
        deadline = timeout * 2**attempt
        try:
            return run(command, timeout=deadline, **options)
        except subprocess.TimeoutExpired:
            if attempt + 1 == attempts:
                raise
            log(f"expanded cache: {Path(command[0]).name} exceeded {deadline:g}s; retrying with {deadline * 2:g}s")
            if reset is not None:
                reset()


def lean_prefix(cwd, env):
    return Path(
        run_tool(subprocess.check_output, ["lean", "--print-prefix"], timeout=10, cwd=cwd, env=env, text=True).strip()
    )


PRESSURE_MARKER = ".tauceti-lean.json"


def unwrapped_lean(binary):
    """The toolchain's own `lean` behind any lean-pressure wrapper (scripts/tauceti-lean).

    A worker's `lean --print-prefix` names its wrapper overlay: `bin/lean` there is the wrapper,
    which waits for host memory before starting Lean, and the overlay's marker file names the
    compiler it wraps. Same detection as the wrapper's own `unwrapped`.
    """
    binary = Path(binary).resolve()
    seen = set()
    while True:
        try:
            with binary.open("rb") as stream:
                header = stream.read(4096)
        except OSError:
            return binary
        if not (header.startswith(b"#!") and b'MARKER = "' + PRESSURE_MARKER.encode() + b'"' in header):
            return binary
        if binary in seen:
            raise OSError(f"lean-pressure wrapper cycle: {binary}")
        seen.add(binary)
        marker = binary.parent.parent / PRESSURE_MARKER
        try:
            binary = Path(json.loads(marker.read_text())["lean"]).resolve()
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise OSError(f"lean-pressure wrapper {binary} names no compiler: {error}") from error


# Long enough for another round's helper build (lean -c with its retries, then leanc) to finish.
HELPER_WAIT_SECONDS = 300


def native(cwd, env, pool, *, deadline=None):
    """This toolchain's shared-cache hash helper, built once and kept in the pool.

    With a monotonic `deadline`, wait (until then) for another round building the same helper,
    instead of failing at once; expansion waits, the canonical store does not.
    """
    clean = dict(env, LEAN_PATH="")
    clean.pop("LEAN_SYSROOT", None)
    prefix = lean_prefix(cwd, clean)
    driver = HERE / "scripts/CacheHash.lean"
    info = (prefix / "bin/lean").stat()
    libraries = [
        (str(p), p.stat().st_size, p.stat().st_mtime_ns) for p in (prefix / "lib/lean").glob("libLake_shared.*")
    ]
    key = hashlib.sha256(
        driver.read_bytes() + str((prefix, info.st_size, info.st_mtime_ns, libraries)).encode()
    ).hexdigest()
    target = pool / "helpers" / key
    if target.is_file():
        os.utime(target, None)
        return target
    failed = target.with_suffix(".failed.json")
    if read_json(failed).get("until", 0) > time.time():
        raise OSError("shared-cache helper unavailable for this toolchain (retried hourly)")
    # The toolchain's own `lean`, not the lean-pressure wrapper: this compile takes about a second
    # and 430 MB, while the wrapper waits as long as host memory use is above its limit for a 9 GB
    # TauCeti file, and timed out every round's helper build on a host busy with CI VMs. A watchdog
    # toolchain (TauCetiTools perf) keeps the compiler it wraps at `bin/lean-real`. Resolved before
    # the failure marker can be written: a damaged overlay is not a broken toolchain.
    launcher = prefix / "bin/lean-real"
    compiler = unwrapped_lean(launcher if launcher.exists() else prefix / "bin/lean")
    arguments = ["-c", "Main.c", "Main.lean"]
    if clean.get("TAUCETI_LEAN_SERIAL_ELAB") == "1":
        arguments.insert(0, "-DElab.async=false")  # as the wrapper's `compiler_arguments` would
    with locked(pool, "helper-" + key, deadline=deadline):
        if target.is_file():
            return target
        if read_json(failed).get("until", 0) > time.time():
            raise OSError("shared-cache helper unavailable for this toolchain (retried hourly)")
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with (
                tempfile.TemporaryDirectory(dir=target.parent, prefix="build-") as tmp,
                contextlib.ExitStack() as leases,
            ):
                work = Path(tmp)
                leases.enter_context(locked(pool, "helperstage-" + work.name))
                shutil.copyfile(driver, work / "Main.lean")
                # A host busy with many rounds' expansions can run `lean -c` past its deadline.
                # It is one process that writes `Main.c` by rename, so `run_tool` may retry it.
                run_tool(
                    subprocess.run,
                    [str(compiler), *arguments],
                    cwd=work,
                    env=clean,
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
                # Not retried: `leanc` runs a C compiler that a timeout leaves running.
                subprocess.run(
                    [
                        str(prefix / "bin/leanc"),
                        "-O1",
                        "-o",
                        "hash",
                        "Main.c",
                        "-lLake_shared",
                        f"-Wl,-rpath,{prefix / 'lib/lean'}",
                    ],
                    cwd=work,
                    env=clean,
                    check=True,
                    capture_output=True,
                    timeout=30,
                )
                os.replace(work / "hash", target)  # Our helper binary; no build output.
        except subprocess.TimeoutExpired:
            raise  # A slow host, not a broken toolchain: the next round tries again.
        except (OSError, subprocess.SubprocessError):
            atomic_json(failed, dict(until=time.time() + 3600))
            raise
    return target


def hashes(program, paths, directory):
    request = directory / "hash-request.json"
    request.write_text(json.dumps([str(p) for p in paths]))
    result = run_tool(subprocess.check_output, [str(program), str(request)], timeout=45, text=True)
    return {path: f"{value:016x}" for path, value in map(json.loads, result.splitlines())}


def descriptions(data):
    """Validate precisely the native module-output shape this adapter understands."""
    if not isinstance(data, dict) or not isinstance(data.get("o"), list) or not data["o"] or "i" not in data:
        raise ValueError("unsupported module outputs")
    result = []
    for key in ("o", "i", "rs", "r", "c", "b", "l"):
        values = data.get(key, [])
        for name in values if isinstance(values, list) else [values]:
            if not isinstance(name, str) or not ARTIFACT.fullmatch(name):
                raise ValueError("unsafe artifact description")
            result.append(name)
    return result


def clock():
    own = resource.getrusage(resource.RUSAGE_SELF)
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.monotonic(), own.ru_utime + own.ru_stime + children.ru_utime + children.ru_stime


def record_phase(report, name, started):
    if report is not None:
        wall, cpu = clock()
        row = report.setdefault("phases", {}).setdefault(name, dict(seconds=0, cpu_seconds=0))
        row["seconds"] = round(row["seconds"] + wall - started[0], 6)
        row["cpu_seconds"] = round(row["cpu_seconds"] + cpu - started[1], 6)


@contextlib.contextmanager
def measured(report, name):
    started = clock()
    try:
        yield
    finally:
        record_phase(report, name, started)


def mappings(download):
    # This download directory contains only fresh native CI metadata, never a
    # worker's locally compiled output mappings. Keep it in memory for this pass.
    try:
        return {
            path.stem: read_json(path)
            for path in (download / "outputs/TauCeti").glob("*.json")
            if HASH.fullmatch(path.stem)
        }
    except OSError as error:
        log(f"expanded cache metadata unavailable; retaining private fallback ({error})")
        return {}


def revision_mtime(path):
    try:
        return path.stat().st_mtime
    except FileNotFoundError:
        return 0  # Another preparation trimmed this optional revision hint.


def entries(download, manifest=None):
    for key, row in (mappings(download) if manifest is None else manifest).items():
        data = row.get("data")
        if isinstance(data, str) and ARTIFACT.fullmatch(data) and data.endswith(".ltar"):
            yield key, data


class Remembered:
    """Parsed JSON files remembered between rounds by inode, size and mtime.

    Preparation reads tens of thousands of small metadata files each round (this worker's private
    mappings, the pool's `entry.json` files), and almost all are unchanged since its last round. A
    remembered value is used only while the file's `(dev, ino, size, mtime_ns)` is exactly what it
    was when read, so a replaced file (a new inode) or one rewritten in place (a new mtime) is read
    again. A file modified within `RACY` seconds of being read is not remembered: a same-size
    rewrite inside one timestamp tick would otherwise look unchanged. Stored in the private store,
    which only this worker writes and which retention deletes as a whole, with a sha256 over its
    rows: an index that does not match it is ignored, so a damaged index is never trusted.

    `replaced_only` files (a pool `entry.json`) are only ever replaced by a rename, never rewritten,
    and hydration moves their mtime as the pool's reuse clock: for them the mtime is left out.
    """

    RACY = 2.0
    NAME = "tauceti-json-index.json"

    def __init__(self, private):
        self.path = Path(private) / self.NAME
        self.rows = {}
        self.used = {}
        self.read_count = 0
        try:
            with open(self.path) as stream:
                stored = json.load(stream)
            rows = stored.get("rows")
            if isinstance(rows, dict) and stored.get("sha256") == self._digest(rows):
                self.rows = rows
        except (OSError, ValueError, AttributeError):
            pass

    @staticmethod
    def _digest(rows):
        return hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def read(self, path, *, replaced_only=False):
        key = str(path)
        try:
            info = os.stat(path)
        except FileNotFoundError:
            self.used.pop(key, None)
            return {}
        fingerprint = [info.st_dev, info.st_ino, info.st_size] + ([] if replaced_only else [info.st_mtime_ns])
        row = self.rows.get(key)
        if isinstance(row, list) and len(row) == 2 and row[0] == fingerprint and isinstance(row[1], dict):
            self.used[key] = row
            return row[1]
        self.read_count += 1
        value = read_json(path)
        if (replaced_only or time.time() - info.st_mtime > self.RACY) and value:
            self.used[key] = [fingerprint, value]
        else:
            self.used.pop(key, None)
        return value

    def save(self):
        """Keep what this round used: a key nothing names any more ages out."""
        if not self.read_count and self.used.keys() == self.rows.keys():
            return  # Every file was remembered: the index is already right.
        with contextlib.suppress(OSError):
            atomic_json(self.path, dict(sha256=self._digest(self.used), rows=self.used))


def private_mapping(private, key, known, remembered=None):
    if key not in known:
        path = private / "outputs/TauCeti" / (key + ".json")
        known[key] = read_json(path) if remembered is None else remembered.read(path)
    return known[key]


def hydrate(
    entry,
    private,
    input_hash,
    *,
    private_mappings=None,
    report=None,
    guard=None,
    refused=None,
    ci_outputs=None,
    remembered=None,
):
    path = entry / "entry.json"
    row = read_json(path) if remembered is None else remembered.read(path, replaced_only=True)
    names = list(dict.fromkeys(descriptions(row["data"])))
    try:
        if not all(stat.S_ISREG((entry / name).lstat().st_mode) for name in names):
            raise ValueError("incomplete expanded entry")
    except FileNotFoundError:
        raise ValueError("incomplete expanded entry") from None
    desired = dict(schemaVersion=SCHEMA, service=None, data=row["data"])
    keys = input_hash if isinstance(input_hash, list) else [input_hash]
    known = {} if private_mappings is None else private_mappings
    changed = [key for key in keys if private_mapping(private, key, known, remembered) != desired]
    from .canonical_store import Guard, fingerprint, rejected

    guard = Guard() if guard is None else guard
    refused = rejected(entry.parent.parent) if refused is None else refused
    if refused and any(fingerprint((entry / name).lstat()) in refused for name in names):
        # Relinking proved these bytes wrong: re-expand the entry from its verified archive.
        raise ValueError("entry holds bytes relinking rejected")
    # No reconcile here: hydration runs under exclusive batch locks for every round on the host,
    # and reconciling hashes whole files. The pool collector's sweep merges duplicate inodes.
    missing = [name for name in names if not (private / "artifacts" / name).is_file()]
    started = clock()
    for name in missing:
        # Deferred links stop here, before any mapping names these artifacts.
        link(entry / name, private / "artifacts" / name, guard)
    for key in changed:
        atomic_json(private / "outputs/TauCeti" / (key + ".json"), desired)
        known[key] = desired
    if ci_outputs is not None:
        ci_outputs.update(dict.fromkeys(keys, row["data"]))  # what Lake now restores for each key
    if report is not None:
        report["installed_artifacts"] = report.get("installed_artifacts", 0) + len(missing)
        report["written_mappings"] = report.get("written_mappings", 0) + len(changed)
        record_phase(report, "install", started)
    # Explicit reuse timestamp: archive mtimes and filesystem atime are not LRU.
    if time.time() - (entry / "entry.json").stat().st_mtime > 60:
        os.utime(entry / "entry.json", None)


REVISION = re.compile(r"[0-9a-f]{40}")


def foreign_inputs(download, cwd):
    """Input hashes that only revisions on another Lean toolchain list.

    The main warm-up fetches base-branch outputs under the base branch's toolchain, whose leantar
    may write a format this checkout's cannot read (0.1.20 rejects 0.1.21 archives: "unrecognized
    LGZ version"). Their input hashes cannot match this checkout's modules, so they stay private
    downloads; after a rebase, Lake restores them with the matching toolchain."""
    try:
        own = (Path(cwd) / "lean-toolchain").read_text().strip()
    except OSError:
        return set()
    paths = [p for p in (download / "revisions/TauCeti").glob("*.jsonl") if REVISION.fullmatch(p.stem)]
    if not own or not paths:
        return set()
    try:
        # One batch lookup: a revision this checkout lacks reports "missing".
        out = subprocess.run(
            ["git", "cat-file", "--batch"],
            cwd=cwd,
            input="".join(f"{p.stem}:lean-toolchain\n" for p in paths).encode(),
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    foreign, native = set(), set()
    for path in paths:
        header, _, out = out.partition(b"\n")
        parts = header.split()
        toolchain = None
        if len(parts) == 3:
            size = int(parts[2])
            toolchain, out = out[:size].decode(errors="replace").strip(), out[size + 1 :]
        if toolchain is None:
            continue  # A revision this checkout lacks proves neither toolchain.
        try:
            lines = path.read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            with contextlib.suppress(ValueError, TypeError, IndexError):
                (native if toolchain == own else foreign).add(json.loads(line)[0])
    return foreign - native


SEED_PER_WALK = 2  # pool maps taken from each history walk the fetch will make
SEED_RECENT = 4  # newest pool maps, for a revision CI published after this host last fetched
NAMED_ARCHIVE = re.compile(r'"([0-9a-f]{16}\.ltar)"')


def likely_revisions(pool, cwd, env, *, recent=SEED_RECENT, timeout=60, strict=False, run=subprocess.run):
    """The pool revision maps a fetch from `cwd` can pick, or None when no walk finds one.

    A walk that cannot run gives None too, or raises with `strict`. `run` stands in for
    `subprocess.run` (a caller that must stop promptly passes an interruptible one).

    The nearest `SEED_PER_WALK` published revisions walking back from HEAD and from the base
    branch, then the `recent` newest maps (a revision CI published after this host last fetched).
    """
    revisions = pool / "revisions/TauCeti"
    maps = {p.stem: p for p in revisions.glob("*.jsonl") if REVISION.fullmatch(p.stem)}
    if not maps:
        return None
    max_revs = env.get("LAKE_CACHE_MAX_REVS", "100")
    count = [] if max_revs == "0" or not max_revs.isdigit() else [f"--max-count={max_revs}"]
    chosen = []
    for ref in ("HEAD", "origin/" + os.environ.get("TAUCETI_BASE_BRANCH", "main")):
        try:
            walk = run(["git", "rev-list", *count, ref], cwd=cwd, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            if strict:
                raise
            return None
        if walk.returncode != 0:
            if strict and (ref == "HEAD" or _ref_exists(cwd, ref, timeout, run)):
                # Only an absent base branch is an ordinary miss; a broken walk proves nothing.
                raise subprocess.CalledProcessError(walk.returncode, walk.args, walk.stdout, walk.stderr)
            continue
        hits = [maps[revision] for revision in walk.stdout.split() if revision in maps]
        chosen.extend(hits[:SEED_PER_WALK])
    if not chosen:
        return None
    chosen.extend(sorted(maps.values(), key=revision_mtime, reverse=True)[:recent])
    return list(dict.fromkeys(chosen))


def _ref_exists(cwd, ref, timeout, run=subprocess.run):
    """False only when Git says the ref is absent (exit 1); a ref to a missing object, or any Git
    error, counts as present, so a strict walk treats it as broken rather than as no branch."""
    found = run(["git", "rev-parse", "--verify", "--quiet", ref], cwd=cwd, capture_output=True, timeout=timeout)
    return found.returncode != 1


def revision_inputs(path):
    """The input hashes a pool revision map lists (`[input hash, archive]` rows after a header)."""
    keys = set()
    try:
        lines = path.read_text().splitlines()[1:]
    except FileNotFoundError:
        return keys  # Another preparation trimmed this revision hint.
    for line in lines:
        with contextlib.suppress(ValueError, TypeError, IndexError):
            key = json.loads(line)[0]
            if isinstance(key, str) and HASH.fullmatch(key):
                keys.add(key)
    return keys


def named_archives(pool, cwd, env):
    """The archive names this round's `lake cache get` can want, or None to seed every archive.

    Seeding hard-links each candidate into a throwaway download directory, and the directory's
    removal unlinks it again. Linking the whole pool (137,924 archives on tauchonki) cost 276,000
    metadata operations a round, serialised on XFS's per-user quota record. The fetch only reads
    archives that the revision map it picks names: the first published revision walking back from
    HEAD, then from the base branch (`warm_host_build_caches`). Pool maps for the nearest revisions
    on those walks name nearly all of them; the newest pool maps cover a revision CI published since
    this host last fetched. An archive this misses is a download Lake makes, never a wrong result.
    None (no git history, or no pool map on either walk) keeps the old seed of everything.
    """
    chosen = likely_revisions(pool, cwd, env)
    if not chosen:
        return None
    names = set()
    for path in chosen:
        try:
            names.update(NAMED_ARCHIVE.findall(path.read_text()))
        except FileNotFoundError:
            continue  # Another preparation trimmed this revision hint.
    return names


def expand(*args, **options):
    """Expand and hydrate every selected archive (see `_expand`), retrying helpers that run past a deadline."""
    token = RETRY_TOOLS.set(True)
    try:
        return _expand(*args, **options)
    finally:
        RETRY_TOOLS.reset(token)


def _expand(
    download,
    private,
    cwd,
    env,
    pool,
    report,
    *,
    manifest=None,
    private_mappings=None,
    deadline=None,
    ci_outputs=None,
    remembered=None,
):
    """Expand and hydrate every selected archive, or raise: partial hydration is not a fallback.

    Entry locks held by another round are waited for: their holder is publishing or reading an
    entry this round needs, and a dead holder releases its lock. Only an explicit ``deadline``
    (tests) bounds the wait; the round's hard cap bounds it otherwise."""
    grouped = {}
    foreign = foreign_inputs(download, cwd)
    report["foreign_toolchain"] = len(foreign)
    for input_hash, archive in entries(download, manifest):
        if input_hash not in foreign:
            grouped.setdefault(archive, []).append(input_hash)
    pending = [(inputs, archive) for archive, inputs in grouped.items()]
    if not pending:
        return
    # Recorded for the pool collector, which keeps what a hydration under way may reuse.
    with hydrating(pool):
        deadline = math.inf if deadline is None else deadline
        program = None
        prefix = None
        completed = 0
        from .canonical_store import Guard, fingerprint, reconcile, rejected

        guard = Guard()  # One lazy /proc scan for every alias this expansion may replace.
        refused = rejected(pool)  # read once per expansion, not once per entry
        for offset in range(0, len(pending), 128):
            with contextlib.ExitStack() as stack:
                missing = []
                batch = pending[offset : offset + 128]

                def hydrated(input_hash, entry):
                    hydrate(
                        entry,
                        private,
                        input_hash,
                        private_mappings=private_mappings,
                        report=report,
                        guard=guard,
                        refused=refused,
                        ci_outputs=ci_outputs,
                        remembered=remembered,
                    )
                    report["hits"] += 1

                # Hydrating a published entry only reads it, so it takes SHARED locks: rounds that
                # hydrate the same entries never wait on each other. Exclusive locks are taken only
                # below, for the entries this batch must publish or replace.
                unusable = []
                try:
                    with locked_all(pool, [archive[:-5] for _, archive in batch], deadline=deadline, shared=True):
                        for input_hash, archive in batch:
                            entry = pool / "entries" / archive[:-5]
                            try:
                                if (entry / "entry.json").is_file():
                                    hydrated(input_hash, entry)
                                    completed += 1
                                else:
                                    missing.append((input_hash, archive, entry))
                            except (ValueError, KeyError) as error:
                                unusable.append((input_hash, archive, entry, error))
                except BlockingIOError:
                    raise Unavailable("expansion entries still locked at the preparation deadline") from None
                if not missing and not unusable:
                    continue
                if program is None:
                    # Before the exclusive entry locks, which every other round needing these entries
                    # waits on with no deadline: a slow or failing helper build then holds up only
                    # this round. After the first build it is a cached file lookup. Another round
                    # building the same helper is waited for, but not for ever.
                    try:
                        program = native(cwd, env, pool, deadline=min(deadline, time.monotonic() + HELPER_WAIT_SECONDS))
                    except BlockingIOError:
                        raise Unavailable("hash helper still being built by another round") from None
                try:
                    # Another publisher is useful work: wait for it, then hydrate its entry.
                    keys = [archive[:-5] for _, archive, *_ in missing + unusable]
                    stack.enter_context(locked_all(pool, keys, deadline=deadline))
                except BlockingIOError:
                    raise Unavailable("expansion entries still locked at the preparation deadline") from None
                pending_here, missing = missing, []
                for input_hash, archive, entry, error in unusable:
                    try:
                        hydrated(input_hash, entry)  # replaced by another publisher meanwhile
                        completed += 1
                        continue
                    except (ValueError, KeyError, FileNotFoundError):
                        pass
                    log(f"expanded cache: replacing unusable entry {archive[:-5]}: {error}")
                    if entry.is_dir() and not entry.is_symlink():
                        # Only this invalid entry's alias names go, under its exclusive entry
                        # lock; every linked inode survives in its other names.
                        shutil.rmtree(entry)
                    missing.append((input_hash, archive, entry))
                for input_hash, archive, entry in pending_here:
                    try:
                        if (entry / "entry.json").is_file():
                            hydrated(input_hash, entry)  # another round published it meanwhile
                            completed += 1
                            continue
                    except (ValueError, KeyError) as error:
                        log(f"expanded cache: replacing unusable entry {archive[:-5]}: {error}")
                        if entry.is_dir() and not entry.is_symlink():
                            shutil.rmtree(entry)
                    missing.append((input_hash, archive, entry))
                if not missing:
                    continue
                staging = pool / "staging"
                staging.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(dir=staging, prefix="expand-") as tmp:
                    work = Path(tmp)
                    stack.enter_context(locked(pool, "stage-" + work.name))
                    verified = hashes(program, [download / "artifacts" / a for _, a, _ in missing], work)
                    jobs = []
                    for input_hash, archive, _ in missing:
                        if verified[str(download / "artifacts" / archive)] != archive[:-5]:
                            raise CorruptArchive(archive)
                        base = work / archive[:-5]
                        (base / "lib").mkdir(parents=True)
                        (base / "ir").mkdir()
                        jobs.append(
                            dict(
                                file=str(download / "artifacts" / archive),
                                hash=input_hash[0],
                                base=[str(base / "lib"), str(base / "ir")],
                            )
                        )
                    if prefix is None:
                        prefix = lean_prefix(cwd, env)  # once per expansion, not once per batch

                    def clear_partial_output(jobs=jobs):
                        for job in jobs:
                            for directory in job["base"]:
                                shutil.rmtree(directory)
                                os.mkdir(directory)

                    run_tool(
                        subprocess.run,
                        [str(prefix / "bin/leantar"), "--jobs", "4", "-x", "-j", "-"],
                        timeout=60,
                        reset=clear_partial_output,
                        input=json.dumps(jobs),
                        text=True,
                        check=True,
                        capture_output=True,
                    )
                    files = [p for p in work.rglob("*") if p.is_file() and p.suffix not in (".trace", ".hash", ".json")]
                    computed = hashes(program, files, work)
                    for input_hash, archive, entry in missing:
                        base = work / archive[:-5]
                        traces = list(base.rglob("*.trace"))
                        if len(traces) != 1:
                            raise ValueError("archive must contain one module trace")
                        data = read_json(traces[0]).get("outputs")
                        names = descriptions(data)
                        artifacts = {
                            computed[str(p)] + "." + p.name.split(".", 1)[1]: p
                            for p in base.rglob("*")
                            if str(p) in computed
                        }
                        data["l"] = archive
                        names = descriptions(data)
                        publication = base / "publish"
                        publication.mkdir()
                        artifacts[archive] = download / "artifacts" / archive
                        for name in names:
                            # Deduplicate identical outputs across archive bundles as well as workers.
                            shared = pool / ("archives" if name.endswith(".ltar") else "artifacts") / name
                            # An identical canonical object (a local build published first) wins.
                            reconcile(pool, name, artifacts[name], guard=guard, refused=refused)
                            # Create a publication link FIRST, so a newly published canonical
                            # artifact never appears to GC as an unreferenced single link.
                            artifacts[name].chmod(0o444)  # Read-only even if `shared` keeps other bytes.
                            link(artifacts[name], publication / name, guard)
                            link(publication / name, shared, guard)
                            shared.chmod(0o444)  # Only ever removes write permission.
                            reconcile(pool, name, shared, guard=guard, refused=refused)
                            if shared.stat().st_ino != (publication / name).stat().st_ino and (
                                fingerprint(shared.lstat()) not in refused  # Never adopt rejected bytes.
                            ):
                                (publication / name).unlink()  # Our staging name.
                                link(shared, publication / name, guard)
                        atomic_json(publication / "entry.json", dict(data=data))
                        entry.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(publication, entry)  # A new entry name from our staging directory.
                        hydrate(
                            entry,
                            private,
                            input_hash,
                            private_mappings=private_mappings,
                            report=report,
                            guard=guard,
                            refused=refused,
                            ci_outputs=ci_outputs,
                            remembered=remembered,
                        )
                        report["expanded"] += 1
                        completed += 1
        if completed != len(pending):
            raise Unavailable(f"expanded {completed} of {len(pending)} selected archives")


def transfer(
    download, private, seeded=(), *, manifest=None, private_mappings=None, guard=None, remembered=None, virtual=()
):
    """Preserve downloads on unsupported toolchains, without linking mutable metadata.

    `virtual` names TauCeti mappings answered from the host (`FetchReuse`): they are in `manifest`
    but not on disk, and are transferred as if Lake had written them."""
    manifest = mappings(download) if manifest is None else manifest
    known = {} if private_mappings is None else private_mappings
    from .canonical_store import Guard

    guard = Guard() if guard is None else guard
    wanted = {name for _, name in entries(download, manifest)}
    for row in manifest.values():
        if isinstance(row.get("data"), dict):
            with contextlib.suppress(ValueError):
                wanted.update(descriptions(row["data"]))
    answered = {download / "outputs/TauCeti" / (key + ".json") for key in virtual}
    for directory in ("artifacts", "outputs", "revisions"):
        sources = list((download / directory).rglob("*"))
        if directory == "outputs":
            sources += sorted(answered.difference(sources))
        for source in sources:
            if directory == "artifacts" and source.name not in wanted and source.name in seeded:
                continue
            if source not in answered and (source.is_symlink() or not source.is_file()):
                continue
            target = private / directory / source.relative_to(download / directory)
            if directory == "artifacts":
                link(source, target, guard)
                continue
            if source.suffix != ".json":
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(source, target)
                continue
            key = source.stem if source.parent == download / "outputs/TauCeti" else None
            before = private_mapping(private, key, known, remembered) if key in manifest else read_json(target)
            if directory == "outputs" and isinstance(before.get("data"), dict):
                try:
                    descriptions(before["data"])
                    continue  # Preserve this worker's valid expanded native mapping.
                except ValueError:
                    pass  # Repair malformed private mappings using the fresh download.
            target.parent.mkdir(parents=True, exist_ok=True)
            data = manifest[key] if key in manifest else read_json(source)
            if not data:
                continue  # Interrupted/malformed fresh metadata must not replace good private state.
            if before != data:
                atomic_json(target, data)
            if key in manifest:
                known[key] = data


def drop_disagreeing_traces(checkout, ci_outputs, report, *, guard=None):
    """Remove module traces whose input hash CI published with different outputs.

    A checkout outlives its rounds. A module an earlier round compiled keeps a trace naming its
    own input hash and its locally built outputs, and Lake trusts that trace over the CI outputs
    hydration has just mapped for the same hash. Local bytes need not equal CI's (a compiler option
    can change them), and every downstream input hash then diverges from CI's, so one stale trace
    turns into a local rebuild of everything above it. Without the trace, Lake restores CI's
    outputs by hard link from the private mapping `hydrate` wrote.

    Traces CI has not published are the agent's own work and stay. The output files stay too:
    restoring replaces them, and the canonical store's collector releases what nothing names.
    Maintenance only: an I/O failure is logged and the next preparation retries.
    """
    lib = Path(checkout) / ".lake/build/lib/lean"
    if not ci_outputs or not lib.is_dir():
        return
    from .canonical_store import LIBRARY, Guard

    guard = Guard() if guard is None else guard
    ir = lib.parent.parent / "ir"
    found = removed = skipped = 0
    try:
        for base, dirs, files in os.walk(lib, followlinks=False):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(base, d))]
            for file in files:
                if not file.endswith(".trace") or file.endswith(".ir.trace"):
                    continue
                trace = Path(base) / file
                try:
                    before = trace.lstat()
                except FileNotFoundError:
                    continue
                row = read_json(trace)
                ci = ci_outputs.get(row.get("depHash"))
                local = row.get("outputs")
                if not isinstance(ci, dict) or not isinstance(local, dict):
                    continue
                # "l" names the archive a restored module came from; a local build has none.
                if {k: v for k, v in local.items() if k != "l"} == {k: v for k, v in ci.items() if k != "l"}:
                    continue
                found += 1
                if not guard.unlink(trace, before):
                    skipped += 1
                    continue
                removed += 1
                module, relative = file[: -len(".trace")], trace.parent.relative_to(lib)
                with contextlib.suppress(ValueError):
                    for name in descriptions(local):
                        extension = name.split(".", 1)[1]
                        output = (lib if extension in LIBRARY else ir) / relative / (module + "." + extension)
                        # Lake's per-checkout hash sidecars: never shared, rewritten on restore.
                        output.with_name(output.name + ".hash").unlink(missing_ok=True)
    except OSError as error:
        log(f"expanded cache: checking local traces against CI deferred ({error})")
    finally:
        report["ci_disagreeing_traces"] = report.get("ci_disagreeing_traces", 0) + found
        report["ci_disagreeing_removed"] = report.get("ci_disagreeing_removed", 0) + removed
        report["ci_disagreeing_skipped"] = report.get("ci_disagreeing_skipped", 0) + skipped
    if found:
        log(
            f"expanded cache: {found} local module traces disagree with CI's outputs for the same input; "
            f"removed {removed} so Lake restores CI's, deferred {skipped} busy"
        )


FETCH_REUSE_SECONDS = 12 * 3600  # a recorded fetch is re-proved by a real one at least this often
FETCH_REUSE_PROBES = 32  # unmapped revisions above the map a reused walk may confirm unpublished
FETCH_REUSE_PROBE_SECONDS = 60  # for all of them together; past it, Lake runs
_FETCH = contextvars.ContextVar("expanded_cache_fetch", default=None)


class FetchReuse:
    """Answer a round's `lake cache get` from the maps and archives already on the host.

    About 95% of preparations expand nothing, yet each ran Lake twice (the branch, then main), about
    a minute of CPU each, only to rewrite tens of thousands of mappings this host already has. What a
    fetch does is fixed by three things: the revision map it picks, the archives that map names and
    the mapping form Lake writes for each row. Lake picks the first revision on the walk from HEAD
    whose map is in the download directory or published (with `--rev`, that revision), so a map
    already there is the one it would use. Published maps are immutable, as the pool's seeded copies
    already assume. The mapping form is recorded host-wide, per workspace configuration, from a real
    fetch's own output, and re-proved by a real fetch every `FETCH_REUSE_SECONDS`.

    A fetch is answered here only when the map is already in the download directory, every archive
    the map names was seeded there, every local-path dependency exists, and a record matches. For a
    walk (no `--rev`), Lake asks the service about each commit above the first map it has; so
    unless that map is HEAD's own, each of those commits must get the answer Lake would treat as
    "not published" (HTTP 404) from the URL Lake itself requested for this configuration
    (`_unpublished`). Otherwise Lake runs exactly as before. The
    answered mappings stay in memory (`virtual`) and enter the manifest as if Lake had written them;
    before Lake writes into the directory itself, they are written out first, so later writes win.
    `TAUCETI_CACHE_FETCH_REUSE=0` turns this off.
    """

    def __init__(self, download, private, pool):
        self.download = Path(download)
        self.private = Path(private)
        self.pool = Path(pool)
        self.virtual = {}
        self.reused = []

    def materialize(self):
        """Write answered mappings where Lake would have, before Lake itself writes there."""
        if not self.virtual:
            return
        folder = self.download / "outputs/TauCeti"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for key, row in self.virtual.items():
                (folder / (key + ".json")).write_text(json.dumps(row))
        except OSError as error:
            raise Unavailable(f"expanded cache: writing reused mappings failed: {error}") from error
        self.virtual.clear()


def _fetch_reuse(env):
    state = _FETCH.get()
    if state is None or env.get("TAUCETI_CACHE_FETCH_REUSE", "1") == "0":
        return None
    if env.get("LAKE_CACHE_DIR") != str(state.download):
        return None
    return state


def _option(command, name):
    """The value of `name` in `command` (`--name value` or `--name=value`), or None."""
    for index, word in enumerate(command):
        if word == name and index + 1 < len(command):
            return command[index + 1]
        if word.startswith(name + "="):
            return word[len(name) + 1 :]
    return None


def _fetch_key(command, cwd, env):
    """The workspace configuration a fetch's mapping form and its success depend on (not its revision)."""
    shape = []
    skip = False
    for word in command:
        if skip:
            shape.append("<rev>")
            skip = False
            continue
        skip = word == "--rev"
        shape.append("--rev=<rev>" if word.startswith("--rev=") else word)
    files = {}
    for name in (
        "lakefile.toml",
        "lakefile.lean",
        "lake-manifest.json",
        "lean-toolchain",
        ".lake/package-overrides.json",
    ):
        try:
            files[name] = hashlib.sha256((Path(cwd) / name).read_bytes()).hexdigest()
        except FileNotFoundError:
            files[name] = None
    config = env.get("LAKE_CONFIG")
    files["LAKE_CONFIG"] = hashlib.sha256(Path(config).read_bytes()).hexdigest() if config else None
    lake = shutil.which("lake", path=env.get("PATH"))
    value = dict(
        lake=os.path.realpath(lake) if lake else None,
        elan_toolchain=env.get("ELAN_TOOLCHAIN"),
        version=1,
        command=shape,
        files=files,
        view=bool(json.loads(env.get("TAUCETI_SHARED_MATHLIB_VIEW", "[]"))),
    )
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _record_path(pool, key):
    return pool / "fetch-reuse" / (key + ".json")


def read_revision_map(path):
    """`{input hash: archive}` from a revision map, or None unless every row is a plain archive.

    Lake skips a line it cannot parse with a warning; a map like that is left to Lake."""
    rows = {}
    with open(path, encoding="utf-8", newline="") as stream:
        text = stream.read()
    if "\r" in text:
        return None  # Lake splits at LF only; leave any other framing to Lake.
    header, *lines = text.split("\n")
    if not isinstance(json.loads(header or "null"), str):
        return None
    for line in lines:
        if line.strip():
            row = json.loads(line)
            if not (
                isinstance(row, list)
                and len(row) == 2
                and isinstance(row[0], str)
                and HASH.fullmatch(row[0])
                and isinstance(row[1], str)
                and ARTIFACT.fullmatch(row[1])
                and row[1].endswith(".ltar")
            ):
                return None
            rows[row[0]] = row[1]
    return rows


LAKE_LOOKUP = re.compile(r"revision ([0-9a-f]{40})[ \t]*\n[ \t]*local path: [^\n]*\n[ \t]*remote URL: (\S+)")
CONFLICTING = ""  # `lookup_prefix`: Lake's log names lookups, but no single usable prefix


def lookup_prefix(output):
    """The revision-map URL prefix Lake requested in `output` (its own log), None if it asked nothing.

    Lake logs each service lookup as the revision, its local path and its remote URL,
    `<prefix>/<revision>.jsonl`. The prefix (service endpoint, repository, platform and toolchain
    scopes) is fixed by the workspace configuration a fetch record is keyed on. Lookups that
    disagree, or a URL of another shape, give `CONFLICTING`."""
    prefixes = set()
    for revision, url in LAKE_LOOKUP.findall(output or ""):
        suffix = f"/{revision}.jsonl"
        if not url.endswith(suffix) or not url.startswith(("https://", "http://")):
            return CONFLICTING
        prefixes.add(url[: -len(suffix)])
    if not prefixes:
        return None
    return prefixes.pop() if len(prefixes) == 1 else CONFLICTING


def _unpublished(prefix, revision, cwd, env, *, timeout):
    """True only when Lake's own lookup of this revision's map would read "none" (HTTP 404).

    Run exactly as Lake's `getUrl?` runs it (`$CURL` or `curl`, `-s -L -w "%{stderr}%{json}\n"
    --retry 3`, in the checkout with the fetch's environment): curl must exit 0 and its whole stderr
    must be the one JSON object whose response code is 404. 200 is a map Lake would use, and
    anything else fails Lake's fetch; so any other outcome, or `timeout` passing, is False here and
    Lake runs. The service need not answer other clients alike (it refuses Python's with 403)."""
    try:
        result = subprocess.run(
            [env.get("CURL") or "curl", "-s", "-L", "-w", "%{stderr}%{json}\n", "--retry", "3"]
            + [f"{prefix}/{revision}.jsonl"],
            cwd=cwd,
            env=env,
            capture_output=True,
            timeout=timeout,
        )
        if result.returncode != 0:
            return False
        data = json.loads(result.stderr.decode())
        code = data["response_code"] if "response_code" in data else data.get("http_code")
        return type(code) is int and code == 404
    except Exception:
        return False


ELAN_ACTIVE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+:[A-Za-z0-9_.+-]+) \(overridden by '([^']+)'\)$", re.M)


def _toolchain_scope(cwd, env):
    """The `/tc/` segment Lake puts in revision URLs for this checkout, or None if unsure.

    Lake's segment is `toolchain2Dir` of its `ELAN_TOOLCHAIN`, which elan sets to the toolchain it
    resolves when it launches Lake. So this answers only when the fetch's `lake` is elan's proxy
    (the first `lake` on PATH past the worker's own wrapper), the environment names no toolchain
    itself, and `elan show` says the checkout's own `lean-toolchain` selects a named release, the
    name that file holds. Not `lean --print-prefix`: a round's `lean` is the worker's admission
    wrapper, whose prefix is a private directory, and a path toolchain names its directory
    differently in Lake's URL."""
    if env.get("ELAN_TOOLCHAIN"):
        return None
    elan = shutil.which("elan", path=env.get("PATH"))
    if not elan:
        return None
    wrapper = (HERE / "scripts").resolve()
    lake = None
    for folder in (env.get("PATH") or "").split(os.pathsep):
        candidate = Path(folder or ".") / "lake"
        if candidate.is_file() and os.access(candidate, os.X_OK) and candidate.resolve().parent != wrapper:
            lake = candidate
            break
    if lake is None or os.path.realpath(lake) != os.path.realpath(elan):
        return None  # a standalone Lake takes its toolchain name from elsewhere
    shown = subprocess.run([elan, "show"], cwd=cwd, env=env, capture_output=True, text=True, timeout=30)
    if shown.returncode != 0:
        return None
    active = shown.stdout.split("active toolchain", 1)[-1]
    found = ELAN_ACTIVE.search(active)
    file = Path(cwd).resolve() / "lean-toolchain"
    if found is None or Path(found.group(2)).resolve() != file:
        return None  # another override, or a format this does not know
    name = found.group(1)
    if file.read_text().strip() != name:
        return None
    return name.replace("/", "--").replace(":", "---")


def _fetch_revision(command, cwd, download, env=None):
    """`(revision, above)`: the map this fetch would use if `above` are all unpublished; or None.

    With `--rev`, that revision's map must be in `download`, and `above` is empty. Without, Lake
    walks `git rev-list HEAD -n <max-revs>`, takes the first commit whose map is in `download`, and
    asks the service about each commit before it (`above`, at most `FETCH_REUSE_PROBES`). A fix
    branch's own commits are usually unpublished, so its fetch resolves to the nearest mapped
    ancestor once `_confirm_unpublished` has asked about them as Lake would."""
    maps = download / "revisions/TauCeti"
    revision = _option(command, "--rev")
    if revision is not None:
        found = REVISION.fullmatch(revision) and (maps / f"{revision}.jsonl").is_file()
        return (revision, []) if found else None
    max_revs = _option(command, "--max-revs")
    if max_revs is None or not max_revs.isdigit():
        return None
    count = int(max_revs)  # Lake reads `--max-revs=00` as 0 (the whole history) too
    walk = subprocess.run(
        ["git", "rev-list", "HEAD", *(["-n", str(count)] if count else [])],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if walk.returncode != 0:
        return None
    revisions = walk.stdout.split()
    if not revisions or not all(REVISION.fullmatch(r) for r in revisions):
        return None
    index = next((i for i, r in enumerate(revisions) if (maps / f"{r}.jsonl").is_file()), None)
    if index is None or index > FETCH_REUSE_PROBES:
        return None  # no map within the walk (Lake reports the miss), or too many lookups to confirm
    return revisions[index], revisions[:index]


def _confirm_unpublished(prefix, above, cwd, env, *, probe=None):
    """Whether Lake's lookup of every revision in `above` at `prefix` would answer 404 right now."""
    if not above:
        return True
    if not isinstance(prefix, str) or not prefix:
        return False  # no lookup URL recorded from Lake for this configuration
    import urllib.parse

    scope = _toolchain_scope(cwd, env)
    if scope is None or urllib.parse.unquote(prefix.rsplit("/tc/", 1)[-1]) != scope or "/tc/" not in prefix:
        return False  # the recorded URL is for another toolchain than this checkout's
    probe = _unpublished if probe is None else probe
    deadline = time.monotonic() + FETCH_REUSE_PROBE_SECONDS
    for revision in above:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not probe(prefix, revision, cwd, env, timeout=remaining):
            return False
    return True


def _path_dependencies_present(cwd):
    """Whether every local-path package the manifest names exists (Lake loads them before fetching)."""
    packages = json.loads((Path(cwd) / "lake-manifest.json").read_text()).get("packages", [])
    if not isinstance(packages, list):
        return False
    for package in packages:
        if not isinstance(package, dict):
            return False
        if package.get("type") == "path":
            folder = package.get("dir")
            if not isinstance(folder, str) or not (Path(cwd) / folder).is_dir():
                return False
    return True


def reuse_fetch(command, cwd, env):
    """Answer `lake cache get` (`command`, no runner prefix) from the host; the revision used, or None."""
    state = _fetch_reuse(env)
    if state is None:
        return None
    try:
        record = read_json(_record_path(state.pool, _fetch_key(command, cwd, env)))
        template = record.get("template")
        at = record.get("at")
        if not isinstance(template, dict) or "data" in template or not isinstance(at, (int, float)):
            return None
        if not 0 <= time.time() - at < FETCH_REUSE_SECONDS:
            return None
        if not _path_dependencies_present(cwd):
            return None  # Lake would fail to load this workspace: let it say so.
        found = _fetch_revision(command, cwd, state.download, env)
        if found is None:
            return None
        revision, above = found
        rows = read_revision_map(state.download / "revisions/TauCeti" / f"{revision}.jsonl")
        if not rows:
            return None
        artifacts = state.download / "artifacts"
        # Only what seeding already put there, which Lake would also find: nothing is linked late.
        if not all((artifacts / name).is_file() for name in set(rows.values())):
            return None  # Lake would download (and check) an archive: let Lake.
        # Last, as the only network step: Lake would take a map CI published for any of these.
        if not _confirm_unpublished(record.get("revision_url"), above, cwd, env):
            return None
    except Exception as error:
        log(f"expanded cache: running Lake's fetch ({type(error).__name__}: {error})")
        return None
    for key, archive in rows.items():
        state.virtual[key] = dict(template, data=archive)
    state.reused.append(revision)
    return revision


def before_fetch(env):
    """Lake is about to write into the download directory: earlier answered mappings go first."""
    state = _fetch_reuse(env)
    if state is not None:
        state.materialize()


def record_fetch(command, cwd, env, output=None):
    """After Lake's own successful fetch, record the mapping form it wrote for this workspace.

    `output` is that fetch's log: the revision-map URL prefix Lake requested there is kept with the
    record (`lookup_prefix`), so a later walk can ask the service exactly what Lake asked."""
    state = _fetch_reuse(env)
    if state is None:
        return
    try:
        revision = _option(command, "--rev")
        if revision is None:
            from .build_cache_wait import installed_revision

            revision = installed_revision(Path(cwd), str(state.download), _option(command, "--max-revs") or "0")
        if revision is None or not REVISION.fullmatch(revision):
            return
        rows = read_revision_map(state.download / "revisions/TauCeti" / f"{revision}.jsonl")
        if not rows:
            return
        keys = sorted(rows)
        template = None
        for key in keys[:: max(1, len(keys) // 64)]:
            row = read_json(state.download / "outputs/TauCeti" / (key + ".json"))
            if row.get("data") != rows[key]:
                return
            rest = {name: value for name, value in row.items() if name != "data"}
            if template is None:
                template = rest
            elif rest != template:
                return
        path = _record_path(state.pool, _fetch_key(command, cwd, env))
        known = read_json(path)
        at = known.get("at")
        fresh = isinstance(at, (int, float)) and 0 <= time.time() - at < FETCH_REUSE_SECONDS / 12
        prefix = lookup_prefix(output)
        if prefix is None and known.get("template") == template and isinstance(known.get("revision_url"), str):
            prefix = known["revision_url"]  # this fetch asked the service nothing; keep the last URL Lake used
        if known.get("template") == template and fresh and known.get("revision_url") == (prefix or None):
            return
        value = dict(template=template, at=time.time(), revision=revision)
        if prefix:  # an unclear log (`CONFLICTING`) drops the URL: walks above a map then run Lake
            value["revision_url"] = prefix
        atomic_json(path, value)
    except Exception as error:
        log(f"expanded cache: not recording this fetch for reuse ({type(error).__name__}: {error})")


@contextlib.contextmanager
def preparation(cwd, env, *, refetch=None, report=None):
    """Use fresh CI metadata, reusing existing archive bytes without trusting agent mappings.

    Every failure after the operator opt-out raises `Unavailable`: a round that silently kept
    private copies would undo the one-copy-per-host invariant. `CorruptArchive` refetches once.
    """
    if env.get("TAUCETI_SHARED_ARTIFACTS", "1") == "0" or not env.get("LAKE_CACHE_DIR"):
        yield env
        return
    private = Path(env["LAKE_CACHE_DIR"])
    pool = root(env)
    staging = pool / "downloads"
    try:
        from .cache_storage import initialize

        initialize(pool)
        staging.mkdir(parents=True, exist_ok=True, mode=0o700)
        same_filesystem(pool, private, cwd)
        temporary = tempfile.TemporaryDirectory(dir=staging, prefix="prepare-")
    except Unavailable:
        raise
    except (OSError, ValueError) as error:
        raise Unavailable(f"expanded cache unavailable: {error}") from error
    started = time.monotonic()
    deadline = None  # wait for entry locks: see expand()
    report = {} if report is None else report
    report.update(hits=0, expanded=0)
    with temporary as tmp, contextlib.ExitStack() as leases:
        try:
            # A shared lease: rounds whose download names share a lock shard never exclude each
            # other, while collection (an exclusive, non-blocking attempt) still skips the tree.
            leases.enter_context(_flock(lock_path(pool, "download-" + Path(tmp).name), deadline=math.inf, shared=True))
        except OSError as error:
            raise Unavailable(f"expanded cache download lock unavailable: {error}") from error
        download = Path(tmp)
        turn = leases.enter_context(contextlib.ExitStack())
        with measured(report, "fetch_turn"):
            try:
                turn.enter_context(fetch_turn(pool))
            except OSError as error:
                raise Unavailable(f"expanded cache fetch turn unavailable: {error}") from error
        # Pool contains only previously verified CI artifacts; private .ltars are also
        # candidates, but the native verifier checks their hash before publication. Other rounds'
        # downloads are candidates only as they list them (`SHARED_DOWNLOADS`): Lake's verified
        # downloads and pool seeds, never a private archive no check has passed.
        seeded = set()
        unverified = set()  # seeded from this worker's private store: not shared with other rounds
        seed_started = clock()
        try:
            wanted = named_archives(pool, cwd, env)
            report["seed_selection"] = "all" if wanted is None else "named"
            shared = {}
            for other in sorted(staging.glob("prepare-*")):
                if other.name == download.name or "." in other.name:
                    continue  # this round's own, or a tree retention is deleting
                listed = read_json(other / SHARED_DOWNLOADS).get("archives")
                for name in listed if isinstance(listed, list) else ():
                    if isinstance(name, str) and ARTIFACT.fullmatch(name) and name.endswith(".ltar"):
                        shared.setdefault(name, other / "artifacts" / name)
            sources = (pool / "archives", private / "artifacts")
            candidates = (
                itertools.chain((path for source in sources for path in source.glob("*.ltar")), shared.values())
                if wanted is None
                else (
                    path
                    for name in sorted(wanted)
                    for path in (*(source / name for source in sources), *([shared[name]] if name in shared else ()))
                )
            )
            for path in candidates:
                if path.name in seeded:
                    continue
                try:
                    if ARTIFACT.fullmatch(path.name) and not path.is_symlink():
                        link(path, download / "artifacts" / path.name)
                        seeded.add(path.name)
                        if path.parent == private / "artifacts":
                            unverified.add(path.name)
                except FileNotFoundError:
                    continue  # Pool GC won the race, or this source lacks it; Lake can fetch it.
            # Reuse only the host-owned immutable revision maps, never agent-created metadata.
            revisions = pool / "revisions/TauCeti"
            recent = sorted(revisions.glob("*.jsonl"), key=revision_mtime, reverse=True)[:64]
            for path in recent:
                with contextlib.suppress(FileNotFoundError):
                    link(path, download / "revisions/TauCeti" / path.name)
        except Unavailable:
            raise
        except (OSError, ValueError) as error:
            raise Unavailable(f"expanded cache setup unavailable: {error}") from error
        record_phase(report, "seed", seed_started)
        report["seeded_artifacts"] = len(seeded)
        warm_env = dict(env, LAKE_CACHE_DIR=str(download))
        ready = False
        ci_outputs = {}  # input hash -> CI's output description, as hydration installs it
        fetches = FetchReuse(download, private, pool)
        try:
            token = _FETCH.set(fetches)
            try:
                with measured(report, "native_fetch"):
                    yield warm_env
            finally:
                _FETCH.reset(token)
            ready = True
        finally:
            # Even failed expansion retains the ordinary verified downloads.
            # Copy mutable metadata, never hard-link it to something Lake may rewrite.
            with measured(report, "manifest"):
                manifest = mappings(download)
                manifest.update(fetches.virtual)  # answered after Lake's last own write
                report["mappings"] = len(manifest)
                report["fetch_reused"] = len(fetches.reused)
            private_mappings = {}
            remembered = Remembered(private)
            try:
                with measured(report, "transfer"):
                    transfer(
                        download,
                        private,
                        seeded,
                        manifest=manifest,
                        private_mappings=private_mappings,
                        remembered=remembered,
                        virtual=fetches.virtual,
                    )
            except Exception as error:
                if ready:
                    raise Unavailable(f"expanded cache transfer failed: {type(error).__name__}: {error}") from error
                # The fetch's own failure is the outcome to report, not this one.
                log(f"expanded cache: transfer after a failed fetch also failed ({type(error).__name__}: {error})")
            if ready:
                with contextlib.suppress(OSError):
                    for path in (download / "revisions/TauCeti").glob("*.jsonl"):
                        if not path.is_symlink():
                            link(path, pool / "revisions/TauCeti" / path.name)
                    revisions = sorted((pool / "revisions/TauCeti").glob("*.jsonl"), key=revision_mtime, reverse=True)
                    for old in revisions[64:]:
                        old.unlink(missing_ok=True)  # Revision maps: metadata, not build outputs.
            # The next round can now seed from this download and the maps just published.
            with contextlib.suppress(OSError):
                listed = [
                    path.name
                    for path in (download / "artifacts").glob("*.ltar")
                    if path.name not in unverified and not path.is_symlink()
                ]
                atomic_json(download / SHARED_DOWNLOADS, dict(archives=sorted(listed)))
            turn.close()
            if ready and env.get("LAKE_ARTIFACT_CACHE", "1").lower() not in ("0", "false", "off"):
                try:
                    try:
                        with measured(report, "expand_hydrate"):
                            expand(
                                download,
                                private,
                                cwd,
                                warm_env,
                                pool,
                                report,
                                manifest=manifest,
                                private_mappings=private_mappings,
                                deadline=deadline,
                                ci_outputs=ci_outputs,
                                remembered=remembered,
                            )
                    except CorruptArchive as error:
                        # A stale local .ltar must not poison every future round. Detach
                        # the known-bad candidate and let the existing downloader repair it.
                        (download / "artifacts" / error.name).unlink(missing_ok=True)  # Our download.
                        from .canonical_store import Guard

                        alias = private / "artifacts" / error.name
                        with contextlib.suppress(FileNotFoundError):
                            if not Guard().unlink(alias, alias.lstat(), recent_ok=True):
                                raise Unavailable(f"corrupt archive {alias} is in use; not removing it") from error
                        if refetch is None:
                            raise
                        with measured(report, "refetch"):
                            fetches.materialize()
                            refetch(warm_env)
                        with measured(report, "manifest"):
                            manifest = mappings(download)
                            report["mappings"] = len(manifest)
                        with measured(report, "transfer"):
                            transfer(
                                download,
                                private,
                                seeded,
                                manifest=manifest,
                                private_mappings=private_mappings,
                                remembered=remembered,
                            )
                        with measured(report, "expand_hydrate"):
                            expand(
                                download,
                                private,
                                cwd,
                                warm_env,
                                pool,
                                report,
                                manifest=manifest,
                                private_mappings=private_mappings,
                                deadline=deadline,
                                ci_outputs=ci_outputs,
                                remembered=remembered,
                            )
                    with measured(report, "ci_disagreeing"):
                        drop_disagreeing_traces(cwd, ci_outputs, report)
                except Unavailable:
                    raise
                except Exception as error:
                    # Partial hydration would leave Lake unpacking private copies (case b).
                    raise Unavailable(f"expanded cache preparation failed: {type(error).__name__}: {error}") from error
                finally:
                    remembered.save()
                    report["json_read"] = remembered.read_count
                    report["json_remembered"] = len(remembered.used)
                    finish(pool, private, report, started, env, warm_env)
            else:
                remembered.save()
                finish(pool, private, report, started, env, warm_env)


def finish(pool, private, report, started, env, warm_env):
    report["seconds"] = round(time.monotonic() - started, 3)
    report["at"] = time.time()
    status_key = hashlib.sha256(str(private).encode()).hexdigest()
    with contextlib.suppress(OSError):
        atomic_json(pool / "status" / (status_key + ".json"), report)
    env.update({key: value for key, value in warm_env.items() if key.startswith("TAUCETI_PR_CACHE_")})
    log(f"expanded cache: {report['hits']} reused, {report['expanded']} expanded; {report['seconds']:.1f}s preparation")
    if report.get("expanded"):
        from .cache_storage import keep_floor

        keep_floor(pool, prune=False)  # preparation must not wait: only ask the collector


def same_filesystem(*paths):
    """Hard links need one filesystem; fail preparation instead of letting anyone copy."""
    devices = {}
    for path in paths:
        path = Path(path)
        while not path.exists() and path != path.parent:
            path = path.parent
        devices[str(path)] = path.stat().st_dev
    if len(set(devices.values())) > 1:
        raise SharedLinkUnavailable(f"build cache paths are on different filesystems: {devices}")


def summary():
    rows = [read_json(path) for path in (root() / "status").glob("*.json")]
    rows = [row for row in rows if time.time() - row.get("at", 0) < 3 * 86400]
    return dict(
        workers=len(rows),
        hits=sum(row.get("hits", 0) for row in rows),
        expanded=sum(row.get("expanded", 0) for row in rows),
        seconds=sum(row.get("seconds", 0) for row in rows),
    )
