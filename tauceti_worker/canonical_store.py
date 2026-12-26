"""Store each TauCeti build output once per host, as one inode every checkout links to.

The boundary is the worker's own process lifecycle. Before the agent starts only the hard-link
probe runs; `relink()` runs after the round's process group has been reaped (and after a
worker-driven build), and the full pass, which also sweeps the private Lake store, runs between
rounds on the idle tree (`between_rounds`, driven by `background_relink`). A `/proc` scan for Lake
or Lean writers, an open-for-writing check and an mtime check are supplementary evidence; any
doubt skips an output, it never publishes it.

Objects live under the owned build-cache pool (`expanded_cache.root()`) in a versioned namespace:

- `objects/<lakehash>.<ext>`: the payload, mode 0444 (0555 keeps an execute bit);
- `meta/<prefix>/<lakehash>.<ext>.json`: `{sha256, size, provenance, published_at, ino}`;
- `locks/obj-<prefix>.lock`: sharded object locks: shared to link, exclusive to publish or evict;
- `slots/slot-<n>.lock`: a host-wide bound on concurrent relinks;
- `uses/<checkout>.list`: the names a checkout linked at its last relink; a lease for the collector;
- `manifests/<checkout>.json` (and `.private`): what the last complete between-rounds pass saw, so
  the next one reads only directories that changed since (`Manifest`).

Lake's 64-bit name is not an integrity check, so convergence requires equal sha256 and size.
A build file or private-store file whose bytes differ from an established object is stale build
state (an interrupted rebuild leaves new bytes beside the old trace): its module is invalidated,
so Lake rebuilds it. An object that no longer matches its own sidecar is an integrity failure: it
is evicted and reported. Nothing is ever copied. Same-uid workers share these files cooperatively;
this is not yet a security boundary (step 6 of the plan).
"""

from __future__ import annotations

import array
import bisect
import contextlib
import errno
import fcntl
import hashlib
import json
import math
import os
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import expanded_cache
from .config import log
from .excerpt import ends
from .runtime_status import read_json

NAMESPACE = "canonical-v1"
# Descriptor extensions Lake keeps next to the trace; the rest live under `ir/`.
LIBRARY = frozenset({"olean", "olean.server", "olean.private", "ilean", "ir", "ir.sig"})
# Only these write `.lake/build`; servers never do.
WRITERS = frozenset({"lake", "lean", "leanc", "leantar", "leanir"})
HASH_BATCH = 512
PROBE = r"""
import os, sys
made = []
code = 0
try:
    for source, target in zip(sys.argv[1::2], sys.argv[2::2]):
        os.link(source, target)
        made.append(target)
except OSError as error:
    print(f"[Errno {error.errno}] {error.strerror}: {error.filename} -> {error.filename2}")
    code = 1
finally:
    for path in made:
        try:
            os.unlink(path)
        except OSError:
            pass
sys.exit(code)
"""


class Unavailable(expanded_cache.Unavailable):
    """Hard links are unavailable or relinking hit an I/O failure."""


def store(pool=None):
    return (expanded_cache.root() if pool is None else Path(pool)) / NAMESPACE


def legacy(pool, name):
    """The pre-namespace pool copy of `name`, which expansion verified against CI's archive."""
    return pool / ("archives" if name.endswith(".ltar") else "artifacts") / name


def sidecar(directory, name):
    return directory / "meta" / name[:2] / (name + ".json")


@contextlib.contextmanager
def object_lock(directory, name, *, exclusive=False, blocking=True, deadline=None):
    """The object's shard lock. With a monotonic `deadline`, poll until then, then raise TimeoutError."""
    locks = directory / "locks"
    locks.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (locks / f"obj-{name[:3]}.lock").open("a+") as stream:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        if deadline is None:
            fcntl.flock(stream, mode | (0 if blocking else fcntl.LOCK_NB))
        else:
            while True:
                try:
                    fcntl.flock(stream, mode | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"object lock for {name} still held at the relink deadline") from None
                    time.sleep(0.05)
        yield


@contextlib.contextmanager
def slot(directory, *, count, wait, stop=None):
    """Yield True while holding one of `count` host-wide relink slots, or False after `wait` s
    (or as soon as `stop()` is true)."""
    slots = directory / "slots"
    slots.mkdir(parents=True, exist_ok=True, mode=0o700)
    deadline = time.monotonic() + wait
    while True:
        for index in range(count):
            stream = (slots / f"slot-{index}.lock").open("a+")
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                stream.close()
                continue
            try:
                yield True
            finally:
                stream.close()
            return
        if time.monotonic() >= deadline or (stop is not None and stop()):
            yield False
            return
        time.sleep(0.5)


def digest(path, deadline=None):
    """`(sha256, size)`; with a monotonic `deadline`, stop between 1 MiB chunks (TimeoutError)."""
    with open(path, "rb") as stream:
        info = os.fstat(stream.fileno())
        if deadline is None:
            return hashlib.file_digest(stream, "sha256").hexdigest(), info.st_size
        hasher = hashlib.sha256()
        while chunk := stream.read(1 << 20):
            if time.monotonic() >= deadline:
                raise TimeoutError(f"hashing {path} reached the relink deadline")
            hasher.update(chunk)
        return hasher.hexdigest(), info.st_size


def rejected(pool):
    """Fingerprints of bytes relinking proved wrong; hydration must not reinstall them."""
    try:
        lines = (store(pool) / "rejected.list").read_text().split()
    except FileNotFoundError:
        return set()
    found = set()
    for line in lines:
        with contextlib.suppress(ValueError):
            found.add(tuple(int(part) for part in line.split(":")))
    return found


def reject(pool, info):
    """Remember a rejected inode snapshot (one short O_APPEND line: atomic across workers)."""
    path = store(pool) / "rejected.list"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as out:
        out.write(":".join(map(str, fingerprint(info))) + "\n")


def fingerprint(info):
    """What must not change between inspecting a file and acting on it."""
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def recorded(directory, name, info):
    """True if the sidecar still describes this inode: the cheap check before any shortcut."""
    row = read_json(sidecar(directory, name))
    return (row.get("size"), row.get("ino"), row.get("mtime_ns")) == (info.st_size, info.st_ino, info.st_mtime_ns)


def record(directory, name, sha, size, provenance, *, exclusive=False):
    path = sidecar(directory, name)
    info = (directory / "objects" / name).stat()
    value = dict(
        sha256=sha,
        size=size,
        provenance=provenance,
        published_at=time.time(),
        ino=info.st_ino,
        mtime_ns=info.st_mtime_ns,
    )
    if not exclusive:
        expanded_cache.atomic_json(path, value)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
        json.dump(value, out)
    try:
        os.link(out.name, path)
    except FileExistsError:
        pass  # The publisher's own record wins.
    finally:
        os.unlink(out.name)


def expected(directory, name, deadline=None):
    """`(sha256, size, intact)` of the canonical object, from its sidecar.

    The sidecar is trusted while the object's inode, size and mtime are as recorded; otherwise
    the object is re-hashed (Lake's `adjustMTime` legitimately moves mtimes). A re-hash that
    disagrees with the recorded sha256 means the object was written in place: `intact` is False.
    A missing sidecar is healed from the object, created only if still absent so a concurrent
    publisher's provenance wins.
    """
    canonical = directory / "objects" / name
    row = read_json(sidecar(directory, name))
    info = canonical.stat()
    recorded = isinstance(row.get("sha256"), str) and isinstance(row.get("size"), int)
    if recorded and (row["size"], row.get("ino"), row.get("mtime_ns")) == (
        info.st_size,
        info.st_ino,
        info.st_mtime_ns,
    ):
        return row["sha256"], row["size"], True
    sha, size = digest(canonical, deadline)
    if recorded and (sha, size) != (row["sha256"], row["size"]) and row.get("ino") == info.st_ino:
        return row["sha256"], row["size"], False
    record(directory, name, sha, size, row.get("provenance", "unknown"), exclusive=not row)
    return sha, size, True


class Stopped(Exception):
    """A between-rounds pass was asked to give the tree back to the next round."""


def outputs(build, stop=None):
    """Completed module outputs as `{trace: [(path, name), ...]}`, and the setup files.

    A file no trace names is not "completed" and is left alone. `stop()` true raises `Stopped`.
    """
    lib, ir = build / "lib/lean", build / "ir"
    modules, setups = {}, []
    for base, dirs, files in os.walk(build, followlinks=False):
        if stop is not None and stop():
            raise Stopped
        dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(base, d))]
        for file in files:
            if file.endswith(".setup.json"):
                setups.append(Path(base) / file)
            if not file.endswith(".trace") or file.endswith(".ir.trace"):
                continue
            trace = Path(base) / file
            try:
                relative = trace.parent.relative_to(lib)
            except ValueError:
                continue
            try:
                names = expanded_cache.descriptions(read_json(trace).get("outputs"))
            except ValueError:
                continue  # Not a module trace, or an interrupted one.
            module = file[: -len(".trace")]
            found = modules[trace] = []
            for name in dict.fromkeys(names):
                extension = name.split(".", 1)[1]
                found.append(((lib if extension in LIBRARY else ir) / relative / (module + "." + extension), name))
    return modules, setups


def writers(checkout):
    """Lake or Lean processes that name the checkout by cwd or argument (Linux `/proc` only).

    Evidence only: the owned process lifecycle is the boundary. Language servers never write
    `.lake/build`, so they never count.
    """
    if not os.path.isdir("/proc/self"):
        return []
    root = os.path.realpath(checkout)
    found = []
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            comm = Path(entry.path, "comm").read_text().strip()
            if comm not in WRITERS:
                continue
            args = Path(entry.path, "cmdline").read_bytes().decode(errors="replace").split("\0")
            if "--server" in args or (comm == "lake" and "serve" in args):
                continue
            cwd = os.readlink(os.path.join(entry.path, "cwd"))
        except OSError:
            continue
        inside = [cwd, *(os.path.realpath(a) for a in args[1:] if a.startswith(os.sep))]
        if any(p == root or p.startswith(root + os.sep) for p in inside):
            found.append(int(entry.name))
    return found


def open_for_writing():
    """Every `(dev, ino)` some process of this user holds open for writing (Linux `/proc` only).

    One scan per relink pass. An fd whose flags cannot be read counts as writable. Where `fdinfo`
    names the inode, a writable file is `(None, ino)`, busy on any device, unless it is proven a
    device node such as a pty (see `_descriptor`).
    """
    if not os.path.isdir("/proc/self/fd"):
        return set()
    found = set()
    uid = os.getuid()
    scan = _Scan()
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit():
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            descriptors = list(os.scandir(os.path.join(entry.path, "fd")))
        except OSError:
            continue
        for descriptor in descriptors:
            found |= _descriptor(entry.path, descriptor.name, scan)
    return found


MFD_CLOEXEC = getattr(os, "MFD_CLOEXEC", 0x1)  # <linux/memfd.h>
MFD_HUGETLB = getattr(os, "MFD_HUGETLB", 0x4)


def _memfd_create(name, flags):
    """`os.memfd_create`, or the same libc call where this Python was built without it (uv's
    CPython 3.14.6 on some Linux hosts): without a memfd probe `_Scan` never learns the internal
    shmem mount, and every memfd a process holds reads as a busy inode on every device."""
    if hasattr(os, "memfd_create"):
        return os.memfd_create(name, flags)
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    create = getattr(libc, "memfd_create", None)  # glibc 2.27 and later, musl 1.1.20 and later
    if create is None:
        raise OSError(errno.ENOSYS, "memfd_create is unavailable")
    create.argtypes = (ctypes.c_char_p, ctypes.c_uint)
    create.restype = ctypes.c_int
    fd = create(name.encode(), flags)
    if fd < 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    return fd


class _Scan:
    """What one `/proc` scan learns once from descriptors of our own."""

    def __init__(self):
        # Pipes, sockets and anonymous inodes live on kernel-internal mounts that no path reaches,
        # so no canonical object or checkout output is ever on one. Learn their ids from our own.
        self.internal = set()
        self.inodes = False  # Whether fdinfo names the inode and mount (Linux 5.14 and later).
        opened = []
        # Each probe on its own: a syscall policy that refuses one must not hide the others.
        with contextlib.suppress(OSError, AttributeError):
            opened.extend(os.pipe())
        with contextlib.suppress(OSError, AttributeError):
            opened.extend(p.detach() for p in socket.socketpair())
        with contextlib.suppress(OSError, AttributeError):
            opened.append(os.eventfd(0))
        # A memfd lives on the kernel's internal shmem mount, which no path reaches either; a
        # huge-page memfd on the internal hugetlbfs mount of the default page size.
        for flags in (MFD_CLOEXEC, MFD_CLOEXEC | MFD_HUGETLB):
            with contextlib.suppress(OSError, AttributeError):
                opened.append(_memfd_create("tauceti-scan", flags))
        for fd in opened:
            fields = _fdinfo("/proc/self", str(fd)) or {}
            if fields.get("mnt_id", "").isdigit():
                self.internal.add(fields["mnt_id"])
                self.inodes = self.inodes or fields.get("ino", "").isdigit()
            os.close(fd)


def _fdinfo(process, fd):
    """`fd`'s `fdinfo` fields, `None` if the fd is closed, `{}` if they cannot be read."""
    try:
        text = Path(process, "fdinfo", fd).read_text()
    except FileNotFoundError:
        return None
    except OSError:
        return {}
    fields = {}
    for line in text.splitlines():
        field, _, value = line.partition(":")
        fields.setdefault(field.strip(), value.strip())
    return fields


def _legacy(path, fdinfo):
    """Stat, then flags: what kernels whose fdinfo names no inode allow (and main always did).

    An fd closed or reused between the two looks counts the file stat'ed as writable.
    """
    try:
        info = os.stat(path)
    except OSError:
        return set()
    if not stat.S_ISREG(info.st_mode):
        return set()
    try:
        flags = int(_fdinfo(*fdinfo)["flags"], 8)
    except (TypeError, KeyError, ValueError):
        return {(info.st_dev, info.st_ino)}
    return {(info.st_dev, info.st_ino)} if flags & (os.O_WRONLY | os.O_RDWR) else set()


def _pin(path):
    """`(mnt_id, kernel ino, stat)` of the file `path` names now, through a descriptor of our own.

    Nothing else can reuse our `O_PATH` descriptor, so its `fdinfo` and `fstat` describe one file.
    If we cannot open one (out of descriptors, say), a plain stat with an unknown identity
    `(None, None, stat)`, which proves nothing either way; None once the fd is closed.
    """
    try:
        ours = os.open(path, os.O_PATH | os.O_CLOEXEC)
    except FileNotFoundError:
        return None  # Closed: a stat now would name whatever reused the fd.
    except OSError:
        ours = None
    if ours is not None:
        try:
            fields = _fdinfo("/proc/self", str(ours)) or {}
            return fields.get("mnt_id"), fields.get("ino"), os.fstat(ours)
        except OSError:
            pass
        finally:
            os.close(ours)
    try:
        return None, None, os.stat(path)
    except OSError:
        return None


def _descriptor(process, fd, scan):
    """The `(dev, ino)` keys that `process`'s `fd` holds open for writing.

    The process keeps opening, closing and `dup2`ing descriptors while it is scanned, so two
    lookups of `fd` may describe different files: stat-then-flags once charged a lock file's
    writable flags to the read-only output it replaced, deferring a relink that nothing blocked.
    The verdict rests on one `fdinfo` read, which describes one open file: its flags, mount and
    kernel inode. A read-only fd, or one on a kernel-internal mount (pipe, socket, eventfd, memfd), is
    never a file a relink could share. A writable fd is pinned before and after that read (see
    `_pin`); each pin is kept unless its known `(mnt_id, ino)` differs from the read's, which
    proves it another file. A match is not proof of the same file (multi-layer overlayfs
    without `xino` repeats kernel inodes in one mount), so every other pin counts. A proven
    device node (a pty or other tty) is not a build output and publishes nothing: `(None, ino)`
    is busy on any device, so `/dev/ptmx`'s small inode collides with a freshly staged ext4 file
    that nothing has open. Any other writable file keeps `(None, ino)`: overlayfs reports one file
    with different `st_dev` through its merged and underlying paths, so a regular file's own
    `(st_dev, st_ino)` does not settle it. Pins give the `(st_dev, st_ino)` the guard
    compares, which NFS and overlayfs may report differently from the kernel inode. Every
    unproven outcome errs toward busy. An unreadable `fdinfo` counts the file pinned before it,
    and kernels whose `fdinfo` names no inode (before 5.14) get main's stat-first judgement.
    Like any snapshot, a writer moved to an already-scanned fd before this fd's `fdinfo` is read
    is not seen.
    """
    path = os.path.join(process, "fd", fd)
    if not scan.inodes:
        return _legacy(path, (process, fd))
    before = _pin(path)
    fields = _fdinfo(process, fd)
    if fields is None:
        return set()  # Closed: nothing open here to judge.
    ino, mount = fields.get("ino", ""), fields.get("mnt_id", "")
    try:
        flags = int(fields["flags"], 8)
    except (KeyError, ValueError):
        flags = None
    if flags is None or not (ino.isdigit() and mount.isdigit()):
        pins = [before]  # Unreadable: judged as main did, by the file seen just before.
    elif not flags & (os.O_WRONLY | os.O_RDWR) or mount in scan.internal:
        return set()
    else:
        # Only a pin whose identity is known and differs is proven to be another file.
        pins = [pin for pin in (before, _pin(path)) if pin is not None and pin[:2] in ((mount, ino), (None, None))]
        # Proven `(mnt_id, ino)` names this fd. A device node must not publish `(None, ino)`:
        # that key is busy on every device and matches a staged ext4 inode. A pin that could not
        # be identified is not that device, so its exact key still counts. Anything else, below,
        # keeps `(None, ino)`.
        proven = [pin for pin in pins if pin[:2] == (mount, ino)]
        if proven and all(not stat.S_ISREG(pin[2].st_mode) for pin in proven):
            return {
                (pin[2].st_dev, pin[2].st_ino)
                for pin in pins
                if pin[:2] == (None, None) and stat.S_ISREG(pin[2].st_mode)
            }
    found = {(None, int(ino))} if ino.isdigit() and flags is not None else set()
    for pin in pins:
        if pin is not None and stat.S_ISREG(pin[2].st_mode):
            found.add((pin[2].st_dev, pin[2].st_ino))
    return found


def probe(checkout, private_store, directory, *, prefix=(), env=None):
    """Hard-link store -> private store -> checkout inside the agent's exact namespace."""
    build = checkout / ".lake/build"
    target_dir = build if build.is_dir() else checkout / ".lake"
    if not target_dir.is_dir():
        return
    source = directory / "link-probe"
    if not source.is_file():
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
            out.write(b"tauceti hard-link probe\n")
        os.chmod(out.name, 0o444)
        os.replace(out.name, source)
    (private_store / "artifacts").mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(6)
    middle = private_store / "artifacts" / f".link-probe-{token}"
    final = target_dir / f".link-probe-{token}"
    args = [str(source), str(middle), str(middle), str(final)]
    if not prefix:
        made = []
        try:
            for a, b in ((source, middle), (middle, final)):
                os.link(a, b)
                made.append(b)
        except OSError as error:
            raise Unavailable(f"hard links unavailable ({error}); Lake would silently copy build outputs") from None
        finally:
            for path in made:
                path.unlink(missing_ok=True)
        return
    from .shared_mathlib import lease_fds

    try:
        result = subprocess.run(
            [*prefix, sys.executable, "-I", "-c", PROBE, *args],
            cwd=checkout,
            env=env,
            pass_fds=lease_fds(env or {}),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise Unavailable(f"hard-link probe could not run in the agent namespace: {error}") from None
    finally:
        middle.unlink(missing_ok=True)
        final.unlink(missing_ok=True)
    if result.returncode:
        detail = ends(result.stdout + result.stderr, 400)
        raise Unavailable(f"hard links unavailable in the agent namespace: {detail}")


class Guard:
    """The one gate for mutating a shared name.

    Every link, rename or unlink of a canonical object, pool artifact, private-store alias or
    checkout output goes through a guard. It proceeds only if each affected inode is not open for
    writing by this user's processes (one lazy `/proc` scan per guard), is not in `opened` (inodes
    a collector saw open at all), was not modified after `not_after`, and still has the
    fingerprint it had when it was inspected, re-checked immediately before the system call.
    Otherwise the mutation is deferred and `deferred_busy` / `deferred_changed` counted.
    Only our own temporary files, cursors, leases and sidecars bypass it.
    """

    def __init__(self, *, writable=None, opened=(), not_after=None, report=None):
        self._writable = writable
        self.opened = set(opened or ())
        self.not_after = not_after
        self.report = {} if report is None else report

    @property
    def writable(self):
        if self._writable is None:
            self._writable = open_for_writing()
        return self._writable

    def rescan(self):
        """Forget this guard's `/proc` scan, so the next check scans again.

        A scan describes the moment it ran. An inode some process was writing then may since
        have been closed and published under a new name, and a freed inode number is reused at
        once (XFS), so an old scan can call a finished file busy.
        """
        self._writable = None

    def _count(self, key):
        self.report[key] = self.report.get(key, 0) + 1

    def busy(self, info):
        key = info.st_dev, info.st_ino
        return key in self.opened or key in self.writable or (None, info.st_ino) in self.writable

    def idle(self, *pairs, recent_ok=False):
        """True if every `(path, inspected_info)` is quiescent right now."""
        for path, before in pairs:
            if self.busy(before) or (not recent_ok and self.not_after is not None and before.st_mtime > self.not_after):
                self._count("deferred_busy")
                return False
            try:
                now = path.lstat()
            except FileNotFoundError:
                return False
            if fingerprint(now) != fingerprint(before):
                self._count("deferred_changed")
                return False
        return True

    def unlink(self, path, before, *, recent_ok=False):
        if not self.idle((path, before), recent_ok=recent_ok):
            return False
        path.unlink(missing_ok=True)
        return True

    def link(self, source, before, target, *, recent_ok=False):
        """`os.link(source, target)`; FileExistsError and other OSErrors reach the caller."""
        if not self.idle((source, before), recent_ok=recent_ok):
            return False
        os.link(source, target)
        return True

    def replace(self, source, source_info, path, path_info, *, recent_ok=False):
        """Atomically make `path` a link to `source`, if both are quiescent."""
        if not self.idle((source, source_info), recent_ok=True) or not self.idle(
            (path, path_info), recent_ok=recent_ok
        ):
            return False
        replace(source, path)
        return True

    def chmod(self, path, before, mode):
        if not self.idle((path, before)):
            return False
        os.chmod(path, mode)
        return True


def replace(canonical, path):
    """Atomically make `path` a link to `canonical`; a concurrent reader never sees it missing.

    Callers go through `Guard.replace`; the temporary name is ours alone.
    """
    temporary = path.parent / f".relink-{secrets.token_hex(6)}"
    try:
        os.link(canonical, temporary)
    except OSError as error:
        raise Unavailable(f"cannot hard-link {canonical} -> {path}: {error}") from None
    try:
        os.rename(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


# Files hashed and then converged together; small enough that one batch fits any budget.
BATCH = 16
# Report counters for a file a pass left for a later one; it keeps the pass incomplete.
DEFERRALS = ("deferred", "deferred_slow", "deferred_busy", "deferred_changed")
GRACE = 30


def exhaustion(name, raw):
    """The file an exhausted long retry was for: a rebuilt output gets a long retry of its own."""
    try:
        return [name, *fingerprint(Path(raw).lstat())]
    except FileNotFoundError:
        return None


class Pass:
    """One bounded relink pass over a checkout. Every destructive step re-checks quiescence.

    Decisions follow the bytes: a file is trusted when its Lake hash matches its name (and, to
    converge, when its sha256 matches the canonical object's). A file that fails its Lake hash is
    removed with its module trace so Lake rebuilds it; a verified file is never deleted.
    """

    def __init__(self, checkout, pool, private_store, env, report, *, deadline, not_after, cwd=None, stop=None):
        self.checkout = checkout
        self.cwd = checkout if cwd is None else cwd  # Where `lean` resolves the tree's toolchain.
        self.stop = stop
        self.pool = Path(pool)
        self.env = env
        self.directory = store(self.pool)
        self.objects = self.directory / "objects"
        self.private = Path(private_store) / "artifacts" if private_store else None
        self.report = report
        self.deadline = deadline
        self.not_after = not_after
        self.guard = Guard(writable=open_for_writing(), not_after=not_after, report=report)
        self.writable = self.guard.writable
        self.shas = {}
        self.lakes = {}
        self.seen = set()  # Fingerprints asked about this pass: what the persisted cache keeps.
        self.program = None
        self.helper_failed = False
        self.trace_of = {}
        self.suspect = set()  # Names whose bytes failed here: their private aliases get checked.
        self.private_only = set()  # Private-store names with no object, left out of the work items.
        self.suspects_checked = set()  # Suspect names whose private alias this pass re-examined.
        self.published = set()  # Names this pass gave an object: their private aliases converge too.
        # Stamped first: a rejection appended while the set is read shows as a change next time.
        self.rejected_stamp = _file_stamp(self.directory / "rejected.list")
        self.rejected = rejected(self.pool)  # Snapshots earlier passes proved wrong.
        for name in ("objects", "meta", "locks", "uses", "cursors", "hashes", "manifests"):
            (self.directory / name).mkdir(parents=True, exist_ok=True, mode=0o700)

    def count(self, key, amount=1):
        self.report[key] = self.report.get(key, 0) + amount

    def stopped(self):
        if self.stop is not None and self.stop():
            self.report["stopped"] = True
            return True
        return False

    def expired(self):
        """The pass must end now: its deadline passed, or the next round wants the tree."""
        return time.monotonic() >= self.deadline or self.stopped()

    def quiescent(self, path, before):
        """Unchanged since inspected, not open for writing, not modified since the boundary began."""
        return self.guard.idle((path, before))

    def sha(self, path, info):
        key = fingerprint(info)
        if key not in self.shas:
            self.shas[key] = digest(path, self.deadline)
        return self.shas[key]

    def helper(self):
        if self.program is None and not self.helper_failed:
            try:
                self.program = expanded_cache.native(self.cwd, dict(self.env), self.pool)
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                self.helper_failed = True
                log(f"canonical store: Lake hash helper unavailable; deferring decisions ({error})")
        return self.program

    def prefetch(self, items):
        """Lake-hash `(path, name, info)` items in one helper call; unknown stays unknown."""
        self.seen.update(fingerprint(i) for _, _, i in items)
        items = [(p, n, i) for p, n, i in items if fingerprint(i) not in self.lakes]
        if not items or self.expired() or self.helper() is None:
            return
        try:
            with tempfile.TemporaryDirectory(dir=self.directory, prefix="hash-") as tmp:
                computed = expanded_cache.hashes(self.program, [p for p, _, _ in items], Path(tmp))
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            log(f"canonical store: Lake hashing failed; deferring ({error})")
            return
        for path, _, info in items:
            if str(path) in computed:
                # The bytes' hash, not a verdict: two names may share one inode.
                self.lakes[fingerprint(info)] = computed[str(path)]

    def lake(self, path, name, info):
        """True if the bytes hash to `name`, False if not, None if unknown."""
        self.seen.add(fingerprint(info))
        if fingerprint(info) not in self.lakes:
            self.prefetch([(path, name, info)])
        computed = self.lakes.get(fingerprint(info))
        return None if computed is None else computed == name.split(".", 1)[0]

    def mislabelled(self, path, name, info):
        """True if bytes that fail `name` are another known artifact of the same kind.

        A stale trace beside outputs Lake restored for the same input (local and CI builds of one
        module can differ, e.g. in `.olean.private`) names them wrongly, but the bytes are right:
        their own Lake hash names a canonical object, pool copy or private-store file that is this
        inode, or a canonical object with the same sha256. Such bytes must not be rejected host-wide.
        """
        computed = self.lakes.get(fingerprint(info))
        if computed is None:
            return False
        other = computed + "." + name.split(".", 1)[1]
        aliases = [self.objects / other, legacy(self.pool, other)] + ([self.private / other] if self.private else [])
        for alias in aliases:
            with contextlib.suppress(FileNotFoundError):
                found = alias.lstat()
                if (found.st_dev, found.st_ino) == (info.st_dev, info.st_ino):
                    return True
        # Read-only and lock-free (the caller holds `name`'s object lock): trust only a sidecar
        # that still describes its object.
        row = read_json(sidecar(self.directory, other))
        try:
            if not recorded(self.directory, other, (self.objects / other).stat()) or row.get("size") != info.st_size:
                return False
            return self.sha(path, info) == (row.get("sha256"), info.st_size)
        except (OSError, TimeoutError):
            return False

    def invalidate(self, path, name, info, private):
        """Remove bytes that fail their own Lake hash so Lake rebuilds them.

        The module trace stays: Lake's up-to-date check requires every recorded output to exist,
        so one missing output already forces a rebuild, and the trace still lists the module's
        unfinished siblings for the next relink pass. Only bytes that are no known artifact are
        rejected host-wide; a mislabelled alias is just removed.
        """
        self.suspect.add(name)
        if not self.mislabelled(path, name, info):
            self.remember(info)
        if not private:
            self.drop_private_alias(name, info)
        if not self.guard.unlink(path, info):
            return
        if private:
            self.count("stale_store_files")
            return
        # Lake's per-checkout `.hash` sidecar: never shared, and Lake rewrites it on restore.
        path.with_name(path.name + ".hash").unlink(missing_ok=True)
        self.count("invalidated_outputs")
        log(f"canonical store: {path} fails its Lake hash {name}; removed it so Lake rebuilds its module")

    def idle(self, path, info):
        """A pool file may be published, quarantined or evicted only while nothing can write it."""
        return self.guard.idle((path, info), recent_ok=True)

    def remember(self, info):
        if fingerprint(info) not in self.rejected:
            self.rejected.add(fingerprint(info))
            with contextlib.suppress(OSError):
                reject(self.pool, info)

    def drop_private_alias(self, name, rejected_info):
        """The private store's link to bad bytes would let Lake restore them: remove it too.

        Only while the alias is still exactly the rejected snapshot: repaired bytes are kept.
        """
        if self.private is None:
            return
        alias = self.private / name
        with contextlib.suppress(FileNotFoundError):
            if fingerprint(alias.lstat()) == fingerprint(rejected_info):
                if self.guard.unlink(alias, rejected_info, recent_ok=True):
                    self.count("stale_store_files")

    def evict(self, name, info, reason):
        canonical = self.objects / name
        aliases = [canonical]
        old = legacy(self.pool, name)
        with contextlib.suppress(FileNotFoundError):
            if old.lstat().st_ino == info.st_ino:
                aliases.append(old)
        if not self.guard.idle(*((alias, info) for alias in aliases), recent_ok=True):
            return False
        for alias in aliases:
            self.guard.unlink(alias, info, recent_ok=True)
        sidecar(self.directory, name).unlink(missing_ok=True)  # Our metadata for the evicted name.
        self.suspect.add(name)
        self.remember(info)
        self.drop_private_alias(name, info)
        self.report.setdefault("integrity_failures", []).append(name)
        log(f"canonical store: INTEGRITY FAILURE: object {name} {reason}; evicted")
        return True

    def link_in(self, canonical, canonical_info, path, info, private):
        if self.guard.replace(canonical, canonical_info, path, info):
            self.count("relinked_private" if private else "relinked")

    def decide(self, path, name, private):
        """Under the exclusive object lock: converge, publish, invalidate or defer `path`."""
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode):
            return
        canonical = self.objects / name
        for _ in range(3):
            try:
                canonical_info = canonical.stat()
            except FileNotFoundError:
                canonical_info = None
            if canonical_info is not None:
                if self.guard.busy(canonical_info):
                    self.count("deferred_busy")  # Neither trusted nor re-recorded while writable.
                    return
                sha, size, intact = expected(self.directory, name, self.deadline)
                if not intact:
                    if self.evict(name, canonical_info, "no longer matches its recorded sha256"):
                        continue
                    return
                if canonical_info.st_ino == info.st_ino:
                    return
                if info.st_size == size and self.sha(path, info) == (sha, size):
                    self.link_in(canonical, canonical_info, path, info, private)
                    return
                self.differs(path, name, info, private)
                return
            outcome = self.publish(path, name, info, private)
            if outcome != "again":
                return
        self.count("deferred")

    def differs(self, path, name, info, private):
        """`path` disagrees with a verified object: its own Lake hash decides."""
        verdict = self.lake(path, name, info)
        if verdict is False:
            self.invalidate(path, name, info, private)
        elif verdict is True:
            self.count("conflicts")
            log(f"canonical store: {path} and object {name} both verify but differ; leaving both")
        else:
            self.count("deferred")

    def publish(self, path, name, info, private):
        """No canonical object yet: adopt a verified pool copy or publish a verified local file."""
        canonical = self.objects / name
        old = legacy(self.pool, name)
        try:
            pool_info = old.lstat()
            if not stat.S_ISREG(pool_info.st_mode):
                pool_info = None
        except FileNotFoundError:
            pool_info = None
        verdict = None
        if pool_info is not None:
            pool_verdict = self.lake(old, name, pool_info)
            if pool_verdict is None:
                self.count("deferred")
                return None
            if pool_verdict:
                try:
                    if not self.idle(old, pool_info):
                        return None
                    sha, size = self.sha(old, pool_info)
                    # Re-checked inside: changed while hashing means not the bytes that were verified.
                    if not self.guard.link(old, pool_info, canonical, recent_ok=True):
                        return None
                except FileExistsError:
                    return "again"
                except FileNotFoundError:
                    return "again"  # Legacy GC won the race: decide again without it.
                except OSError as error:
                    raise Unavailable(f"cannot publish {name}: {error}") from None
                record(self.directory, name, sha, size, "ci")
                self.count("published_ci")
                self.published.add(name)
                return "again"  # Converge `path` on the object just adopted.
            verdict = False if pool_info.st_ino == info.st_ino else self.lake(path, name, info)
            if verdict is not True:
                # Neither copy verifies (or the checkout's is unknown): leave both.
                self.count("unverifiable" if verdict is False else "deferred")
                log(f"canonical store: pool copy of {name} fails its Lake hash, and so does {path}; leaving it")
                return None
            # The checkout's bytes are right and the pool's are not: quarantine the pool copy.
            if not self.guard.unlink(old, pool_info, recent_ok=True):
                return None
            self.count("pool_quarantined")
            log(f"canonical store: pool copy of {name} fails its Lake hash; removed it")
        elif private and name not in self.suspect and fingerprint(info) not in self.rejected:
            return None  # Private-store-only names are Lake's metadata; not hashed.
        elif private:
            verdict = self.lake(path, name, info)
            if verdict is False:
                self.invalidate(path, name, info, private)  # A corrupt alias Lake could restore.
            elif verdict is None:
                self.count("deferred")  # A suspect stays pending until its verdict is known.
            return None
        if verdict is None:
            verdict = self.lake(path, name, info)
        if verdict is False:
            self.invalidate(path, name, info, private)
            return None
        if verdict is None:
            self.count("deferred")
            return None
        if not self.quiescent(path, info):
            return None
        mode = 0o555 if info.st_mode & 0o111 else 0o444
        if stat.S_IMODE(info.st_mode) != mode and not self.guard.chmod(path, info, mode):
            return None
        sha, size = self.sha(path, info)
        try:
            if not self.guard.link(path, info, canonical):
                return None
        except FileExistsError:
            return "again"
        except OSError as error:
            raise Unavailable(f"cannot publish {name}: {error}") from None
        record(self.directory, name, sha, size, "local")
        self.count("published_local")
        self.published.add(name)
        return None


def relink(
    checkout,
    private_store,
    pool=None,
    *,
    env=None,
    sweep_private=False,
    delete_setup=True,
    budget=None,
    slots=None,
    slot_wait=None,
    limit=None,
    report=None,
    lake=None,
    stop=None,
    incremental=False,
):
    """Converge `checkout/.lake/build` (and the private Lake store) on canonical objects.

    Bounded and resumable: at most `slots` relinks run on the host at once, a relink that cannot
    get a slot within `slot_wait` seconds is skipped, and a pass stops at `budget` seconds (or
    after `limit` names, or once `stop()` is true), keeping a per-checkout cursor so the next pass
    continues where this one stopped. `lake` names the checkout's `.lake` when it is not inside
    the checkout (parked between rounds); the cursor stays the checkout's. Missing build
    directories are a no-op. Raises `Unavailable` only for link failures. `incremental` reads only
    what changed since the last complete pass (`Manifest`), with a full pass at least daily.
    """
    checkout = Path(checkout)
    report = {} if report is None else report
    tree = checkout if lake is None else Path(lake)
    build = (checkout / ".lake" if lake is None else Path(lake)) / "build"
    if not (build / "lib/lean").is_dir():
        return report
    env = os.environ if env is None else env
    budget = float(env.get("TAUCETI_RELINK_BUDGET_S", 180)) if budget is None else budget
    slots = int(env.get("TAUCETI_RELINK_SLOTS", 4)) if slots is None else slots
    slot_wait = float(env.get("TAUCETI_RELINK_SLOT_WAIT_S", 60)) if slot_wait is None else slot_wait
    # A parked tree's Lake may still name the checkout (its cwd), or the tree itself.
    if busy := sorted(set(writers(checkout)) | set(writers(tree))):
        report["skipped"] = f"Lake or Lean processes {busy} name the checkout"
        return report
    pool = expanded_cache.root(env) if pool is None else Path(pool)
    try:
        expanded_cache.same_filesystem(build, *([private_store] if private_store else []), pool)
    except expanded_cache.SharedLinkUnavailable as error:
        raise Unavailable(str(error)) from None
    with slot(store(pool), count=slots, wait=slot_wait, stop=stop) as held:
        if not held:
            if stop is not None and stop():
                report["stopped"] = True
                report["skipped"] = "the next round needs the checkout"
            else:
                report["skipped"] = f"{slots} relinks already running on this host"
            return report
        started = time.monotonic()
        work = Pass(
            checkout,
            pool,
            private_store,
            env,
            report,
            deadline=started + budget,
            not_after=time.time(),
            cwd=checkout if lake is None or checkout.is_dir() else build,
            stop=stop,
        )
        try:
            _relink(work, build, sweep_private, delete_setup, limit, incremental=incremental)
        except Stopped:
            report["stopped"] = report["incomplete"] = True  # Stopped before converging anything.
        report["seconds"] = round(time.monotonic() - started, 3)
        return report


MANIFEST_VERSION = 1
FULL_HOURS = 24.0
PRIVATE_RESCAN_HOURS = 6.0


def incremental_enabled(env) -> bool:
    """On by default; `TAUCETI_RELINK_INCREMENTAL=0` makes every between-rounds pass a full one."""
    return env.get("TAUCETI_RELINK_INCREMENTAL", "1").strip().lower() not in {"0", "false", "no", "off"}


def full_seconds(env) -> float:
    """How old the last full pass may be before an incremental pass is a full one again."""
    try:
        hours = float(env.get("TAUCETI_RELINK_FULL_HOURS", FULL_HOURS))
    except ValueError:
        hours = FULL_HOURS
    return max(0.0, hours if math.isfinite(hours) else FULL_HOURS) * 3600


def _stamp(info):
    """A directory's identity and last change: any entry created, removed or renamed in it moves
    its mtime and ctime; a directory deleted and recreated has a new inode."""
    return [info.st_ino, info.st_mtime_ns, info.st_ctime_ns]


def _file_stamp(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return [info.st_ino, info.st_size, info.st_mtime_ns]


def _settled_key(name, ino):
    """A private-store entry (name and inode) the last pass found needs nothing; 64 bits."""
    return int.from_bytes(hashlib.blake2b(f"{name}:{ino}".encode(), digest_size=8).digest(), "little")


def _relative(value):
    """A path relative to the build directory that cannot leave it."""
    return (
        isinstance(value, str)
        and value
        and "\0" not in value
        and not value.startswith("/")
        and "." not in value.split("/")
        and ".." not in value.split("/")
        and "" not in value.split("/")
    )


def _ints(value, count):
    return isinstance(value, list) and len(value) == count and all(type(v) is int for v in value)


def _valid(row):
    """Every field a pass trusts has the shape it was saved with; anything else means a full pass."""
    dirs = row.get("dirs")
    if not isinstance(dirs, dict) or "" not in dirs:
        return False
    for relative, record in dirs.items():
        if not (relative == "" or _relative(relative)) or not isinstance(record, dict):
            return False
        if not _ints(record.get("s"), 3):
            return False
        for field in ("d", "u"):
            names = record.get(field)
            if not isinstance(names, list) or not all(
                isinstance(n, str) and n and "/" not in n and "\0" not in n and n not in (".", "..") for n in names
            ):
                return False
        pending = record.get("p")
        if not isinstance(pending, list):
            return False
        for item in pending:
            if not (
                isinstance(item, list)
                and len(item) == 3
                and _relative(item[0])
                and isinstance(item[1], str)
                and expanded_cache.ARTIFACT.fullmatch(item[1])
                and _relative(item[2])
            ):
                return False
    private = row.get("private")
    if private is not None and not (
        isinstance(private, dict)
        and _ints(private.get("s"), 3)
        and isinstance(private.get("at"), (int, float))
        and isinstance(private.get("p"), list)
        and all(isinstance(n, str) and expanded_cache.ARTIFACT.fullmatch(n) for n in private["p"])
    ):
        return False
    return True


class Manifest:
    """What the last complete between-rounds pass on a checkout saw, so the next reads only changes.

    Lake's module rebuild removes the module's outputs (in `lib/` and `ir/`) before writing new
    ones, Lean writes each `.olean` by rename, and restores create new files. Traces, `.ilean` and
    C files are written in place, but only after that removal. So a build directory whose stamp
    (`_stamp`) is unchanged holds the same outputs as when it was read, and the outputs that were
    then shared still are, short of bytes written into a shared inode outside a rebuild (which the
    store's read-only modes refuse) or an object evicted for its integrity, which adds to
    `rejected.list`. A directory is re-read when it or its `ir/` twin changed; outputs that were
    not shared when read (`pending`) are re-examined every pass, since another worker may have
    published their object since. The private Lake store is one flat directory; when it changed,
    entries whose name and inode a pass already found shared are skipped without a `stat`; Lake's
    private-only metadata is examined whenever the store changed, and at least every
    `PRIVATE_RESCAN_HOURS` otherwise, since another worker may publish its object.

    What this can miss until the next full pass: bytes written in place into a shared inode (a
    full pass, on any worker of the host, notices that by fingerprint). So the pass is full when there is no usable manifest, when
    `rejected.list` changed, when the checkout's lease is gone, and once the last full pass is older
    than `TAUCETI_RELINK_FULL_HOURS` (default 24).
    """

    def __init__(self, work, key, build):
        self.work = work
        self.path = work.directory / "manifests" / (key + ".json")
        self.keys_path = self.path.with_suffix(".private")
        self.lease = work.directory / "uses" / (key + ".list")
        self.build = build
        self.rejected = work.rejected_stamp  # What `work.rejected` was read under.
        self.previous = self._previous()

    def _previous(self):
        row = read_json(self.path)
        # Keyed by checkout, with paths relative to the build directory: parking the `.lake` beside
        # a removed worktree renames it but keeps every directory's stamp.
        if not isinstance(row, dict) or row.get("version") != MANIFEST_VERSION:
            return None
        full_at = row.get("full_at")
        if not isinstance(full_at, (int, float)) or not 0 <= time.time() - full_at < full_seconds(self.work.env):
            return None
        if row.get("rejected") != self.rejected or not self.lease.is_file() or not _valid(row):
            return None
        return row

    def keys(self):
        """The settled private-store keys, sorted, or None."""
        try:
            data = self.keys_path.read_bytes()
        except FileNotFoundError:
            return None
        found = array.array("Q")
        if len(data) % found.itemsize:
            return None
        found.frombytes(data)
        return found

    def save(self, dirs, private, keys, *, full):
        """After a complete pass. The keys file only lets a scan of a changed private store skip
        entries: when it is missing or unreadable, that scan `stat`s every entry."""
        if keys is not None:
            data = array.array("Q", sorted(set(keys))).tobytes()
            with tempfile.NamedTemporaryFile(dir=self.keys_path.parent, delete=False) as out:
                out.write(data)
            os.replace(out.name, self.keys_path)
        elif private is None:
            self.keys_path.unlink(missing_ok=True)
        expanded_cache.atomic_json(
            self.path,
            dict(
                version=MANIFEST_VERSION,
                full_at=time.time() if full else self.previous["full_at"],
                rejected=self.rejected,
                dirs=dirs,
                private=private,
            ),
        )


def _has(keys, key):
    index = bisect.bisect_left(keys, key)
    return index < len(keys) and keys[index] == key


def _walk(build, previous, stop):
    """Every directory under `build` as `{relative: {s: stamp, d: subdirectories, u: setup files,
    p: pending outputs}}`, and the set of those read now. A directory whose stamp matches its
    `previous` record is not read again; its record, with its subdirectories, carries over."""
    records, read = {}, set()
    stack = [""]
    while stack:
        if len(records) % 256 == 0 and stop is not None and stop():
            raise Stopped
        relative = stack.pop()
        path = build / relative if relative else build
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        old = (previous or {}).get(relative)
        if isinstance(old, dict) and old.get("s") == _stamp(info):
            record = old
        else:
            # Stamped before reading: a change while reading shows as a changed stamp next time.
            dirs, setups = [], []
            try:
                with os.scandir(path) as entries:
                    for entry in entries:
                        if entry.is_dir(follow_symlinks=False):
                            dirs.append(entry.name)
                        elif entry.name.endswith(".setup.json"):
                            setups.append(entry.name)
            except (FileNotFoundError, NotADirectoryError):
                continue
            record = dict(s=_stamp(info), d=sorted(dirs), u=sorted(setups), p=[])
            read.add(relative)
        records[relative] = record
        stack.extend(f"{relative}/{name}" if relative else name for name in record.get("d") or ())
    return records, read


def _module_outputs(build, trace):
    """`[(path, name), ...]` a module trace lists, or None when it is not a module trace."""
    lib, ir = build / "lib/lean", build / "ir"
    relative = trace.parent.relative_to(lib)
    try:
        names = expanded_cache.descriptions(read_json(trace).get("outputs"))
    except ValueError:
        return None  # Not a module trace, or an interrupted one.
    module = trace.name[: -len(".trace")]
    return [
        ((lib if name.split(".", 1)[1] in LIBRARY else ir) / relative / (module + "." + name.split(".", 1)[1]), name)
        for name in dict.fromkeys(names)
    ]


def _changed_outputs(build, records, read, previous, stop):
    """Module outputs of the library directories to re-read, setup files of the directories read,
    and the pending outputs `(path, name, trace)` carried over from the others."""
    modules, setups, carried = {}, [], []
    for relative in read:
        base = build / relative if relative else build
        setups.extend(base / name for name in records[relative].get("u") or ())
    for relative, record in records.items():
        if stop is not None and stop():
            raise Stopped
        if relative != "lib/lean" and not relative.startswith("lib/lean/"):
            continue
        rest = relative[len("lib/lean") :]
        twin = "ir" + rest
        if previous is None or relative in read or twin in read or (twin in previous and twin not in records):
            directory = build / relative
            try:
                with os.scandir(directory) as entries:
                    traces = [
                        entry.name
                        for entry in entries
                        if entry.name.endswith(".trace")
                        and not entry.name.endswith(".ir.trace")
                        and not entry.is_dir(follow_symlinks=False)
                    ]
            except (FileNotFoundError, NotADirectoryError):
                continue
            for name in sorted(traces):
                found = _module_outputs(build, directory / name)
                if found is not None:
                    modules[directory / name] = found
            record["p"] = None  # Recomputed by the pass.
        else:
            for item in record.get("p") or ():
                with contextlib.suppress(TypeError, ValueError):
                    path, name, trace = item
                    carried.append((build / path, name, build / trace))
    return modules, setups, carried


def _shared(work, path, name):
    """Whether a checkout output is its canonical object, as the sidecar still records it."""
    try:
        info = path.lstat()
        return (
            stat.S_ISREG(info.st_mode)
            and (work.objects / name).stat().st_ino == info.st_ino
            and recorded(work.directory, name, info)
        )
    except FileNotFoundError:
        return False


def _private_item(work, name, info, by_name):
    """Whether a private-store file is a work item; if not, it is shared or Lake's own metadata.

    No object, no pool copy to adopt, and no checkout output of the name that this pass may
    publish: `publish` leaves Lake's private metadata alone unless its bytes were rejected or its
    name turns suspect (re-examined after the work items)."""
    try:
        return (work.objects / name).stat().st_ino != info.st_ino
    except FileNotFoundError:
        if (
            name not in by_name
            and name not in work.suspect
            and not legacy(work.pool, name).exists()
            and fingerprint(info) not in work.rejected
        ):
            work.private_only.add(name)
            return False
        return True


def _relink(work, build, sweep_private, delete_setup, limit, incremental=False):
    report = work.report
    key = hashlib.sha256(str(work.checkout.resolve()).encode()).hexdigest()[:16]
    manifest = Manifest(work, key, build) if incremental else None
    previous = manifest.previous if manifest is not None else None
    carried = []
    if manifest is None:
        modules, setups = outputs(build, work.stopped)
    else:
        records, read = _walk(build, previous and previous["dirs"], work.stopped)
        modules, setups, carried = _changed_outputs(build, records, read, previous and previous["dirs"], work.stopped)
        report["full"] = previous is None
        report["directories_read"] = len(read)
        report["outputs_carried"] = len(carried)
    pending = {}  # Library directory: outputs not shared when examined, for the manifest.
    by_name = {}
    found = 0
    examined = [(path, name, trace) for trace, pairs in modules.items() for path, name in pairs] + carried
    for index, (path, name, trace) in enumerate(examined):
        if index % 4096 == 0 and work.stopped():
            raise Stopped
        found += 1
        work.trace_of[path] = trace
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                continue
            # Shortcut only while the sidecar still describes this exact inode.
            if (work.objects / name).stat().st_ino == info.st_ino and recorded(work.directory, name, info):
                work.count("in_place")
                continue
        except FileNotFoundError:
            pass
        by_name.setdefault(name, []).append(path)
        if manifest is not None:
            pending.setdefault(str(trace.parent.relative_to(build)), []).append(
                [str(path.relative_to(build)), name, str(trace.relative_to(build))]
            )
    report["outputs"] = found
    cursor_path = work.directory / "cursors" / (key + ".json")
    cursor = read_json(cursor_path)
    # Names an interrupted pass found bad but had not yet re-examined in the private store.
    work.suspect.update(name for name in cursor.get("suspect") or () if isinstance(name, str))
    private_names = set()
    private_record = settled = None
    if sweep_private and work.private is not None and work.private.is_dir():
        old = (previous or {}).get("private")
        stamp = _stamp(work.private.lstat())  # Before reading, like `_walk`.
        if (
            manifest is not None
            and isinstance(old, dict)
            and old.get("s") == stamp
            and 0 <= time.time() - old["at"] < PRIVATE_RESCAN_HOURS * 3600
        ):
            # Unchanged since the last complete pass: only what it left unsettled, and the names
            # this pass sees in the checkout or found suspect, which the full sweep also re-examines.
            names = {n for n in old.get("p") or () if isinstance(n, str)} | set(by_name) | work.suspect
            for name in sorted(names):
                with contextlib.suppress(FileNotFoundError):
                    info = (work.private / name).lstat()
                    if stat.S_ISREG(info.st_mode) and _private_item(work, name, info, by_name):
                        private_names.add(name)
            report["private_scanned"] = False
            scanned_at = old["at"]
        else:
            scanned_at = time.time()
            keys = manifest.keys() if manifest is not None and previous is not None and old else None
            settled = [] if manifest is not None else None
            for index, entry in enumerate(os.scandir(work.private)):
                if index % 4096 == 0 and work.stopped():
                    raise Stopped
                if not expanded_cache.ARTIFACT.fullmatch(entry.name) or not entry.is_file(follow_symlinks=False):
                    continue
                if settled is not None:
                    # The inode number comes with the directory listing: no `stat`.
                    key_ = _settled_key(entry.name, entry.inode())
                    if (
                        keys is not None
                        and entry.name not in by_name
                        and entry.name not in work.suspect
                        and _has(keys, key_)
                    ):
                        settled.append(key_)
                        continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    private_names.add(entry.name)
                    continue
                if _private_item(work, entry.name, info, by_name):
                    private_names.add(entry.name)
                elif settled is not None and entry.name not in work.private_only:
                    settled.append(key_)  # Shared: only a rejection, which forces a full pass, unshares it.
            if manifest is not None:
                report["private_scanned"] = True
        private_record = dict(s=stamp, at=scanned_at, p=sorted(private_names))
    elif work.private is not None:
        for name in by_name:
            with contextlib.suppress(FileNotFoundError):
                if (work.private / name).lstat().st_ino != (work.objects / name).stat().st_ino:
                    private_names.add(name)
    # One work item per file, so a name with many copies is bounded like many names.
    items = sorted(
        [(name, str(path), False) for name, paths in by_name.items() for path in paths]
        + [(name, str(work.private / name), True) for name in private_names]
    )
    after = tuple(cursor.get("after") or ("", ""))
    split = next((i for i, item in enumerate(items) if item[:2] > after), len(items))
    order = items[split:] + items[:split]
    # Files whose sha256 outlasted an earlier pass: skipped then, retried one per pass, first.
    slow = set(cursor.get("slow") or ()) & {raw for _, raw, _ in items}
    # Slow files whose long retry timed out too: deferring them again leaves a pass complete.
    name_of = {raw: name for name, raw, _ in items}
    recorded_exhausted = cursor.get("exhausted")
    recorded_exhausted = recorded_exhausted if isinstance(recorded_exhausted, dict) else {}
    exhausted = {raw for raw, key in recorded_exhausted.items() if raw in slow and key == exhaustion(name_of[raw], raw)}
    retry = next((item for item in order if item[1] in slow - exhausted), None) or next(
        (item for item in order if item[1] in slow), None
    )
    if retry is not None:
        order = [retry] + [item for item in order if item is not retry]
    done = 0
    deferred = 0
    swept = False
    last = None
    regranted = False
    deadline = work.deadline
    # Lake hashes computed by earlier passes, keyed by fingerprint: a pass that ran out of time
    # while hashing leaves that work for the next one instead of discarding it.
    hashes_path = work.directory / "hashes" / (key + ".json")
    for raw_key, value in read_json(hashes_path).items():
        with contextlib.suppress(ValueError):
            work.lakes[tuple(int(part) for part in raw_key.split(":"))] = value
    reserve = min(30.0, max(0.5, 0.2 * (deadline - time.monotonic())))  # Kept for converging.
    per_file = None
    # Every pass finishes at least one file, so even an exhausted budget makes progress.
    work.deadline = max(deadline, time.monotonic() + (3 * GRACE if retry is not None else GRACE))
    try:
        offset = 0
        while offset < len(order):
            batch = order[offset : offset + BATCH]
            if limit is not None:
                batch = batch[: max(0, limit - done)]
            if not batch or work.expired():
                raise TimeoutError("relink budget reached")
            # Hash what this batch needs to decide new names, then converge this batch.
            fetch, names, sizes = [], set(), []
            for name, raw, _ in batch:
                before = len(fetch)
                if not (work.objects / name).exists():
                    candidates = [Path(raw)] + ([legacy(work.pool, name)] if name not in names else [])
                    names.add(name)
                    for candidate in candidates:
                        with contextlib.suppress(FileNotFoundError):
                            info = candidate.lstat()
                            if not stat.S_ISREG(info.st_mode):
                                continue
                            work.seen.add(fingerprint(info))
                            if fingerprint(info) not in work.lakes:
                                fetch.append((candidate, name, info))
                sizes.append(len(fetch) - before)
            if done and per_file:
                # Shrink the batch so its hashing leaves time to converge it.
                allowed = (work.deadline - time.monotonic() - reserve) / per_file
                keep, used = 0, 0
                while keep < len(batch) and used + sizes[keep] <= allowed:
                    used += sizes[keep]
                    keep += 1
                if keep == 0:
                    raise TimeoutError("relink budget reached")
                batch, fetch = batch[:keep], fetch[:used]
            started = time.monotonic()
            for start in range(0, len(fetch), HASH_BATCH):
                work.prefetch(fetch[start : start + HASH_BATCH])
            if fetch:
                per_file = max(1e-4, (time.monotonic() - started) / len(fetch))
            if not done:
                # Grace covers converging, too; a retried slow file keeps its longer allowance.
                allowance = 3 * GRACE if retry is not None else GRACE
                work.deadline = max(work.deadline, deadline, time.monotonic() + allowance)
            index = 0
            while index < len(batch):
                name = batch[index][0]
                end = index
                while end < len(batch) and batch[end][0] == name:
                    end += 1
                group = batch[index:end]
                with object_lock(work.directory, name, exclusive=True, deadline=work.deadline):
                    for _, raw, is_private in group:
                        if work.expired():
                            raise TimeoutError("relink budget reached")
                        skipped = False
                        before = sum(report.get(key, 0) for key in DEFERRALS)
                        retried = retry is not None and (name, raw) == retry[:2]
                        try:
                            work.decide(Path(raw), name, is_private)
                            slow.discard(raw)
                            exhausted.discard(raw)
                        except TimeoutError:
                            # Its sha256 did not fit: skip it, retry it first next pass.
                            slow.add(raw)
                            if retried:
                                exhausted.add(raw)
                            work.count("deferred_slow")
                            skipped = True
                        done += 1
                        if sum(report.get(key, 0) for key in DEFERRALS) > before and not (skipped and raw in exhausted):
                            deferred += 1
                        if not retried:
                            last = (name, raw)
                            work.deadline = deadline  # The first file's grace is over.
                            if skipped and not regranted:
                                # Once per pass, a skipped file hands its grace to the next one.
                                regranted = True
                                work.deadline = max(deadline, time.monotonic() + GRACE)
                        else:
                            # The retried file is out of order (no cursor move), and it never
                            # uses up the next file's grace: a slow file cannot pin later work.
                            work.deadline = max(deadline, time.monotonic() + GRACE)
                index += len(group)
            offset += len(batch)
        # A private alias of a name whose checkout bytes failed may hold the same bad bytes, and
        # one of a name published here may now converge: either alias may have been skipped
        # (private-only) or decided before its name turned suspect or got its object.
        for name in sorted(work.suspect | work.published):
            if work.private is not None and (work.private / name).exists():
                if work.expired():
                    raise TimeoutError("relink budget reached")
                before = sum(report.get(key, 0) for key in DEFERRALS)
                with object_lock(work.directory, name, exclusive=True, deadline=work.deadline):
                    work.decide(work.private / name, name, True)
                if sum(report.get(key, 0) for key in DEFERRALS) > before:
                    deferred += 1
                    continue  # A suspect alias stays pending.
            work.suspects_checked.add(name)
        swept = True
    except TimeoutError:
        pass
    finally:
        with contextlib.suppress(OSError):
            expanded_cache.atomic_json(
                hashes_path,
                {":".join(map(str, k)): v for k, v in work.lakes.items() if v is not None and k in work.seen},
            )
    work.deadline = deadline
    suspects = sorted(work.suspect - work.suspects_checked)
    complete = done >= len(order) and swept and not suspects and not deferred
    report["remaining"] = len(order) - done
    if deferred:
        report["deferred_items"] = deferred
    if suspects:
        report["suspects_pending"] = len(suspects)
    state = {}
    if not complete:
        report["incomplete"] = True
        state["after"] = list(last) if last is not None else list(after)
    if slow:
        state["slow"] = sorted(slow)
    bound = {raw: exhaustion(name_of[raw], raw) for raw in sorted(exhausted & slow)}
    if bound := {raw: pinned for raw, pinned in bound.items() if pinned is not None}:
        state["exhausted"] = bound
    if suspects:
        state["suspect"] = suspects
    if state:
        expanded_cache.atomic_json(cursor_path, state)
    else:
        cursor_path.unlink(missing_ok=True)
    if delete_setup and complete:
        removed = 0
        for path in setups:
            with contextlib.suppress(FileNotFoundError):
                info = path.lstat()
                if work.guard.unlink(path, info):
                    report["setup_bytes"] = report.get("setup_bytes", 0) + info.st_blocks * 512
                    removed += 1
        report["setup_removed"] = removed
    used = {name for pairs in modules.values() for _, name in pairs} | {name for _, name, _ in carried}
    lease = work.directory / "uses" / (key + ".list")
    if previous is not None:
        # Unchanged directories' names are in the last lease. Names of outputs since removed stay
        # until the next full pass rewrites the lease exactly: a lease only delays eviction.
        with contextlib.suppress(FileNotFoundError):
            before = set(lease.read_text().split())
            if used <= before:
                os.utime(lease)  # Its age is what the collector reads.
                used = None
            else:
                used |= before
    if used is not None:
        with tempfile.NamedTemporaryFile("w", dir=lease.parent, delete=False) as out:
            out.write("\n".join(sorted(used)) + ("\n" if used else ""))
        os.replace(out.name, lease)  # Our lease file; no build output.
    if manifest is not None and complete:
        for relative, items in list(pending.items()):
            # What this pass shared needs no second look.
            pending[relative] = [item for item in items if not _shared(work, build / item[0], item[1])]
        for relative, record in records.items():
            if record.get("p") is None or relative in pending:
                record["p"] = pending.get(relative, [])
            elif relative.startswith("lib/lean") and record.get("p"):
                record["p"] = []  # Carried items that were shared this time.
        manifest.save(records, private_record, settled, full=previous is None)


def pool_aliases(pool, name, info):
    """The pool-owned names of `info`'s inode: its legacy `artifacts/` copy and canonical object.

    An entry alias is the caller's own. Collectors reclaim an inode once its link count equals
    the pool names they can account for, so canonical adoption never strands a third link.
    """
    found = []
    for path in (legacy(pool, name), store(pool) / "objects" / name):
        with contextlib.suppress(FileNotFoundError):
            alias = path.lstat()
            if stat.S_ISREG(alias.st_mode) and (alias.st_dev, alias.st_ino) == (info.st_dev, info.st_ino):
                found.append(path)
    return found


def release(pool, name, guard, *, dry=False):
    """Remove `name`'s pool-owned names once nothing else links them; returns bytes freed.

    Takes the object lock without waiting (a relink holding it wins) and goes through `guard`.
    Works with relinking disabled, so the switch never strands canonical links.
    """
    directory = store(pool)
    freed = 0
    candidates = [legacy(pool, name), directory / "objects" / name]
    with object_lock(directory, name, exclusive=True, blocking=False):
        for path in candidates:
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            aliases = pool_aliases(pool, name, info)
            if info.st_nlink != len(aliases) or not guard.idle(*((a, info) for a in aliases), recent_ok=True):
                continue
            if not dry:
                for alias in aliases:
                    guard.unlink(alias, info, recent_ok=True)
                if directory / "objects" / name in aliases:
                    sidecar(directory, name).unlink(missing_ok=True)  # Our metadata for the evicted name.
            freed += info.st_blocks * 512
    return freed


def reconcile(pool, name, path, *, blocking=True, guard=None, refused=None):
    """Make a pool alias of `name` (an entry file, `artifacts/`) the canonical inode, if identical.

    Expansion publishes CI outputs independently; this keeps one inode when a local publication
    came first. Best effort: any doubt, or (with `blocking` False) a busy shard, leaves the alias.
    A canonical object holding bytes relinking rejected is never adopted.
    """
    directory = store(pool)
    canonical = directory / "objects" / name
    refused = rejected(pool) if refused is None else refused
    try:
        canonical_info = canonical.stat()
        info = path.lstat()
        if fingerprint(canonical_info) in refused:
            return False
        if canonical_info.st_ino == info.st_ino:
            return True
    except FileNotFoundError:
        return False
    guard = Guard() if guard is None else guard
    try:
        with object_lock(directory, name, blocking=blocking):
            if guard.busy(canonical_info) or guard.busy(info):
                return False  # Neither spread nor re-record an inode someone may be writing.
            sha, size, intact = expected(directory, name)
            if not intact:
                return False  # The next relink evicts it; never spread a damaged object.
            if info.st_size != size or digest(path) != (sha, size):
                return False
            return guard.replace(canonical, canonical_info, path, info, recent_ok=True)
    except (OSError, Unavailable):
        return False


# In `.lake` from before the agent starts until a quiescent round end relinks the tree: a round
# killed in between (or whose agent's cleanup was incomplete) leaves it, so the next one checks the
# tree in full before its agent starts, and no between-rounds pass treats the tree as idle.
IN_PROGRESS = ".tauceti-round-in-progress"


def interrupted(lake) -> bool:
    """Whether the last round on this `.lake` ended without a quiescent round-end relink."""
    return (Path(lake) / IN_PROGRESS).exists()


def _switched_off(env):
    """No canonical store for this round, or an operator switch (read each time: no restart)."""
    if env.get("TAUCETI_SHARED_ARTIFACTS", "1") == "0" or not env.get("LAKE_CACHE_DIR"):
        return True
    return env.get("TAUCETI_CANONICAL_RELINK", "1") == "0" or (store(expanded_cache.root(env)) / "disabled").exists()


def boundary(checkout, env, *, phase, prefix=()):
    """Relink at a round boundary. Only a failed hard-link probe before the agent starts raises.

    Before the agent (`prepare`) only the probe runs: the agent needs working hard links, not a
    converged tree, and the full pass runs between rounds (`between_rounds`). After a round that
    did not reach a quiescent end (`IN_PROGRESS`), the full pass runs here, as before. Everything
    else (I/O errors, busy checkouts, a busy host) is logged and left for the next boundary:
    relinking is maintenance and must not discard or block a round.
    """
    checkout = Path(checkout)
    if not (checkout / ".lake/build/lib/lean").is_dir() or _switched_off(env):
        return None
    pool = expanded_cache.root(env)
    private_store = Path(env["LAKE_CACHE_DIR"])
    if phase == "prepare":
        try:
            from .cache_storage import initialize

            initialize(pool)
            probe(checkout, private_store, store(pool), prefix=prefix, env=env)
        except Unavailable:
            raise
        except (OSError, ValueError) as error:
            raise Unavailable(f"hard-link probe failed: {type(error).__name__}: {error}") from error
        marker = checkout / ".lake" / IN_PROGRESS
        report = {}
        if marker.exists():
            log("canonical store (prepare): the last round on this tree was interrupted; relinking before the agent")
            report = _logged(
                phase,
                lambda: relink(checkout, private_store, pool, env=env, sweep_private=True, delete_setup=True),
            )
        else:
            log("canonical store (prepare): hard links verified; relinking runs between rounds")
        try:
            marker.touch()
        except OSError as error:
            log(f"canonical store (prepare): could not mark the tree in use: {error}")
        return report or {}
    if phase == "round-end":
        from . import background_relink

        if background_relink.will_follow(env, checkout):
            # The agent's processes are gone; the full pass runs between rounds, so the round
            # itself waits for nothing but this check.
            if busy := sorted(writers(checkout)):
                log(f"canonical store (round-end): Lake or Lean processes {busy} name the checkout; not quiescent")
                return {"skipped": "busy"}
            # The request first: a tree is never left with neither a request nor the mark.
            if background_relink.request(checkout, env, deferred=True):
                (checkout / ".lake" / IN_PROGRESS).unlink(missing_ok=True)
                log("canonical store (round-end): quiescent; relinking runs between rounds")
                return {"deferred": True}
    report = _logged(
        phase,
        lambda: relink(
            checkout,
            private_store,
            pool,
            env=env,
            # Lean reads setup files while compiling; delete them only at round boundaries.
            delete_setup=phase == "round-end",
        ),
    )
    if phase == "round-end" and report is not None and not report.get("skipped"):
        (checkout / ".lake" / IN_PROGRESS).unlink(missing_ok=True)  # A quiescent end was relinked.
    if report and (report.get("published_local") or report.get("published_ci")):
        from .cache_storage import keep_floor

        keep_floor(pool, prune=False)  # the round waits for this pass: only ask the collector
    return report


def between_rounds(checkout, lake, env, *, stop=None):
    """The full pass on a worker's idle `.lake` (maybe parked beside its removed checkout).

    The caller holds the worker's build-tree lock, so no round uses the tree; `stop()` turning
    true (the next round wants it) ends the pass at the next file, keeping its cursor. It also
    sweeps the private Lake store and deletes setup files once the tree has converged. It reads
    only what changed since the last complete pass (`Manifest`), and everything at least daily.
    """
    if _switched_off(env):
        return None
    budget = float(env.get("TAUCETI_BACKGROUND_RELINK_BUDGET_S", 900))
    return _logged(
        "between rounds",
        lambda: relink(
            checkout,
            Path(env["LAKE_CACHE_DIR"]),
            expanded_cache.root(env),
            env=env,
            sweep_private=True,
            delete_setup=True,
            budget=budget,
            # Nobody waits for this pass, so it queues for a slot as long as it may run.
            slot_wait=budget,
            lake=lake,
            stop=stop,
            incremental=incremental_enabled(env),
        ),
    )


def _logged(phase, run):
    try:
        report = run()
    except Exception as error:  # noqa: BLE001 - maintenance; the next boundary retries
        log(f"canonical store ({phase}): relinking deferred ({type(error).__name__}: {error})")
        return None
    if report.get("skipped"):
        log(f"canonical store ({phase}): relinking skipped: {report['skipped']}")
        return report
    log(
        f"canonical store ({phase}): {report.get('outputs', 0)} outputs, {report.get('in_place', 0)} shared, "
        f"{report.get('relinked', 0)} relinked, {report.get('relinked_private', 0)} store links, "
        f"{report.get('published_local', 0) + report.get('published_ci', 0)} published, "
        f"{report.get('invalidated_modules', 0)} stale modules removed, "
        f"{report.get('setup_removed', 0)} setup files removed"
        f"{', stopped for the next round' if report.get('stopped') else ''}"
        f"{', incomplete' if report.get('incomplete') else ''}; {report.get('seconds', 0):.1f}s"
    )
    if report.get("integrity_failures"):
        log(f"canonical store ({phase}): INTEGRITY FAILURES evicted: {report['integrity_failures'][:10]}")
    return report


def sweep(
    pool,
    report,
    *,
    dry=False,
    urgent=False,
    now=None,
    lifetime,
    remove,
    reconcile_budget=60,
    opened=(),
    deadline=None,
    stop=None,
    housekeeping=True,
):
    """Evict canonical objects only their own pool names link to, under the exclusive object lock.

    Link counts are evidence, not a refcount: a checkout or private store that links an object
    keeps it alive. Names a checkout recorded at a recent relink are kept unless under pressure.
    ``stop()`` turning true ends the sweep like its deadline; ``report["evicted_objects"]`` counts
    the objects it evicted. ``housekeeping=False`` leaves expired leases and orphaned sidecars to
    the collector: their unlocked deletion can race a relink renewing them.
    """
    from .retention import note
    from .retention import past as expired

    def past(deadline):
        return expired(deadline) or (stop is not None and stop())

    now = time.time() if now is None else now
    directory = store(pool)
    objects = directory / "objects"
    if not objects.is_dir():
        return 0
    leased = None
    freed = 0
    # Open descriptors add no link: protect every inode the collector saw open.
    guard = Guard(opened=opened)
    refused = rejected(pool)
    reconciling_until = time.monotonic() + reconcile_budget
    for lease in (directory / "uses").glob("*.list") if housekeeping else ():
        if past(deadline):
            break
        with contextlib.suppress(FileNotFoundError):
            if now - lease.stat().st_mtime > lifetime:
                remove(lease, pool, report, dry=dry, check_users=False, mounts=[])
    for entry in os.scandir(objects):  # Lazily: the store can hold millions of objects.
        path = Path(entry.path)
        if past(deadline):
            report.setdefault("deferred", []).append("canonical-objects")
            break
        name = path.name
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode):
                continue
            aliases = [path]
            old = legacy(pool, name)
            with contextlib.suppress(FileNotFoundError):
                if (
                    old.lstat().st_ino != info.st_ino
                    and not dry
                    and time.monotonic() < reconciling_until
                    and not past(deadline)
                    # Busy shards wait for the next sweep.
                    and reconcile(pool, name, old, blocking=False, guard=guard, refused=refused)
                ):
                    info = path.lstat()  # Expansion had published a second inode; now one.
                if old.lstat().st_ino == info.st_ino:
                    aliases.append(old)
            if info.st_nlink > len(aliases):
                continue
            if not urgent:
                if leased is None:
                    leased = set()
                    for lease in (directory / "uses").glob("*.list"):
                        if past(deadline):
                            break
                        with contextlib.suppress(FileNotFoundError):
                            leased.update(lease.read_text().split())
                if past(deadline):
                    continue  # A partial lease set protects nothing; the loop stops at its next check.
                if name in leased:
                    continue
            with object_lock(directory, name, exclusive=True, blocking=False):
                info = path.lstat()
                if info.st_nlink > len(aliases):
                    continue  # A relink linked it after the first look.
                if not guard.idle(*((alias, info) for alias in aliases), recent_ok=True):
                    note(report, "protected", str(path))
                    continue
                if dry:
                    freed += info.st_blocks * 512
                    continue
                unlinked = [guard.unlink(alias, info, recent_ok=True) for alias in aliases]
                sidecar(directory, name).unlink(missing_ok=True)  # Our metadata for the evicted name.
                freed += info.st_blocks * 512
                if all(unlinked):
                    report["evicted_objects"] = report.get("evicted_objects", 0) + 1
        except BlockingIOError:
            note(report, "protected", str(path))
        except FileNotFoundError:
            continue
        except OSError as error:
            note(report, "errors", f"{path}: {error}")
    for meta in (directory / "meta").glob("*/*.json") if housekeeping else ():
        if past(deadline):
            break
        with contextlib.suppress(FileNotFoundError):
            if not (objects / meta.name[: -len(".json")]).exists() and now - meta.stat().st_mtime > 3600:
                if not dry:
                    meta.unlink()
    return freed
