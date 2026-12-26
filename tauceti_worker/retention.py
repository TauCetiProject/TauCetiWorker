"""Three-day lifetimes for disposable worker data. No GitHub reads or cache service."""

from __future__ import annotations

import contextlib
import dataclasses
import fcntl
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from .config import Config, Die, legacy_project, log, worker_state_root
from .paths import DATA_PARTS, HERE, PLATFORM_EXECUTABLES, canonical_candidate, legacy_data_root, self_env
from .runtime_status import atomic_json, read_json

LIFETIME = 3 * 86400
# Agent transcripts are the per-turn record of a round; keep a month of them. Claude prunes its own
# (cleanupPeriodDays in the isolated settings); Codex keeps every session forever.
TRANSCRIPT_LIFETIME = 30 * 86400
# A worker's private Lake store (`LAKE_CACHE_DIR`) has no eviction of its own. Where the host sets a
# cap, the store is measured at most this often at a round boundary, each walk bounded in time.
LAKE_STORE_CHECK_SECONDS = 1800
LAKE_STORE_WALK_SECONDS = 60.0
LAKE_STORE_POLICY = "lake-store.json"
# Review scratch whose rendered output no code path can reconcile (a plan, but neither a publication
# receipt nor a review context; see `_unreconcilable`) keeps that output, but loses its review inputs
# once untouched this long, a few directories per cleanup command: the inputs are about 50k files a
# directory, and a burst of unlinks churns the host's filesystem metadata.
# `TAUCETI_ABANDONED_REVIEW_WORK_PER_RUN` overrides the count (0: keep them).
ABANDONED_REVIEW_AGE = 7 * 86400
ABANDONED_REVIEW_PER_RUN = 8
ABANDONED_REVIEW_SECONDS = 180.0
# The review engine's copies of its inputs; everything else in a review directory is its output.
REVIEW_INPUTS = ("code", "mathlib", "roadmap")
LAKE_STORE_MARKER = "lake-store-size.json"
GIB = 1024**3


def safe(path, root):
    """Only managed paths; aliases are resolved at the root, never inside it."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            return False
    return bool(relative.parts)


def open_files():
    """One /proc pass per daily sweep, rather than one pass per old log file."""
    if not Path("/proc/self/fd").is_dir():
        return _open_files_psutil() if sys.platform == "darwin" else None
    opened = set()
    for process in Path("/proc").glob("[0-9]*"):
        try:
            for descriptor in (process / "fd").iterdir():
                with contextlib.suppress(OSError):
                    info = descriptor.stat()
                    opened.add((info.st_dev, info.st_ino))
        except OSError:
            continue
    return opened


# macOS system agents that run as the user yet refuse inspection, and cannot use worker data.
# Not /usr/bin or /bin in general: git, sh and python live there.
_PLATFORM_EXECUTABLES = PLATFORM_EXECUTABLES


def _open_files_psutil():
    """macOS has no /proc: observe this user's processes through psutil. Only this user can hold
    this user's private data open. A process that refuses inspection makes the observation
    unavailable, unless it is an operating-system binary that cannot be one of ours."""
    try:
        import psutil
    except ImportError:
        return None
    uid = os.getuid()
    opened = set()
    for process in psutil.process_iter():
        try:
            if process.uids().real != uid:
                continue
            paths = [item.path for item in process.open_files()]
        except psutil.NoSuchProcess:
            continue
        except (psutil.Error, OSError, RuntimeError):  # macOS proc_pidinfo failures are RuntimeError
            try:
                if process.exe().startswith(_PLATFORM_EXECUTABLES):
                    continue
            except psutil.NoSuchProcess:
                continue
            except (psutil.Error, OSError):
                pass
            return None  # Missing observations never mean that diagnostics are unused.
        with contextlib.suppress(psutil.Error, OSError, RuntimeError, TypeError):
            if cwd := process.cwd():
                paths.append(cwd)
        for path in paths:
            with contextlib.suppress(OSError):
                info = os.stat(path)
                opened.add((info.st_dev, info.st_ino))
    return opened


def workspace_idle(cfg, opened):
    if opened is None:
        return False
    try:
        info = (cfg.state / "instance.lock").stat()
    except FileNotFoundError:
        return True
    # FD and path stats use the same device numbering, including subvolumes/overlay filesystems.
    # Merely opening the instance lock counts as live; no collector ever takes that lock.
    return (info.st_dev, info.st_ino) not in opened


def children(path, report):
    try:
        yield from path.iterdir()
    except FileNotFoundError:
        pass
    except OSError as error:
        note(report, "errors", f"{path}: {error}")


def note(report, key, value):
    report[key + "_count"] = report.get(key + "_count", 0) + 1
    if len(report[key]) < 100:
        report[key].append(value)


@contextlib.contextmanager
def locked(path, *, dry=False):
    if dry and not path.exists():
        yield None
        return
    if not dry:
        path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("r" if dry else "a+") as stream:
        fcntl.flock(stream, (fcntl.LOCK_SH if dry else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        if not dry:
            yield stream
            return
    yield None  # observation probes never keep a lease while scanning


def remove(path, root, report, **kwargs):
    try:
        _remove(path, root, report, **kwargs)
    except OSError as error:
        note(report, "errors", f"{path}: {error}")


def mount_points():
    """All visible mounts, including pseudo filesystems; None means unavailable evidence."""
    try:
        if sys.platform == "darwin":
            import psutil

            # getfsstat supplies kernel paths without touching each mounted filesystem.
            return [Path(item.mountpoint) for item in psutil.disk_partitions(all=True)] or None
        if sys.platform != "linux":
            return None

        def unescape(value):
            for escaped, literal in ((r"\040", " "), (r"\011", "\t"), (r"\012", "\n"), (r"\134", "\\")):
                value = value.replace(escaped, literal)
            return value

        return [
            Path(unescape(line.split()[4])) for line in Path("/proc/self/mountinfo").read_text().splitlines()
        ] or None
    except (ImportError, OSError, IndexError, ValueError):
        return None


def _remove(path, root, report, *, dry=False, check_users=True, opened=None, mounts=..., walkers=True):
    """Rename first: a crash leaves an explicitly owned, resumable deletion.

    ``walkers=False`` (checkout preparation only): read-only directory descriptors, as a
    filesystem-wide search holds them, do not protect the tree (``live_use.live_users``)."""
    if not safe(path, root) or not path.exists():
        return
    from .live_use import live_users

    info = path.stat()
    in_use = (
        ((info.st_dev, info.st_ino) in opened)
        if opened is not None
        else check_users and live_users(path, walkers=walkers)
    )
    if mounts is ...:
        mounts = mount_points()
    target = canonical_candidate(path)
    mounted = mounts is None or any(point == target or point.is_relative_to(target) for point in mounts or ())
    if mounted or path.is_mount() or in_use:
        note(report, "protected", str(path))
        return
    if not dry:
        if path.is_file():
            path.unlink()
            note(report, "removed", str(path))
            return
        if path.name.endswith(".retention-deleting"):
            from .shared_mathlib import remove_tree

            remove_tree(path)
            note(report, "removed", str(path))
            return
        trash = path.with_name(path.name + ".retention-deleting")
        if not safe(trash, root):
            raise OSError(f"unsafe deletion staging path: {trash}")
        if trash.exists():
            remove(trash, root, report, dry=dry)
            if trash.exists():
                return  # a protected/failed old deletion must not be bypassed by its replacement
        path.rename(trash)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        from .shared_mathlib import remove_tree

        remove_tree(trash)
    note(report, "removed", str(path))


def fresh_report(now=None):
    return dict(at=now if now is not None else time.time(), removed=[], protected=[], errors=[])


def worker_home(cfg):
    """(isolated home, anchor) of a worker, or None. Never the login home itself."""
    home, anchor = cfg.state / "home", cfg.state
    if sys.platform == "darwin" and legacy_project():
        from .agents import _worker_iso_home

        home = _worker_iso_home(cfg.wid, _base=cfg.home)
        if not safe(home, cfg.home):
            return None
        anchor = home
    return home, anchor


def cache_roots(cfg):
    # Never traverse arbitrary caches in the login home or operator-supplied cache overrides.
    located = worker_home(cfg)
    if located is None:
        return []
    home, anchor = located
    return [(home / ".cache" / name, anchor) for name in ("lake", "mathlib")]


def pressure_roots(cfg, *, live):
    """The caches a pressure request may clear: `cache_roots`, less a live worker's Lake store.

    A running loop's next build fetches its whole Lake store again as single-link files, so
    clearing it frees nothing for longer than a round. On chungus2 (24 Dec 2026) each pressure
    request moved one 7.5 GiB copy from the selected worker to the next, while three byte-identical
    copies stayed on disk. The store's own cap (`lake_store_over_cap`), the critical path and an
    expired generation still clear it, and so does pressure on a worker with no loop running."""
    return [(path, anchor) for path, anchor in cache_roots(cfg) if not (live and path.name == "lake")]


def expire_transcripts(cfg, report, *, now, dry=False, opened=None, mounts=...):
    """Codex sessions in a worker's isolated home older than TRANSCRIPT_LIFETIME."""
    located = worker_home(cfg)
    if located is None:
        return
    home, anchor = located
    sessions = home / ".codex" / "sessions"
    try:
        if sessions.is_symlink() or not sessions.is_dir() or not safe(sessions, anchor):
            return
    except OSError as error:
        note(report, "errors", f"{sessions}: {error}")
        return
    for base, _dirs, files in os.walk(
        sessions, topdown=False, onerror=lambda error: note(report, "errors", str(error))
    ):
        directory = Path(base)
        for name in files:
            path = directory / name
            try:
                if path.is_symlink() or now - path.lstat().st_mtime < TRANSCRIPT_LIFETIME:
                    continue
                remove(path, sessions, report, dry=dry, opened=opened, mounts=mounts)
            except FileNotFoundError:
                continue
            except OSError as error:
                note(report, "errors", f"{path}: {error}")
        if directory != sessions and not dry:
            with contextlib.suppress(OSError):
                directory.rmdir()  # only once empty: the date directories Codex leaves behind


def merge_report(report, result):
    for key in ("removed", "protected", "errors"):
        report[key].extend(result[key])
        report[key + "_count"] = report.get(key + "_count", 0) + result.get(key + "_count", len(result[key]))
        del report[key][100:]


def evict_tree(cfg, tree, anchor, report, **kwargs):
    try:
        _evict_tree(cfg, tree, anchor, report, **kwargs)
    except OSError as error:
        note(report, "errors", f"{tree}: {error}")


def _evict_tree(cfg, tree, anchor, report, *, dry=False, discard=False):
    from .live_use import CACHE_DIRS, CACHE_TOP, live_users

    if not safe(tree, anchor) or not tree.is_dir() or tree.name.endswith(".retention-deleting"):
        return
    if live_users(tree):
        note(report, "protected", str(tree))
        return
    if discard:
        # Rounds are all-or-nothing: an idle checkout holds nothing that was not pushed. A clone
        # that other linked worktrees still use keeps its Git store; its caches are still evicted.
        from .live_use import dependent_worktrees

        dependents = dependent_worktrees(tree)
        if not dependents:
            remove(tree, anchor, report, dry=dry)
            return
        note(report, "protected", f"{tree}: used by linked worktrees {', '.join(dependents)}")
    for base, dirs, _ in os.walk(tree, followlinks=False, onerror=lambda error: note(report, "errors", str(error))):
        dirs[:] = [name for name in dirs if name != ".git" and not (Path(base) / name).is_symlink()]
        caches = [name for name in dirs if name in CACHE_DIRS or (Path(base) == tree and name in CACHE_TOP)]
        for name in caches:
            remove(Path(base) / name, anchor, report, dry=dry)
        dirs[:] = [name for name in dirs if name not in caches]


def source_checkouts(cfg):
    """A worker's per-source checkouts (`state/sources/<id>/checkout`), which also outlive rounds."""
    root = cfg.state / "sources"
    try:
        return sorted(p for p in root.glob("*/checkout") if not p.is_symlink() and not p.parent.is_symlink())
    except OSError:
        return []


def evict_workspace(cfg, report, *, dry=False):
    """Only the active generation; unrelated retained history never enters a round-start walk."""
    from .round_worktrees import parked_lake

    anchor = cfg.checkout.parent.parent if legacy_project() else cfg.state
    evict_tree(cfg, cfg.checkout, anchor, report, dry=dry)
    # Between rounds a worktree host keeps the worker's `.lake` beside its (removed) worktree.
    evict_tree(cfg, parked_lake(cfg), anchor, report, dry=dry)
    for checkout in source_checkouts(cfg):
        evict_tree(cfg, checkout, cfg.state, report, dry=dry)
        evict_tree(cfg, checkout.with_name(checkout.name + ".lake-between-rounds"), cfg.state, report, dry=dry)
    for path, root in cache_roots(cfg):
        remove(path.with_name(path.name + ".retention-deleting"), root, report, dry=dry)
        remove(path, root, report, dry=dry)


def collect_retired(cfg, report, *, now, dry=False, discard_checkout=False):
    anchor = cfg.checkout.parent.parent if legacy_project() else cfg.state
    if discard_checkout:
        from .round_worktrees import parked_lake

        evict_tree(cfg, cfg.checkout, anchor, report, dry=dry, discard=True)
        remove(parked_lake(cfg), anchor, report, dry=dry)
        # Workers keep a worktree per source too; Git's record of each is pruned by the next round.
        for checkout in source_checkouts(cfg):
            evict_tree(cfg, checkout, cfg.state, report, dry=dry, discard=True)
            remove(checkout.with_name(checkout.name + ".lake-between-rounds"), cfg.state, report, dry=dry)


class ProcessReferences:
    """One /proc inventory shared by the in-use checks of a cleanup pass, retaken once older than
    ``max_age`` seconds. Rescanning /proc per directory cost millions of reads per run.

    It is evidence only for directories already deletable (owner finished or stopped) when the
    scan began: a reviewer that outlives its owner existed by then, so the scan saw its
    references. ``after`` forces a scan begun after that observation."""

    def __init__(self, max_age=30.0):
        self.max_age = max_age
        self.taken = None
        self.value = None

    def users(self, path, *, after=None):
        from . import live_use

        clock = time.monotonic()
        if self.taken is None or clock - self.taken > self.max_age or (after is not None and self.taken <= after):
            self.taken = time.monotonic()
            self.value = live_use.process_references()
        return live_use.referenced_users(path, self.value)


def _unreconcilable(path, owner, now):
    """Rendered review output that no code path can reconcile, from a run that finished and has
    been untouched for ``ABANDONED_REVIEW_AGE``. Review engines before durable publication
    (TauCetiReview #229, 11 Nov 2026) wrote a plan and posted in the same run, with neither
    ``publication.json`` nor ``review-context.json``. ``review_runtime.recover`` needs one of those
    records to republish and ``pending_reviews`` withholds a head only for one, so such a directory
    is kept for ever and nothing reads it. Its output may still be unpublished (a failed post), so
    only its inputs go. Current engines write the context before any inference."""
    if owner.get("finished") is not True:
        return False
    names = ("publication.json", "review-context.json")
    if any((path / name).exists() or (path / name).is_symlink() for name in names):
        return False
    stamp = _review_stamp(path)
    return stamp is not None and now - stamp >= ABANDONED_REVIEW_AGE


def _review_stamp(path):
    """When a review directory's run last recorded anything: the owner's finish or a plan. Not the
    directory's own mtime, which taking ``live.lock`` for the first time moves."""
    stamps = []
    for name in ("owner.json", "post_plan.json", "plan.json"):
        with contextlib.suppress(FileNotFoundError):
            stamps.append((path / name).lstat().st_mtime)
    return max(stamps, default=None)


def _review_inputs(path):
    """The input copies left in a review directory, including an interrupted deletion of one."""
    found = []
    for name in REVIEW_INPUTS:
        for candidate in (path / name, path / (name + ".retention-deleting")):
            if candidate.is_symlink() or candidate.exists():
                found.append(candidate)
    return found


def abandoned_review_limit(env=None):
    """How many unreconcilable review directories one cleanup command trims."""
    env = os.environ if env is None else env
    raw = env.get("TAUCETI_ABANDONED_REVIEW_WORK_PER_RUN")
    if raw is None:
        return ABANDONED_REVIEW_PER_RUN
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        log(f"retention: ignoring TAUCETI_ABANDONED_REVIEW_WORK_PER_RUN={raw!r}; it must be a count (0: none)")
        return ABANDONED_REVIEW_PER_RUN
    return value


class ReviewTrim:
    """One cleanup command's allowance for trimming unreconcilable review directories: a count,
    and ``ABANDONED_REVIEW_SECONDS`` from the first trim, shared by every data root it sweeps."""

    def __init__(self, count, seconds=None):
        self.left = count
        self.seconds = ABANDONED_REVIEW_SECONDS if seconds is None else seconds
        self.until = None

    def allows(self, deadline):
        if self.left <= 0 or past(deadline):
            return False
        if self.until is None:
            self.until = time.monotonic() + self.seconds
        return not past(self.until)


def _review_scratch_deletable(path, report, *, trim=False, now=None):
    """Under ``path``'s live.lock: (mount points to pass to ``remove``, the paths to remove), or
    None (noted). The paths are ``[path]``, or with ``trim`` an unreconcilable directory's inputs."""
    from . import live_use

    owner = read_json(path / "owner.json")
    if not (owner.get("finished") or live_use.owner_stopped(owner.get("process"))):
        note(report, "protected", str(path))
        return None
    publication = read_json(path / "publication.json")
    targets = [path]
    if ((path / "publication.json").exists() and publication.get("state") not in {"published", "superseded"}) or (
        not publication
        and any(
            (path / name).is_file() and read_json(path / name).get("review_changed") is not False
            for name in ("post_plan.json", "plan.json")
        )
    ):
        targets = (
            _review_inputs(path) if trim and _unreconcilable(path, owner, time.time() if now is None else now) else []
        )
        if not targets:
            note(report, "protected", f"{path}: rendered review output awaits reconciliation")
            return None
    mounts = mount_points()
    if mounts is None or any(p == path.resolve() or p.is_relative_to(path.resolve()) for p in mounts):
        note(report, "protected", str(path))
        return None
    return mounts, targets


def collect_review_scratch(cfg, report, *, dry=False):
    collect_review_scratches([cfg], report, dry=dry)


def collect_review_scratches(configs, report, *, dry=False, deadline=None, trim=None, now=None):
    """Only worker-owned review inputs; review results and outboxes live elsewhere.

    Two passes share one process inventory: the first selects directories whose owner has
    finished or stopped, the second rechecks each under its lock against an inventory begun
    after the selection, and deletes it only if no process references it.

    ``trim`` (a `ReviewTrim`: the cleanup command only, never a round's own collection) also
    removes the inputs of unreconcilable directories (`_unreconcilable`), oldest first, while it
    allows; their output stays. The rest wait for a later command."""
    candidates = []
    for cfg in configs:
        if past(deadline):
            break
        parent = cfg.state / "review-work"
        for path in children(parent, report):
            if not path.name.startswith("review-") or path.is_symlink() or not path.is_dir():
                continue
            try:
                with locked(path / "live.lock", dry=dry):
                    found = _review_scratch_deletable(path, report, trim=trim is not None and trim.left > 0, now=now)
                    if found is not None:
                        partial = found[1] != [path]
                        candidates.append((partial, (_review_stamp(path) or 0) if partial else 0, path, parent))
            except (BlockingIOError, FileNotFoundError):
                continue
            except OSError as error:
                note(report, "errors", f"{path}: {error}")
    # Ordinary scratch first, then unreconcilable output oldest first.
    candidates.sort(key=lambda item: (item[0], item[1]))
    selected = time.monotonic()
    references = ProcessReferences()
    for partial, _, path, parent in candidates:
        if partial and not trim.allows(deadline):
            note(report, "protected", f"{path}: unreconcilable review inputs, deferred to a later run")
            continue
        try:
            with locked(path / "live.lock", dry=dry):
                found = _review_scratch_deletable(path, report, trim=partial, now=now)
                if found is None:
                    continue
                mounts, targets = found
                if references.users(path, after=selected):
                    note(report, "protected", str(path))
                    continue
                if partial:
                    # The inventory may have taken the slice: check again just before deleting.
                    if not trim.allows(deadline):
                        note(report, "protected", f"{path}: unreconcilable review inputs, deferred to a later run")
                        continue
                    trim.left -= 1
                for target in targets:
                    remove(target, path if partial else parent, report, dry=dry, check_users=False, mounts=mounts)
                if partial and not dry and not _review_inputs(path):  # Staged copies count as left.
                    report["abandoned_review_work"] = report.get("abandoned_review_work", 0) + 1
        except (BlockingIOError, FileNotFoundError):
            continue
        except OSError as error:
            note(report, "errors", f"{path}: {error}")


@contextlib.contextmanager
def review_workspace(cfg):
    from .live_use import process_owner

    parent = cfg.state / "review-work"
    parent.mkdir(parents=True, exist_ok=True)
    collect_review_scratch(cfg, fresh_report())
    path = Path(tempfile.mkdtemp(prefix="review-", dir=parent))
    atomic_json(path / "owner.json", dict(process=process_owner()))
    try:
        with locked(path / "live.lock"):
            yield path
    finally:
        # The subprocess has exited. A fresh process observation still protects
        # any independently surviving reviewer that has not released its inputs.
        with contextlib.suppress(OSError):
            atomic_json(path / "owner.json", dict(finished=True))
            collect_review_scratch(cfg, fresh_report())


def _host_workers_state_dir():
    """The login user's workers state directory, even after Linux HOME isolation.

    Managed workers inherit `TAUCETI_WORKERS_STATE_DIR`; a standalone worker's isolated HOME would
    otherwise move the default beneath its own state, away from the host's policy file."""
    from .worker_manager import workers_state_dir

    if sys.platform == "linux" and not (
        os.environ.get("TAUCETI_WORKERS_STATE_DIR") or os.environ.get("XDG_STATE_HOME")
    ):
        import pwd

        return Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state" / "tauceti" / "workers"
    return workers_state_dir()


def lake_store_cap(env=None):
    """The host's cap on each worker's private Lake store, in bytes; None when unset or off.

    `TAUCETI_LAKE_STORE_CAP_GIB` overrides `cap_gib` in `<workers state>/lake-store.json`, which is
    read at every round boundary, so setting or changing it needs no restart. An invalid value is
    logged and treated as no cap: this runs inside recycling, which must not fail on it."""
    env = os.environ if env is None else env
    raw = env.get("TAUCETI_LAKE_STORE_CAP_GIB")
    source = "TAUCETI_LAKE_STORE_CAP_GIB"
    if raw is None:
        path = _host_workers_state_dir() / LAKE_STORE_POLICY
        raw = read_json(path).get("cap_gib")
        source = f"cap_gib in {path}"
    if raw is None or (isinstance(raw, str) and raw.strip().lower() in ("", "off")):
        return None
    try:
        if isinstance(raw, bool):
            raise ValueError
        value = float(raw)
    except (TypeError, ValueError):
        value = math.nan
    if not math.isfinite(value) or value < 0:
        log(f"retention: ignoring {source}={raw!r}; it must be a non-negative number of GiB (0 or off: no cap)")
        return None
    return int(value * GIB) or None


def private_bytes(root, *, limit, deadline):
    """Allocated bytes of the inodes whose every link lies under *root*: what deleting it frees.

    A file hard-linked from the shared build pool or a checkout has a link outside, so it is not
    counted. Symlinks and other filesystems are never entered. Returns (bytes, verdict): "over"
    once the count passes *limit* (the walk stops there), "under" after a complete walk, and
    "unknown" when *deadline* (time.monotonic()) passed first."""
    root = Path(root)
    try:
        device = root.lstat().st_dev
    except FileNotFoundError:
        return 0, "under"
    total = 0
    shared = {}  # (dev, ino) -> [links seen under root, st_nlink, bytes]
    stack = [root]
    while stack:
        if time.monotonic() > deadline:
            return total, "unknown"
        directory = stack.pop()
        try:
            entries = os.scandir(directory)
        except (FileNotFoundError, NotADirectoryError):
            continue
        with entries:
            for seen, entry in enumerate(entries):
                # Lake's artifacts/ is one flat directory, so the deadline is checked within it too.
                if seen % 1024 == 1023 and time.monotonic() > deadline:
                    return total, "unknown"
                try:
                    info = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    if info.st_dev == device:
                        stack.append(entry.path)
                    continue
                if not stat.S_ISREG(info.st_mode):
                    continue
                # Allocated bytes; zero is real (a sparse file), only a missing field falls back.
                blocks = getattr(info, "st_blocks", None)
                size = info.st_size if blocks is None else blocks * 512
                if info.st_nlink <= 1:
                    total += size
                    if total > limit:
                        return total, "over"
                else:
                    row = shared.setdefault((info.st_dev, info.st_ino), [0, info.st_nlink, size])
                    row[0] += 1
    total += sum(size for seen, links, size in shared.values() if seen >= links)
    return total, ("over" if total > limit else "under")


def lake_store_over_cap(cfg, *, now, dry=False):
    """The worker's private Lake store, as [(path, anchor)], when it holds more than the host's cap.

    Only the default store under the worker's own home is measured (`cache_roots`), never an
    operator-supplied `LAKE_CACHE_DIR`. Deleting it keeps the build tree: the next preparation links
    the pool's artifacts back in, and only what the store alone held is rebuilt or copied again."""
    cap = lake_store_cap()
    if cap is None:
        return []
    lake = [(path, anchor) for path, anchor in cache_roots(cfg) if path.name == "lake"]
    if not lake or lake[0][0].is_symlink() or not lake[0][0].is_dir():
        return []
    marker = cfg.state / LAKE_STORE_MARKER
    checked = read_json(marker).get("checked_at")
    if isinstance(checked, (int, float)) and math.isfinite(checked) and 0 <= now - checked < LAKE_STORE_CHECK_SECONDS:
        return []
    started = time.monotonic()
    measured, verdict = private_bytes(lake[0][0], limit=cap, deadline=started + LAKE_STORE_WALK_SECONDS)
    if not dry:
        with contextlib.suppress(OSError):
            atomic_json(
                marker,
                dict(checked_at=now, private_bytes=measured, verdict=verdict, cap_bytes=cap),
            )
    if verdict == "unknown":
        log(f"retention: Lake store size check stopped after {LAKE_STORE_WALK_SECONDS:.0f}s; retrying later")
        return []
    if verdict != "over":
        return []
    log(
        f"retention: {cfg.wid}'s Lake store alone holds over {measured / GIB:.1f} GiB, past the "
        f"{cap / GIB:g} GiB cap; clearing it (the build tree stays)"
    )
    return lake


def recycle(cfg, *, now=None, dry=False, live=False):
    """At a round boundary, a generation expires even if short rounds kept using it.

    ``live``: the worker's own loop calls this between its rounds. A pressure request then leaves
    its default Lake store alone (``pressure_roots``)."""
    now = time.time() if now is None else now
    marker = cfg.state / "cache-generation.json"
    row = read_json(marker)
    born = row.get("started_at")
    report = fresh_report(now)
    from .live_use import CACHE_DIRS, CACHE_TOP

    anchor = cfg.checkout.parent.parent if legacy_project() else cfg.state
    pending = [(cfg.checkout.with_name(cfg.checkout.name + ".retention-deleting"), anchor)]
    pending += [(path.with_name(path.name + ".retention-deleting"), root) for path, root in cache_roots(cfg)]
    pending += [
        (cfg.checkout / name, anchor) for name in CACHE_DIRS | CACHE_TOP if name.endswith(".retention-deleting")
    ]
    pending = [(path, root) for path, root in pending if path.exists() and safe(path, root)]
    valid = isinstance(born, (float, int)) and math.isfinite(born)
    from .activity import root as activity_root

    request = read_json(activity_root() / "cache-pressure.json")
    devices = {str(cfg.state.stat().st_dev)}
    with contextlib.suppress(OSError):
        devices.add(str(cfg.checkout.stat().st_dev))
    last_pressure = row.get("last_pressure_at", 0)
    if not isinstance(last_pressure, (float, int)) or not math.isfinite(last_pressure) or last_pressure > now:
        last_pressure = 0
    from .cache_storage import CRITICAL, LOW, headroom

    critical = False
    for location in (cfg.state, cfg.checkout):
        while not location.exists():
            location = location.parent
        usage = shutil.disk_usage(location)
        latched = read_json(activity_root() / f"critical-{location.stat().st_dev}.json").get("active", False)
        critical |= usage.free < headroom(usage.total, CRITICAL) or (
            latched and usage.free < headroom(usage.total, LOW, scaled=False)
        )
    # Emergency reclamation must not depend on collector availability or its records.
    # Ordinary pressure still targets one worker and preserves young build trees.
    forced = (critical and (not valid or now - last_pressure > 300)) or (
        (not request.get("devices") or bool(devices.intersection(request["devices"])))
        and ("workers" not in request or cfg.wid in request["workers"])
        and request.get("until", 0) > now
        and (not valid or request.get("requested_at", 0) > last_pressure)
    )
    over_cap = lake_store_over_cap(cfg, now=now, dry=dry)
    if valid and not forced and now - born < LIFETIME and not pending and not over_cap:
        return report
    # Deleting this worker's caches: a between-rounds relink must not be walking them.
    from .background_relink import paused

    with contextlib.nullcontext(True) if dry else paused(cfg.state) as idle:
        if not idle:
            note(report, "protected", f"{cfg.state}: a between-rounds relink holds the build tree")
            return report
        # These paths were renamed only after being eligible for disposal. Retry them without
        # removing younger replacement workspaces.
        for path, root in pending:
            remove(path, root, report, dry=dry)
        for path, root in over_cap:
            remove(path, root, report, dry=dry)
        if not valid and not forced:
            if not dry:
                try:
                    atomic_json(marker, dict(started_at=now))
                except OSError as error:
                    note(report, "errors", str(error))
            return report
        if not forced and now - born < LIFETIME:
            return report
        cache_result = fresh_report(now)
        private_only = forced and not critical and (not valid or now - born < LIFETIME)
        if private_only:
            # Drop old private artifact-store references, retaining the warm build tree.
            for path, anchor in pressure_roots(cfg, live=live):
                remove(path, anchor, cache_result, dry=dry)
        else:
            evict_workspace(cfg, cache_result, dry=dry)
        merge_report(report, cache_result)
        # A blocked candidate must not keep every other cache in an expired generation. Renamed
        # deletions retry independently; paths still in use can wait for the next generation boundary.
        if not dry:
            try:
                atomic_json(
                    marker,
                    dict(
                        started_at=born if valid and private_only else now,
                        last_pressure_at=now if forced else row.get("last_pressure_at", 0),
                    ),
                )
            except OSError as error:
                note(report, "errors", str(error))
        return report


IDLE_TRASH = ".idle-reclaim.retention-deleting"


def worker_build_trees(cfg):
    """[(checkouts, [(tree, trash)])] of the generated data through which a worker links pool
    entries: each of its checkouts' `.lake/build`, in place or parked between rounds, and last its
    default Lake store (checkouts None: it serves them all). Dependency checkouts
    (`.lake/packages`) stay: they are not pool data and are slow to restore.

    Each tree is staged for deletion outside the `.lake` a round may move (`round_worktrees._park`),
    beside its checkout on the same filesystem, under a name only this collector uses, so neither
    a round nor ``recycle`` races it."""
    checkouts = [cfg.checkout]
    with contextlib.suppress(OSError):
        sources = cfg.state / "sources"
        if sources.is_dir() and not sources.is_symlink():
            # Also a source whose released worktree left only its parked `.lake` behind.
            checkouts += sorted(p / "checkout" for p in sources.iterdir() if p.is_dir() and not p.is_symlink())
    groups = []
    for checkout in checkouts:
        parked = checkout.with_name(checkout.name + ".lake-between-rounds")
        groups.append(
            (
                [checkout, parked],
                [
                    (checkout / ".lake/build", checkout.with_name(checkout.name + ".build" + IDLE_TRASH)),
                    (parked / "build", checkout.with_name(checkout.name + ".parked-build" + IDLE_TRASH)),
                ],
            )
        )
    stores = [path for path, _ in cache_roots(cfg) if path.name == "lake"]
    groups.append((None, [(path, path.with_name(path.name + IDLE_TRASH)) for path in stores]))
    return groups


def below_low_water(path):
    """Free space under the low-water mark: where admission's critical latch holds new rounds back
    (`cache_storage.LOW` unscaled, 15% or at most 40 GiB)."""
    from .cache_storage import LOW, headroom

    while not path.exists():
        path = path.parent
    usage = shutil.disk_usage(path)
    return usage.free < headroom(usage.total, LOW, scaled=False)


def reclaim_idle_build_trees(
    configs, report, *, opened, dry=False, deadline=None, force=False, keep=(), locks_held=False, claimants=None
):
    """Below the low-water mark, delete the build trees and Lake stores of every worker with no
    round running (`worker_build_trees`); returns the bytes freed. The pool's names alone free
    nothing while an idle checkout links the same files (chungus2, 22 December 2026: 135 GiB of a
    160 GiB pool was linked from idle checkouts, and a collection deleted 10,657 entries for 0
    bytes), so this runs before pool collection, which then deletes entries only the pool links.

    A worker is idle when no process has its `round.lock` open and this collector can take that
    lock and its build-tree lock (stopping a between-rounds relink). A checkout any process uses
    (a working directory or open file anywhere in it, or in its parked `.lake`) keeps its trees,
    and then the worker's Lake store too. Both locks are held only to rename each tree aside: a
    loop's next round waits for `round.lock` (`ROUND_LOCK_WAIT`) and then prepares a cold tree,
    while the staged trees are deleted after the locks are released, within ``deadline``; a later
    run finishes what is left. Only the free space of a tree's own filesystem decides, unless
    ``force`` (`release_pool`, which also passes the paths to ``keep`` and allows only the
    `release_kind` paths, and leaves the deletions earlier runs staged to the automatic
    collector). With ``locks_held`` the caller holds every worker's `round.lock` and build-tree
    lock already. ``claimants`` (default ``configs``) are every configuration whose claim on a
    tree counts, deleted or not. The cost is a rehydrated or rebuilt tree at each such worker's next round.
    Linux only: the build-tree lock and the worker's home layout are only certain there."""
    if opened is None or sys.platform != "linux":
        return 0  # without open-file observations, no tree can be judged unused
    from .background_relink import paused

    references, mounts, freed, workers = ProcessReferences(), mount_points(), 0, []
    if mounts is None:
        return 0
    # A path two configurations claim (roots sharing a data directory) has no single owner whose
    # locks would make it safe: leave it.
    claims = {}
    for cfg in configs if claimants is None else claimants:
        for _, trees in worker_build_trees(cfg):
            for tree, _ in trees:
                key = os.path.realpath(tree)
                claims[key] = claims.get(key, 0) + 1

    def mounted(path):
        target = canonical_candidate(path)
        return path.is_mount() or any(point == target or point.is_relative_to(target) for point in mounts)

    def drain(trash):
        nonlocal freed
        if mounted(trash):
            note(report, "protected", f"{trash}: mounted")
            return
        before = free_bytes(trash.parent)
        if not dry and not _drain(trash, deadline):
            report.setdefault("deferred", []).append("idle-build-trees")
        freed += max(0, free_bytes(trash.parent) - before)

    for cfg in configs:
        try:
            if not cfg.state.is_dir() or cfg.state.is_symlink():
                continue
            groups = worker_build_trees(cfg)
            # A deletion an earlier run left behind is disposable and used by nothing. A release
            # leaves it to the automatic collector: it deletes only what it selected and kept not.
            for _, trees in groups if not force else ():
                for _, trash in trees:
                    if trash.is_dir() and not trash.is_symlink() and not past(deadline):
                        drain(trash)
            groups = [
                (checkouts, [(tree, trash) for tree, trash in trees if tree.is_dir() and not tree.is_symlink()])
                for checkouts, trees in groups
            ]
            groups = [
                (
                    checkouts,
                    [
                        (tree, trash)
                        for tree, trash in trees
                        if not (trash.exists() or trash.is_symlink())
                        and claims.get(os.path.realpath(tree), 0) == 1
                        and (force or below_low_water(tree))
                        and not (force and (kept(tree, keep) or release_kind(tree, [cfg]) is None))
                    ],
                )
                for checkouts, trees in groups
            ]
            if not any(trees for _, trees in groups):
                continue
            if past(deadline):
                report.setdefault("deferred", []).append("idle-build-trees")
                break
            round_lock = cfg.state / "round.lock"
            with contextlib.suppress(FileNotFoundError):
                info = round_lock.stat()
                if (info.st_dev, info.st_ino) in opened and not locks_held:
                    note(report, "protected", f"{cfg.state}: a round is running")
                    continue
            renamed = []
            with (
                contextlib.nullcontext() if locks_held else locked(round_lock, dry=dry),
                contextlib.nullcontext(True) if dry or locks_held else paused(cfg.state) as idle,
            ):
                if not idle:
                    note(report, "protected", f"{cfg.state}: a between-rounds relink holds the build tree")
                    continue
                locked_at, used = time.monotonic(), False
                for checkouts, trees in groups:
                    if checkouts is None:
                        users = ["a checkout of this worker is in use"] if used else []
                    else:
                        users = [
                            user
                            for path in checkouts
                            if path.exists()
                            for user in references.users(path, after=locked_at)
                        ]
                        used = used or bool(users)
                    for tree, trash in trees:
                        users = users or references.users(tree, after=locked_at)
                        used = used or bool(users)
                        if users or mounted(tree):
                            note(report, "protected", f"{tree}: in use" if users else f"{tree}: mounted")
                            continue
                        if not dry:
                            tree.rename(trash)
                            fd = os.open(trash.parent, os.O_RDONLY | os.O_DIRECTORY)
                            try:
                                os.fsync(fd)
                            finally:
                                os.close(fd)
                        renamed.append(trash)
                        note(report, "removed", str(tree))
            for trash in renamed:
                drain(trash)
            if renamed:
                workers.append(str(cfg.state))
        except BlockingIOError:
            note(report, "protected", f"{cfg.state}: a round is running")
        except OSError as error:
            note(report, "errors", f"{cfg.wid}: {error}")
    if "deferred" in report:
        report["deferred"] = list(dict.fromkeys(report["deferred"]))
    if workers or freed:
        report["idle_build_trees"] = dict(workers=workers, freed_bytes=freed)
    return freed


def worker_configs():
    """Discover removed workers too; resolve only the roots, not their children."""
    base = Config.resolve()
    root = worker_state_root().resolve()
    checkout_root = (legacy_data_root(HERE) / "checkouts").resolve() if legacy_project() else root
    ids = (
        {
            p.name
            for p in root.iterdir()
            if p.is_dir()
            and not p.is_symlink()
            and any((p / name).exists() for name in ("home", "checkout", "round.lock", "instance.lock"))
        }
        if root.exists()
        else set()
    )
    if legacy_project() and checkout_root.exists():
        ids.update(
            p.name for p in checkout_root.iterdir() if p.is_dir() and not p.is_symlink() and (p / "TauCeti").is_dir()
        )
    for wid in sorted(ids):
        state = root / wid
        checkout = checkout_root / wid / "TauCeti" if legacy_project() else state / "checkout"
        yield dataclasses.replace(
            base,
            wid=wid,
            state=state,
            checkout=checkout,
            data_home=state / "home",
            logdir=(legacy_data_root(HERE) / "logs").resolve() / wid if legacy_project() else state / "logs",
        )


# Continuation and recovery state from older releases. Rounds are all-or-nothing now: work an agent
# pushed is on the remote, and anything else is abandoned with the round. Older releases kept:
# verification continuations (durable jobs, their locks and indexes, preserved candidate workspaces,
# incomplete-copy markers, Bubble source checkpoints), unfinished-source recovery records with their
# index, cleanup queues and checkout attribution, retained ("moved aside") checkouts, and provider
# conversation identities for resuming repairs. All of it is only ever deleted, never migrated.
LEGACY_VERIFICATION = (
    "verification-pending",
    "verification-copy-incomplete",
    "verification-job-index",
    "verification-storage-generations",
    "verification-storage",
    "verification-candidates",
    "verification-jobs",
    "verification-checkpoints",
    "verification-checkpoint-locks",
)
LEGACY_RECOVERY = (
    "recovery",
    "recovery-index",
    "recovery-index.lock",
    "recovery-cleanup",
    "recovery-save.lock",
    "recovery-prepared.json",
    "recovery-preparation.json",
    "checkout-owners",
    "provider-conversations",
    "retained-checkouts",
)
LEGACY = LEGACY_VERIFICATION + LEGACY_RECOVERY


def _purge(parent, root, names, report, *, dry=False):
    for name in names:
        path = parent / name
        if path.is_symlink():
            note(report, "protected", str(path))
        elif path.exists() or path.with_name(name + ".retention-deleting").exists():
            remove(path.with_name(name + ".retention-deleting"), root, report, dry=dry)
            remove(path, root, report, dry=dry)


def purge_legacy(state, report, *, dry=False, checkout=None):
    """Delete legacy continuation and recovery state of the worker whose state is ``state``.

    That is everything in ``LEGACY`` under ``state``, its Bubble ``verification-state`` and its
    native forge sources (``sources/<id>/``), the
    retained checkouts beside the progress roadmap clone, and, given the worker's ``checkout``, the
    retained checkouts beside it. Every path goes through ``remove``: no deletion through a symlink,
    of a mount point or of a tree a live process still uses (such a tree is reported protected and
    retried next time). Removal restores owner write and search permission first, so read-only
    trees and OverlayFS work directories (mode 000) are deleted too. Candidate trees only link into
    shared Mathlib and immutable installations by symlink, which deletion never follows; hard links
    into a workspace lose only the candidate's own name.
    """
    members = [state, state / "verification-state"]
    # A native forge source keeps the same layout under state/sources/<id>/.
    sources = state / "sources"
    with contextlib.suppress(OSError):
        if safe(sources, state) and sources.is_dir():
            members += [path for path in sorted(sources.iterdir()) if path.is_dir() and not path.is_symlink()]
    for member in members:
        if member != state and not safe(member, state):
            continue
        if not member.is_dir() or member.is_symlink():
            continue
        _purge(member, state, LEGACY, report, dry=dry)
    progress = state / "progress"
    if safe(progress, state) and progress.is_dir():
        _purge(progress, state, ("retained-checkouts",), report, dry=dry)
    if checkout is not None:
        parent = Path(checkout).parent
        with contextlib.suppress(OSError):
            if parent != state and parent.is_dir() and safe(parent, parent.parent):
                _purge(parent, parent.parent, ("retained-checkouts",), report, dry=dry)
    return report


def purge_legacy_host(report, *, dry=False):
    """Delete the host-local ledger older releases kept for verification checkpoints."""
    import pwd

    # TAUCETI_VERIFY_STORAGE_DIR moved the ledger (tests point it at scratch); only that is deleted.
    configured = os.environ.get("TAUCETI_VERIFY_STORAGE_DIR")
    if configured:
        path = Path(configured)
        parent = path.parent
        if path.name != "verification-storage":
            return report
    else:
        parent = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local/state/tauceti"
        path = parent / "verification-storage"
    with contextlib.suppress(OSError):
        if parent.is_dir() and not parent.is_symlink() and (path.exists() or path.is_symlink()):
            _purge(parent, parent, (path.name,), report, dry=dry)
    return report


def past(deadline):
    return deadline is not None and time.monotonic() >= deadline


def remaining(deadline, cap):
    """A phase's time slice: at most ``cap`` seconds, and never past the run's deadline."""
    return cap if deadline is None else max(0.0, min(cap, deadline - time.monotonic()))


def sweep(*, dry=False, now=None, diagnostics_only=False, shared=True, shared_configs=None, deadline=None, trim=None):
    """``deadline`` (time.monotonic()) bounds the whole sweep: each phase checks it before
    starting and the remaining phases are reported as deferred to the next run.
    ``trim`` (a `ReviewTrim`) lets one command share its review trimming allowance across roots."""
    from . import activity, shared_mathlib

    now = time.time() if now is None else now
    report = fresh_report(now)

    def defer(phase):
        if not past(deadline):
            return False
        report.setdefault("deferred", []).append(phase)
        return True

    opened = open_files()
    mounts = mount_points()
    configs = list(worker_configs())
    if not diagnostics_only:
        if not defer("legacy-host-ledger"):
            purge_legacy_host(report, dry=dry)
        if shared and not defer("shared-caches"):
            from .cache_storage import collect

            # The shared caches get half of the remaining time, so the per-worker phases below
            # (recycling, retired checkouts, logs, transcripts) always run too.
            shared_deadline = None if deadline is None else time.monotonic() + remaining(deadline, math.inf) / 2
            try:
                storage = collect(
                    configs if shared_configs is None else shared_configs,
                    dry=dry,
                    now=now,
                    opened=opened,
                    deadline=shared_deadline,
                    run_deadline=deadline,
                )
                merge_report(report, storage)
                report.update(
                    {
                        key: value
                        for key, value in storage.items()
                        if key
                        not in (
                            "at",
                            "removed",
                            "protected",
                            "errors",
                            "removed_count",
                            "protected_count",
                            "errors_count",
                            "deferred",
                        )
                    }
                )
                report.setdefault("deferred", []).extend(storage.get("deferred", []))
            except (OSError, ValueError) as error:
                note(report, "errors", f"shared cache cleanup: {error}")

    # Before the per-worker phases, so one process inventory serves every worker's review scratch.
    if diagnostics_only or trim is None:
        trim = ReviewTrim(0 if diagnostics_only else abandoned_review_limit())
    collect_review_scratches(configs, report, dry=dry, deadline=deadline, trim=trim)
    for cfg in configs:
        if defer(f"worker {cfg.wid}"):
            continue
        try:
            if not safe(cfg.state, cfg.state.parent):
                continue
            if not diagnostics_only:
                # Live workers too: nothing uses this state any more, and remove() still spares
                # symlinks, mount points and any tree an older helper process still has open.
                purge_legacy(cfg.state, report, dry=dry, checkout=cfg.checkout)
            if diagnostics_only or not workspace_idle(cfg, opened):
                raise BlockingIOError  # Live loops recycle their own caches at ordinary boundaries.
            generation = read_json(cfg.state / "cache-generation.json").get("started_at")
            round_lock = cfg.state / "round.lock"
            grace = generation if isinstance(generation, (int, float)) and math.isfinite(generation) else now
            idle_since = max(round_lock.stat().st_mtime, grace) if round_lock.exists() else grace
            with locked(round_lock, dry=dry):
                # A running loop owns instance.lock even between rounds. Retired or one-shot workers
                # have no such owner: after three idle days their saved checkout is a candidate.
                discard = isinstance(idle_since, (int, float)) and now - idle_since >= LIFETIME
                result = recycle(cfg, now=now, dry=dry)
                merge_report(report, result)
                collect_retired(cfg, report, now=now, dry=dry, discard_checkout=discard)
        except BlockingIOError:
            if not diagnostics_only:
                note(report, "protected", str(cfg.state))
        except (OSError, ValueError, TypeError) as error:
            note(report, "errors", f"{cfg.wid}: {error}")
        expire_transcripts(cfg, report, now=now, dry=dry, opened=opened, mounts=mounts)
        # Diagnostic paths have their own independent references and leases. One disappearing
        # telemetry file or inaccessible directory must not skip other roots or workers.
        for root in (cfg.logdir, cfg.state / "verification", cfg.state / "verification-state" / "verification"):
            try:
                if not root.is_dir() or root.is_symlink():
                    continue
                if root != cfg.logdir and not safe(root, cfg.state):
                    continue
                if opened is None:
                    note(report, "protected", str(root))
                    continue
            except OSError as error:
                note(report, "errors", f"{root}: {error}")
                continue
            for path in children(root, report):
                try:
                    if path.is_symlink() or now - path.stat().st_mtime < LIFETIME:
                        continue
                    if diagnostics_only and not path.is_file():
                        continue
                    if root == cfg.logdir and (not path.is_file() or path.suffix != ".log"):
                        continue
                    if path.is_dir() and (path / "live.lock").exists():
                        try:
                            with locked(path / "live.lock", dry=dry):
                                remove(path, root, report, dry=dry)
                        except BlockingIOError:
                            note(report, "protected", str(path))
                    else:
                        remove(path, root, report, dry=dry, opened=opened if path.is_file() else None, mounts=mounts)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError, TypeError) as error:
                    note(report, "errors", f"{path}: {error}")
    try:
        for path in (
            ()
            if not shared or diagnostics_only or not shared_mathlib.root().is_dir()
            else shared_mathlib.collect(shared_mathlib.root(), max_age=LIFETIME, now=now, dry_run=dry)
        ):
            note(report, "removed", path)
    except OSError as error:
        note(report, "errors", str(error))
    if shared and not diagnostics_only:
        from .shared_repositories import review_mathlib_cache

        try:
            from runner.source_cache import collect as collect_review_sources

            sources = collect_review_sources(review_mathlib_cache(), now=now, dry=dry)
            for category, values in sources.items():
                for value in values:
                    note(report, category, value)
        except (ImportError, OSError, ValueError) as error:
            note(report, "errors", f"review source cleanup: {error}")
    if shared:
        from .worker_manager import workers_state_dir

        log_root = workers_state_dir().resolve() / "logs"
        if opened is None:
            note(report, "protected", str(log_root))
        else:
            for directory in children(log_root, report):
                try:
                    if directory.is_symlink() or not directory.is_dir():
                        continue
                except OSError as error:
                    note(report, "errors", f"{directory}: {error}")
                    continue
                for path in children(directory, report):
                    try:
                        if not path.name.startswith("work-") or path.suffix != ".log":
                            continue
                        if not path.is_symlink() and path.is_file() and now - path.stat().st_mtime >= LIFETIME:
                            remove(path, log_root, report, dry=dry, opened=opened, mounts=mounts)
                    except FileNotFoundError:
                        continue
                    except OSError as error:
                        note(report, "errors", f"{path}: {error}")
    if not dry:
        base = worker_state_root()
        while not base.exists():
            base = base.parent
        report["free_bytes"] = shutil.disk_usage(base).free
        atomic_json(activity.root() / "cleanup.json", report)
        activity.emit("storage_cleanup", **report)
    return report


FALLBACK_INTERVAL = 3600  # the installed timer's cadence
TIMER_SECONDS = 2400  # an installed timer run's deletion budget, inside its hour
TIMER_TIMEOUT = 3300  # systemd stops a run that has not finished by then
FALLBACK_RETRY = 300  # after a start that never reported back
# One fallback run's budget, the timer's: a full inventory that missed its deadline may use the
# whole run, and on a loaded 96-core host the walk takes about 17 minutes (58M names), more than a
# 15-minute run allows. Runs without a walk end within minutes; durable cursors resume the rest.
FALLBACK_SECONDS = TIMER_SECONDS
FALLBACK_LOG_BYTES = 1024**2
# The installed timer's environment: project selection and shared roots, nothing worker-specific.
COLLECTOR_ENV = frozenset(
    {
        "PYTHONPATH",
        "TAUCETI_PROJECT_STATE",
        "TAUCETI_LEGACY_DATA_ROOT",
        "TAUCETI_REPO",
        "TAUCETI_ACTIVITY_DIR",
        "TAUCETI_SHARED_MATHLIB_ROOT",
        "TAUCETI_REVIEW_MATHLIB_CACHE",
        "TAUCETI_SHARED_REPOSITORIES_DIR",
        "TAUCETI_GITHUB_SHARED_DIR",
        "TAUCETI_WORKERS_STATE_DIR",
        "TAUCETI_ABANDONED_REVIEW_WORK_PER_RUN",
        "XDG_STATE_HOME",
        "PATH",
        "TAUCETI_BUILD_CACHE_ROOT",
        "TAUCETI_CACHE_MAX_GIB",
        "TAUCETI_CACHE_FREE_FLOOR_GIB",
        "TAUCETI_CACHE_INVENTORY_HOURS",
        "TAUCETI_CACHE_CAP_INVENTORY_HOURS",
    }
)
# Beyond the timer's set: what a user session supplies to a systemd unit implicitly.
_SESSION_ENV = ("USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_RUNTIME_DIR")


def _covered_root():
    return str(legacy_data_root().resolve())


def _stamp(value):
    """A recorded time, or 0 when missing, malformed, non-finite or in the future."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    # Compare before math.isfinite, which overflows on integers too large for a float.
    if isinstance(value, float) and not math.isfinite(value):
        return 0
    return value if 0 <= value <= time.time() + 60 else 0


# Starts of the installed collector service a request may trigger: every round start asks, which on
# a host with dozens of workers would otherwise run the collector back to back.
ROUND_REQUEST_SPACING = 1200
PRESSURE_REQUEST_SPACING = 300  # low disk headroom (cache_storage.admit)


# Installations sharing an activity directory (on a Fleet host, the Fleet worker manager's root and
# a separate `tauceti workers` manager's root) record their data roots here, and the installed
# collector unit collects every recorded root, whichever manager wrote the unit last. Before, the
# unit covered only that manager's root, and the other's round-start fallback kept finding the
# unit's run holding cleanup.lock (chungus2, 22 December 2026: worker2's 36 GiB Lake store, under
# ~/TauCetiWorker, was never collected while free space fell to 18 GiB).
CLEANUP_ROOTS = "cleanup-roots.json"
ROOT_REGISTRATION_REFRESH = 6 * 3600  # a round start rewrites its root's stamp at most this often
ROOT_REGISTRATION_LIFETIME = 30 * 86400  # a root no round has started in for this long is dropped
# A fallback run that finds another collector running waits for it, then collects its own root,
# rather than exit: the unit's run can take most of an hour, and the root would go uncollected.
FALLBACK_LOCK_WAIT = TIMER_TIMEOUT
FALLBACK_LOCK_POLL = 30


def register_root(directory=None):
    """Record this installation's data root for the installed collector (``CLEANUP_ROOTS``)."""
    from .activity import root

    if not legacy_project():
        return  # a project's collector covers its own state only
    directory = root() if directory is None else directory
    path, covered, now = directory / CLEANUP_ROOTS, _covered_root(), time.time()
    rows = read_json(path).get("roots")
    if isinstance(rows, dict) and now - _stamp(rows.get(covered)) < ROOT_REGISTRATION_REFRESH:
        return
    with locked(directory / "cleanup-roots.lock"):
        rows = read_json(path).get("roots")
        rows = {
            key: value
            for key, value in (rows.items() if isinstance(rows, dict) else ())
            if isinstance(key, str) and now - _stamp(value) < ROOT_REGISTRATION_LIFETIME
        }
        rows[covered] = now
        atomic_json(path, dict(roots=rows))


def _unit_digest():
    """The installed unit file's digest. There is one unit per user: an installation using another
    activity directory may have rewritten it since this directory's record, so the record vouches
    for the registry only while the unit is still the one it describes."""
    import hashlib

    from .worker_manager import _service_path

    try:
        return hashlib.sha256((_service_path().parent / "tauceti-cleanup.service").read_bytes()).hexdigest()
    except OSError:
        return None


def registered_roots():
    """Recorded data roots (``register_root``) that are still this user's, resolved."""
    from .activity import root

    rows = read_json(root() / CLEANUP_ROOTS).get("roots")
    now, found = time.time(), []
    for value, seen in rows.items() if isinstance(rows, dict) else ():
        if not isinstance(value, str) or now - _stamp(seen) >= ROOT_REGISTRATION_LIFETIME:
            continue
        path = Path(value)
        try:
            if not path.is_absolute() or path.is_symlink() or not path.is_dir() or path.stat().st_uid != os.getuid():
                continue
            # Its parts may be links (Fleet's migration links them): each must lead to this user's
            # own directory, or the collector would delete inside someone else's data.
            parts = [path / part for part in DATA_PARTS if (path / part).exists()]
            if all(part.is_dir() and part.resolve().stat().st_uid == os.getuid() for part in parts):
                found.append(path.resolve())
        except OSError:
            continue
    return found


def request_cleanup(*, fallback=False, spacing=PRESSURE_REQUEST_SPACING):
    """Ask the collector to run asynchronously, without a disk scan.

    Most installations have no collector service (macOS, Docker, one-off rounds, Linux without
    `workers service install`). With ``fallback`` the caller accepts starting the collector as a
    detached low-priority process instead, at most once per FALLBACK_INTERVAL for its data root."""
    from .activity import root

    directory = root()
    try:
        with contextlib.suppress(OSError, BlockingIOError):
            register_root(directory)
        service = read_json(directory / "cleanup-service.json")
        if not service.get("installed"):
            if fallback:
                _fallback_collector(directory)
            return  # Do not invoke a global unit for an uninstalled/isolated project.
        covered = service.get("root") == _covered_root() or (
            legacy_project()
            and service.get("registered_roots")
            and service.get("unit") == _unit_digest()
            and _covered_root() in map(str, registered_roots())
        )
        if fallback and not covered:
            # A unit from before the root registry covers only the installation that wrote it.
            _fallback_collector(directory)
        with locked(directory / "cleanup-request.lock"):
            marker = directory / "cleanup-request.json"
            previous = read_json(marker)
            now = time.time()
            start = now - previous.get("started_at", previous.get("at", 0)) >= spacing
            atomic_json(
                marker, dict(at=now, started_at=now if start else previous.get("started_at", previous.get("at", 0)))
            )
            if not start:
                return
            subprocess.run(
                ["systemctl", "--user", "start", "--no-block", "tauceti-cleanup.service"],
                capture_output=True,
                timeout=3,
                check=False,
            )
    except Exception:
        pass  # Best effort: cleanup scheduling never affects ordinary worker progress.


def _fallback_marker(directory):
    import hashlib

    key = hashlib.sha256(_covered_root().encode()).hexdigest()[:16]
    return directory / f"cleanup-fallback-{key}.json"


def _collector_env(directory):
    """Reproduce the timer's context rather than the calling worker's isolated one."""
    import pwd

    source = self_env()
    env = {key: value for key, value in source.items() if key in COLLECTOR_ENV or key in _SESSION_ENV}
    env["HOME"] = pwd.getpwuid(os.getuid()).pw_dir  # the worker may run with an isolated HOME
    env["TAUCETI_ACTIVITY_DIR"] = str(directory)
    env["TAUCETI_LEGACY_DATA_ROOT"] = _covered_root()
    return env


def _fallback_collector(directory):
    """Start `cleanup --all-data-roots` like the timer would: hourly, niced, idle I/O, bounded.

    cleanup.lock still serialises collectors, so a start racing a running one exits at once.
    A start counts only once the collector reports back; until then it is retried after
    FALLBACK_RETRY, so one failed launch cannot suppress cleanup for an hour."""
    if os.environ.get("TAUCETI_BACKGROUND_CLEANUP", "").lower() == "off":
        return
    marker = _fallback_marker(directory)
    try:
        with locked(_fallback_lease(marker)):
            pass
    except BlockingIOError:
        return  # this root's fallback is still waiting or running
    with locked(directory / "cleanup-request.lock"):
        now = time.time()
        row = read_json(marker)
        completed, attempted = _stamp(row.get("completed_at")), _stamp(row.get("attempted_at"))
        if now - completed < FALLBACK_INTERVAL or now - attempted < FALLBACK_RETRY:
            return
        atomic_json(marker, {**row, "attempted_at": now})
    from .paths import self_argv

    argv = self_argv("cleanup", "--all-data-roots", "--max-seconds", FALLBACK_SECONDS, "--fallback-marker", marker)
    if sys.platform == "linux" and shutil.which("ionice"):
        argv = ["ionice", "-c3", *argv]
    if shutil.which("nice"):
        argv = ["nice", "-n", "10", *argv]
    log_path = directory / "cleanup-fallback.log"
    with contextlib.suppress(OSError):
        if log_path.stat().st_size > FALLBACK_LOG_BYTES:
            log_path.replace(log_path.with_suffix(".log.1"))
    with log_path.open("ab") as output:
        child = subprocess.Popen(
            argv,
            env=_collector_env(directory),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            start_new_session=True,
            close_fds=True,
        )
    # Reap the child whenever it exits, even in a long-lived `work --loop` or manager.
    threading.Thread(target=child.wait, name="cleanup-fallback-reaper", daemon=True).start()


def _fallback_lease(marker):
    """Held by a fallback collector for its whole life, waiting included."""
    return Path(marker).with_suffix(".lock")


def report_fallback(marker, report):
    """Called by the collector a fallback started, once its run finished."""
    if marker is None:
        return
    row = {key: value for key, value in read_json(marker).items() if key not in ("blocked_at", "gave_up_at")}
    errors = len(report.get("errors", [])) if isinstance(report, dict) else 0
    atomic_json(marker, {**row, "completed_at": time.time(), "errors": errors})


def pressure_cleanup():
    """Preparation invokes this only after a concrete ENOSPC; never touches its active workspace."""
    try:
        run(diagnostics_only=True)
    except (OSError, Die) as error:
        log(f"retention: disk-pressure cleanup deferred: {error}")


def free_bytes(path):
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free


def root_lock(state_root, *, dry=False):
    """cleanup.lock is per activity directory. Installations sharing a data root through different
    activity directories must still never collect it concurrently, so each collected worker-state
    root carries its own lock too; run_all() takes them in sorted order, so none can deadlock."""
    return locked(Path(state_root).resolve() / ".cleanup.lock", dry=dry)


def run(*, dry=False, diagnostics_only=False, deadline=None):
    from .activity import pin_root, root

    pin_root()
    with locked(root() / "cleanup.lock", dry=dry), root_lock(worker_state_root(), dry=dry):
        before = free_bytes(worker_state_root())
        report = sweep(dry=dry, diagnostics_only=diagnostics_only, deadline=deadline)
        if not diagnostics_only:
            retire_roots(report, dry=dry, deadline=deadline)
            sweep_legacy_check_scratch(report, dry=dry, deadline=deadline)
        report["free_before_bytes"] = before
        if not dry and not diagnostics_only:
            report["free_bytes"] = free_bytes(worker_state_root())
            atomic_json(root() / "cleanup.json", report)
        return report


RELEASE_KINDS = ("build tree", "Lake store", "pool entry")


def release_kind(path, configs, pool=None):
    """The kind of a path `release_pool` may delete (`RELEASE_KINDS`), or None. Only a checkout's
    `.lake/build` (in place or parked between rounds), a worker's default Lake store and a pool
    entry qualify: never a checkout, its sources or packages, nor a review clone."""
    path = Path(os.path.abspath(path))
    if os.path.realpath(path) != str(path):
        return None  # a symlink on the way could lead anywhere
    for cfg in configs:
        for checkouts, trees in worker_build_trees(cfg):
            for tree, _ in trees:
                if Path(os.path.abspath(tree)) == path:
                    return "build tree" if checkouts is not None else "Lake store"
    if pool is not None:
        entries = Path(os.path.abspath(pool)) / "entries"
        from . import expanded_cache

        if path.parent == entries and expanded_cache.HASH.fullmatch(path.name):
            return "pool entry"
    return None


def kept(path, keep):
    """Whether ``path`` is one of the ``keep`` paths, inside one, or holds one."""
    path = Path(os.path.realpath(path))
    for other in keep:
        other = Path(os.path.realpath(other))
        # A checkout's parked `.lake` sits beside it (`round_worktrees._park`).
        for name in (other, *([other.with_name(other.name + ".lake-between-rounds")] if other.name else [])):
            if path == name or path.is_relative_to(name) or name.is_relative_to(path):
                return True
    return False


def _allocated(path):
    """Allocated bytes under ``path``, each inode once, never following symlinks."""
    seen, total = set(), 0
    for root, dirs, files in os.walk(path, onerror=lambda error: None):
        for name in files + dirs:
            with contextlib.suppress(OSError):
                info = os.lstat(os.path.join(root, name))
                if (info.st_dev, info.st_ino) not in seen:
                    seen.add((info.st_dev, info.st_ino))
                    total += info.st_blocks * 512
    return total


def release_candidates(configs, pool):
    """The paths `release_pool` may delete: each listed only if `release_kind` allows it."""
    found = []
    for cfg in configs:
        if not cfg.state.is_dir() or cfg.state.is_symlink():
            continue
        for _, trees in worker_build_trees(cfg):
            for tree, _ in trees:
                if tree.is_dir() and not tree.is_symlink() and release_kind(tree, [cfg]):
                    found.append(tree)
    with contextlib.suppress(FileNotFoundError, NotADirectoryError):
        if not pool.is_symlink():
            for entry in sorted((pool / "entries").iterdir()):
                if entry.is_dir() and not entry.is_symlink() and release_kind(entry, (), pool):
                    found.append(entry)
    return found


def release_plan(configs, pool, keep=()):
    """Every path `release_pool` would consider, with its kind, allocated bytes and whether it is
    kept. Bytes count hard links within the path once; links shared with other listed paths make
    the total an upper bound on what is freed, and an entry a kept path links stays."""
    return [
        dict(
            path=str(path),
            kind=release_kind(path, configs, pool),
            bytes=_allocated(path),
            kept=kept(path, keep),
        )
        for path in release_candidates(configs, pool)
    ]


def release_blockers(configs, opened):
    """Why the pool cannot be released now: workers whose `round.lock` or build-tree lock some
    process has open (a round running, or a between-rounds relink). Observed only: no lock is
    taken, no file made, no process signalled."""
    from .background_relink import LOCK, worker_state

    blockers = []
    for cfg in configs:
        if not cfg.state.is_dir() or cfg.state.is_symlink():
            continue
        for name, why in (("round.lock", "a round is running"), (LOCK, "the build-tree lock is held")):
            with contextlib.suppress(FileNotFoundError):
                info = (worker_state(cfg.state) / name).stat()
                if (info.st_dev, info.st_ino) in opened:
                    blockers.append(f"{cfg.wid}: {why}")
                    break
    return blockers


def _release_roots():
    """Every data root sharing this host's build pool, with its worker configurations."""
    if not legacy_project():
        return [(None, list(worker_configs()))]
    previous = os.environ.get("TAUCETI_LEGACY_DATA_ROOT")
    try:
        roots = []
        for path in sorted(data_roots()):
            os.environ["TAUCETI_LEGACY_DATA_ROOT"] = str(path)
            roots.append((path, list(worker_configs())))
        return roots
    finally:
        if previous is None:
            os.environ.pop("TAUCETI_LEGACY_DATA_ROOT", None)
        else:
            os.environ["TAUCETI_LEGACY_DATA_ROOT"] = previous


def release_members(configs, pool):
    """The workers whose rounds use ``pool`` (`expanded_cache.uses`, the record each round
    writes), and why each other worker is left alone. A worker with no record, or whose rounds
    use another pool (a different `TAUCETI_BUILD_CACHE_ROOT`), keeps all of its data."""
    from . import expanded_cache

    members, skipped = [], []
    for cfg in configs:
        if not cfg.state.is_dir() or cfg.state.is_symlink():
            continue
        if expanded_cache.uses(cfg.state, pool):
            members.append(cfg)
        else:
            recorded = read_json(cfg.state / expanded_cache.USER_RECORD).get("pool")
            skipped.append(
                dict(
                    worker=cfg.wid,
                    reason=f"its rounds use {recorded}" if recorded else "no round has recorded its build pool",
                )
            )
    return members, skipped


def _hold_worker(held, cfg):
    """Take a member's `round.lock` and build-tree lock for the whole release, or say why not.
    Rounds wait for `round.lock` (`ROUND_LOCK_WAIT`) and then yield; a between-rounds relink
    starts only with the build-tree lock. No process is signalled."""
    from .background_relink import LOCK

    for name, why in (("round.lock", "a round is running"), (LOCK, "the build-tree lock is held")):
        fd = os.open(cfg.state / name, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600 if name == LOCK else 0o644)
        held.callback(os.close, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return f"{cfg.wid}: {why}"
    return None


def release_pool(*, dry=False, keep=()):
    """`tauceti cleanup --release-pool`: free the shared build pool on purpose.

    The pool must be one this user owns (`cache_storage.ownership_problem`), dry run included.
    A real run holds, from before its checks until its last deletion, the collector's locks of
    every data root, the pool's admission lease exclusively (`expanded_cache.lease`, which
    rounds, between-rounds relinks and collectors of every installation hold shared), and the
    `round.lock` and build-tree lock of each worker of this pool (`release_members`). It refuses,
    deleting nothing, if any of them is held, or any discovered worker's lock is open. Then the
    members' idle checkout build trees and Lake stores go (`reclaim_idle_build_trees`), then
    every pool entry whose data no remaining tree links, with its own canonical object
    (`cache_storage.collect` with ``releasing``: its locks, `held` and `canonical_store.Guard`).
    Only `release_kind` paths are deleted, and none of the ``keep`` paths. A dry run takes no
    lock and lists every path it would consider with its size, and the kept ones. The next round
    on this host downloads its build again."""
    from . import expanded_cache
    from .activity import pin_root, root
    from .cache_storage import collect, ownership_problem

    if sys.platform != "linux":
        raise Die("releasing the build pool requires Linux")
    pin_root()
    keep = [Path(os.path.abspath(path)) for path in keep]
    missing = [str(path) for path in keep if not path.exists()]
    if missing:
        raise Die("--keep: no such path: " + ", ".join(missing))
    pool = expanded_cache.root()
    if str(pool) != os.path.realpath(pool):
        # Every later step names the pool by this one string: no `..` or link to resolve.
        raise Die(f"not releasing the build pool: {pool} is not its own canonical path")
    problem = ownership_problem(pool)
    if problem:
        raise Die(f"not releasing the build pool: {problem}")
    identity = (pool.stat().st_dev, pool.stat().st_ino)
    with locked(root() / "cleanup.lock", dry=dry), contextlib.ExitStack() as held:
        roots = _release_roots()
        for path, _ in roots:
            try:
                held.enter_context(root_lock(worker_state_root() if path is None else path / "state", dry=dry))
            except BlockingIOError:
                raise Die(
                    f"not releasing the build pool: another collector holds {path or worker_state_root()}"
                ) from None
        configs = [cfg for _, group in roots for cfg in group]
        opened = open_files()
        if opened is None:
            raise Die("cannot release the build pool: open files cannot be observed on this host")
        # Before this process opens any lock: its own descriptors would count.
        blockers = release_blockers(configs, opened)
        if blockers and not dry:
            raise Die("not releasing the build pool: " + "; ".join(blockers))
        members, skipped = release_members(configs, pool)
        if not dry:
            try:
                held.callback(expanded_cache.lease(pool, exclusive=True).close)
            except BlockingIOError:
                raise Die(
                    "not releasing the build pool: a round, between-rounds relink or collector is using it"
                ) from None
            except OSError as error:
                raise Die(f"not releasing the build pool: its lease cannot be taken: {error}") from None
            for cfg in members:
                try:
                    why = _hold_worker(held, cfg)
                except OSError as error:
                    why = f"{cfg.wid}: {error}"
                if why:
                    raise Die("not releasing the build pool: " + why)
            # Under the lease and the workers' locks, nothing changes these any more: check again.
            problem = ownership_problem(pool)
            if problem or (pool.stat().st_dev, pool.stat().st_ino) != identity:
                raise Die(f"not releasing the build pool: {problem or f'{pool} was replaced'}")
            if [cfg.state for cfg in release_members(configs, pool)[0]] != [cfg.state for cfg in members]:
                raise Die("not releasing the build pool: a worker's build pool changed meanwhile")
        unmatched = [
            str(path) for path in keep if not any(kept(row, [path]) for row in release_candidates(members, pool))
        ]
        if unmatched:
            raise Die("--keep: matches no build tree, Lake store or pool entry: " + ", ".join(unmatched))
        if dry:
            plan = release_plan(members, pool, keep)
            delete = [row for row in plan if not row["kept"]]
            return dict(
                release_pool=True,
                dry_run=True,
                blockers=blockers,
                skipped_workers=skipped,
                delete=delete,
                keep=[row for row in plan if row["kept"]],
                total_bytes=sum(row["bytes"] for row in delete),
                errors=[],
            )
        devices = {}
        for path in [pool, worker_state_root(), *(cfg.checkout for cfg in members)]:
            with contextlib.suppress(OSError):
                while not path.exists():
                    path = path.parent
                devices.setdefault(path.stat().st_dev, path)
        before = {device: free_bytes(path) for device, path in devices.items()}
        # Fresh open-file observations for deletion (the first may be minutes old on a large
        # host). The members' locks are this process's own now; the other workers are observed.
        member_states = {cfg.state for cfg in members}
        opened = open_files()
        if opened is None or release_blockers([cfg for cfg in configs if cfg.state not in member_states], opened):
            raise Die("not releasing the build pool: a worker started a round meanwhile")
        report = collect(
            members, opened=opened, releasing=True, keep=keep, locks_held=True, claimants=configs, identity=identity
        )
        report["release_pool"] = True
        report["skipped_workers"] = skipped
        report["keep"] = [str(path) for path in release_candidates(members, pool) if kept(path, keep)]
        report["free_before_bytes"] = sum(before.values())
        report["free_bytes"] = sum(free_bytes(path) for path in devices.values())
        report["freed_bytes"] = sum(max(0, free_bytes(path) - before[device]) for device, path in devices.items())
        return report


def install_timer():
    from .activity import pin_root
    from .paths import self_argv
    from .worker_manager import _service_path, _systemd_quote

    if sys.platform != "linux":
        raise Die("the hourly cleanup timer requires Linux with systemd user services")
    pin_root()
    directory = _service_path().parent
    directory.mkdir(parents=True, exist_ok=True)

    def quote(value):
        return _systemd_quote(str(value))

    legacy_data_root()  # resolves and exports this installation's data root for the unit
    environment = self_env()
    extra = "".join(
        "Environment=" + quote(key + "=" + value) + "\n" for key, value in environment.items() if key in COLLECTOR_ENV
    )
    (directory / "tauceti-cleanup.service").write_text(
        "[Unit]\nDescription=Reclaim retired TauCeti worker data\n[Service]\nType=oneshot\nNice=10\n"
        # Bounded runs: one stalled in kernel I/O must not stop the timer from ever firing again.
        f"IOSchedulingClass=idle\nTimeoutStartSec={TIMER_TIMEOUT}\nExecStart="
        + " ".join(map(quote, self_argv("cleanup", "--all-data-roots", "--max-seconds", TIMER_SECONDS)))
        + "\n"
        + extra
    )
    (directory / "tauceti-cleanup.timer").write_text(
        "[Unit]\nDescription=Hourly TauCeti cleanup\n[Timer]\nOnCalendar=hourly\nPersistent=true\n"
        "RandomizedDelaySec=5m\n[Install]\nWantedBy=timers.target\n"
    )
    for argv in (
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "tauceti-cleanup.timer"],
    ):
        try:
            subprocess.run(argv, check=True, capture_output=True, timeout=15)
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or b"").decode(errors="replace").strip()
            raise Die(f"cleanup timer installation failed: {detail or error}") from None
    from .activity import root

    # Record which installation wrote the unit. It also collects every registered root, so other
    # installations sharing this activity directory need no fallback.
    register_root()
    atomic_json(
        root() / "cleanup-service.json",
        dict(installed=True, root=_covered_root(), registered_roots=legacy_project(), unit=_unit_digest()),
    )


def data_roots():
    """Current selection plus already-owned Fleet roots; upgrades may add aliases."""
    from .paths import legacy_data_root

    selected = legacy_data_root(HERE).resolve()
    roots = {selected}
    if not legacy_project():
        return [selected]
    roots.update(path for path in registered_roots() if any((path / name).is_dir() for name in ("state", "checkouts")))
    fleet = Config.resolve().home / ".local/share/tauceti-fleet"
    registry = read_json(fleet / "worker-data/roots.json").get("roots", {})
    candidates = list(registry.values()) if isinstance(registry, dict) else []
    candidates += list((fleet / "worker-runtimes").glob("*/lib/python*/site-packages/tauceti_worker"))
    for value in candidates:
        if not isinstance(value, (str, Path)):
            continue
        path = Path(value).resolve()
        if (
            path.is_relative_to(fleet.resolve())
            and path.is_dir()
            and any((path / name).is_dir() for name in ("state", "checkouts"))
        ):
            roots.add(path)
    # A root whose parts are symbolic links into another is an alias, not a second root: collecting
    # both would take the same state lock twice and sweep the same data twice. Real data first.
    # Roots that merely share a part (say host-repositories) are still collected separately.
    kept, seen, states = [selected], _data_parts(selected), {os.path.realpath(selected / "state")}
    for path in sorted(roots - {selected}, key=lambda root: (_links_parts(root), root)):
        parts, state = _data_parts(path), os.path.realpath(path / "state")
        if parts <= seen or state in states:
            continue
        kept.append(path)
        seen |= parts
        states.add(state)
    return [selected, *sorted(kept[1:])]


def _data_parts(root):
    """Where the existing data parts of ``root`` really are, symbolic links followed."""
    return {os.path.realpath(root / part) for part in DATA_PARTS if (root / part).exists()}


def _links_parts(root):
    return any((root / part).is_symlink() for part in DATA_PARTS)


RETIRED_PARTS = ("state", "checkouts", "logs")
RETIRED_TRASH = ".tauceti-retired-"
# Processes that refuse inspection yet cannot use worker data. Anything else that refuses blocks
# retirement and purge: unreadable never means unused.
_SESSION_HELPERS = frozenset({"(sd-pam)", "sd-pam", "sshd-session", "systemd"})
_SYSTEM_AGENTS = ("/usr/libexec/", "/System/", "/usr/bin/login")


_PYTHON_VALUE_OPTIONS = frozenset({"-W", "-X", "-Q", "--check-hash-based-pycs"})


def invocation(argv):
    """What a command line runs: (argv[0], the Python module or script it runs, or None).

    Interpreter options are skipped, so `python3 -u -m tauceti_worker` and `python3 -I script`
    identify the module or script; arguments after it are data, not the code being executed."""
    if not argv:
        return None, None
    program = argv[0]
    if not os.path.basename(program).startswith("python"):
        return program, None
    index = 1
    while index < len(argv):
        argument = argv[index]
        if argument == "-m":
            return program, ("-m", argv[index + 1]) if index + 1 < len(argv) else None
        if argument.startswith("-m") and len(argument) > 2:
            return program, ("-m", argument[2:])
        if argument in ("-c", "-"):
            return program, None
        if argument in _PYTHON_VALUE_OPTIONS:
            index += 2
            continue
        if argument.startswith("-"):
            index += 1
            continue
        return program, ("script", argument)
    return program, None


def _same_file(first, second):
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def retired_roots():
    """Candidate roots no configuration of this process selects: this installed package's own
    directory (the pre-user_data_root location) and, on Fleet hosts, other runtimes' roots.
    retire_roots() still requires positive evidence that nothing else selects or uses them."""
    from .paths import INSTALLED

    selected = legacy_data_root().resolve()
    candidates = set(data_roots()[1:]) if legacy_project() else set()
    if INSTALLED:
        candidates.add(HERE.resolve())
    # A registered root is another live installation's, not a retired one, and so is any root
    # sharing one of its data parts (a link either way).
    registered = set(registered_roots())
    live = set().union(*(_data_parts(path) for path in registered)) if registered else set()
    candidates = {root for root in candidates if root.resolve() not in registered and not _data_parts(root) & live}
    shared = _data_parts(selected)
    return sorted(
        root
        for root in candidates
        if not _same_file(root, selected)
        and not selected.is_relative_to(root)
        and not root.is_relative_to(selected)
        and not _data_parts(root) & shared
        and (
            any((root / part).is_dir() and not (root / part).is_symlink() for part in RETIRED_PARTS)
            or any(root.glob(RETIRED_TRASH + "*"))
        )
    )


def _linux_process(process, uid):
    """(paths, selected root, commands) of one /proc entry; None to skip it; raises if unknown."""
    try:
        if process.stat().st_uid != uid:
            return None
    except FileNotFoundError:
        return None

    def gone():
        # An exiting process drops its working directory and executable links before it shows
        # as a zombie; look again after a moment before calling it unreadable.
        for attempt in range(3):
            try:
                state = (process / "stat").read_text().rsplit(")", 1)[1].split()[0]
            except (OSError, IndexError):
                return True
            if state in ("Z", "X"):
                return True  # a zombie has no files, working directory or future
            if attempt < 2:
                time.sleep(0.05)
        return False

    paths, commands, selects, denied = [], [], None, False
    readers = (
        ("cwd", lambda: paths.append(os.readlink(process / "cwd"))),
        ("exe", lambda: commands.append(os.readlink(process / "exe"))),
        (
            "cmdline",
            lambda: commands.extend(
                part.decode(errors="replace") for part in (process / "cmdline").read_bytes().split(b"\0") if part
            ),
        ),
    )
    for _name, read in readers:
        try:
            read()
        except FileNotFoundError:
            if gone():
                return None
            denied = True
        except OSError:
            denied = True
    try:
        for fd in (process / "fd").iterdir():
            # A descriptor can close between listing and reading it, including the one this listing
            # itself uses; that never means the whole process is gone.
            with contextlib.suppress(FileNotFoundError):
                paths.append(os.readlink(fd))
    except FileNotFoundError:
        if gone():
            return None
        denied = True
    except OSError:
        denied = True
    try:
        for value in (process / "environ").read_bytes().split(b"\0"):
            if value.startswith(b"TAUCETI_LEGACY_DATA_ROOT="):
                selects = value.split(b"=", 1)[1].decode(errors="replace")
    except FileNotFoundError:
        if gone():
            return None
        denied = True
    except OSError:
        denied = True
    if denied:
        try:
            helper = (process / "comm").read_text().strip() in _SESSION_HELPERS
        except OSError:
            helper = False
        if not (helper and not paths):
            raise PermissionError(f"cannot inspect {process}")
        return None
    return paths, selects, commands, int(process.name)


def _processes():
    """This user's processes as (paths, selected root, commands, pid), or None if any is unknown.

    Paths are working directories and open files; commands are the executable and the full
    command line. A process that exits mid-scan, or a zombie, is skipped. One that refuses
    inspection makes the observation unavailable, unless it is a known session helper or
    operating-system agent that cannot use worker data."""
    uid = os.getuid()
    observed = []
    if Path("/proc/self/fd").is_dir():
        try:
            for process in Path("/proc").glob("[0-9]*"):
                if (entry := _linux_process(process, uid)) is not None:
                    observed.append(entry)
        except OSError:
            return None
        return observed
    if sys.platform != "darwin":
        return None
    try:
        import psutil
    except ImportError:
        return None
    for process in psutil.process_iter():
        try:
            entry = _mac_process(psutil, process, uid)
        except (psutil.Error, OSError):
            return None
        if entry is not None:
            observed.append(entry)
    return observed


def _mac_process(psutil, process, uid):
    """(paths, selected root, commands) of one process; None to skip it; raises if unknown."""
    try:
        if process.uids().real != uid:
            return None
    except psutil.NoSuchProcess:
        return None
    paths, commands, selects, denied = [], [], None, False

    def files():
        paths.extend(item.path for item in process.open_files())

    def directory():
        paths.append(process.cwd())

    def command():
        commands.extend([process.exe(), *process.cmdline()])

    def environment():
        nonlocal selects
        selects = process.environ().get("TAUCETI_LEGACY_DATA_ROOT")

    for read in (files, directory, command, environment):
        try:
            read()
        except psutil.NoSuchProcess:
            return None
        except (psutil.AccessDenied, RuntimeError):  # macOS proc_pidinfo failures are RuntimeError
            denied = True
    if denied:
        try:
            agent = process.exe().startswith(_SYSTEM_AGENTS)
        except psutil.NoSuchProcess:
            return None
        except (psutil.Error, OSError):
            agent = False
        if agent and not paths:
            return None
        raise PermissionError(f"cannot inspect process {process.pid}")
    return paths, selects, [c for c in commands if c], process.pid


def _configured_texts():
    """Text of everything that can select a data root without a process running right now:
    systemd user units and drop-ins with their EnvironmentFile=s, LaunchAgents, and the worker
    configuration files, including any `--config` a unit names. None if any of it exists but
    cannot be read, or names a file through a systemd specifier other than %h or %%."""
    import shlex

    from .paths import login_home
    from .worker_manager import default_workers_config

    home = login_home()
    directories = [home / ".config/systemd/user", home / "Library/LaunchAgents"]
    if xdg := os.environ.get("XDG_CONFIG_HOME"):
        directories.append(Path(xdg) / "systemd/user")
    files = []
    for directory in directories:
        for base, _dirs, names in os.walk(directory):
            files += [Path(base) / n for n in names if n.endswith((".service", ".timer", ".conf", ".plist"))]
    with contextlib.suppress(Exception):
        files.append(default_workers_config())
    if configured := os.environ.get("TAUCETI_WORKERS_CONFIG"):
        files.append(Path(configured).expanduser())

    def unescape(token):
        """systemd C-style escapes, as _systemd_unit's json.dumps() writes non-ASCII paths."""

        def decode(match):
            code = match[1]
            if code[0] in "uUx":
                return chr(int(code[1:], 16))
            return {"n": "\n", "t": "\t", "\\": "\\", '"': '"', "'": "'"}[code]

        decoded = re.sub(r"\\(u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|x[0-9a-fA-F]{2}|[nt\\\"'])", decode, token)
        if "\\" in decoded:
            raise ValueError(token)  # an escape we cannot interpret: unknown, never absent
        return decoded

    def split(value):
        # Keep backslashes for unescape(): posix shlex would drop them outside quotes.
        lexer = shlex.shlex(value.replace("\\", "\0"), posix=True)
        lexer.whitespace_split = True
        lexer.escape = ""
        return [unescape(token.replace("\0", "\\")) for token in lexer]

    def referenced(value):
        value = value.replace("%h", str(home)).replace("%%", "\0")
        if "%" in value:
            raise ValueError(value)  # a specifier we cannot resolve: unknown, never absent
        return Path(value.replace("\0", "%")).expanduser()

    def configs(arguments):
        for index, argument in enumerate(arguments):
            if argument == "--config" and index + 1 < len(arguments):
                yield arguments[index + 1]
            elif argument.startswith("--config="):
                yield argument.split("=", 1)[1]

    texts, seen = [], set()
    while files:
        path = files.pop()
        if path in seen or not (path.exists() or path.is_symlink()):
            continue
        seen.add(path)
        try:
            raw = path.read_bytes()
            text = raw.decode()
        except (OSError, UnicodeDecodeError):
            return None
        texts.append(text)
        try:
            if path.suffix == ".plist":
                import plistlib

                agent = plistlib.loads(raw)
                files += [
                    Path(value).expanduser() for value in configs([str(a) for a in agent.get("ProgramArguments", [])])
                ]
                texts.append(" ".join(f"{k}={v}" for k, v in (agent.get("EnvironmentVariables") or {}).items()))
                continue
            for line in text.splitlines():
                key, _, value = line.strip().partition("=")
                if key == "EnvironmentFile":
                    files += [referenced(token.removeprefix("-")) for token in split(value)]
                elif key in ("ExecStart", "ExecStartPre", "ExecStartPost"):
                    files += [referenced(token) for token in configs(split(value.lstrip("@-:+!")))]
        except (ValueError, TypeError, AttributeError):
            return None
    return texts


def _venv(root):
    return next((parent for parent in root.parents if (parent / "pyvenv.cfg").is_file()), None)


def _retirement_blocker(root, processes, mounts, configured):
    """Why ``root`` must be kept for now, or None when it is provably retired."""
    if processes is None:
        return "process observation unavailable"
    if mounts is None:
        return "mount observation unavailable"
    if configured is None:
        return "service or worker configuration unreadable"
    target = canonical_candidate(root)
    if any(point == target or point.is_relative_to(target) for point in mounts):
        return "contains a mount"
    if any(str(root) in text for text in configured):
        return "selected by a service or worker configuration"
    parts = [os.path.join(str(root), part) for part in RETIRED_PARTS]
    runtime = _venv(root) if root != HERE.resolve() else None
    for paths, selects, commands, _pid in processes:
        if selects and (_same_file(selects, root) or Path(selects).resolve() == root):
            return "selected by a running process"
        if any(path == part or path.startswith(part + os.sep) for path in paths for part in parts):
            return "in use by a running process"
        # The executable, argv[0] and a Python script identify what runs; other arguments are
        # data (a file an editor has open there is covered by the open-file check above).
        program, code = invocation(commands[1:])
        running = [commands[0] if commands else "", program or ""]
        if code and code[0] == "script":
            running.append(code[1])
        if runtime and any(command.startswith(str(runtime) + os.sep) for command in running):
            return "its runtime is running"
    return None


@contextlib.contextmanager
def _idle_root(root):
    """Hold every worker slot and round lock of a root, or yield False if any is in use.

    Older runtimes keep these flocks for the life of a worker or round, so holding them all
    while the root is renamed away excludes every process that could still be writing there."""
    held = []
    try:
        for lock in sorted([*root.glob("state/*/instance.lock"), *root.glob("state/*/round.lock")]):
            if lock.is_symlink():
                yield False
                return
            fd = os.open(lock, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            held.append(fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
                return
        yield True
    finally:
        for fd in held:
            os.close(fd)


def _drain(path, deadline=None):
    """Delete a staged tree bottom-up, stopping at ``deadline``; True once it is gone.

    Lake and Git leave read-only directories, which regain owner write permission first."""

    def writable(directory):
        with contextlib.suppress(OSError):
            os.chmod(directory, os.stat(directory, follow_symlinks=False).st_mode | 0o700)

    def unreadable(error):
        if error.filename:
            writable(error.filename)

    def expired():
        return deadline is not None and time.monotonic() >= deadline

    if expired():
        return False
    for base, dirs, files in os.walk(path, topdown=False, onerror=unreadable):
        if expired():
            return False
        for name in [*files, *(d for d in dirs if os.path.islink(os.path.join(base, d)))]:
            if deadline is not None and time.monotonic() >= deadline:
                return False
            target = os.path.join(base, name)
            try:
                os.unlink(target)
            except PermissionError:
                writable(base)
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(target)
            except FileNotFoundError:
                pass
        for name in dirs:
            if expired():
                return False
            directory = os.path.join(base, name)
            if not os.path.islink(directory):
                with contextlib.suppress(OSError):
                    os.rmdir(directory)
    if expired():
        return False
    try:
        os.rmdir(path)
    except FileNotFoundError:
        pass
    except OSError:
        return False  # an unreadable corner; the next run retries it
    return True


def retire_roots(report, *, dry=False, deadline=None):
    """Delete worker data left by earlier installations and runtimes, once nothing uses it.

    Nothing migrates such data, so it is deleted outright: checkouts, caches, logs and
    unpublished recovery records alike. A root is staged (renamed aside, which is instant) only
    while every worker and round lock in it is held and no process, service unit or mount refers
    to it; its contents are then deleted in deadline-bounded passes that resume on later runs.
    An older runtime's worker starting a new worker id at the instant of staging is not fenced:
    such code predates this protocol."""
    roots = retired_roots()
    if not roots:
        return
    processes, mounts, configured = _processes(), mount_points(), _configured_texts()
    for root in roots:
        try:
            # A part that is a symbolic link belongs to the root it points into: never staged.
            owned = [part for part in RETIRED_PARTS if (root / part).is_dir() and not (root / part).is_symlink()]
            if owned:
                if reason := _retirement_blocker(root, processes, mounts, configured):
                    note(report, "protected", f"{root}: {reason}")
                    continue
                if dry:
                    for part in owned:
                        note(report, "removed", str(root / part))
                    continue
                with _idle_root(root) as idle:
                    if not idle:
                        note(report, "protected", f"{root}: a worker or round holds its lock")
                        continue
                    for part in owned:
                        path = root / part
                        if path.is_dir() and not path.is_symlink():
                            path.rename(root / f"{RETIRED_TRASH}{part}-{os.getpid()}-{time.time_ns()}")
            if dry:
                continue
            for trash in sorted(root.glob(RETIRED_TRASH + "*")):
                if trash.is_symlink() or not trash.is_dir():
                    continue
                target = canonical_candidate(trash)
                if mounts is None or any(point == target or point.is_relative_to(target) for point in mounts):
                    note(report, "protected", f"{trash}: contains a mount")
                    continue
                if _drain(trash, deadline):
                    note(report, "removed", str(trash))
                else:
                    note(report, "protected", f"{trash}: deletion continues next run")
        except OSError as error:
            note(report, "errors", f"{root}: {error}")


# Scratch trees TauCetiTools' local checks and script wrapper made in the temporary directory before
# their names recorded an owner (TauCetiTools before 22 Dec 2026): `tempfile.mkdtemp` names, whose
# cleanup a SIGTERM or SIGKILL skipped. TauCetiTools' own sweep keeps to owner-named trees, so
# nothing else removes these. `tauceti-imports-` is left out: a long-lived process keeps one for
# its whole life.
LEGACY_CHECK_SCRATCH = re.compile(
    r"(?:local-checks|local-dot-notation|local-guard-index|local-shims|tauceti-scripts)-[a-z0-9_]{8}"
    r"(?:\.retention-deleting)?"
)
# A check runs for hours at most; the usual three-day lifetime leaves a stalled one alone.
LEGACY_CHECK_SCRATCH_AGE = LIFETIME


def check_scratch_root():
    """The temporary directory the checks used; tests point `TAUCETI_CHECK_SCRATCH_DIR` elsewhere."""
    return Path(os.environ.get("TAUCETI_CHECK_SCRATCH_DIR") or tempfile.gettempdir())


def sweep_legacy_check_scratch(report, *, dry=False, deadline=None, now=None):
    """Remove this user's owner-less check scratch trees untouched for three days, oldest first.

    A `.retention-deleting` tree is this collector's own interrupted removal: its age restarted
    when the removal began, so it is finished whatever its age."""
    from .live_use import process_references, referenced_users

    if past(deadline):
        return
    now = time.time() if now is None else now
    root = check_scratch_root()
    try:
        try:
            info = root.stat()
        except FileNotFoundError:
            return
        # Only where no other user can swap an entry between these checks and the removal.
        ours = info.st_uid == os.getuid()
        if not (
            (info.st_mode & stat.S_ISVTX and info.st_uid in (0, os.getuid())) or (ours and not info.st_mode & 0o022)
        ):
            return
        candidates = []
        with os.scandir(root) as scan:
            for entry in scan:
                if not LEGACY_CHECK_SCRATCH.fullmatch(entry.name):
                    continue
                with contextlib.suppress(FileNotFoundError):
                    item = entry.stat(follow_symlinks=False)
                    if stat.S_ISDIR(item.st_mode) and item.st_uid == os.getuid():
                        staged = entry.name.endswith(".retention-deleting")
                        if staged or now - item.st_mtime >= LEGACY_CHECK_SCRATCH_AGE:
                            candidates.append((item.st_mtime, root / entry.name))
    except OSError as error:
        note(report, "errors", f"{root}: {error}")
        return
    if not candidates:
        return
    references = process_references()
    mounts = mount_points()
    for _, path in sorted(candidates):
        if past(deadline):
            note(report, "protected", f"{root}: legacy check scratch continues next run")
            return
        if referenced_users(path, references):
            note(report, "protected", str(path))
            continue
        remove(path, root, report, dry=dry, check_users=False, mounts=mounts)


def run_all(*, dry=False, deadline=None):
    """One collector covers current and retired roots, with fair deletion slices."""
    from .activity import pin_root, root

    if not legacy_project():
        return run(dry=dry, deadline=deadline)
    pin_root()
    previous = os.environ.get("TAUCETI_LEGACY_DATA_ROOT")
    report = fresh_report()
    report["roots"] = []
    report["free_before_bytes"] = free_bytes(worker_state_root())
    with locked(root() / "cleanup.lock", dry=dry), contextlib.ExitStack() as roots:
        try:
            retire_roots(report, dry=dry, deadline=deadline)
            paths = data_roots()
            for path in sorted(paths):
                try:
                    roots.enter_context(root_lock(path / "state", dry=dry))
                except BlockingIOError:
                    if path == paths[0]:
                        raise
                    # Another collector (another activity directory's) is collecting it now: the
                    # other roots still get this run.
                    note(report, "protected", f"{path}: another collector holds its state lock")
                    paths = [other for other in paths if other != path]
            configs = []
            for path in paths:
                os.environ["TAUCETI_LEGACY_DATA_ROOT"] = str(path)
                configs.extend(worker_configs())
            initial = {path: dict(free_before_bytes=free_bytes(path)) for path in paths}
            trim = ReviewTrim(abandoned_review_limit())
            for index, path in enumerate(paths):
                os.environ["TAUCETI_LEGACY_DATA_ROOT"] = str(path)
                try:
                    result = sweep(dry=dry, shared=index == 0, shared_configs=configs, deadline=deadline, trim=trim)
                except Exception as error:
                    result = fresh_report()
                    note(result, "errors", str(error))
                result["free_before_bytes"] = initial[path]["free_before_bytes"]
                report["roots"].append(dict(path=str(path), **result))
            for result in report["roots"]:
                base = Path(result["path"]) / "state"
                try:
                    result["free_bytes"] = free_bytes(base)
                except (OSError, ValueError, TypeError) as error:
                    note(result, "errors", f"free-space report: {error}")
                merge_report(report, result)
                if result.get("abandoned_review_work"):
                    report["abandoned_review_work"] = (
                        report.get("abandoned_review_work", 0) + result["abandoned_review_work"]
                    )
        finally:
            if previous is None:
                os.environ.pop("TAUCETI_LEGACY_DATA_ROOT", None)
            else:
                os.environ["TAUCETI_LEGACY_DATA_ROOT"] = previous
        sweep_legacy_check_scratch(report, dry=dry, deadline=deadline)
        report["free_bytes"] = free_bytes(worker_state_root())
        if not dry:
            atomic_json(root() / "cleanup.json", report)
    return report


def cmd_cleanup(args):
    if getattr(args, "release_pool", False) and (
        args.install_timer or args.all_data_roots or args.max_seconds or args.fallback_marker
    ):
        raise Die("--release-pool takes only --dry-run and --keep")
    if getattr(args, "keep", None) and not getattr(args, "release_pool", False):
        raise Die("--keep applies only to --release-pool")
    if args.install_timer:
        install_timer()
        return 0
    if getattr(args, "release_pool", False):
        try:
            report = release_pool(dry=args.dry_run, keep=getattr(args, "keep", None) or ())
        except BlockingIOError:
            raise Die("cleanup is already running") from None
        print(json.dumps(report, indent=2))
        return int(bool(report["errors"]))
    seconds = getattr(args, "max_seconds", None)
    marker = getattr(args, "fallback_marker", None)
    lease = contextlib.ExitStack()
    if marker is not None and not args.dry_run:
        try:
            lease.enter_context(locked(_fallback_lease(marker)))
        except BlockingIOError:
            log(f"cleanup: another fallback collector for {_covered_root()} is waiting or running")
            return 0
    with lease:
        return _cleanup(args, seconds, marker)


def _cleanup(args, seconds, marker):
    waited, started = time.monotonic(), time.time()
    while True:
        deadline = time.monotonic() + seconds if seconds else None
        try:
            report = (run_all if args.all_data_roots else run)(dry=args.dry_run, deadline=deadline)
            break
        except BlockingIOError:
            if marker is None or args.dry_run:
                raise Die("cleanup is already running") from None
            # A fallback waits for the running collector, keeping its marker's attempt fresh so no
            # second fallback starts meanwhile, then collects its own root.
            row = read_json(marker)
            blocked = dict(row, attempted_at=time.time(), blocked_at=time.time(), root=_covered_root())
            if time.monotonic() - waited >= FALLBACK_LOCK_WAIT:
                atomic_json(marker, dict(blocked, gave_up_at=time.time()))
                raise Die(
                    f"cleanup is already running; {_covered_root()} not collected after waiting "
                    f"{FALLBACK_LOCK_WAIT}s, retried by the next round start"
                ) from None
            if "blocked_at" not in row:
                log(f"cleanup: another collector is running; waiting to collect {_covered_root()}")
            atomic_json(marker, blocked)
            time.sleep(FALLBACK_LOCK_POLL)
            if _stamp(read_json(marker).get("completed_at")) > started:
                return 0  # a collector covering this root finished meanwhile
    if not args.dry_run:
        report_fallback(getattr(args, "fallback_marker", None), report)
    print(json.dumps(report, indent=2))
    return int(bool(report["errors"]))
