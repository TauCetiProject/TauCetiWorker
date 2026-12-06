"""Prune a worker's private Lake store to what its trees and the next preparations use.

Lake never evicts from its store (`LAKE_CACHE_DIR`), and every preparation writes about 18k new
`outputs/TauCeti/<input hash>.json` mappings on tauchonki (the modules a newer main revision
changed), so a worker's store reaches 300k to 600k mappings, all private inodes, before the 3-day
generation recycle deletes it whole (decision 325). Each one costs an inode the host's XFS metadata
buffers cycle through.

This runs in the between-rounds child (`background_relink.main`) before its relink passes (it is
short, and a smaller store shortens their private-store sweep), holding the worker's build-tree lock, so no round and no Lake process of this worker uses the store. It
keeps a mapping when any of these holds:

- a module trace in one of the worker's build trees names its input hash (`depHash`);
- a pool revision map the next preparation can fetch lists it: the nearest published revisions
  walking back from each tree's HEAD and the base branch, and the newest `REVISIONS` maps
  (`expanded_cache.likely_revisions`, the same choice the preparation's seed makes). Deleting
  those would make every preparation write them again, adding churn instead of removing it;
- it is younger than `GRACE` (2 hours);
- Lake built it locally (outputs without the `l` archive a CI restore records) and it is younger
  than `LOCAL_AGE` (a day): a builder's next round on the same PR restores it (`build_affinity`).

Every other TauCeti mapping is deleted. A deleted mapping only costs a cache miss: a preparation
that wants it hydrates it again from the pool, or Lake rebuilds the module. Then, once no mapping
is left to delete and at most every `ARTIFACT_HOURS`, artifacts are deleted that no remaining
mapping (of any package) and no tree output names, unless linked or changed within `GRACE`.

Both phases share `PER_PASS` unlinks per pass; each gets `BUDGET_S` seconds of deleting, counted
after it has listed its directory (reading what to keep is bounded by the trees, not by time).
Everything stops at the next check once the next round wants the tree, and each scan resumes
after the last name it examined. After a pass that left nothing to delete, passes
rest for `REST_MIN` minutes. Only the default store under the worker's own home
is pruned, never an operator-supplied `LAKE_CACHE_DIR`. `TAUCETI_LAKE_PRUNE=0` turns it off.
"""

from __future__ import annotations

import bisect
import contextlib
import json
import math
import os
import re
import stat
import subprocess
import time
from pathlib import Path

from . import expanded_cache
from .config import log
from .runtime_status import read_json

GRACE = 2 * 3600
LOCAL_AGE = 24 * 3600
REVISIONS = 4
PER_PASS = 50_000
BUDGET_S = 120.0
ARTIFACT_HOURS = 6.0
# After a pass that left nothing to delete, the next ones rest this long: each reads every trace.
REST_MIN = 30.0
# Host-wide: at most this many workers prune at once (each queues up to SLOT_WAIT_S for a slot).
SLOTS = 2
SLOT_WAIT_S = 30.0
STATE = "lake-store-prune.json"
PACKAGE = "TauCeti"
CHECK_EVERY = 1024
# Any artifact name a mapping or trace mentions, whatever key holds it.
NAMES = re.compile(r"[0-9a-f]{16}\.(?:ltar|olean(?:\.server|\.private)?|ilean|ir(?:\.sig)?|c|bc|o)\b")


class Stopped(Exception):
    """The next round wants the tree, or the pass's budget is spent."""


def enabled(env) -> bool:
    return env.get("TAUCETI_LAKE_PRUNE", "1").strip().lower() not in {"0", "false", "no", "off"}


def _number(env, name, default):
    try:
        value = float(env.get(name, default))
    except (TypeError, ValueError):
        return default
    return value if value >= 0 else default


def primary_checkout(state: Path) -> Path:
    """The worker's main checkout, as `config` places it (TauCeti keeps the legacy layout)."""
    from .config import legacy_project
    from .paths import HERE, legacy_data_root

    return legacy_data_root(HERE) / "checkouts" / state.name / "TauCeti" if legacy_project() else state / "checkout"


def trees(state: Path, requested=()):
    """`(checkout, lake)` for each of the worker's build trees: in place, or parked between rounds.

    The main checkout, every per-source checkout and any checkout a relink request names. A parked
    tree counts even when its checkout is gone (a released per-round worktree)."""
    from .background_relink import parked

    checkouts = [primary_checkout(state), *(Path(c) for c in requested)]
    # Missing means none; any other listing failure propagates and defers the pass, since a
    # checkout it hides would leave its mappings unprotected.
    with contextlib.suppress(FileNotFoundError):
        checkouts += sorted(p / "checkout" for p in (state / "sources").iterdir() if p.is_dir() and not p.is_symlink())
    found = []
    for checkout in dict.fromkeys(checkouts):
        for lake in (checkout / ".lake", parked(checkout)):
            # Explicit: `Path.is_dir` reads a permission error as "no tree", which would leave
            # that tree's entries unprotected; only a missing one is absent.
            try:
                info = os.lstat(lake)
            except (FileNotFoundError, NotADirectoryError):
                continue
            if stat.S_ISDIR(info.st_mode):
                found.append((checkout, lake))
    return found


class Budget:
    def __init__(self, limit, seconds, stop):
        self.limit, self.seconds, self.stop = limit, seconds, stop
        # Reading what to keep is bounded by the trees and stops only for the next round: a time
        # limit there could stop every pass before it deletes anything.
        self.deadline = math.inf
        self.used = 0
        self.checks = 0
        self.halted = False  # the next round asked for the tree: no further deleting this pass

    def restart(self):
        """Start the time limit: it bounds each deleting phase (the unlink limit is per pass)."""
        self.deadline = time.monotonic() + self.seconds

    def spent(self):
        return self.halted or self.used >= self.limit or time.monotonic() >= self.deadline

    def remaining(self):
        return max(0.0, self.deadline - time.monotonic())

    def run(self, command, *, timeout, **kw):
        """`subprocess.run` that kills its command once the next round wants the tree."""
        kw.pop("capture_output", None)
        text = kw.pop("text", False)
        with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=text, **kw) as process:
            ends = time.monotonic() + timeout
            while True:
                try:
                    out, err = process.communicate(timeout=0.2)
                    return subprocess.CompletedProcess(command, process.returncode, out, err)
                except subprocess.TimeoutExpired:
                    if self.stop():
                        process.kill()
                        process.communicate()
                        raise Stopped from None
                    if time.monotonic() >= ends:
                        process.kill()
                        process.communicate()
                        raise subprocess.TimeoutExpired(command, timeout) from None

    def check(self, *, now=False, timed=True):
        """Raise once the round wants the tree or (if `timed`) the time is up, every few calls."""
        self.checks += 1
        if (now or (self.checks - 1) % CHECK_EVERY == 0) and (
            self.stop() or (timed and time.monotonic() >= self.deadline)
        ):
            raise Stopped


def scan(directory, valid, cursor, budget, decide, deleted):
    """Visit `directory`'s valid names in sorted order, from just after `cursor` to the last name.

    `decide(name)` returns `(path, info)` to delete, or None; `deleted(info)` follows each unlink.
    Returns `(done, cursor, count)`: done once the scan reached the last name, which completes a
    cycle that earlier passes may have begun (the next one starts from the first name again);
    otherwise the last name visited, where the next pass resumes, so a pass that runs out of time
    or unlinks still moves the cycle forward. `count` is how many valid names the listing held.
    Listing stops for the next round but not for the time limit, which bounds only deleting.
    """
    names = []
    with os.scandir(directory) as entries:
        for entry in entries:
            budget.check(timed=False)
            if valid(entry.name):
                names.append(entry.name)
    names.sort()
    budget.restart()  # Listing is done: the time limit bounds what follows.
    start = bisect.bisect_right(names, cursor) if cursor else 0
    last = cursor
    for name in names[start:]:
        try:
            budget.check()
        except Stopped:
            budget.halted = budget.halted or bool(budget.stop())
            return False, last, len(names)
        target = decide(name)
        if target is not None:
            if budget.stop():  # Asked between samples: the round must not wait on our unlinks.
                budget.halted = True
                return False, last, len(names)
            if budget.spent():
                return False, last, len(names)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(target[0])  # Our worker's own Lake store, under its build-tree lock.
                budget.used += 1
                deleted(target[1])
        last = name
    return True, None, len(names)


def _unreadable(error):
    if not isinstance(error, FileNotFoundError):
        raise error


def traced(lakes, budget):
    """Input hashes and artifact names the module traces of these trees name."""
    keys, names = set(), set()
    for lake in lakes:
        build = lake / "build"
        # A listing that fails (other than a missing tree) aborts the pass: the subtree it hides
        # may hold the only traces naming some entries, and those must not be deleted.
        for base, dirs, files in os.walk(build, followlinks=False, onerror=_unreadable):
            dirs[:] = [d for d in dirs if not os.path.islink(os.path.join(base, d))]
            for file in files:
                if not file.endswith(".trace"):
                    continue
                budget.check()
                try:
                    with open(os.path.join(base, file)) as stream:
                        text = stream.read()
                except FileNotFoundError:
                    continue
                names.update(NAMES.findall(text))
                with contextlib.suppress(ValueError, AttributeError):
                    key = json.loads(text).get("depHash")
                    if isinstance(key, str) and expanded_cache.HASH.fullmatch(key):
                        keys.add(key)
    return keys, names


def wanted(pool, checkouts, env, recent, budget):
    """Input hashes the pool revision maps a next preparation can fetch list, or None if unknown."""
    maps = sorted(
        (p for p in (pool / "revisions" / PACKAGE).glob("*.jsonl") if expanded_cache.REVISION.fullmatch(p.stem)),
        key=expanded_cache.revision_mtime,
        reverse=True,
    )
    if not maps:
        return None  # No revision index: what the next preparation fetches is unknown.
    chosen = maps[:recent]
    for checkout in checkouts:
        budget.check(now=True)
        if (checkout / ".git").exists():
            timeout = max(1.0, min(60.0, budget.remaining()))
            walked = expanded_cache.likely_revisions(
                pool, checkout, env, recent=recent, timeout=timeout, strict=True, run=budget.run
            )
            chosen += walked or []
    keys = set()
    for path in dict.fromkeys(chosen):
        budget.check(now=True)
        keys |= expanded_cache.revision_inputs(path)
    return keys


def _local(path):
    """Whether Lake built this mapping's outputs here (no CI archive), or the file cannot be read."""
    try:
        data = read_json(path).get("data")
    except AttributeError:
        return True
    if isinstance(data, str):
        # A raw CI mapping names its archive; any other single artifact (a native object) Lake built here.
        return not data.endswith(".ltar")
    return not isinstance(data, dict) or "l" not in data


def prune_mappings(outputs, keep, budget, report, *, now, grace, local_age, cursor=None):
    """Delete TauCeti mappings nothing keeps. Returns `(done, cursor)` (see `scan`)."""
    listed = 0

    def decide(name):
        nonlocal listed
        listed += 1
        if name[:-5] in keep:
            return None
        path = outputs / name
        try:
            age = now - path.lstat().st_mtime
        except FileNotFoundError:
            return None
        if age < grace or (age < local_age and _local(path)):
            return None
        return path, None

    def deleted(_):
        report["mappings_deleted"] += 1

    def valid(name):
        return name.endswith(".json") and bool(expanded_cache.HASH.fullmatch(name[:-5]))

    done, cursor, count = scan(outputs, valid, cursor, budget, decide, deleted)
    report["mappings_examined"] = listed
    report["mappings_left"] = count - report["mappings_deleted"]
    return done, cursor


def named_by_mappings(store, budget):
    """Every artifact name a mapping of any package names. Raises OSError if one cannot be read."""
    names = set()
    outputs = store / "outputs"
    for package in os.scandir(outputs):
        if package.is_symlink():
            # Lake reads mappings through it, but its inventory is not this store's to vouch for.
            raise OSError(f"{package.path} is a symbolic link")
        if not package.is_dir(follow_symlinks=False):
            continue
        with os.scandir(package.path) as entries:
            for entry in entries:
                budget.check()
                if not entry.name.endswith(".json"):
                    continue
                try:
                    with open(entry.path) as stream:
                        names.update(NAMES.findall(stream.read()))
                except FileNotFoundError:
                    continue
    return names


def prune_artifacts(store, keep, budget, report, *, now, grace, cursor=None):
    """Delete artifacts no mapping and no tree output names. Returns `(done, cursor)` (see `scan`)."""
    artifacts = store / "artifacts"

    def decide(name):
        if name in keep:
            return None
        path = artifacts / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        # ctime moves when anything links or unlinks the inode: a recent restore keeps it.
        if not stat.S_ISREG(info.st_mode) or now - max(info.st_mtime, info.st_ctime) < grace:
            return None
        return path, info

    def deleted(info):
        report["artifacts_deleted"] += 1
        if info.st_nlink <= 1:
            report["artifact_inodes_freed"] += 1

    valid = lambda name: bool(expanded_cache.ARTIFACT.fullmatch(name))  # noqa: E731
    done, cursor, _ = scan(artifacts, valid, cursor, budget, decide, deleted)
    return done, cursor


def prune(state, env, *, stop=lambda: False, now=None, requested=()):
    """One bounded pass over `state`'s own Lake store. Returns its report, or None when off."""
    state = Path(state)
    if not enabled(env) or not env.get("LAKE_CACHE_DIR"):
        return None
    store = state / "home" / ".cache" / "lake"
    configured = Path(env["LAKE_CACHE_DIR"])
    if os.path.abspath(configured) != os.path.abspath(store) or os.path.realpath(store) != os.path.join(
        os.path.realpath(state), "home", ".cache", "lake"
    ):
        # Only the default store under the worker's own home, reached through no link at all.
        return None
    outputs = store / "outputs" / PACKAGE
    # Never through a link: a redirected directory could be shared, and our keep set is not its.
    for directory in (store / "outputs", outputs, store / "artifacts"):
        if directory.is_symlink():
            return None
    if not outputs.is_dir():
        return None
    from .canonical_store import IN_PROGRESS, interrupted, slot, writers

    now = time.time() if now is None else now
    budget = Budget(
        int(_number(env, "TAUCETI_LAKE_PRUNE_PER_PASS", PER_PASS)),
        _number(env, "TAUCETI_LAKE_PRUNE_BUDGET_S", BUDGET_S),
        stop,
    )
    previous = read_json(state / STATE)
    at = previous.get("at")
    rest = _number(env, "TAUCETI_LAKE_PRUNE_REST_MIN", REST_MIN) * 60
    if (
        isinstance(at, (int, float))
        and 0 <= now - at < rest
        and not any(previous.get(k) for k in ("incomplete", "skipped", "error", "artifacts_pending"))
    ):
        return None
    last = previous.get("artifacts_complete_at", 0)
    report = dict(
        at=now,
        mappings_deleted=0,
        artifacts_deleted=0,
        artifact_inodes_freed=0,
        # When the artifact phase last finished: kept across skipped and stopped passes.
        artifacts_complete_at=last if isinstance(last, (int, float)) and last <= now else 0,
    )
    started = time.monotonic()
    found = trees(state, requested)
    for checkout, lake in found:
        if stop():
            report["stopped"] = True
            report["skipped"] = "the next round wanted the tree before the prune began"
            return _finish(state, _carry(report, previous), started)
        # A recently interrupted round may have left its agent's processes behind; after a day,
        # a tree the worker has not used again must not hold up the store every tree shares.
        if interrupted(lake) and _younger((lake / IN_PROGRESS), now, LOCAL_AGE):
            report["skipped"] = f"the last round on {lake} was interrupted"
            return _finish(state, _carry(report, previous), started)
        if busy := sorted(set(writers(checkout)) | set(writers(lake))):
            report["skipped"] = f"Lake or Lean processes {busy} name {checkout}"
            return _finish(state, _carry(report, previous), started)
    pool = expanded_cache.root(env)
    if not (pool / "owner.json").is_file() or not any((pool / "revisions" / PACKAGE).glob("*.jsonl")):
        # Checked before the slot, whose lock files would make an uninitialized pool nonempty.
        report["skipped"] = "no pool revision index"
        return _finish(state, _carry(report, previous), started)
    slots = int(_number(env, "TAUCETI_LAKE_PRUNE_SLOTS", SLOTS))
    with slot(pool / "lake-prune", count=max(1, slots), wait=SLOT_WAIT_S, stop=stop) as held:
        if not held:
            if stop():
                # The round came while this waited: the relinks go first next time, as after any stop.
                report["stopped"] = True
                report["skipped"] = "the next round wanted the tree while waiting for a prune slot"
            else:
                report["skipped"] = f"{slots} prunes already running on this host"
            return _finish(state, _carry(report, previous), started)
        return _pruning(state, env, store, outputs, found, pool, budget, report, previous, started, now)


def _younger(path, now, age):
    try:
        return now - path.stat().st_mtime < age
    except FileNotFoundError:
        return False


def _pruning(state, env, store, outputs, found, pool, budget, report, previous, started, now):
    grace = _number(env, "TAUCETI_LAKE_PRUNE_GRACE_H", GRACE / 3600) * 3600
    local_age = _number(env, "TAUCETI_LAKE_PRUNE_LOCAL_AGE_H", LOCAL_AGE / 3600) * 3600
    recent = int(_number(env, "TAUCETI_LAKE_PRUNE_REVISIONS", REVISIONS))
    try:
        keys, traced_names = traced([lake for _, lake in found], budget)
        if gone := [str(lake) for _, lake in found if not lake.is_dir()]:
            # Parked or removed while its traces were read: what they name is unknown.
            report["skipped"] = f"build trees moved while their traces were read: {gone}"
            return _finish(state, _carry(report, previous), started)
        try:
            revision_keys = wanted(pool, [checkout for checkout, _ in found], env, recent, budget)
        except (OSError, subprocess.SubprocessError) as error:
            report["skipped"] = (
                f"a revision walk failed ({type(error).__name__}): the next preparation's inputs are unknown"
            )
            return _finish(state, _carry(report, previous), started)
        if revision_keys is None:
            report["skipped"] = "no pool revision index: the next preparation's inputs are unknown"
            return _finish(state, _carry(report, previous), started)
        report["kept_traced"], report["kept_revisions"] = len(keys), len(revision_keys)
        budget.restart()
        cursor = previous.get("mapping_cursor")
        every = _number(env, "TAUCETI_LAKE_PRUNE_ARTIFACT_HOURS", ARTIFACT_HOURS) * 3600
        pending = isinstance(previous.get("artifact_cursor"), str) or previous.get("artifacts_pending")
        if pending and not isinstance(cursor, str) and not previous.get("artifacts_deferred"):
            # A finished mapping cycle left the artifacts to do: they go before the next cycle,
            # which could otherwise take every pass and never reach them.
            converged = True
        else:
            converged, cursor = prune_mappings(
                outputs,
                keys | revision_keys,
                budget,
                report,
                now=now,
                grace=grace,
                local_age=local_age,
                cursor=cursor if isinstance(cursor, str) else None,
            )
            if cursor is not None:
                report["mapping_cursor"] = cursor
        due = pending or now - report["artifacts_complete_at"] >= every
        if converged and due and not budget.spent():
            try:
                budget.deadline = math.inf  # Reading what to keep stops only for the next round.
                named = named_by_mappings(store, budget)
                budget.restart()
            except OSError as error:
                report["artifacts_deferred"] = f"a mapping could not be read: {error}"
                report["artifacts_pending"] = bool(pending)
                if isinstance(previous.get("artifact_cursor"), str):
                    report["artifact_cursor"] = previous["artifact_cursor"]
            else:
                cursor = previous.get("artifact_cursor")
                done, cursor = prune_artifacts(
                    store,
                    named | traced_names,
                    budget,
                    report,
                    now=now,
                    grace=grace,
                    cursor=cursor if isinstance(cursor, str) else None,
                )
                if done:
                    report["artifacts_complete_at"] = now
                else:
                    report["artifacts_pending"] = True
                    if cursor is not None:
                        report["artifact_cursor"] = cursor
        elif pending or (converged and due):
            # Due but not reached (the mappings used up this pass): the next pass starts with it.
            report["artifacts_pending"] = True
            if isinstance(previous.get("artifact_cursor"), str):
                report["artifact_cursor"] = previous["artifact_cursor"]
        if budget.halted:
            report["stopped"] = True
        if not converged or report.get("artifacts_pending") or budget.halted:
            report["incomplete"] = True
    except Stopped:
        report["stopped"] = True
        report["incomplete"] = True
        _carry(report, previous)
    except OSError as error:
        report["error"] = f"{type(error).__name__}: {error}"
        _carry(report, previous)
    return _finish(state, report, started)


def pending(state):
    """Whether the last pass left work for the next one (the between-rounds child then runs even
    if no round asked for a relink)."""
    report = read_json(Path(state) / STATE)
    return isinstance(report, dict) and bool(report.get("incomplete"))


def relink_first(state):
    """Whether the next round stopped the last prune: the between-rounds child relinks first.

    Asking takes that turn: the flag clears, so the window after this one prunes first again even
    if the next round also stops these relinks, and neither task can keep the other waiting.
    """
    path = Path(state) / STATE
    report = read_json(path)
    if not (isinstance(report, dict) and report.get("stopped")):
        return False
    report["stopped"] = False
    with contextlib.suppress(OSError):
        expanded_cache.atomic_json(path, report)
    return True


def _carry(report, previous):
    """Keep the saved progress of a pass that did not get to (or through) its scans."""
    for name in ("mapping_cursor", "artifact_cursor", "artifacts_pending", "incomplete"):
        if previous.get(name) and name not in report:
            report[name] = previous[name]
    return report


def _finish(state, report, started):
    report["seconds"] = round(time.monotonic() - started, 3)
    with contextlib.suppress(OSError):
        expanded_cache.atomic_json(state / STATE, report)
    if report.get("skipped"):
        log(f"lake store prune: skipped: {report['skipped']}")
    else:
        log(
            f"lake store prune: {report['mappings_deleted']} mappings and {report['artifacts_deleted']} artifacts "
            f"deleted ({report['artifact_inodes_freed']} inodes freed); "
            f"{report.get('mappings_left', 'not yet counted')} TauCeti mappings left"
            f"{', stopped for the next round' if report.get('stopped') else ''}"
            f"{', incomplete' if report.get('incomplete') else ''}"
            f"{', error ' + report['error'] if report.get('error') else ''}; {report['seconds']:.1f}s"
        )
    return report
