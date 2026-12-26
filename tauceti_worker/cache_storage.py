"""Local cache headroom policy. Slow inventory/GC is never part of status or a paid round."""

from __future__ import annotations

import contextlib
import math
import os
import shutil
import stat
import time
from pathlib import Path

from . import expanded_cache
from .runtime_status import atomic_json, read_json

LOW = 0.15
TARGET = 0.20
CRITICAL = 0.05
MIN_PRIVATE_RECLAIM = 256 * 1024**2
# The full inventory stats every file of the pool and of every worker's build trees (tens of
# millions on a fleet host), which keeps that much filesystem metadata cached, so the kernel
# reports the memory as unavailable. Collections in between reuse the last complete inventory,
# grown by the device's own growth since, and do a full one at once when free space nears the
# target or that estimate reaches the cap.
INVENTORY_INTERVAL = 12 * 3600
# A full inventory that itself finds the caches over their cap is repeated for the cap alone only
# this often. Where workers' own build trees hold most of the bytes, deletion cannot get under the
# cap, so a walk every run (every 20 minutes on a busy host) only confirms it again while keeping
# the metadata of every walked name cached (tauchonki, December 2026: about 150M names per walk).
# Free space nearing the target still takes a full inventory at once.
CAP_INVENTORY_INTERVAL = 6 * 3600
INVENTORY_PRESSURE_CHECK = 30  # seconds between free-space checks during a walk that may use the whole run
INVENTORY_RETRY = 3600  # after a full inventory that did not finish within its run's deadline
# Urgent collection keeps the entries reused within this long of the pool's most recent reuse (one
# build's working set) unless free space is critically short (`collect`).
WORKING_SET = 6 * 3600
# Reuses this recent may be a hydration still under way: the working set also keeps the build last
# reused before them, which that hydration may be about to reuse too.
WORKING_SET_SETTLED = 3600


def _hours(name, default):
    """Seconds from an hours setting in the environment; ``default`` when unset or invalid."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw) * 3600
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        from .config import log

        log(f"cache storage: ignoring {name}={raw!r}; it must be a non-negative number of hours")
        return default
    return value


def inventory_interval():
    """Seconds between full inventories (``TAUCETI_CACHE_INVENTORY_HOURS``, default 12)."""
    return _hours("TAUCETI_CACHE_INVENTORY_HOURS", INVENTORY_INTERVAL)


def cap_inventory_interval():
    """Seconds between full inventories the cap alone asks for once one has found it exceeded
    (``TAUCETI_CACHE_CAP_INVENTORY_HOURS``, default 6), never more than ``inventory_interval``."""
    return min(_hours("TAUCETI_CACHE_CAP_INVENTORY_HOURS", CAP_INVENTORY_INTERVAL), inventory_interval())


# On very large disks the collector's reserves grow with the disk, above their fixed ceilings: a
# 60 GiB reserve on a 3.5 TiB host let free space fall below that host's 60 GiB health alarm before
# any reclamation began (chungus2, decision 411). Disks under 1.6 TiB keep the fixed ceilings.
LARGE_DISK_SHARE = {LOW: 0.025, TARGET: 0.03}


def headroom(total, fraction, *, scaled=True):
    """Percentage thresholds on small disks, bounded free-byte reserves on fleet disks.

    LOW (collection starts) and TARGET (collection stops) grow on very large disks
    (``LARGE_DISK_SHARE``). Admission's critical latch and the workers' emergency band pass
    ``scaled=False``: they keep the fixed 20 and 40 GiB, so a large host recovers from critical
    headroom as soon as before. So does the free-space trigger for a full inventory: on a large
    host a walk costs tens of millions of names, and collection between full inventories
    reuses the last one."""
    ceiling = {CRITICAL: 20, LOW: 40, TARGET: 60}[fraction] * 1024**3
    if scaled:
        ceiling = max(ceiling, int(total * LARGE_DISK_SHARE.get(fraction, 0)))
    return min(int(total * fraction), ceiling)


# The free space the shared build cache keeps on its filesystem, whatever its size limit. Between
# hourly collections the pool grew by 20 to 30 GiB on a shared 3.5 TiB disk that often had only 60
# to 120 GiB free (chungus2, December 2026). A fixed size, not a share of the disk: 5% of that
# disk (about 175 GiB) is above the free space it normally has, so nearly every round would prune.
FREE_FLOOR_GIB = 100
FLOOR_PRUNE_SECONDS = 60  # one prune where a build enters the cache
FLOOR_PRUNE_SPACING = 120  # between prunes on one host
FLOOR_CHECK_SECONDS = 1.0  # between a prune's free-space checks


def free_floor(total):
    """Free bytes the build cache keeps on a filesystem of ``total`` bytes: below them, collection
    is urgent and a store into the cache prunes it (``keep_floor``).

    ``TAUCETI_CACHE_FREE_FLOOR_GIB`` sets it for a host (0 turns it off). The default, 100 GiB,
    never exceeds the low-water share (15%) of a small disk, where collection starts anyway."""
    default = min(FREE_FLOOR_GIB * 1024**3, int(total * LOW))
    raw = os.environ.get("TAUCETI_CACHE_FREE_FLOOR_GIB")
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw) * 1024**3
    except ValueError:
        value = math.nan
    if not math.isfinite(value) or value < 0:
        from .config import log

        log(f"cache storage: ignoring TAUCETI_CACHE_FREE_FLOOR_GIB={raw!r}; it must be a non-negative number of GiB")
        return default
    return int(value)


def restored(usage, floor):
    """Free space at which pressure collection of the pool stops: with a floor, the floor (or the
    fixed target, or where pressure starts, if higher); without one, the usual target. Not the
    scaled target of a very large disk above its floor: on chungus2 that is 115 GB against a
    107 GB floor, and a run that could not get back over it deleted every entry (ref 571)."""
    if not floor:
        return headroom(usage.total, TARGET)
    return max(headroom(usage.total, TARGET, scaled=False), headroom(usage.total, LOW), floor)


def _gib(value):
    return f"{value / 1024**3:.1f} GiB"


def keep_floor(pool=None, *, prune=True, stop=None, seconds=FLOOR_PRUNE_SECONDS):
    """Called where builds enter the shared cache: keep its filesystem's free space above the floor.

    Above the floor this is one statvfs. Below it, the collector is asked to run (it collects urgently
    there), and with ``prune`` this process also evicts, for at most ``seconds`` (and only until
    ``stop()``), canonical objects that no checkout, private store or open file uses, as the
    collector's sweep does; names a checkout recorded at its last relink are kept. At most one prune
    runs per host per ``FLOOR_PRUNE_SPACING``. Never raises: the cache is maintenance, and a round
    must not wait on or fail because of it. Returns the prune's report, or None."""
    from .config import log

    try:
        return _keep_floor(pool, prune=prune, stop=stop, seconds=seconds)
    except Exception as error:  # noqa: BLE001 - maintenance; the collector and the next store retry
        log(f"build cache floor: deferred ({type(error).__name__}: {error})")
        return None


def _keep_floor(pool, *, prune, stop, seconds):
    from .canonical_store import store, sweep
    from .config import log
    from .retention import LIFETIME, locked, open_files, remove, request_cleanup

    pool = expanded_cache.root() if pool is None else Path(pool)
    if not (pool / "owner.json").is_file():
        return None
    try:
        initialize(pool)  # the collector's ownership checks: an owned directory, not a link
    except (OSError, ValueError) as error:
        log(f"build cache floor: not checked: {error}")
        return None
    usage = shutil.disk_usage(pool)
    floor = free_floor(usage.total)
    if usage.free >= floor:
        return None
    if stop is not None and stop():
        return None
    request_cleanup()
    directory = store(pool)
    if any(path.is_symlink() for path in (directory, directory / "objects", directory / "uses")):
        log(f"build cache floor: {directory} or its objects are links; no prune")
        return None
    if not prune or not (directory / "objects").is_dir():
        log(f"build cache floor: {_gib(usage.free)} free, under the {_gib(floor)} floor; collection requested")
        return None
    with contextlib.ExitStack() as held:
        try:
            held.callback(expanded_cache.lease(pool).close)
        except BlockingIOError:
            return None  # the pool is being released (`retention.release_pool`)
        except OSError as error:
            if not expanded_cache.lease_unavailable(error):
                return None
            # Otherwise a release cannot take it either.
        try:
            held.enter_context(locked(directory / "floor-prune.lock"))
        except BlockingIOError:
            return None  # another prune on this host is running
        marker = directory / "floor-prune.json"
        now = time.time()
        last = read_json(marker).get("at", 0)
        if isinstance(last, (int, float)) and not isinstance(last, bool) and 0 <= now - last < FLOOR_PRUNE_SPACING:
            return None
        atomic_json(marker, dict(at=now))
        started = time.monotonic()
        opened = open_files()
        if opened is None:
            # Without the open-file observation an evicted object could be one a process holds.
            log(
                f"build cache floor: {_gib(usage.free)} free, under the {_gib(floor)} floor; open files unknown, no prune"
            )
            return None
        report = dict(removed=[], protected=[], errors=[])
        checked = [started, False]

        def done():
            # Back above the floor: the rest is the collector's, at its own pace.
            if stop is not None and stop():
                return True
            if time.monotonic() - checked[0] >= FLOOR_CHECK_SECONDS:
                checked[0] = time.monotonic()
                checked[1] = shutil.disk_usage(pool).free >= floor
            return checked[1]

        freed = sweep(
            pool,
            report,
            urgent=False,
            now=now,
            lifetime=LIFETIME,
            remove=remove,
            reconcile_budget=0,
            opened=opened,
            deadline=started + seconds,
            stop=done,
            housekeeping=False,
        )
        after = shutil.disk_usage(pool).free
        summary = dict(
            at=now,
            free_before=usage.free,
            free_after=after,
            floor=floor,
            freed_bytes=freed,
            evicted_objects=report.get("evicted_objects", 0),
            seconds=round(time.monotonic() - started, 1),
        )
        report.update(summary)
        with contextlib.suppress(OSError):
            atomic_json(marker, summary)
        log(
            f"build cache floor: pruned {summary['evicted_objects']} unused objects, {_gib(freed)}, in "
            f"{summary['seconds']:.1f}s; free {_gib(usage.free)} -> {_gib(after)} (floor {_gib(floor)})"
            + (
                "; back above the floor"
                if after >= floor
                else "; stopped at its time limit"
                if report.get("deferred")
                else ""
            )
            + (f"; {report['errors_count']} errors" if report.get("errors_count") else "")
        )
        return report


def initialize(pool):
    """An explicit ownership record is required before collecting a shared directory."""
    if pool.is_symlink():
        raise ValueError(f"build cache must not be a symlink: {pool}")
    pool.mkdir(parents=True, exist_ok=True, mode=0o700)
    if pool.stat().st_uid != os.getuid():
        raise ValueError(f"build cache is not owned by this user: {pool}")
    marker = pool / "owner.json"
    if marker.exists():
        if read_json(marker) != dict(version=1, uid=os.getuid()):
            raise ValueError(f"unrecognized build cache owner: {pool}")
    else:
        if any(not path.name.startswith(".owner.json.") for path in pool.iterdir()):
            raise ValueError(f"refusing to adopt nonempty build cache: {pool}")
        # Competing first users may publish the identical record; the replacement is atomic.
        atomic_json(marker, dict(version=1, uid=os.getuid()))
    if pool.is_symlink() or pool.stat().st_uid != os.getuid():
        raise ValueError(f"build cache must be an owned directory, not a symlink: {pool}")


def ownership_problem(pool):
    """Why ``pool`` is not a build pool this user owns, or None; changes nothing, unlike
    `initialize`, which adopts an empty directory. `retention.release_pool` asks before anything."""
    pool = Path(os.path.abspath(pool))
    if os.path.realpath(pool) != str(pool):
        return f"the build pool {pool} is reached through a symlink"
    try:
        info = pool.lstat()
    except FileNotFoundError:
        return f"no build pool at {pool}"
    except OSError as error:
        return f"the build pool {pool}: {error}"
    if not stat.S_ISDIR(info.st_mode):
        return f"the build pool {pool} is not a directory"
    if info.st_uid != os.getuid():
        return f"the build pool {pool} is not owned by this user"
    marker = pool / "owner.json"
    if marker.is_symlink() or not marker.is_file():
        return f"the build pool {pool} has no ownership record"
    if read_json(marker) != dict(version=1, uid=os.getuid()):
        return f"the build pool {pool} has an unrecognized ownership record"
    from .canonical_store import NAMESPACE

    for name in ("entries", "artifacts", "archives", "locks", NAMESPACE, f"{NAMESPACE}/objects", f"{NAMESPACE}/meta"):
        if (pool / name).is_symlink():
            return f"the build pool's {name} is a symlink"
    return None


def legacy_lock(pool, name, *, dry=False):
    """The canonical object lock, exclusive and non-blocking, before deleting a pool copy."""
    from .canonical_store import object_lock, store

    if dry:
        return contextlib.nullcontext()
    return object_lock(store(pool), name, exclusive=True, blocking=False)


def roots(configs, pool):
    from .retention import cache_roots

    yield pool
    for cfg in configs:
        for path, _ in cache_roots(cfg):
            yield path
        for name in (".lake", "lake-packages", "build"):
            yield cfg.checkout / name
        yield cfg.checkout.with_name(cfg.checkout.name + ".lake-between-rounds")


class InventoryDeferred(Exception):
    """The run's deadline passed during the walk; nothing was decided from a partial inventory."""


INVENTORY_CHECK_EVERY = 4096  # entries between deadline checks: cheap, yet well under a second


class _Clock:
    """One deadline counter for a whole inventory, across every root it walks."""

    def __init__(self, deadline, abort=None):
        self.deadline, self.entries, self.abort = deadline, 0, abort
        self.names = 0  # directory entries the walk listed, for the report

    def check(self, *, now=False):
        self.entries += 1
        if (now or self.entries % INVENTORY_CHECK_EVERY == 0) and self.abort is not None and self.abort():
            raise InventoryDeferred("disk pressure")
        if (now or self.entries % INVENTORY_CHECK_EVERY == 0) and self.deadline is not None:
            if time.monotonic() >= self.deadline:
                raise InventoryDeferred("inventory deadline")


_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)


def _scan(root, clock):
    """Every non-directory, non-symlink entry under ``root`` with its lstat, never following links.

    One lstat per entry (scandir caches it). A directory is opened without following a final
    symbolic link and must still be the inode that was queued, so one swapped for a link meanwhile
    is skipped. A directory that cannot be opened or listed is skipped, as os.walk does; a failing
    stat of an entry other than a vanished one propagates rather than leave a silent gap."""
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(info.st_mode):
        return
    pending = [(str(root), info.st_dev, info.st_ino)]
    while pending:
        path, device, inode = pending.pop()
        try:
            descriptor = os.open(path, _DIRECTORY_FLAGS)
        except OSError:
            continue
        try:
            opened = os.fstat(descriptor)
            if (opened.st_dev, opened.st_ino) != (device, inode):
                continue  # replaced since it was queued
            try:
                entries = os.scandir(descriptor)
            except OSError:
                continue
            with entries:
                while True:
                    try:
                        entry = next(entries)
                    except StopIteration:
                        break
                    except OSError:
                        break  # an unreadable listing: skip the rest of it, as os.walk does
                    clock.names += 1
                    clock.check()
                    try:
                        found = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    if stat.S_ISLNK(found.st_mode):
                        continue
                    if stat.S_ISDIR(found.st_mode):
                        pending.append((os.path.join(path, entry.name), found.st_dev, found.st_ino))
                    else:
                        yield found
        finally:
            os.close(descriptor)


def _overlapping(roots):
    """Whether one name can be reached through two walked roots: a root repeated (by any
    spelling) or lying inside another."""
    resolved = [Path(os.path.realpath(root)) for root in roots]
    unique = set(resolved)
    return len(unique) < len(resolved) or any(parent in unique for root in unique for parent in root.parents)


def inventory(paths, *, protected=(), owners=None, details=None, private=None, deadline=None, abort=None, walked=None):
    """Allocated bytes, deduplicated by inode across both pool and private hard links.

    `named_bytes` counts every name, as `du --count-links` would: hard-linked files count once per
    link there, so it overstates what the disk holds. `managed_bytes` counts each inode once, and
    `unique_inodes` is how many inodes that is.

    Memory stays bounded by the hard-linked inodes: a file with one link has one name, so it is
    totalled at once and never remembered, unless the roots overlap and that name can be reached
    twice. ``details`` receives the remembered inodes as
    [bytes, names seen, links, protected, {owner: names}]. ``private`` receives, per
    (device, owner), the bytes of that owner's unprotected single-link files that were not
    remembered. Raises InventoryDeferred once ``deadline`` (time.monotonic) has passed, checked
    before, during and after the walk. ``walked`` receives ``names``: the entries listed, also when
    the walk is deferred."""
    seen, result = {}, {}
    owners = owners or {}
    clock = _Clock(deadline, abort)
    try:
        return _inventory(paths, protected, owners, details, private, clock, seen, result)
    finally:
        if walked is not None:
            walked["names"] = clock.names


def _inventory(paths, protected, owners, details, private, clock, seen, result):
    clock.check(now=True)
    roots = [root for root in paths if root.is_dir() and not root.is_symlink()]
    remember_all = _overlapping(roots)

    def row(device):
        return result.setdefault(
            device,
            dict(managed_bytes=0, externally_linked_bytes=0, protected_bytes=0, named_bytes=0, unique_inodes=0),
        )

    for root in roots:
        busy, owner = root in protected, owners.get(root)
        for info in _scan(root, clock):
            size = info.st_blocks * 512
            if info.st_nlink <= 1 and not remember_all:
                totals = row(info.st_dev)
                totals["managed_bytes"] += size
                totals["named_bytes"] += size
                totals["unique_inodes"] += 1
                if busy:
                    totals["protected_bytes"] += size
                elif owner is not None and private is not None:
                    key = info.st_dev, owner
                    private[key] = private.get(key, 0) + size
                continue
            key = info.st_dev, info.st_ino
            if key in seen:
                seen[key][1] += 1
                seen[key][3] = seen[key][3] or busy
            else:
                seen[key] = [size, 1, info.st_nlink, busy, {}]
            if owner is not None:
                labels = seen[key][4]
                labels[owner] = labels.get(owner, 0) + 1
    clock.check(now=True)
    for (device, _), (size, count, links, busy, _) in seen.items():
        clock.check()
        totals = row(device)
        totals["managed_bytes"] += size
        totals["named_bytes"] += size * count
        totals["unique_inodes"] += 1
        if busy:
            totals["protected_bytes"] += size
        if links > count:
            totals["externally_linked_bytes"] += size
    clock.check(now=True)  # nothing is decided on an inventory finished past the deadline
    if details is not None:
        details.update(seen)
    return result


def limits(path):
    usage = shutil.disk_usage(path)
    override = os.environ.get("TAUCETI_CACHE_MAX_GIB")
    cap = int(float(override) * 1024**3) if override else int(usage.total * 0.25)
    if cap <= 0:
        raise ValueError("TAUCETI_CACHE_MAX_GIB must be positive")
    return usage, cap


def admit(cfg):
    """Only a genuine critical disk threshold defers a new round; retries need no operator."""
    from .activity import root as activity_root
    from .config import AdmissionUnavailable

    checked = set()
    for location in (cfg.state, getattr(cfg, "checkout", cfg.state)):
        while not location.exists():
            location = location.parent
        device = location.stat().st_dev
        if device in checked:
            continue
        checked.add(device)
        usage = shutil.disk_usage(location)
        marker = activity_root() / f"critical-{location.stat().st_dev}.json"
        critical = usage.free < headroom(usage.total, CRITICAL)
        if usage.free < max(headroom(usage.total, LOW), free_floor(usage.total)):
            from .retention import request_cleanup

            request_cleanup()
        if critical:
            # Keep the hysteresis marker separate from GC requests so collection cannot clear
            # the critical threshold while free space is still below the recovery threshold.
            with contextlib.suppress(OSError, ValueError):
                atomic_json(marker, dict(active=True))
        critical = critical or read_json(marker).get("active", False)
        if critical and usage.free < headroom(usage.total, LOW, scaled=False):
            raise AdmissionUnavailable(
                f"disk headroom low: {usage.free / 1024**3:.1f} GiB free; new work retries automatically above {headroom(usage.total, LOW, scaled=False) / 1024**3:.1f} GiB free",
                state="waiting-storage",
            )
        if critical:
            with contextlib.suppress(OSError):
                marker.unlink(missing_ok=True)


_INVENTORY_KEYS = ("managed_bytes", "externally_linked_bytes", "protected_bytes", "named_bytes", "unique_inodes")


def _recorded_at(record):
    from .retention import _stamp

    return _stamp(record.get("at")) if isinstance(record, dict) else 0


def _retry_wait(record):
    """After consecutive full inventories that missed their deadline: 1, 2, 4... hours, up to the
    interval. A host whose walk never fits its run's budget must not repeat the futile walk hourly."""
    deferrals = record.get("deferrals", 0) if isinstance(record, dict) else 0
    if isinstance(deferrals, bool) or not isinstance(deferrals, int) or deferrals <= 0:
        return 0
    return min(inventory_interval(), INVENTORY_RETRY * 2 ** min(deferrals - 1, 16))


def _retry_due(record, now):
    """Whether a retried walk may have the whole run: the backoff counts from the last such long
    walk (``extended_at``), not from ``attempted_at``. Short walks for the cap run every run and
    rewrite ``attempted_at``, so counting from it would never let the backoff elapse."""
    from .retention import _stamp

    extended = _stamp(record.get("extended_at")) if isinstance(record, dict) else 0
    return now - extended >= _retry_wait(record)


def _plan(record, pool, observed, now):
    """("full", why), ("estimated", per-device totals) or ("unknown", None).

    Estimated totals come from the last complete inventory: a device's cache can have grown by at
    most the device's own growth since, unless other data on it shrank meanwhile; the interval
    bounds how long such an underestimate can last. "unknown" is a deferred inventory's view: no
    totals, and a full inventory is retried only after _retry_wait."""
    from .retention import _stamp

    attempted = _stamp(record.get("attempted_at")) if isinstance(record, dict) else 0
    waiting = now - attempted < _retry_wait(record)
    if any(usage.free < headroom(usage.total, TARGET, scaled=False) for _, usage, _ in observed.values()):
        # A walk that missed its deadline is not repeated every run while space stays short: it
        # took half of each such run and decided nothing (chungus2, 22 December 2026: 604 s over
        # 5.58M names). Deletion needs no inventory.
        return ("unknown", None) if waiting else ("full", "free space")
    at = _recorded_at(record)
    if not at or record.get("pool") != str(pool) or not isinstance(record.get("devices"), dict):
        return ("unknown", None) if waiting else ("full", "no inventory")
    if record.get("stale"):
        # It counted build trees deleted since (`collect`): only a walk tells what is left.
        return ("unknown", None) if waiting else ("full", str(record["stale"]))
    estimate = {}
    for device, (_, usage, cap) in observed.items():
        row = record["devices"].get(str(device))
        if not isinstance(row, dict) or not all(
            isinstance(row.get(key), int) and not isinstance(row.get(key), bool)
            for key in (*_INVENTORY_KEYS, "used_bytes")
        ):
            return ("unknown", None) if waiting else ("full", "new filesystem")
        growth = max(0, usage.total - usage.free - row["used_bytes"])
        estimate[device] = dict({key: row[key] for key in _INVENTORY_KEYS}, managed_bytes=row["managed_bytes"] + growth)
        if estimate[device]["managed_bytes"] > cap:
            # Growth since an inventory that was under the cap may have crossed it: look now. One
            # that already found it over is repeated for the cap alone only after a pause.
            if row["managed_bytes"] <= cap or now - at >= cap_inventory_interval():
                return "full", "cap"
    if now - at >= inventory_interval() and not waiting:
        return "full", "interval"
    return "estimated", estimate


def identifying(entry, payload):
    """The payload files whose links show that a build tree uses this pool entry: its module
    outputs (``o`` in ``entry.json``, the .olean files) and its own archive (``l``), or all of it
    when that list is unreadable or names a file the entry lacks.

    Artifact names are content hashes, so a module's .c, .ilean or .ir.sig is often byte-identical
    across its versions and one inode serves many entries. A busy checkout linking its current
    version's .c does not use an older version's entry, and deleting that entry only drops its pool
    name of the shared file (chungus2, December 2026: one busy checkout's .c and .ilean links kept
    150k of 230k entries, about 49 GiB that only the pool held, from every collection)."""
    data = read_json(entry / "entry.json").get("data")
    outputs = data.get("o") if isinstance(data, dict) else None
    if not isinstance(outputs, list) or not outputs or not all(isinstance(name, str) for name in outputs):
        return payload
    names = set(outputs)
    if isinstance(data.get("l"), str):
        names.add(data["l"])
    found = [(path, info) for path, info in payload if path.name in names]
    if not set(outputs) <= {path.name for path, _ in found}:
        return payload  # an incomplete entry: judge it by everything it holds
    return found


def collect(configs, *, releasing=False, **options):
    """``deadline`` bounds this collection; ``run_deadline`` (both time.monotonic()), the whole
    collector run, which a full inventory may use up once a shorter one has missed its deadline.

    ``releasing`` (`retention.release_pool`) frees the pool on purpose, whatever the free space:
    idle workers' build trees go, then every entry deleting which frees its data, working set
    included, with its canonical object, except ``keep``. Nothing else in the pool is touched:
    no staging, Mathlib archives, status files, or canonical sweep. ``locks_held``: the caller
    holds the pool's lease and every worker's `round.lock` and build-tree lock.

    Otherwise the collector holds the pool's admission lease shared, and leaves the pool alone
    while a release holds it."""
    pool = expanded_cache.root()
    with contextlib.ExitStack() as held:
        busy = False
        if not releasing and not options.get("dry"):
            # Whether or not the pool is owned yet: a round may make it meanwhile.
            try:
                held.callback(expanded_cache.lease(pool).close)
            except BlockingIOError:
                busy = True
            except OSError as error:
                busy = not expanded_cache.lease_unavailable(error)  # else a release cannot take it either
        return _collect(configs, releasing=releasing, pool_released=busy, **options)


def _collect(
    configs,
    *,
    dry=False,
    now=None,
    opened=...,
    deadline=None,
    run_deadline=None,
    releasing=False,
    keep=(),
    locks_held=False,
    claimants=None,
    identity=None,
    pool_released=False,
):
    from .retention import (
        LIFETIME,
        fresh_report,
        mount_points,
        note,
        open_files,
        past,
        pressure_roots,
        reclaim_idle_build_trees,
        release_kind,
        remove,
        workspace_idle,
    )
    from .retention import kept as kept_path

    now = time.time() if now is None else now
    pool = expanded_cache.root()
    report = fresh_report(now)
    owned = False
    if pool_released:
        note(report, "protected", f"{pool}: being released")
    elif (pool / "owner.json").is_file():
        try:
            initialize(pool)
            owned = True
        except (OSError, ValueError) as error:
            note(report, "errors", str(error))
    if releasing and (
        not owned or (identity is not None and (pool.stat().st_dev, pool.stat().st_ino) != tuple(identity))
    ):
        # The pool the release validated, or nothing at all: not even the private trees.
        note(report, "errors", f"{pool}: not the build pool being released")
        return report
    mounts = mount_points() if releasing else []
    # Private cache reclamation must still work if sharing is disabled/unavailable.
    paths = list(dict.fromkeys(list(roots(configs, pool))[0 if owned else 1 :]))
    from .activity import root as activity_root

    request = activity_root() / "cache-pressure.json"
    if opened is ...:
        opened = open_files()
    # Below the low-water mark, idle workers' build trees go first: while they link the pool's
    # files, deleting pool entries frees nothing. Before free space is observed, so the plan below
    # sees what is left.
    # They get half of this collection's time at most: pool deletion, which frees the blocks once
    # the trees' links are gone, needs the rest.
    reclaim_idle_build_trees(
        configs,
        report,
        opened=opened,
        dry=dry,
        deadline=None if deadline is None else time.monotonic() + max(0.0, deadline - time.monotonic()) / 2,
        force=releasing,
        keep=keep,
        locks_held=locks_held,
        claimants=claimants,
    )
    reclaimed_trees = bool(report.get("idle_build_trees", {}).get("workers"))
    protected = {
        cfg.checkout / name
        for cfg in configs
        if not workspace_idle(cfg, opened)
        for name in (".lake", "lake-packages", "build")
    }
    # What a pressure request could free per worker: a running loop keeps its Lake store
    # (`retention.pressure_roots`), so a store counts only for a worker seen with no loop (none
    # is seen without an open-file observation).
    owners = {path: cfg.wid for cfg in configs for path, _ in pressure_roots(cfg, live=not workspace_idle(cfg, opened))}
    from .canonical_store import Guard

    # Pool copies are deleted only while no process holds them open (open fds add no link).
    guard = Guard(opened=opened or ())
    details, private_candidates = {}, {}
    # Free space is observed before any walk, so growth during the walk counts as later growth.
    observed = {}
    for path in paths:
        if not path.exists():
            continue
        device = path.stat().st_dev
        if device not in observed:
            observed[device] = (path, *limits(path))
    record_path = activity_root() / "cache-inventory.json"
    record = read_json(record_path)
    if not isinstance(record, dict):
        record = {}
    mode, plan = _plan(record, pool, observed, now)
    reason = plan if mode == "full" else None
    if any(usage.free < headroom(usage.total, LOW, scaled=False) for _, usage, _ in observed.values()):
        # Still below the low-water mark after idle build trees went: no walk. One takes half the
        # run on a large host, and what deletion needs here (each candidate's own links, free
        # space) it does not provide.
        mode, plan, reason = "skipped", None, "low free space"
    elif releasing:
        # No walk: deletion judges each candidate by its own links, and every worker is idle.
        mode, plan, reason = "skipped", None, "release"
    elif mode == "estimated" and reclaimed_trees:
        # The last inventory counted the trees just deleted, and an estimate only ever grows it.
        mode, plan, reason = "skipped", None, "build trees reclaimed"
    if reclaimed_trees and not dry and isinstance(record.get("devices"), dict):
        # Nor may a later run's estimate count them: as an overage of the cap it would delete the
        # working set. Only a walk that completes replaces the record; a deferred one keeps the mark.
        record = dict(record, stale="build trees reclaimed")
        try:
            atomic_json(record_path, record)
        except OSError as error:
            note(report, "errors", f"{record_path}: {error}")
    if mode == "estimated":
        before = plan
        # Entries a checkout links are kept until a full inventory tells busy from idle checkouts,
        # but only while one is recent: where full inventories keep missing their deadline, expiry
        # falls back to each candidate's own links, as a deferred inventory's does.
        conservative = now - _recorded_at(record) < 2 * inventory_interval()
    elif mode in ("unknown", "skipped"):
        if mode == "unknown":
            report.setdefault("deferred", []).append("shared-cache-inventory")
        before, conservative = {}, False
    else:
        conservative = False
        # The walk gets half the time, so deletion always has the rest. A cold walk can need more,
        # and a full inventory is rare: after a deferred one it may use the whole run but a minute,
        # leaving this run's deletions and per-worker phases to the next run. Never when free space
        # is short: then deletion, which needs no inventory, must not wait. A cap exceeded with
        # space to spare also extends, but only once the retry backoff has elapsed: a walk for the
        # cap does not wait for it, and one that never fits must not take every run from deletion.
        # Space running short still stops a long walk (``abort``).
        walk = None if deadline is None else time.monotonic() + max(0.0, deadline - time.monotonic()) / 2
        abort, pressured_walk, walked, extended = None, [], {}, False
        if (
            walk is not None
            and run_deadline is not None
            and _retry_wait(record)
            and reason != "free space"
            and _retry_due(record, now)
        ):
            walk = max(walk, run_deadline - min(60.0, max(0.0, run_deadline - time.monotonic()) / 20))
            extended = True
            checked = [time.monotonic()]

            def abort():
                # Space can run short during a long walk: stop it, and deletion gets the run's rest.
                if time.monotonic() - checked[0] < INVENTORY_PRESSURE_CHECK:
                    return False
                checked[0] = time.monotonic()
                for path, _, _ in observed.values():
                    with contextlib.suppress(OSError):
                        usage = shutil.disk_usage(path)
                        if usage.free < headroom(usage.total, TARGET, scaled=False):
                            pressured_walk.append(path)
                            return True
                return False

        started = time.monotonic()
        try:
            before = inventory(
                paths,
                protected=protected,
                owners=owners,
                details=details,
                private=private_candidates,
                deadline=walk,
                abort=abort,
                walked=walked,
            )
            recorded = dict(at=now, attempted_at=now, pool=str(pool), devices={})
            for device, (_, usage, _) in observed.items():
                row = before.get(device, {})
                row = {key: row.get(key, 0) for key in _INVENTORY_KEYS}
                recorded["devices"][str(device)] = dict(row, used_bytes=usage.total - usage.free)
        except InventoryDeferred:
            # Without the full picture, still delete oldest-first: each candidate's own link counts and
            # locks decide, and urgency comes from free space alone. Private reclamation waits for a
            # complete walk.
            report.setdefault("deferred", []).append("shared-cache-inventory")
            mode, before, details, private_candidates = "deferred", {}, {}, {}
            deferrals = record.get("deferrals", 0)
            deferrals = deferrals if isinstance(deferrals, int) and not isinstance(deferrals, bool) else 0
            recorded = dict(record, attempted_at=now, deferrals=max(0, deferrals) + 1)
            if extended:
                recorded["extended_at"] = now
            if pressured_walk:
                deadline = max(deadline, run_deadline)
        if not dry:
            try:
                atomic_json(record_path, recorded)
            except OSError as error:
                note(report, "errors", f"{record_path}: {error}")
    report["inventory"] = dict(mode=mode, reason=reason, at=now if mode == "full" else _recorded_at(record))
    if mode in ("full", "deferred"):
        report["inventory"].update(names_walked=walked.get("names", 0), seconds=round(time.monotonic() - started, 1))
    for (device, _), (size, _, _, busy, labels) in details.items():
        if not busy and labels:
            for worker in labels:
                key = device, worker
                private_candidates[key] = private_candidates.get(key, 0) + size // len(labels)
    # Read once: the setting does not change during a run, and a bad one is logged once.
    pool_floor = free_floor(shutil.disk_usage(pool).total) if owned else 0
    devices = {}
    for device, (path, usage, cap) in observed.items():
        devices[device] = dict(
            before[device] if device in before else dict(managed_bytes=0),
            device=device,
            total=usage.total,
            free_before=usage.free,
            limit_bytes=cap,
            floor_bytes=pool_floor if owned and device == pool.stat().st_dev else free_floor(usage.total),
            path=str(path),
        )
    pressured = [
        str(dev)
        for dev, row in devices.items()
        if row["managed_bytes"] > row["limit_bytes"] or row["free_before"] < headroom(row["total"], LOW)
    ]
    pool_device = pool.stat().st_dev if owned else None
    urgent = str(pool_device) in pressured or (owned and releasing)
    if owned:
        # Under the floor, pool collection is urgent whatever the inventory says.
        usage = shutil.disk_usage(pool)
        urgent = urgent or usage.free < pool_floor
    if owned and mode in ("unknown", "skipped", "deferred"):
        # The pool's size is unknown: free space alone decides, up to the usual target (on a very
        # large disk, up to where collection starts).
        usage = shutil.disk_usage(pool)
        urgent = urgent or usage.free < max(headroom(usage.total, TARGET, scaled=False), headroom(usage.total, LOW))
    # Oldest reuse first. These are disposable entries, not source or accounting records.
    candidates = []
    for entry in (pool / "entries").glob("*") if owned else ():
        if (
            entry.is_dir()
            and not entry.is_symlink()
            and expanded_cache.HASH.fullmatch(entry.name.removesuffix(".retention-deleting"))
        ):
            candidates.append((entry / "entry.json", entry, entry.name.removesuffix(".retention-deleting")))
    for parent, prefix in (
        (pool / "downloads", "download-"),
        (pool / "staging", "stage-"),
        (pool / "helpers", "helperstage-"),
    ):
        for entry in parent.glob("*") if owned else ():
            if entry.is_dir() and not entry.is_symlink():
                candidates.append((entry, entry, prefix + entry.name.removesuffix(".retention-deleting")))
    for path in (pool / "mathlib").glob("*.ltar") if owned else ():
        if path.is_file() and not path.is_symlink():
            candidates.append((path, path, "mathlib-" + path.name))
    remaining = before.get(pool_device, {}).get("managed_bytes", 0)
    protected_roots = [os.path.realpath(path) + os.sep for path in protected]

    def held(path, info):
        """Protected: in a protected root by any name. A single-link file has only this name."""
        row = details.get((info.st_dev, info.st_ino))
        # A link made since a full walk passed (a build restoring this output) is not in the
        # inventory yet: keep the entry until the next one sees it. The walk remembered every
        # inode it saw with more than one link, so a forgotten one had a single link then.
        if row is not None:
            return row[3] or info.st_nlink > row[2]
        if mode == "full" and info.st_nlink > 1:
            return True
        return (os.path.realpath(path) + os.sep).startswith(tuple(protected_roots))

    removed_bytes = {device: 0 for device in devices}

    def stamp(candidate):
        try:
            return candidate[0].stat().st_mtime
        except FileNotFoundError:
            return 0

    def out_of_time():
        if past(deadline):
            report.setdefault("deferred", []).append("shared-cache-deletion")
            return True
        return False

    # The pool's working set: the entries reused within WORKING_SET before the last hydration that
    # completed began (`expanded_cache.hydrating`), and since. That is the build its rounds hydrate,
    # or last hydrated if they have stopped since. A hydration under way extends it back to when it
    # began: the build before it may be the one it is reusing. A future time (a clock stepped back)
    # counts as now, and a deletion left half done is no reuse.
    last, active, unpinned = (
        expanded_cache.hydrations(pool, prune=not dry and not releasing) if owned else (None, [], False)
    )
    active = [min(value, now) for value in active]
    anchors = [] if last is None else [last]
    if last is None or unpinned:
        # No completion recorded (an older runtime), or a hydration under way began before the
        # first one was: the most recent reuse before any hydration under way, or the one before
        # it while that is under an hour old, as a hydration that did not record itself may still
        # be under way.
        stamps = [
            min(stamp(candidate), now)
            for candidate in candidates
            if candidate[1].parent.name == "entries"
            and not candidate[1].name.endswith(".retention-deleting")
            and stamp(candidate) < min(active, default=math.inf)
        ]
        settled = [value for value in stamps if value < now - WORKING_SET_SETTLED]
        anchors.append(min(max(stamps, default=math.inf), max(settled, default=math.inf)))
    working_since = min([now, *anchors, *active]) - WORKING_SET
    # Below critical headroom the working set goes too, oldest first, and keeps going (as admission's
    # latch holds rounds back) until free space is back over the low-water mark, where the latch
    # releases, so a latched host recovers without an operator.
    critical_marker = activity_root() / f"critical-{pool.stat().st_dev}.json" if owned else None
    critical = bool(critical_marker and read_json(critical_marker).get("active", False))
    kept_working_set = 0
    if releasing:
        # The release allowlist (`retention.release_kind`): pool entries only, less those kept.
        candidates = [
            candidate
            for candidate in candidates
            if release_kind(candidate[1], (), pool) == "pool entry" and not kept_path(candidate[1], keep)
        ]

    def working(candidate, usage, cap):
        """Kept as the working set. Deleting it frees space only until the next round downloads it
        again (58 GiB on chungus2, ref 571): only critically short space or the size cap deletes it,
        the cap only as this run's full inventory measured it. An estimate only ever grows, so it
        can still count private data deleted since (a round's own cache cleanup); it may still
        start a walk or delete colder entries."""
        clock = stamp(candidate)
        return (
            urgent
            and candidate[1].parent.name == "entries"
            and not candidate[1].name.endswith(".retention-deleting")
            and clock >= working_since
            and now - clock < LIFETIME
            and not (critical and usage.free < headroom(usage.total, LOW, scaled=False))
            and (remaining <= cap or mode != "full")
        )

    for clock, entry, key in sorted(candidates, key=stamp):
        if out_of_time():
            break
        usage, cap = limits(pool)
        if usage.free >= headroom(usage.total, LOW, scaled=False):
            critical = False  # admission's latch releases here; a later fall starts afresh
        critical = critical or usage.free < headroom(usage.total, CRITICAL)
        if not urgent and not dry and usage.free < pool_floor:
            urgent = True  # free space fell below the floor during this run (rounds keep storing)
        if not urgent and now - stamp((clock, entry, key)) < LIFETIME:
            continue
        if not releasing and urgent and not dry and usage.free >= restored(usage, pool_floor) and remaining <= cap:
            urgent = False
            if now - stamp((clock, entry, key)) < LIFETIME:
                continue
        if entry.parent.name in ("downloads", "staging", "helpers") and now - stamp((clock, entry, key)) < 4 * 3600:
            continue
        if not releasing and working((clock, entry, key), usage, cap):
            kept_working_set += 1
            continue
        try:
            with expanded_cache.locked(pool, key, readonly=dry):
                disposable_stage = entry.parent.name in ("downloads", "staging", "helpers")
                # Hydration refreshes the reuse stamp under this key's shared lock, so it can land
                # between the look above and this lock: decide expiry again on the stamp now held.
                if not urgent and now - stamp((clock, entry, key)) < LIFETIME:
                    continue
                if not releasing and working((clock, entry, key), usage, cap):
                    kept_working_set += 1
                    continue
                if disposable_stage and now - stamp((clock, entry, key)) < 4 * 3600:
                    continue
                names = (
                    list(entry.rglob("*"))
                    if disposable_stage
                    else (list(entry.iterdir()) if entry.is_dir() else [entry])
                )
                payload = [p for p in names if p.is_file() and p.name != "entry.json"]
                infos = [p.stat() for p in payload]
                # A busy build tree protects the entry it uses, judged by the entry's own outputs.
                outputs = [] if disposable_stage else identifying(entry, list(zip(payload, infos, strict=True)))
                if any(held(p, i) for p, i in outputs):
                    note(report, "protected", str(entry))
                    continue
                output_names = {p.name for p, _ in outputs}
                # Pool-only bundles are linked only by pool names: the entry alias, the legacy
                # artifacts/ copy and the canonical object. Private links cannot be reclaimed by
                # deleting a pool name, so don't churn warm entries.
                from .canonical_store import pool_aliases, release

                aliases = [len(pool_aliases(pool, p.name, i)) for p, i in zip(payload, infos, strict=True)]
                if (
                    conservative
                    and not disposable_stage
                    and any(
                        i.st_nlink > 1 + count
                        for p, i, count in zip(payload, infos, aliases, strict=True)
                        if p.name in output_names
                    )
                ):
                    # Without this run's inventory a checkout's link cannot be told busy from idle:
                    # keep the entry until the next full inventory decides.
                    note(report, "protected", f"{entry}: linked outside the pool; the next full inventory decides")
                    continue
                reclaimable = sum(
                    i.st_blocks * 512
                    for i, count in zip(infos, aliases, strict=True)
                    # A release counts the pool's own names exactly: a kept store's one link holds.
                    if i.st_nlink <= (1 if entry.is_dir() else 0) + (count if releasing else max(1, count))
                )
                if releasing and (
                    not reclaimable
                    # A release keeps an entry any path outside the pool still links (a kept or
                    # busy build tree, judged by the entry's own outputs), even if another of its
                    # files is pool-only: the next hydration of that tree would miss it.
                    or any(
                        i.st_nlink > (1 if entry.is_dir() else 0) + count
                        for p, i, count in zip(payload, infos, aliases, strict=True)
                        if p.name in output_names
                    )
                ):
                    report["linked_outside_pool"] = report.get("linked_outside_pool", 0) + 1
                    continue
                if not disposable_stage and urgent and now - stamp((clock, entry, key)) < LIFETIME and not reclaimable:
                    # Deleting it alone would free nothing: other names link all of its payload (a
                    # build tree outside the pool, or another entry with the same outputs).
                    report["no_reclaimable_payload"] = report.get("no_reclaimable_payload", 0) + 1
                    continue
                if releasing and not guard.idle(*zip(payload, infos, strict=True), recent_ok=True):
                    note(report, "protected", f"{entry}: open")
                    continue
                if releasing and (entry.with_name(entry.name + ".retention-deleting").exists() or mounts is None):
                    # An earlier deletion staged beside it is the automatic collector's to finish,
                    # and without the mount table a mount inside the entry cannot be ruled out.
                    note(report, "protected", f"{entry}: left to the automatic collector")
                    continue
                unique = sum(p.stat().st_blocks * 512 for p in names if p.is_file() and p.stat().st_nlink == 1)
                remove(entry, pool, report, dry=dry, check_users=False, mounts=mounts if releasing else [])
                if not dry and not entry.exists():
                    remaining -= unique
                    removed_bytes[pool_device] = removed_bytes.get(pool_device, 0) + unique
                    identities = {p.name: (i.st_dev, i.st_ino) for p, i in zip(payload, infos, strict=True)}
                    for old in names:
                        if old.name not in identities or not expanded_cache.ARTIFACT.fullmatch(old.name):
                            continue
                        # The legacy copy and canonical object go together once only they link it;
                        # a relink holding the object lock while it adopts the copy wins. Only the
                        # inode the entry held: a same-named object on another inode is the sweep's.
                        with contextlib.suppress(BlockingIOError):
                            size = release(pool, old.name, guard, identity=identities.get(old.name))
                            remaining -= size
                            removed_bytes[pool_device] = removed_bytes.get(pool_device, 0) + size
        except BlockingIOError:
            note(report, "protected", str(entry))
        except FileNotFoundError:
            continue
        except OSError as error:
            note(report, "errors", str(error))
    if kept_working_set:
        report["working_set_kept"] = kept_working_set
    for parent in (pool / "status", pool / "helpers"):
        for path in parent.glob("*") if owned and not releasing else ():
            try:
                if path.is_file() and not path.is_symlink() and now - path.stat().st_mtime > LIFETIME:
                    remove(path, pool, report, dry=dry, check_users=False, mounts=[])
            except OSError as error:
                note(report, "errors", str(error))
    # Publication links its private staging file before making a canonical name,
    # so a canonical file with one remaining link is safely unreferenced.
    for directory in ("artifacts", "archives"):
        for path in (pool / directory).glob("*") if owned and not releasing else ():
            if out_of_time():
                break
            try:
                info = path.lstat()
                if path.is_symlink() or info.st_nlink != 1:
                    continue
                with legacy_lock(pool, path.name, dry=dry):
                    info = path.lstat()
                    if info.st_nlink != 1:
                        continue  # Adopted as a canonical object since the first look.
                    if not guard.idle((path, info), recent_ok=True):
                        note(report, "protected", str(path))
                        continue
                    remove(path, pool, report, dry=dry, check_users=False, mounts=[])
                if not dry and not path.exists():
                    removed_bytes[info.st_dev] = removed_bytes.get(info.st_dev, 0) + info.st_blocks * 512
                    if info.st_dev == pool_device:
                        remaining -= info.st_blocks * 512  # the cap check below and in the sweep
            except BlockingIOError:
                note(report, "protected", str(path))
            except FileNotFoundError:
                continue
    if owned and not dry:
        # Bundle deletion may have restored the target already (or found nothing to delete):
        # the canonical sweep then evicts only what has expired. Free space may also have fallen
        # below the floor since this run began.
        usage, cap = limits(pool)
        if not releasing and urgent and usage.free >= restored(usage, pool_floor) and remaining <= cap:
            urgent = False
        elif usage.free < pool_floor:
            urgent = True
    if owned and not releasing:
        from .canonical_store import sweep

        sweeping = dict(urgent=urgent)

        def pressure(freed):
            # Urgency during the sweep, as in the bundle loop: it ends once free space is back over
            # where urgent collection stops and the pool is under its cap, and returns under the floor.
            usage, cap = limits(pool)
            if sweeping["urgent"] and usage.free >= restored(usage, pool_floor) and remaining - freed <= cap:
                sweeping["urgent"] = False
            elif not sweeping["urgent"] and usage.free < pool_floor:
                sweeping["urgent"] = True
            return sweeping["urgent"]

        # Canonical objects (and their adopted pool alias) go once no checkout or store links them.
        freed = sweep(
            pool,
            report,
            dry=dry,
            urgent=urgent,
            pressure=None if dry else pressure,
            now=now,
            lifetime=LIFETIME,
            remove=remove,
            opened=opened or (),
            deadline=deadline,
        )
        if not dry:
            removed_bytes[pool_device] = removed_bytes.get(pool_device, 0) + freed
    # One inventory per sweep; update the estimate for known last-link removals.
    # Actual free-space recovery is separately observed with statvfs below.
    after = {
        dev: dict(row, managed_bytes=max(0, row["managed_bytes"] - removed_bytes.get(dev, 0)))
        for dev, row in before.items()
    }
    report["filesystems"] = []
    for dev, row in devices.items():
        usage = shutil.disk_usage(row["path"])
        report["filesystems"].append(
            dict(
                row,
                **{k: v for k, v in after.get(dev, {}).items()},
                free_bytes=usage.free,
                reclaimed_bytes=max(0, usage.free - row["free_before"]),
            )
        )
    if not dry and mode in ("full", "estimated") and any(removed_bytes.values()):
        # Later estimates start from the last inventory: carry this run's known removals into it,
        # with the device's use measured after them, so a cap deletion met is not pressure again.
        stored = read_json(record_path)
        rows = stored.get("devices") if isinstance(stored, dict) else None
        if isinstance(rows, dict) and stored.get("pool") == str(pool):
            for row in report["filesystems"]:
                kept = rows.get(str(row["device"]))
                if isinstance(kept, dict) and row["device"] in after:
                    kept["managed_bytes"] = row["managed_bytes"]
                    kept["used_bytes"] = row["total"] - row["free_bytes"]
            try:
                atomic_json(record_path, stored)
            except OSError as error:
                note(report, "errors", f"{record_path}: {error}")
    report["managed_bytes"] = sum(row["managed_bytes"] for row in report["filesystems"])
    report["named_bytes"] = sum(row.get("named_bytes", 0) for row in report["filesystems"])
    report["unique_inodes"] = sum(row.get("unique_inodes", 0) for row in report["filesystems"])
    report["protected_bytes"] = sum(row.get("protected_bytes", 0) for row in report["filesystems"])
    report["reclaimed_bytes"] = sum(row["reclaimed_bytes"] for row in report["filesystems"])
    pressured = [
        str(row["device"])
        for row in report["filesystems"]
        if row["managed_bytes"] > row["limit_bytes"] or row["free_bytes"] < headroom(row["total"], LOW)
    ]
    report["pressure"] = bool(pressured)
    # Only a full inventory knows each worker's private bytes. Under pressure, a collection without one
    # keeps the last full one's request open, as its selected worker may be in a long
    # round, rather than cancel it or let it lapse before the next full inventory.
    if releasing:
        if not dry:
            # The last inventory counted what this release deleted: the next collection walks.
            stored = read_json(record_path)
            if isinstance(stored, dict) and stored.get("at"):
                with contextlib.suppress(OSError):
                    atomic_json(record_path, dict(stored, at=0))
    elif not dry and mode in ("estimated", "skipped", "unknown") and pressured:
        asked = read_json(request)
        until = asked.get("until") if isinstance(asked, dict) else None
        if asked.get("workers") and isinstance(until, (int, float)) and not isinstance(until, bool) and until > now:
            with contextlib.suppress(OSError):
                atomic_json(request, dict(asked, until=max(until, now + 7200)))
    elif not dry:
        busy_workers = set()
        for cfg in configs if pressured else ():
            try:
                # Reuse the open-file observation without taking work locks: even a
                # brief probe could make a concurrently starting round lose its lock.
                paths = [cfg.state / "round.lock"]
                for path in paths if opened is not None else ():
                    try:
                        info = path.stat()
                    except FileNotFoundError:
                        continue
                    if (info.st_dev, info.st_ino) in opened:
                        busy_workers.add(cfg.wid)
                        break
            except OSError:
                busy_workers.add(cfg.wid)
                note(report, "protected", str(cfg.state))
        candidates = []
        for cfg in configs:
            generation = read_json(cfg.state / "cache-generation.json")
            last = generation.get("last_pressure_at", 0)
            if now - last < 12 * 3600:
                continue
            potential = sum(
                size
                for (dev, worker), size in private_candidates.items()
                if worker == cfg.wid and str(dev) in pressured
            )
            if potential >= MIN_PRIVATE_RECLAIM:
                candidates.append((cfg.wid in busy_workers, generation.get("started_at", 0), cfg.wid))
        selected = min(candidates)[-1] if candidates else None
        # Request only one useful reclamation, after pool GC has had its chance.
        # Held working sets/unrelated disk use must not flush the fleet every hour.
        atomic_json(
            request,
            dict(
                until=now + 7200 if selected else 0,
                requested_at=now,
                devices=pressured,
                workers=[selected] if selected else [],
            ),
        )
        report["private_reclamation_worker"] = selected
    return report
