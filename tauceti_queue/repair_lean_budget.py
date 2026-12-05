"""The host-wide Lean job budget of the repair workers (decision 330, option A; decision 231, option C).

Every repair build is capped at ``repair_sandbox.lean_jobs`` Lean jobs (16 on tauchonki2), because
three 16-job builds beside staging got oomd-killed on 2 Dec. The preparation of the next head's
pre-rebased chain (``repair_task.pre_rebased``) is the queue's long pole, and about two thirds of it
is its whole-library build. This module lets that one build run wider while the other workers' builds
run narrower, so the host's total stays within the same budget:

- The controller's runtime settings ``critical_lean_jobs`` (default 32; 0 turns all of this off) and
  ``repair_lean_job_budget`` (default 48, today's three builds at 16) reach the worker in the claim's
  ``extra.lean_budget`` and in every renewal (``TaskClient.renew``), so an operator's change applies
  within one renewal interval, without a deploy. A controller that sends neither leaves the budget off.
- Each worker registers the task it runs in a lease directory shared by the host's workers
  (``lean-jobs`` beside the task roots, as the heavy-check lock): ``worker-<pid>.json`` says whether the
  task is the critical prepare and the most Lean jobs its builds were granted, and ``worker-<pid>.lock``
  holds this process's flock, so a killed worker's lease counts as gone.
- At each build start (``repair_sandbox.jobs_env``) a build at the per-build cap is granted:
  for the critical prepare, ``critical_lean_jobs`` less what the other leases hold beyond the budget,
  never below the per-build cap; for any other task while a critical prepare holds more than the cap,
  an equal share of what the critical one leaves (``OTHER_WORKERS``), at least ``MIN_SHARE`` and at most
  the per-build cap. A build already capped lower (a lookahead helper's share) is never raised.
- Memory is watched. A boost starts only with ``BOOST_MIN_AVAILABLE`` of host memory available and
  the cgroups' memory pressure low. While the critical prepare holds a lease, a thread samples memory
  every ``WATCH_SECONDS``: when memory is tight (``FALLBACK_MIN_AVAILABLE``, ``FALLBACK_PRESSURE``; oomd
  kills at 80% pressure for 30 s) or the setting is turned off, the running boosted build falls back
  to the per-build cap at once, through its slot limit (below), and a tight sample writes
  ``fallback.json``, which keeps every worker's builds at the per-build cap for ``FALLBACK_SECONDS``.
- A boosted build's own Lean processes stay as today's: each gets the per-build cap as its thread
  count, and the compiler wrapper (``scripts/tauceti-lean``) holds one of the lease's slot files'
  flocks while Lean runs, taking only slots below the number in the slot directory's ``limit``. Lake
  runs at most that many Lean processes for the build, and lowering ``limit`` narrows a running
  build as its current modules finish.

Anything unreadable (no lease directory, a broken file, no memory figures) gives the per-build cap,
today's behaviour.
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
# The other repair workers on the host, which share what the critical prepare leaves: tauchonki2
# runs three (repair, repair@2, repair@3).
OTHER_WORKERS = 2
MIN_SHARE = 4
# A boost starts only with this much host memory available (about 1 GB a Lean job: the 16 extra jobs
# of a 32-job build, and as much again of headroom), and the highest "full" memory pressure of this
# worker's cgroups (its unit, the repair slice and their ancestors) below this over the last minute.
BOOST_MIN_AVAILABLE = 32 * GIB
BOOST_MAX_PRESSURE = 10.0
# Memory is tight below this much available, or at this "full" pressure over 10 s in any of the
# cgroups; systemd-oomd kills a repair unit at 80% for 30 s.
FALLBACK_MIN_AVAILABLE = 8 * GIB
FALLBACK_PRESSURE = 40.0
FALLBACK_SECONDS = 3 * 3600
WATCH_SECONDS = 10.0

_LOCK = threading.Lock()
_ACTIVE: Lease | None = None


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


def memory_sample() -> dict:
    """Host memory available (``MemAvailable``) and the highest ``full`` memory pressure (avg10 and
    avg60, percent) among this process's cgroup and its ancestors. A figure that cannot be read is None."""
    sample: dict = {"available": None, "pressure10": None, "pressure60": None}
    with contextlib.suppress(OSError, ValueError, IndexError):
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                sample["available"] = int(line.split()[1]) * 1024
    with contextlib.suppress(OSError, ValueError):
        relative = next(
            (line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::")), None
        )
        root = Path("/sys/fs/cgroup")
        group = root / (relative or "").lstrip("/") if relative is not None else None
        while group is not None and group.is_relative_to(root) and group != root:
            with contextlib.suppress(OSError, ValueError, IndexError):
                for line in (group / "memory.pressure").read_text().splitlines():
                    if line.startswith("full "):
                        fields = dict(part.split("=", 1) for part in line.split()[1:])
                        for key, name in (("avg10", "pressure10"), ("avg60", "pressure60")):
                            value = float(fields[key])
                            sample[name] = value if sample[name] is None else max(sample[name], value)
            group = group.parent
    return sample


def boost_allowed(sample: dict) -> bool:
    """Enough memory to start a boosted build; False when a figure is missing."""
    return (
        sample.get("available") is not None
        and sample["available"] >= BOOST_MIN_AVAILABLE
        and sample.get("pressure60") is not None
        and sample["pressure60"] < BOOST_MAX_PRESSURE
        and (sample.get("pressure10") or 0.0) < FALLBACK_PRESSURE
    )


def tight(sample: dict) -> str | None:
    """Why memory is tight, or None. A missing figure is not evidence of pressure."""
    if sample.get("available") is not None and sample["available"] < FALLBACK_MIN_AVAILABLE:
        return f"{sample['available'] / GIB:.1f} GiB available (below {FALLBACK_MIN_AVAILABLE / GIB:.0f})"
    if sample.get("pressure10") is not None and sample["pressure10"] >= FALLBACK_PRESSURE:
        return f"memory pressure {sample['pressure10']:.1f}% over 10 s (at least {FALLBACK_PRESSURE:.0f})"
    return None


def _describe(sample: dict) -> str:
    available = "unknown" if sample.get("available") is None else f"{sample['available'] / GIB:.1f} GiB"
    return f"available {available}, pressure {sample.get('pressure10')}/{sample.get('pressure60')}"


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


def others(root: Path, own_pid: int | None = None) -> list[dict]:
    """The live leases of other worker processes. A lease whose lock nobody holds is a dead worker's and
    is removed; an unreadable live lease counts as a critical one holding ``None`` jobs (unknown)."""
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


def grant(base: int, critical: bool, critical_jobs: int, host_jobs: int, leases: list[dict], memory_ok: bool) -> int:
    """The Lean jobs of a new build at the per-build cap ``base``, given the other workers' ``leases``.

    Off (``critical_jobs`` at most ``base``, or no host budget): ``base``. The critical prepare gets
    ``critical_jobs`` when ``memory_ok`` and no other lease holds a boost, less what the others hold beyond
    ``host_jobs``, never below ``base``. Another task, while a critical lease holds more than ``base``
    (or has not said yet), gets ``(host_jobs - that) // OTHER_WORKERS``, no more than what the budget has
    left, at least ``MIN_SHARE`` and at most ``base``."""
    if critical_jobs <= base or host_jobs <= 0:
        return base
    held = [lease.get("jobs") for lease in leases]
    if critical:
        if not memory_ok or any(
            lease.get("critical") and (lease.get("jobs") is None or lease["jobs"] > base) for lease in leases
        ):
            return base
        if any(jobs is None for jobs in held):
            return base
        return min(critical_jobs, max(base, host_jobs - sum(held)))
    boosts = [
        critical_jobs if lease.get("jobs") is None else lease["jobs"]
        for lease in leases
        if lease.get("critical") and (lease.get("jobs") is None or lease["jobs"] > base)
    ]
    if not boosts:
        return base
    left = host_jobs - sum(critical_jobs if jobs is None else jobs for jobs in held)
    share = min((host_jobs - max(boosts)) // OTHER_WORKERS, left)
    return max(1, min(base, max(MIN_SHARE, share)))


class Lease:
    """One task's place in the host's budget, for the duration of ``with``. See the module docstring."""

    def __init__(self, task, base: int | None, root: Path | None, *, critical: bool, watch: bool = True):
        self.task = task
        self.base = base
        self.root = root
        self.critical = critical
        self.pid = os.getpid()
        self.jobs = 0  # the most Lean jobs granted to one of this task's builds
        self.limit: int | None = None  # the slot limit of its boosted builds
        self.fallback: dict | None = None
        self.grants: list[int] = []
        self.watch = watch and critical
        self.lowest_available: int | None = None
        self.highest_pressure: float | None = None
        self._descriptor: int | None = None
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
        if self.root is not None and self.base:
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                # Locked before it gets its name, so no other worker takes it for a dead one's.
                temporary = self.root / f".worker-{self.pid}.lock.tmp"
                self._descriptor = os.open(
                    temporary, os.O_CREAT | os.O_TRUNC | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
                )
                fcntl.flock(self._descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._publish()
                os.replace(temporary, self._stem().with_suffix(".lock"))
            except OSError as error:
                _say(f"no host-wide Lean job budget for this task: {error}")
                self._close()
        with _LOCK:
            _ACTIVE = self
        if self._descriptor is not None and self.watch:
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
                + (f"; fell back: {self.fallback['reason']}" if self.fallback else "")
            )
        if self._descriptor is not None:
            for path in (self._stem().with_suffix(".json"), self._stem().with_suffix(".lock")):
                with contextlib.suppress(OSError):
                    path.unlink()
            with contextlib.suppress(OSError):
                shutil.rmtree(self.slots)
        self._close()

    def _close(self) -> None:
        if self._descriptor is not None:
            with contextlib.suppress(OSError):
                os.close(self._descriptor)
            self._descriptor = None

    @property
    def active(self) -> bool:
        return self._descriptor is not None

    def _publish(self) -> None:
        _write_json(
            self._stem().with_suffix(".json"),
            {
                "task_id": str(getattr(self.task, "task_id", "")),
                "critical": self.critical,
                # A critical prepare that has not started a build yet: None, which the others read as a
                # boost to come (`grant`).
                "jobs": None if self.critical and not self.jobs else self.jobs,
                "base": self.base,
                "updated": time.time(),
            },
        )

    def grant(self) -> int:
        """The Lean jobs of a build this task starts now at the per-build cap, recorded in the lease."""
        base = self.base or 0
        if not self.active or not base:
            return base
        critical_jobs, host_jobs = settings(self.task)
        with self._lock:
            if critical_jobs <= base or host_jobs <= 0:
                jobs = base
            elif self.fallback is not None or fallback_active(self.root) is not None:
                jobs = base
            else:
                sample = memory_sample() if self.critical else {}
                jobs = grant(
                    base,
                    self.critical,
                    critical_jobs,
                    host_jobs,
                    others(self.root, self.pid),
                    boost_allowed(sample) if self.critical else True,
                )
                if self.critical and jobs <= base and critical_jobs > base:
                    _say(f"critical prepare builds at {jobs} Lean jobs: {_describe(sample)}")
            if jobs > base and not self._slots(jobs):
                jobs = base
            self.jobs = max(self.jobs, jobs)
            self.grants.append(jobs)
            with contextlib.suppress(OSError):
                self._publish()
            return jobs

    def _slots(self, jobs: int) -> bool:
        """Create the slot files up to ``jobs`` and set the limit; False when they cannot be made."""
        try:
            self.slots.mkdir(parents=True, exist_ok=True)
            for index in range(jobs):
                (self.slots / f"{SLOT_PREFIX}{index}").touch()
            self.limit = max(self.limit or 0, jobs)
            _write_json_text(self.slots / LIMIT_FILE, str(self.limit))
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
        if granted <= jobs:
            return {"LEAN_NUM_THREADS": str(granted)}
        return {
            "LEAN_NUM_THREADS": str(granted),
            SLOTS_VARIABLE: str(self.slots),
            PROCESS_THREADS_VARIABLE: str(self.base),
        }

    def fall_back(self, reason: str, sample: dict, *, latch: bool = True) -> None:
        """Narrow this task's running and later builds to the per-build cap, and with ``latch`` every
        worker's for ``FALLBACK_SECONDS``."""
        with self._lock:
            first = self.fallback is None
            self.fallback = {"reason": reason, "at": time.time(), **{k: sample.get(k) for k in sample}}
            if self.limit is not None and self.limit != self.base:
                self.limit = self.base
                with contextlib.suppress(OSError):
                    _write_json_text(self.slots / LIMIT_FILE, str(self.base))
            self.jobs = min(self.jobs, self.base or self.jobs)
            with contextlib.suppress(OSError):
                self._publish()
            if latch:
                with contextlib.suppress(OSError):
                    _write_json(
                        self.root / FALLBACK_FILE,
                        {
                            "reason": reason,
                            "task_id": str(getattr(self.task, "task_id", "")),
                            "at": time.time(),
                            "until": time.time() + FALLBACK_SECONDS,
                            "sample": sample,
                        },
                    )
        if first:
            _say(f"task {getattr(self.task, 'task_id', '?')}: back to {self.base} Lean jobs a build: {reason}")

    def check(self, sample: dict | None = None) -> None:
        """One watch step: fall back when memory is tight or the setting is now off."""
        sample = memory_sample() if sample is None else sample
        if sample.get("available") is not None:
            self.lowest_available = min(self.lowest_available or sample["available"], sample["available"])
        if sample.get("pressure10") is not None:
            self.highest_pressure = max(self.highest_pressure or 0.0, sample["pressure10"])
        if self.fallback is not None or self.limit is None:
            return
        reason = tight(sample)
        if reason is not None:
            self.fall_back(reason, sample)
            return
        critical_jobs, host_jobs = settings(self.task)
        if critical_jobs <= (self.base or 0) or host_jobs <= 0:
            self.fall_back("critical_lean_jobs is off", sample, latch=False)
        elif critical_jobs < self.limit:
            with self._lock:
                self.limit = critical_jobs
                with contextlib.suppress(OSError):
                    _write_json_text(self.slots / LIMIT_FILE, str(critical_jobs))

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


def build_env(jobs: int) -> dict[str, str]:
    """The cap's variables for a build capped at ``jobs`` Lean jobs, through this process's lease."""
    lease = active()
    if lease is None or not lease.active:
        return {"LEAN_NUM_THREADS": str(jobs)}
    return lease.build_env(jobs)


def agent_jobs(jobs: int | None) -> int | None:
    """The cap for the agent's own builds: this task's grant, never above the per-build cap (the
    agent's shims run outside this process, so they cannot take part in a boost's slot limit)."""
    lease = active()
    if jobs is None or lease is None or not lease.active:
        return jobs
    return min(jobs, lease.base or jobs) if lease.critical else min(jobs, lease.grant())
