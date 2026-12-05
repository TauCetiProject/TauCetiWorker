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

Both phases share a budget of `PER_PASS` unlinks and `BUDGET_S` seconds per pass, and stop at the
next check once the next round wants the tree. After a pass that left nothing to delete, passes
rest for `REST_MIN` minutes. Only the default store under the worker's own home
is pruned, never an operator-supplied `LAKE_CACHE_DIR`. `TAUCETI_LAKE_PRUNE=0` turns it off.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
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
    with contextlib.suppress(OSError):
        checkouts += sorted(p / "checkout" for p in (state / "sources").iterdir() if p.is_dir() and not p.is_symlink())
    found = []
    for checkout in dict.fromkeys(checkouts):
        for lake in (checkout / ".lake", parked(checkout)):
            if lake.is_dir() and not lake.is_symlink():
                found.append((checkout, lake))
    return found


class Budget:
    def __init__(self, limit, seconds, stop):
        self.limit, self.deadline, self.stop = limit, time.monotonic() + seconds, stop
        self.used = 0
        self.checks = 0

    def spent(self):
        return self.used >= self.limit or time.monotonic() >= self.deadline

    def remaining(self):
        return max(0.0, self.deadline - time.monotonic())

    def check(self, *, now=False):
        """Raise once the round wants the tree or the time is up (cheaply, every few calls)."""
        self.checks += 1
        if (now or self.checks % CHECK_EVERY == 1) and (self.stop() or time.monotonic() >= self.deadline):
            raise Stopped


def traced(lakes, budget):
    """Input hashes and artifact names the module traces of these trees name."""
    keys, names = set(), set()
    for lake in lakes:
        build = lake / "build"
        for base, dirs, files in os.walk(build, followlinks=False):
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
            chosen += expanded_cache.likely_revisions(pool, checkout, env, recent=recent, timeout=timeout) or []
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
        return False  # A raw CI mapping to an archive.
    return not isinstance(data, dict) or "l" not in data


def prune_mappings(outputs, keep, budget, report, *, now, grace, local_age):
    """Delete TauCeti mappings nothing keeps. True once none is left to delete."""
    listed = 0
    with os.scandir(outputs) as entries:
        for entry in entries:
            budget.check()
            name = entry.name
            if not name.endswith(".json") or not expanded_cache.HASH.fullmatch(name[:-5]):
                continue
            listed += 1
            if name[:-5] in keep:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            age = now - info.st_mtime
            if age < grace or (age < local_age and _local(Path(entry.path))):
                continue
            if budget.spent():
                report["mappings_listed"] = None  # Not every name was listed.
                return False
            with contextlib.suppress(FileNotFoundError):
                os.unlink(entry.path)  # Our worker's own Lake metadata, under its build-tree lock.
                budget.used += 1
                report["mappings_deleted"] += 1
    report["mappings_listed"] = listed
    report["mappings_left"] = listed - report["mappings_deleted"]
    return True


def named_by_mappings(store, budget):
    """Every artifact name a mapping of any package names. Raises OSError if one cannot be read."""
    names = set()
    outputs = store / "outputs"
    for package in os.scandir(outputs):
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


def prune_artifacts(store, keep, budget, report, *, now, grace):
    """Delete artifacts no mapping and no tree output names. True once none is left to delete."""
    with os.scandir(store / "artifacts") as entries:
        for entry in entries:
            budget.check()
            name = entry.name
            if name in keep or not expanded_cache.ARTIFACT.fullmatch(name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            # ctime moves when anything links or unlinks the inode: a recent restore keeps it.
            if now - max(info.st_mtime, info.st_ctime) < grace:
                continue
            if budget.spent():
                return False
            with contextlib.suppress(FileNotFoundError):
                os.unlink(entry.path)  # A name in our worker's own store; pool objects keep their inodes.
                budget.used += 1
                report["artifacts_deleted"] += 1
                if info.st_nlink <= 1:
                    report["artifact_inodes_freed"] += 1
    return True


def prune(state, env, *, stop=lambda: False, now=None, requested=()):
    """One bounded pass over `state`'s own Lake store. Returns its report, or None when off."""
    state = Path(state)
    if not enabled(env) or not env.get("LAKE_CACHE_DIR"):
        return None
    store = state / "home" / ".cache" / "lake"
    configured = Path(env["LAKE_CACHE_DIR"])
    if os.path.abspath(configured) != os.path.abspath(store) or store.is_symlink():
        return None  # Only the default store under the worker's own home is ours to prune.
    outputs = store / "outputs" / PACKAGE
    if not outputs.is_dir() or outputs.is_symlink():
        return None
    from .canonical_store import interrupted, writers

    now = time.time() if now is None else now
    grace = _number(env, "TAUCETI_LAKE_PRUNE_GRACE_H", GRACE / 3600) * 3600
    local_age = _number(env, "TAUCETI_LAKE_PRUNE_LOCAL_AGE_H", LOCAL_AGE / 3600) * 3600
    recent = int(_number(env, "TAUCETI_LAKE_PRUNE_REVISIONS", REVISIONS))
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
        if interrupted(lake):
            report["skipped"] = f"the last round on {lake} was interrupted"
            return _finish(state, report, started)
        if busy := sorted(set(writers(checkout)) | set(writers(lake))):
            report["skipped"] = f"Lake or Lean processes {busy} name {checkout}"
            return _finish(state, report, started)
    try:
        keys, traced_names = traced([lake for _, lake in found], budget)
        revision_keys = wanted(expanded_cache.root(env), [checkout for checkout, _ in found], env, recent, budget)
        if revision_keys is None:
            report["skipped"] = "no pool revision index: the next preparation's inputs are unknown"
            return _finish(state, report, started)
        report["kept_traced"], report["kept_revisions"] = len(keys), len(revision_keys)
        converged = prune_mappings(
            outputs, keys | revision_keys, budget, report, now=now, grace=grace, local_age=local_age
        )
        every = _number(env, "TAUCETI_LAKE_PRUNE_ARTIFACT_HOURS", ARTIFACT_HOURS) * 3600
        due = previous.get("artifacts_pending") or now - report["artifacts_complete_at"] >= every
        if converged and due and not budget.spent():
            try:
                named = named_by_mappings(store, budget)
            except OSError as error:
                report["artifacts_deferred"] = f"a mapping could not be read: {error}"
            else:
                if prune_artifacts(store, named | traced_names, budget, report, now=now, grace=grace):
                    report["artifacts_complete_at"] = now
                else:
                    report["artifacts_pending"] = True
        elif previous.get("artifacts_pending"):
            report["artifacts_pending"] = True
        if not converged or report.get("artifacts_pending"):
            report["incomplete"] = True
    except Stopped:
        report["stopped"] = True
        report["incomplete"] = True
        if previous.get("artifacts_pending"):
            report["artifacts_pending"] = True
    except OSError as error:
        report["error"] = f"{type(error).__name__}: {error}"
    return _finish(state, report, started)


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
            f"{report.get('mappings_left', 'not all')} TauCeti mappings left"
            f"{', stopped for the next round' if report.get('stopped') else ''}"
            f"{', incomplete' if report.get('incomplete') else ''}"
            f"{', error ' + report['error'] if report.get('error') else ''}; {report['seconds']:.1f}s"
        )
    return report
