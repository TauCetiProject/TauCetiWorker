"""The host-wide Lean job budget of the repair workers (decision 330, option A; decision 231, option C).

Every repair build is capped at ``repair_sandbox.lean_jobs`` Lean jobs (16 on tauchonki2), because
three 16-job builds beside staging got oomd-killed on 2 Dec. A task on the queue's critical path
(``repair_task.heavy_check_priority``: the preparation of the next head's pre-rebased chain, or the
head's own required repair or rebase conflict) holds up every batch behind it, and much of it is its
whole-library build. This module lets one such task's build run wider while the other workers' builds
run narrower, so the host's total stays within the same budget. Such a task is "critical" below:

- The controller's runtime settings ``critical_lean_jobs`` (default 32; 0 turns all of this off) and
  ``repair_lean_job_budget`` (default 48, today's three builds at 16) reach the worker in the claim's
  ``extra.lean_budget`` and in every renewal (``TaskClient.renew``), so an operator's change applies
  within one renewal interval, without a deploy. A controller that sends neither leaves the budget off.
- Each worker process holds a lease in a directory shared by the host's workers (``lean-jobs``
  beside the task roots, as the heavy-check lock) for as long as it lives, idle or not:
  ``worker-<pid>.lock`` holds its flock, so a killed worker's lease counts as gone, and
  ``worker-<pid>.json`` says whether its task is critical and the task's reservation (the
  most Lean jobs granted to one of its builds, plus its lookahead helpers'; it only grows during the
  task, since a narrowed build's running compilers keep their memory until they finish). Every
  worker reads the leases, decides and publishes under one host-wide flock (``ALLOCATION_FILE``).
- At each ``lake build`` start (``repair_sandbox.jobs_env``) a build at the per-build cap is granted:
  for a critical task, once all ``OTHER_WORKERS`` other workers hold leases (so a worker on older
  code never builds unseen beside a boost), ``critical_lean_jobs`` less what their reservations take
  beyond the budget, never below the per-build cap; for any other task while a critical task holds
  more than the cap or may still widen (below), an equal share of what the critical one leaves, at
  least ``MIN_SHARE`` and at most the per-build cap, and its lookahead budget shrinks in proportion. A
  build already capped lower (a lookahead helper's share) is never raised.
- Two tasks can be critical at once (the head's repair beside a preparation that is still running). Only
  one of them is boosted: the first whose build asks for it, until its task ends. The other builds at
  the cap, never at another task's narrower share, and widens once the first has ended (below).
- The others narrow for the preparation from its start, since it builds at once, but for the head's own
  task only from its first build (`Lease`, ``early``): its agent may work for hours before that.
- A critical task's build refused its boost (memory, the others' reservations, a fallback record)
  starts widenable: its Lake pool is ``critical_lean_jobs`` behind a slot limit at the cap, and its
  lease says ``widen``, so the others' new builds narrow as beside a boost. The watch (below) raises
  the limit when a boost could start now and the others' reservations leave room; a boost granted
  narrower gets the same pool and widens too. Before that
  nothing is boosted, so tight memory only keeps it at the cap (the prepares of 21 Dec 2026,
  ref-498: the boost started on few builds and a refused one stayed at 16 for its whole 46 to 94 min
  stream build).
- Memory is watched. A boost to ``jobs`` starts only with ``boost_memory(jobs)`` of host memory
  available (``BOOST_MEMORY_PER_JOB`` for each job above the cap, at least ``BOOST_MIN_AVAILABLE``),
  as much left below the cgroups' ``memory.high`` and ``memory.max``, and the cgroups' memory
  pressure low; with less, it is as wide as the memory there is pays for (`boost_jobs`). While a critical task holds a lease, a thread samples memory every ``WATCH_SECONDS``:
  when memory is tight (below ``FALLBACK_MIN_AVAILABLE`` available or left below a cgroup limit,
  pressure at ``FALLBACK_SPIKE_PRESSURE``, or at ``FALLBACK_PRESSURE`` in ``FALLBACK_SAMPLES`` samples
  in a row; oomd kills at 80% pressure for 30 s) or the setting is turned off, the running boosted
  build falls back to the per-build cap at once, through its slot limit (below), and tight memory
  writes ``fallback.json``, which keeps critical tasks' later builds at the per-build cap
  until ``FALLBACK_SECONDS`` after the last sample its watch saw at ``FALLBACK_PRESSURE`` or tight.
  The task that fell back may widen again once its watch has seen ``FALLBACK_SECONDS`` of calm
  samples (readable, none tight or at ``FALLBACK_PRESSURE``) and no fallback record is in force; it
  then boosts and falls back as before. Until 25 Dec 2026 a fallback held the task at the cap to its
  end: prepares 2849 and 2858 (ref-563) built at 16 for their whole stream builds after one tight
  sample while the previous head's staging guest ran.
- A boosted build's own Lean processes stay as today's: each gets the per-build cap as its thread
  count, and the compiler wrapper (``scripts/tauceti-lean``) holds one of the lease's slot files'
  flocks while Lean runs, taking only slots below the number in the slot directory's ``limit``. Lake
  runs at most that many Lean processes for the build, and lowering ``limit`` narrows a running
  build as its current modules finish. A Lean started by a slot holder runs under its slot
  (``TAUCETI_LEAN_SLOT_HELD``), so nested compilers never wait for each other.

Anything unreadable (no lease directory, a broken file, missing memory figures, a slot or reservation
that cannot be written) gives the per-build cap, today's behaviour, and the watch falls back after
``UNREAD_SAMPLES`` samples in a row without memory figures.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import threading
import time
from pathlib import Path

DIR_VARIABLE = "TAUCETI_REPAIR_LEAN_BUDGET_DIR"
DIR_NAME = "lean-jobs"
FALLBACK_FILE = "fallback.json"
# The task record's and the renewal's field: {"critical_jobs": int, "host_jobs": int}.
EXTRA_KEY = "lean_budget"
# Read by the compiler wrapper (scripts/tauceti-lean) inside the build sandbox.
SLOTS_VARIABLE = "TAUCETI_LEAN_SLOTS"
PROCESS_THREADS_VARIABLE = "TAUCETI_LEAN_PROCESS_THREADS"
LIMIT_FILE = "limit"
SLOT_PREFIX = "slot-"

GIB = 1 << 30
# The other repair workers on the host, which share what a critical task leaves: tauchonki2
# runs three (repair, repair@2, repair@3).
OTHER_WORKERS = 2
MIN_SHARE = 4
# A boost to ``jobs`` starts only with ``boost_memory(jobs)`` of host memory available, and as much left
# below the cgroups' limits: ``BOOST_MEMORY_PER_JOB`` for each job above the per-build cap (about 1 GB
# a Lean job and half as much again of headroom; 72 GiB for a 64-job boost over 16), never less than
# ``BOOST_MIN_AVAILABLE`` (today's 32 GiB for a 32-job boost). Without the scaling a 64-job boost
# could start on 32 GiB and rely on the 8 GiB fallback (ref-563). The highest "full" memory pressure
# of this worker's cgroups (its unit, the repair slice and their ancestors) must be below
# ``BOOST_MAX_PRESSURE`` over the last minute.
BOOST_MIN_AVAILABLE = 32 * GIB
BOOST_MEMORY_PER_JOB = 3 * GIB // 2
BOOST_MAX_PRESSURE = 10.0
# Memory is tight below this much available, at ``FALLBACK_SPIKE_PRESSURE`` "full" pressure over 10 s in
# any of the cgroups, or at ``FALLBACK_PRESSURE`` in ``FALLBACK_SAMPLES`` samples in a row (20 s after
# the first); systemd-oomd kills a repair unit when the repair slice is above 80% for 30 s. On
# tauchonki2 (6 to 10 Dec) single samples of 40.2% to 48.4% ended 12 of 39 boosts, most often the
# task's highest pressure, while every oomd kill came after minutes of climbing pressure (avg60 above
# 70%). Pressure on its way to 80% crosses the spike threshold, which still acts on one sample.
FALLBACK_MIN_AVAILABLE = 8 * GIB
FALLBACK_PRESSURE = 40.0
FALLBACK_SPIKE_PRESSURE = 50.0
FALLBACK_SAMPLES = 3
# A fallback holds new boosts back this long after the last sample at ``FALLBACK_PRESSURE`` or tight.
FALLBACK_SECONDS = 30 * 60
WATCH_SECONDS = 10.0

UNREAD_SAMPLES = 3
ALLOCATION_FILE = "allocation.lock"

_LOCK = threading.Lock()
_ACTIVE: Lease | None = None
_REGISTERED: dict[Path, int] = {}  # lease directory -> this process's held lock


def _say(message: str) -> None:
    print(f"[lean-budget] {message}", flush=True)


def directory(env: dict | None = None) -> Path | None:
    """The host's lease directory: ``DIR_VARIABLE``, else ``DIR_NAME`` beside the task root (the parent
    of ``TAUCETI_QUEUE_TASK_ROOT``, which the host's workers share), else None: no budget."""
    env = os.environ if env is None else env
    explicit = (env.get(DIR_VARIABLE) or "").strip()
    if explicit:
        return None if explicit.lower() in ("0", "off", "none") else Path(explicit)
    task_root = (env.get("TAUCETI_QUEUE_TASK_ROOT") or "").strip()
    return Path(task_root).resolve().parent / DIR_NAME if task_root else None


def settings(task) -> tuple[int, int]:
    """``(critical_jobs, host_jobs)`` from the task's ``extra.lean_budget``; (0, 0), off, when the
    controller sent none or an unreadable one."""
    value = (getattr(task, "extra", None) or {}).get(EXTRA_KEY)
    if not isinstance(value, dict):
        return 0, 0
    critical, host = value.get("critical_jobs"), value.get("host_jobs")
    if type(critical) is not int or type(host) is not int or critical < 0 or host < 0:
        return 0, 0
    return critical, host


def update_settings(task, value) -> None:
    """A renewal's ``lean_budget``: the operator's current settings, applied to the running task."""
    if isinstance(value, dict) and getattr(task, "extra", None) is not None:
        task.extra[EXTRA_KEY] = dict(value)


def _limit_headroom(group: Path) -> int | None:
    """Bytes left in one cgroup before its ``memory.high`` or ``memory.max``, clean file cache and
    reclaimable kernel slab counted as free; None without a finite limit or with unreadable figures."""
    limits = []
    for name in ("memory.high", "memory.max"):
        with contextlib.suppress(OSError, ValueError):
            value = (group / name).read_text().strip()
            if value != "max":
                limits.append(int(value))
    if not limits:
        return None
    try:
        current = int((group / "memory.current").read_text())
    except (OSError, ValueError):
        return None
    reclaimable = 0
    with contextlib.suppress(OSError, ValueError, KeyError):
        stats = dict(line.split() for line in (group / "memory.stat").read_text().splitlines())
        reclaimable = max(
            0,
            int(stats["file"])
            - int(stats.get("shmem", 0))
            - int(stats.get("file_dirty", 0))
            - int(stats.get("file_writeback", 0))
            + int(stats.get("slab_reclaimable", 0)),
        )
    return max(0, min(limits) - max(0, current - reclaimable))


def memory_sample(proc: Path = Path("/proc"), cgroup_root: Path = Path("/sys/fs/cgroup")) -> dict:
    """Host memory available (``MemAvailable``), the highest ``full`` memory pressure (avg10 and
    avg60, percent) among this process's cgroup and its ancestors, and ``headroom``: the least room
    left before any of their ``memory.high`` or ``memory.max`` (clean file cache and reclaimable kernel slab counted as free). The
    controller lowers the repair slice's ``memory.high`` live to what the VMs leave, which host
    ``MemAvailable`` does not show. A figure that cannot be read, or no finite limit, is None."""
    sample: dict = {"available": None, "pressure10": None, "pressure60": None, "headroom": None}
    with contextlib.suppress(OSError, ValueError, IndexError):
        for line in (proc / "meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                sample["available"] = int(line.split()[1]) * 1024
    with contextlib.suppress(OSError, ValueError):
        relative = next(
            (line[3:] for line in (proc / "self/cgroup").read_text().splitlines() if line.startswith("0::")), None
        )
        root = cgroup_root
        group = root / (relative or "").lstrip("/") if relative is not None else None
        while group is not None and group.is_relative_to(root) and group != root:
            with contextlib.suppress(OSError, ValueError, IndexError):
                for line in (group / "memory.pressure").read_text().splitlines():
                    if line.startswith("full "):
                        fields = dict(part.split("=", 1) for part in line.split()[1:])
                        for key, name in (("avg10", "pressure10"), ("avg60", "pressure60")):
                            value = float(fields[key])
                            sample[name] = value if sample[name] is None else max(sample[name], value)
            left = _limit_headroom(group)
            if left is not None:
                sample["headroom"] = left if sample["headroom"] is None else min(sample["headroom"], left)
            group = group.parent
    return sample


def boost_memory(jobs: int, base: int) -> int:
    """The memory a boost to ``jobs`` over the per-build cap ``base`` needs available to start."""
    return max(BOOST_MIN_AVAILABLE, BOOST_MEMORY_PER_JOB * max(0, jobs - base))


def boost_allowed(sample: dict) -> bool:
    """Enough memory to start the narrowest boosted build (``BOOST_MIN_AVAILABLE``); False when a
    figure is missing. No cgroup limit (``headroom`` None) is no constraint. How wide it may be is
    `boost_jobs`."""
    return (
        sample.get("available") is not None
        and sample["available"] >= BOOST_MIN_AVAILABLE
        and (sample.get("headroom") is None or sample["headroom"] >= BOOST_MIN_AVAILABLE)
        and sample.get("pressure60") is not None
        and sample["pressure60"] < BOOST_MAX_PRESSURE
        and sample.get("pressure10") is not None
        and sample["pressure10"] < FALLBACK_PRESSURE
    )


def boost_jobs(sample: dict, base: int, wanted: int) -> int:
    """The widest build up to ``wanted`` Lean jobs whose `boost_memory` this sample has, both
    available and below the cgroups' limits; ``base`` when no boost may start (`boost_allowed`)."""
    if wanted <= base or not boost_allowed(sample):
        return base
    room = sample["available"] if sample.get("headroom") is None else min(sample["available"], sample["headroom"])
    return max(base, min(wanted, base + room // BOOST_MEMORY_PER_JOB))


def tight(sample: dict) -> str | None:
    """Why this one sample is tight enough to fall back at once, or None. A missing figure is not
    evidence of pressure; pressure at ``FALLBACK_PRESSURE`` counts only sustained (`pressured`)."""
    if sample.get("available") is not None and sample["available"] < FALLBACK_MIN_AVAILABLE:
        return f"{sample['available'] / GIB:.1f} GiB available (below {FALLBACK_MIN_AVAILABLE / GIB:.0f})"
    if sample.get("headroom") is not None and sample["headroom"] < FALLBACK_MIN_AVAILABLE:
        return (
            f"{sample['headroom'] / GIB:.1f} GiB left below the cgroup memory limit "
            f"(below {FALLBACK_MIN_AVAILABLE / GIB:.0f})"
        )
    if sample.get("pressure10") is not None and sample["pressure10"] >= FALLBACK_SPIKE_PRESSURE:
        return f"memory pressure {sample['pressure10']:.1f}% over 10 s (at least {FALLBACK_SPIKE_PRESSURE:.0f})"
    return None


def pressured(sample: dict) -> bool:
    """Pressure at ``FALLBACK_PRESSURE`` or more over 10 s: one of ``FALLBACK_SAMPLES`` in a row falls back."""
    return sample.get("pressure10") is not None and sample["pressure10"] >= FALLBACK_PRESSURE


def _describe(sample: dict) -> str:
    available = "unknown" if sample.get("available") is None else f"{sample['available'] / GIB:.1f} GiB"
    headroom = "unlimited" if sample.get("headroom") is None else f"{sample['headroom'] / GIB:.1f} GiB"
    return (
        f"available {available}, cgroup headroom {headroom}, "
        f"pressure {sample.get('pressure10')}/{sample.get('pressure60')}"
    )


def fallback_active(root: Path, now: float | None = None) -> dict | None:
    """The recorded memory fallback (``FALLBACK_FILE``) while it lasts, else None."""
    try:
        record = json.loads((root / FALLBACK_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or type(record.get("until")) not in (int, float):
        return None
    return record if record["until"] > (time.time() if now is None else now) else None


def _write_json(path: Path, value: dict) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(value, sort_keys=True))
    os.replace(temporary, path)


@contextlib.contextmanager
def allocation(root: Path):
    """Hold the host's allocation lock (``ALLOCATION_FILE``): every worker reads the leases, decides a
    grant and publishes it, registers and clears dead workers' leases under it, one at a time."""
    descriptor = os.open(root / ALLOCATION_FILE, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def register(root: Path) -> bool:
    """This worker process's lease in ``root``, held for the process's lifetime, so an idle worker counts
    too and its lease file is never made again while it lives; True when held. A boost waits until the
    other workers have theirs (`grant`), so a worker on older code, or one that could not register,
    never runs unseen beside one."""
    with _LOCK:
        if root in _REGISTERED:
            return True
        try:
            root.mkdir(parents=True, exist_ok=True)
            with allocation(root):
                pid = os.getpid()
                temporary = root / f".worker-{pid}.lock.tmp"
                descriptor = os.open(
                    temporary, os.O_CREAT | os.O_TRUNC | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
                )
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    _write_json(root / f"worker-{pid}.json", _idle())
                    os.replace(temporary, root / f"worker-{pid}.lock")
                except OSError:
                    os.close(descriptor)
                    raise
        except OSError as error:
            _say(f"no host-wide Lean job budget for this worker: {error}")
            return False
        _REGISTERED[root] = descriptor
        return True


def unregister(root: Path) -> None:
    """Give up this process's lease in ``root`` (tests; a worker's ends with the process)."""
    with _LOCK:
        descriptor = _REGISTERED.pop(root, None)
    if descriptor is None:
        return
    pid = os.getpid()
    for path in (root / f"worker-{pid}.json", root / f"worker-{pid}.lock"):
        with contextlib.suppress(OSError):
            path.unlink()
    with contextlib.suppress(OSError):
        os.close(descriptor)


def _idle() -> dict:
    return {"task_id": None, "critical": False, "jobs": 0, "updated": time.time()}


def others(root: Path, own_pid: int | None = None) -> list[dict]:
    """The leases of the other live worker processes, read under the allocation lock. A lease whose lock
    nobody holds is a dead worker's and is removed (its slots too); an unreadable live lease counts as
    a critical one holding ``None`` jobs (unknown)."""
    leases = []
    try:
        names = sorted(p.name for p in root.glob("worker-*.lock"))
    except OSError:
        return leases
    for name in names:
        stem = name[: -len(".lock")]
        try:
            pid = int(stem.split("-", 1)[1])
        except ValueError:
            continue
        if pid == own_pid:
            continue
        lock = root / name
        try:
            descriptor = os.open(lock, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                alive = True
            else:
                alive = False
        finally:
            os.close(descriptor)
        if not alive:
            # Registration takes the allocation lock too, so these are still the dead worker's files.
            for path in (lock, root / f"{stem}.json"):
                with contextlib.suppress(OSError):
                    path.unlink()
            with contextlib.suppress(OSError):
                shutil.rmtree(root / f"slots-{pid}")
            continue
        try:
            record = json.loads((root / f"{stem}.json").read_text())
            if not isinstance(record, dict):
                raise ValueError
        except (OSError, ValueError):
            record = {"critical": True, "jobs": None}
        record["pid"] = pid
        leases.append(record)
    return leases


def committed(lease: dict, base: int, critical_jobs: int, host_jobs: int) -> int:
    """The Lean jobs another worker's lease counts for in the budget: its reservation, or, while
    boosting is on, ``critical_jobs`` for a lease that has not said yet (None) and at least that for a
    critical task whose running build may still widen (``widen``)."""
    pending = critical_jobs if critical_jobs > base and host_jobs > 0 else base
    jobs = lease.get("jobs")
    if jobs is None:
        return pending
    if lease.get("critical") and lease.get("widen") is True:
        return max(jobs, pending)
    return jobs


def boosted(lease: dict, base: int) -> bool:
    """Whether another worker's critical task holds a boost. Its ``jobs`` includes its lookahead
    helpers', which are not one; a lease that does not say (an older worker's) is judged by ``jobs``,
    and one without ``jobs`` either holds none that is known."""
    return bool(lease.get("critical")) and bool(lease.get("boosted", (lease.get("jobs") or 0) > base))


def grant(base: int, critical: bool, critical_jobs: int, host_jobs: int, leases: list[dict], memory_ok: bool) -> int:
    """The Lean jobs of a new build at the per-build cap ``base``, given the other workers' ``leases``.

    Off (``critical_jobs`` at most ``base``, or no host budget): ``base``. A critical task gets
    ``critical_jobs`` when ``memory_ok``, every other worker has a lease (``OTHER_WORKERS`` of them, idle
    or not) and none holds a boost, less what the others hold beyond ``host_jobs``, never below ``base``.
    Another task, while a critical lease holds more than ``base``, has not said yet, or may still widen
    its running build (``widen``, `Lease.check`), gets ``(host_jobs - that) // OTHER_WORKERS``, no more
    than what the budget has left, at least ``MIN_SHARE`` and at most ``base``; a lease that may widen
    counts at ``critical_jobs``, so its widening finds the room it needs."""
    held = [lease.get("jobs") for lease in leases]
    if critical:
        if (
            critical_jobs <= base
            or host_jobs <= 0
            or not memory_ok
            or len(leases) < OTHER_WORKERS
            or any(jobs is None for jobs in held)
            or any(boosted(lease, base) for lease in leases)
        ):
            return base
        return min(critical_jobs, max(base, host_jobs - sum(held)))
    # A boost already granted is honoured while its compilers run, whether boosting is still on or not:
    # the budget then is today's three builds at the cap. A critical lease that does not say
    # (None) counts as a boost to come only while boosting is on.
    counted = [committed(lease, base, critical_jobs, host_jobs) for lease in leases]
    host_jobs = host_jobs if host_jobs > 0 else base * (OTHER_WORKERS + 1)
    boosts = [jobs for lease, jobs in zip(leases, counted, strict=True) if lease.get("critical") and jobs > base]
    if not boosts:
        return base
    left = host_jobs - sum(counted)
    share = min((host_jobs - max(boosts)) // OTHER_WORKERS, left)
    return max(1, min(base, max(MIN_SHARE, share)))


class Lease:
    """One task's use of this worker's lease, for the duration of ``with``. See the module docstring.

    The lease's ``jobs`` is the task's reservation: the most Lean jobs granted to one of its builds at
    the per-build cap, plus its lookahead helpers' (``reserve_helpers``). It only grows during the task,
    even when a fallback narrows the slot limit, since the compilers already running keep their memory
    until they finish; it returns to 0 when the task ends.

    A critical task's lease says ``widen``, so the others narrow, from its start, or with ``early``
    false (the head's own task, whose agent may work for hours first) from its first own build."""

    def __init__(
        self, task, base: int | None, root: Path | None, *, critical: bool, early: bool = True, watch: bool = True
    ):
        self.task = task
        self.base = base
        self.root = root
        self.critical = critical
        self.started = early  # the others narrow for this critical task (the class docstring)
        self.pid = os.getpid()
        self.jobs = 0  # the most Lean jobs granted to one of this task's builds at the cap
        self.helpers = 0  # its lookahead helpers' Lean jobs
        self.limit: int | None = None  # the slot limit of its boosted or widenable builds
        self.pool = 0  # the widest Lake pool of those builds: the most a widening can reach
        self.widened: list[int] = []  # the limits the watch widened the running builds to
        self.fallback: dict | None = None
        self.fallen: list[str] = []  # every fallback's reason, for the task's summary
        self.recovered = 0  # how often the task widened again after a fallback and the calm after it
        self.unsettled_at = 0.0  # the last sample after a fallback that was not calm (monotonic)
        self.fallback_published = True  # the lease shows the fallback (no ``widen``)
        self.grants: list[int] = []
        self.watch = watch and critical
        self.lowest_available: int | None = None
        self.highest_pressure: float | None = None
        self.unread = 0  # memory samples in a row without any figure
        self.pressured = 0  # memory samples in a row at FALLBACK_PRESSURE or more
        self.boosted_at: float | None = None  # when the first boost was granted (monotonic)
        self.latch: dict | None = None  # a memory fallback's record, kept to retry a failed write
        self.latch_written = False
        self.active = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def slots(self) -> Path | None:
        return None if self.root is None else self.root / f"slots-{self.pid}"

    def _stem(self) -> Path:
        return self.root / f"worker-{self.pid}"

    def __enter__(self) -> Lease:
        global _ACTIVE
        if self.root is not None and self.base and register(self.root):
            try:
                with allocation(self.root):
                    self._publish()
                self.active = True
            except OSError as error:
                # Without its reservation this worker would count as idle beside a boost: give the lease
                # up, so no other worker boosts until it registers again (its next task).
                _say(f"no host-wide Lean job budget for this task: {error}")
                unregister(self.root)
        with _LOCK:
            _ACTIVE = self
        if self.active and self.watch:
            self._thread = threading.Thread(target=self._watch, name="lean-budget-watch", daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        global _ACTIVE
        self._stop.set()
        if self._thread is not None:
            self._thread.join(WATCH_SECONDS + 5)
        with _LOCK:
            if _ACTIVE is self:
                _ACTIVE = None
        if self.grants and self.root is not None:
            _say(
                f"task {getattr(self.task, 'task_id', '?')}: {'critical' if self.critical else 'other'} task, builds at "
                + ", ".join(f"{jobs} Lean jobs x{self.grants.count(jobs)}" for jobs in sorted(set(self.grants)))
                + (
                    f"; lowest available {self.lowest_available / GIB:.1f} GiB"
                    if self.lowest_available is not None
                    else ""
                )
                + (f", highest pressure {self.highest_pressure:.1f}%" if self.highest_pressure is not None else "")
                + (f"; widened while building to {', '.join(map(str, self.widened))}" if self.widened else "")
                + (f"; fell back: {'; then '.join(self.fallen)}" if self.fallen else "")
                + (f"; widened again after calm x{self.recovered}" if self.recovered else "")
            )
        if self.active:
            # The task's builds have ended with it (the stream build is stopped, every command waited for).
            try:
                with allocation(self.root):
                    _write_json(self._stem().with_suffix(".json"), _idle())
            except OSError as error:
                _say(f"cannot mark this worker idle: {error}")
            with contextlib.suppress(OSError):
                shutil.rmtree(self.slots)
            self.active = False

    def _publish(self) -> None:
        base = self.base or 0
        _write_json(
            self._stem().with_suffix(".json"),
            {
                "task_id": str(getattr(self.task, "task_id", "")),
                "critical": self.critical,
                # A critical task that has not started a build yet holds the cap, which its agent's
                # builds may use: a known figure leaves another critical task's boost in place (`_resize`).
                "jobs": (self.jobs or (base if self.critical else 0)) + self.helpers,
                "boosted": self.critical and self.jobs > base,
                # A critical task whose running build may still widen (`check`): the others narrow
                # beside it as beside a boost, so the room it needs is there (`grant`).
                "widen": self.critical and self.started and self.fallback is None,
                "base": self.base,
                "updated": time.time(),
            },
        )

    def _decide(self) -> int:
        """The grant (`grant`) under the allocation lock. Boosting off, a fallback or unreadable memory
        stop new boosts only; another task still honours a boost whose compilers may be running."""
        base = self.base or 0
        critical_jobs, host_jobs = settings(self.task)
        if self.critical and (
            critical_jobs <= base
            or host_jobs <= 0
            or self.fallback is not None
            or fallback_active(self.root) is not None
        ):
            return base
        sample = memory_sample() if self.critical else {}
        jobs = grant(
            base,
            self.critical,
            critical_jobs,
            host_jobs - self.helpers if self.critical else host_jobs,  # its own helpers' share
            others(self.root, self.pid),
            boost_allowed(sample) if self.critical else True,
        )
        if self.critical and jobs > base:
            # As wide as the memory there is pays for; the watch widens it later (`_resize`).
            jobs = boost_jobs(sample, base, jobs)
        if self.critical and jobs <= base:
            _say(
                f"critical task builds at {jobs} Lean jobs: {_describe(sample)}, {len(others(self.root, self.pid))} other worker lease(s)"
            )
        return jobs

    def grant(self) -> int:
        """The Lean jobs of a build this task starts now at the per-build cap: decided and published
        under the host's allocation lock. A boost needs its slots and its published reservation; when
        either cannot be written the build gets the cap."""
        base = self.base or 0
        if not self.active or not base:
            return base
        with self._lock:
            try:
                with allocation(self.root):
                    jobs = self._decide()
                    previous, previous_limit, started = self.jobs, self.limit, self.started
                    # Slots for the whole pool (`build_env`), so a boost granted narrower can still widen.
                    # The limit is this grant's, lower than an earlier build's if memory now pays for less:
                    # lowering it narrows a build still running as well, which is always safe.
                    if jobs > base and not self._slots(max(jobs, settings(self.task)[0]), jobs, exact=True):
                        jobs = base
                    self.jobs = max(self.jobs, jobs)
                    self.started = True
                    try:
                        self._publish()
                        if jobs > base and self.boosted_at is None:
                            self.boosted_at = time.monotonic()  # the sustained-pressure window starts here
                    except OSError as error:
                        _say(f"cannot publish this task's reservation: {error}")
                        self.jobs, self.started = previous, started
                        if jobs > base:
                            self._narrow(base if previous_limit is None else previous_limit)
                        jobs = min(jobs, base)
            except OSError as error:
                # Only serial capacity already reserved is reused. Without any, this build is unseen: give
                # the lease up, so a running boost narrows (`check`) and no new one starts.
                _say(f"no allocation lock: {error}")
                jobs = min(base, self.jobs) if self.jobs else base
                if not self.jobs:
                    unregister(self.root)
            self.grants.append(jobs)
            return jobs

    def plan_lookahead(self, per_build: int, budget: int, split) -> tuple[int, int]:
        """A rebase task's lookahead plan, decided with its serial build's grant and reserved in one
        allocation: ``split(per_build, budget)`` gives ``(helpers, jobs)``; a narrowed serial grant
        shrinks the budget in proportion. When the reservation cannot be published: one helper at one
        job."""
        with self._lock:
            try:
                with allocation(self.root):
                    granted = per_build if self.critical else min(per_build, self._decide())
                    if granted < per_build:
                        # Beside a boost: the serial build and the helpers together within what the
                        # others' reservations leave (at least the serial grant and one helper job).
                        critical_jobs, host_jobs = settings(self.task)
                        leases = others(self.root, self.pid)
                        held = [committed(lease, per_build, critical_jobs, host_jobs) for lease in leases]
                        host_jobs = host_jobs if host_jobs > 0 else per_build * (OTHER_WORKERS + 1)
                        unknown = any(lease.get("jobs") is None for lease in leases)
                        left = 0 if unknown else host_jobs - sum(held)
                        budget = max(granted + 1, min(budget * granted // per_build, left))
                    helpers, jobs = split(granted, budget)
                    previous = self.jobs, self.helpers
                    self.jobs = max(self.jobs, granted)
                    self.helpers = max(self.helpers, helpers * jobs)
                    try:
                        self._publish()
                    except OSError:
                        self.jobs, self.helpers = previous
                        raise
                    return helpers, jobs
            except OSError as error:
                _say(f"cannot reserve the lookahead helpers' Lean jobs: {error}")
                return 1, 1

    def _slots(self, jobs: int, limit: int | None = None, *, exact: bool = False) -> bool:
        """Create the slot files up to ``jobs`` and raise the limit to ``limit`` (default ``jobs``), or
        with ``exact`` set it to ``limit``; False when they cannot be made."""
        try:
            self.slots.mkdir(parents=True, exist_ok=True)
            for index in range(jobs):
                (self.slots / f"{SLOT_PREFIX}{index}").touch()
            limit = jobs if limit is None else limit
            limit = limit if exact else max(self.limit or 0, limit)
            _write_json_text(self.slots / LIMIT_FILE, str(limit))
            self.limit = limit
            return True
        except OSError as error:
            _say(f"cannot make the build's Lean slots: {error}")
            return False

    def build_env(self, jobs: int) -> dict[str, str]:
        """``LEAN_NUM_THREADS`` and, for a boosted build, the wrapper's slot variables."""
        if jobs != self.base:
            # Capped below the per-build cap already (a lookahead helper's share): never raised.
            return {"LEAN_NUM_THREADS": str(jobs if self.critical else min(jobs, self.grant()))}
        granted = self.grant()
        pool = max(granted, settings(self.task)[0]) if granted > jobs else self._widenable()
        if not pool:
            return {"LEAN_NUM_THREADS": str(granted)}
        self.pool = max(self.pool, pool)
        return {
            "LEAN_NUM_THREADS": str(pool),
            SLOTS_VARIABLE: str(self.slots),
            PROCESS_THREADS_VARIABLE: str(self.base),
        }

    def _widenable(self) -> int:
        """For a critical task's build refused a boost (memory, the others' reservations, a
        fallback record): a Lake pool of ``critical_jobs`` behind a slot limit at the cap, so the watch
        can widen it while it runs once memory and the budget allow (`check`) rather than leave the
        whole build at the cap. A build started while this task is fallen back is widenable too: it
        stays at the cap until the fallback ends (`_recover`). 0, a plain build at the cap, when
        boosting is off, its reservation could not be published, a boosted build's limit is above the
        cap (its slots are shared) or the slots cannot be made."""
        base = self.base or 0
        with self._lock:
            critical_jobs, host_jobs = settings(self.task)
            if (
                not self.critical
                or critical_jobs <= base
                or host_jobs <= 0
                or self.jobs < base  # its reservation at the cap is not published
                or (self.limit or 0) > base
            ):
                return 0
            return critical_jobs if self._slots(critical_jobs, base) else 0

    def _narrow(self, limit: int) -> None:
        """Lower the boosted builds' slot limit; the reservation stays (the class docstring)."""
        if self.limit is None or limit >= self.limit:
            return
        try:
            _write_json_text(self.slots / LIMIT_FILE, str(limit))
            self.limit = limit
        except OSError as error:
            _say(f"cannot narrow the build to {limit} Lean jobs: {error}")

    def _latch(self, reason: str | None = None, sample: dict | None = None) -> None:
        """Record the memory fallback (``FALLBACK_FILE``) until ``FALLBACK_SECONDS`` from now: the first
        time for ``reason``, then renewed with the latest pressured ``sample``. Without a sample: write
        the record as it stands (a retry of a failed write)."""
        self.fallback["latch"] = True
        if self.latch is None:
            self.latch = {
                "reason": reason,
                "task_id": str(getattr(self.task, "task_id", "")),
                "at": time.time(),
                "until": time.time() + FALLBACK_SECONDS,
                "sample": sample,
            }
        elif sample is not None:
            self.latch.update(until=time.time() + FALLBACK_SECONDS, sample=sample)
        try:
            _write_json(self.root / FALLBACK_FILE, self.latch)
            self.latch_written = True
        except OSError as error:
            self.latch_written = False
            _say(f"cannot record the memory fallback for the other workers: {error}")

    def fall_back(self, reason: str, sample: dict, *, latch: bool = True) -> None:
        """Narrow this task's running and later builds to the per-build cap, and with ``latch`` the later
        critical tasks' until ``FALLBACK_SECONDS`` after memory was last pressured (`check`)."""
        with self._lock:
            first = self.fallback is None
            self.fallback = {"reason": reason, "at": time.time(), "latch": False, **{k: sample.get(k) for k in sample}}
            self.unsettled_at = time.monotonic()
            if first:
                self.fallen.append(reason)
            self._narrow(self.base)
            if latch:
                self._latch(reason, sample)
            if first:
                # The lease is to stop saying ``widen`` (the next `check`, never waiting for the host
                # lock here), so the others' new builds take what is left.
                self.fallback_published = False
        if first:
            _say(f"task {getattr(self.task, 'task_id', '?')}: back to {self.base} Lean jobs a build: {reason}")

    def _recover(self) -> bool:
        """End this task's fallback after the calm `check` waits for (the caller holds ``_lock``): its
        running build is then an unwidened one again (`check`), and widens (`_resize`) and its later
        builds boost (`_decide`) as a refused one's would, watched as before. The old boost's
        compilers have long finished, so its pressure window starts again with the next boost. The
        lease says ``widen`` again, so the others' new builds narrow beside it. False, and still
        fallen back, when that cannot be published (the next calm sample tries again)."""
        saved = self.fallback, self.latch, self.latch_written
        self.fallback, self.latch, self.latch_written = None, None, False
        try:
            with allocation(self.root):
                self._publish()
        except OSError as error:
            self.fallback, self.latch, self.latch_written = saved
            _say(f"cannot publish this task's reservation: {error}")
            return False
        self.recovered += 1
        self.boosted_at = None
        self.pressured = 0
        return True

    def check(self, sample: dict | None = None) -> None:
        """One watch step: fall back when memory is tight or unreadable or the setting is now off, and
        narrow to a lowered setting or budget."""
        sampled_at = time.monotonic()
        sample = memory_sample() if sample is None else sample
        if sample.get("available") is not None:
            self.lowest_available = min(self.lowest_available or sample["available"], sample["available"])
        if sample.get("pressure10") is not None:
            self.highest_pressure = max(self.highest_pressure or 0.0, sample["pressure10"])
        self.unread = self.unread + 1 if sample.get("available") is None or sample.get("pressure10") is None else 0
        with self._lock:
            # Only samples taken since the first boost began count towards a streak.
            counts = self.boosted_at is not None and sampled_at >= self.boosted_at
            self.pressured = self.pressured + 1 if counts and pressured(sample) else 0
        if self.limit is None:
            return
        base = self.base or 0
        if self.boosted_at is None and self.limit <= base and self.fallback is None:
            # A widenable build not widened yet (`build_env`), or one whose fallback ended
            # (`_recover`): no boost to fall back from. It widens once a boost could start
            # (`boost_allowed`, no fallback record) and the budget has room.
            critical_jobs, host_jobs = settings(self.task)
            if (
                self.fallback is None
                and critical_jobs > base
                and host_jobs > 0
                and tight(sample) is None
                and boost_allowed(sample)
            ):
                self._resize(sample, critical_jobs, host_jobs)
            return
        reason = tight(sample)
        if reason is None and self.pressured >= FALLBACK_SAMPLES:
            reason = (
                f"memory pressure at least {FALLBACK_PRESSURE:.0f}% over 10 s in {self.pressured} samples "
                f"in a row (now {sample['pressure10']:.1f}%)"
            )
        if self.fallback is not None:
            with self._lock:
                self._narrow(self.base)  # again, when the first write failed
                if not self.fallback.get("latch"):
                    if reason is not None:  # tight memory after another fallback: latch it all the same
                        self._latch(reason, sample)
                elif reason is not None or self.pressured:
                    # Still pressured: the later prepares stay at the cap until it has been low a while.
                    self._latch(sample=sample)
                elif not self.latch_written:
                    self._latch()
                if not self.fallback_published:
                    try:
                        with allocation(self.root):
                            self._publish()
                        self.fallback_published = True
                    except OSError as error:
                        _say(f"cannot publish this task's reservation: {error}")
                calm = reason is None and not self.pressured and not pressured(sample) and not self.unread
                if not calm:
                    self.unsettled_at = sampled_at
                critical_jobs, host_jobs = settings(self.task)
                recover = (
                    calm
                    and self.limit <= (self.base or 0)  # the narrowing has been written
                    and critical_jobs > (self.base or 0)
                    and host_jobs > 0
                    and sampled_at - self.unsettled_at >= FALLBACK_SECONDS
                    and (self.latch is None or self.latch["until"] <= time.time())
                    and fallback_active(self.root) is None
                )
                if recover:
                    recover = self._recover()
            if recover:
                _say(
                    f"task {getattr(self.task, 'task_id', '?')}: memory calm for {FALLBACK_SECONDS // 60} min "
                    f"after its fallback, may widen again: {_describe(sample)}"
                )
            return
        if reason is not None:
            self.fall_back(reason, sample)
            return
        if self.unread >= UNREAD_SAMPLES:
            self.fall_back("memory figures unreadable", sample, latch=False)
            return
        critical_jobs, host_jobs = settings(self.task)
        if critical_jobs <= base or host_jobs <= 0:
            self.fall_back("critical_lean_jobs is off", sample, latch=False)
            return
        if self.pressured:
            return  # a streak to confirm: no wider than now, without the host lock; the next sample decides
        self._resize(sample, critical_jobs, host_jobs)

    def _resize(self, sample: dict, critical_jobs: int, host_jobs: int) -> None:
        """Narrow the running builds to what the others' reservations leave of the budget, or widen
        them towards it (within their Lake pool) when a boost could start now: memory allows, no
        fallback record, no other boost."""
        base = self.base or 0
        with self._lock:
            try:
                with allocation(self.root):
                    # A renewal may have changed the settings while the lock was awaited.
                    critical_jobs, host_jobs = settings(self.task)
                    if critical_jobs <= base or host_jobs <= 0:
                        return
                    leases = others(self.root, self.pid)
                    held = [lease.get("jobs") for lease in leases]
                    if any(jobs is None for jobs in held) or len(held) < OTHER_WORKERS:
                        # The others' reservations are unknown, or a worker gave its lease up and builds
                        # unseen: no wider than the cap.
                        self._narrow(base)
                        return
                    target = min(critical_jobs, max(base, host_jobs - self.helpers - sum(held)))
                    if target <= self.limit:
                        self._narrow(target)
                        return
                    target = min(target, self.pool)
                    if (
                        target <= self.limit
                        or self.fallback is not None
                        or fallback_active(self.root) is not None
                        or any(boosted(lease, base) for lease in leases)
                    ):
                        return
                    # Memory as it is now, not as it was before the lock was awaited, and no wider than
                    # it pays for (`boost_jobs`).
                    sample = memory_sample()
                    if tight(sample) is not None:
                        return
                    target = boost_jobs(sample, base, target)
                    if target <= self.limit:
                        return
                    previous = self.jobs
                    self.jobs = max(self.jobs, target)
                    try:
                        self._publish()
                    except OSError as error:
                        self.jobs = previous
                        _say(f"cannot publish this task's reservation: {error}")
                        return
                    if not self._slots(target):
                        # Nothing ran at the wider limit, so the reservation can shrink back.
                        self.jobs = previous
                        with contextlib.suppress(OSError):
                            self._publish()
                        return
                    if self.boosted_at is None:
                        self.boosted_at = time.monotonic()  # the sustained-pressure window starts here
                    self.widened.append(target)
            except OSError as error:
                _say(f"no allocation lock for the watch: {error}")
                self._narrow(base)
                return
        _say(
            f"task {getattr(self.task, 'task_id', '?')}: running build widened to {target} Lean jobs: {_describe(sample)}"
        )

    def _watch(self) -> None:
        while not self._stop.wait(WATCH_SECONDS):
            try:
                self.check()
            except Exception as error:  # the watch must not end the task
                _say(f"memory watch failed: {error}")


def _write_json_text(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(text + "\n")
    os.replace(temporary, path)


def active() -> Lease | None:
    with _LOCK:
        return _ACTIVE


def build_env(jobs: int, *, boost: bool = True) -> dict[str, str]:
    """The cap's variables for a command capped at ``jobs`` Lean jobs, through this process's lease;
    only a ``boost`` command (a ``lake build``) of a critical task is widened."""
    lease = active()
    if lease is None or not lease.active:
        return {"LEAN_NUM_THREADS": str(jobs)}
    if not boost and lease.critical:
        return {"LEAN_NUM_THREADS": str(min(jobs, lease.base or jobs))}
    return lease.build_env(jobs)


def plan_lookahead(per_build: int, budget: int, split) -> tuple[int, int]:
    """``split(per_build, budget)``, through this process's lease when it has one (``Lease.plan_lookahead``)."""
    lease = active()
    if lease is None or not lease.active or per_build != lease.base:
        return split(per_build, budget)
    return lease.plan_lookahead(per_build, budget, split)


def child_env(env: dict) -> dict:
    """``env`` for a child process that runs this task's agents (``repair_parallel``'s group runners):
    the task's narrower share as its Lean job cap, since the child holds no lease of its own."""
    from tauceti_queue import repair_sandbox

    jobs = repair_sandbox.lean_jobs(env)
    share = agent_jobs(jobs)
    if jobs is None or share is None or share >= jobs:
        return env
    return {**env, repair_sandbox.LEAN_JOBS_VARIABLE: str(share)}


def agent_jobs(jobs: int | None) -> int | None:
    """The cap for the agent's own builds: this task's grant, never above the per-build cap (the
    agent's shims run outside this process, so they cannot take part in a boost's slot limit)."""
    lease = active()
    if jobs is None or lease is None or not lease.active:
        return jobs
    return min(jobs, lease.base or jobs) if lease.critical else min(jobs, lease.grant())
