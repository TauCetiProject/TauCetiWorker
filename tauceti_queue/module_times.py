"""The per-module elaboration limit of the queue's prepare (decision 395 B).

A ``prepare`` task removes a batch member that adds a new module taking more than ``new_seconds``
(300 s) to elaborate, or makes a module it changes more than ``slowdown_percent`` (150 %) of its earlier
time and more than ``slowdown_seconds`` (60 s) slower. The limits mean a module elaborated on its own.
Modules no member adds or changes are never judged: existing slow modules are grandfathered.

**Screening, then measuring.** Lake prints each module it compiles with its time
(``✔ [12/345] Built TauCeti.Foo (412s)``), but a module built among 32 parallel Lean jobs takes longer
than alone, by a factor that varies with the host's load. Over the repair workers' build logs on
tauchonki2 to 16 Dec 2026, the 76 modules of at least 60 s built both in prepare-sized builds (over
5,000 modules) and in small ones (under 400) took a median 1.54 times as long in the large builds
(quartiles 1.16 and 1.84), and single builds took several times as long under memory pressure. So the
build's times only select the modules to measure: each time is scaled by the build's own contention
factor (the median ratio of its times to the history's over the modules with a history at the same
`Tree.key`, `contention_factor`) and by ``queue_factor_percent`` (150) to an estimate for the module
alone. A build's or the history's time counts only at the module's `Tree.key`: its source, every import's
source and the build inputs. A module whose estimate reaches `SCREEN_PERCENT` of its limit, or that has
none, is then elaborated on its own in the built worktree (``lake lean``, `time_alone`), and once more
when that run is over the limit; only the faster of the two removes a member, within
`MEASURE_BUDGET_SECONDS` per task. What the budget leaves unmeasured is not judged.

**Attribution.** A module is charged to the member whose commit changes its source. It is not judged
when several members change it, or another member changes a module it imports (directly or not), since
that change may be what slowed it, nor when a member changes the build itself (toolchain, manifest or
Lakefile).

**History.** Earlier times come from the workers' own green builds of at least `HISTORY_MIN_BUILT`
modules, kept in a SQLite file in the shared clone's Git directory (`HISTORY_FILE`): for each module
and `Tree.key`, its latest `SAMPLES` times. A changed module's earlier time is the median at its key at
the base, scaled by the queue factor; without one the module is not judged (it fails open),
and neither is any module when the history cannot be read.

**Removal.** The worker empties the member's commit itself, replaying the later members onto it
(`eject`), and appends an explanation that starts with `MARKER` and names the module, its time and the
limit. The controller then withdraws the emptied member and comments with that explanation, through
the same path as a member a repair reduced to an empty commit (``withdraw_emptied_at_adoption``).
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import dataclasses
import hashlib
import os
import re
import signal
import sqlite3
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path

from tauceti_queue import chain as chain_tool

# What every removal's explanation starts with; the controller recognises it (`Controller._module_limit`).
MARKER = "Removed by the merge queue's per-module elaboration limit."
# Lake's line for a compiled module, at the start of a line. A module or job number seen twice in one
# build (a diagnostic can quote such a line) is not trusted (`parse_times`).
BUILT = re.compile(
    r"^(?:✔|⚠|✖) \[(\d+)/\d+\] Built (TauCeti(?:\.[^\s(]+)+) \((\d+(?:\.\d+)?)(ms|s)\)[^\S\n]*$", re.MULTILINE
)
MODULE_PATH = re.compile(r"^(TauCeti/[^\s]+)\.lean$")
# Any Lean file of the repository, a node of the import graph (`tree_of`): the library imports a few
# outside `TauCeti/` (for example `scripts.DocRoles`), though only the library's modules are judged.
LEAN_PATH = re.compile(r"^([^\s]+)\.lean$")
# Files outside the library that change every module's build: a member changing one is not judged.
BUILD_INPUTS = ("lean-toolchain", "lake-manifest.json", "lakefile.lean", "lakefile.toml")
HISTORY_FILE = "tauceti-module-times.sqlite"
SAMPLES = 5  # the latest times kept per module and blob; the baseline is their median
HISTORY_MIN_BUILT = 1000  # only prepare-sized builds feed the history
HISTORY_RETENTION_SECONDS = 30 * 86400
REFERENCE_FLOOR_SECONDS = 10.0  # faster modules are too noisy to measure the build's contention by
MIN_REFERENCES = 20
FACTOR_BOUNDS = (0.25, 10.0)
SQLITE_TIMEOUT_SECONDS = 60.0
SCREEN_PERCENT = 75  # an estimate this close to its limit is measured alone
MEASURE_BUDGET_SECONDS = 1800  # per task, for the modules measured alone


@dataclasses.dataclass(frozen=True)
class Limits:
    """The controller's runtime settings (``module_time_*``), sent in a prepare's claim as
    ``extra.module_time_limits``. 0 turns a rule off."""

    new_seconds: int = 300
    slowdown_percent: int = 150
    slowdown_seconds: int = 60
    queue_factor_percent: int = 150

    @classmethod
    def from_extra(cls, extra: dict) -> Limits | None:
        """None when the claim carries no limits (an older controller) or they are malformed."""
        raw = extra.get("module_time_limits") if isinstance(extra, dict) else None
        if not isinstance(raw, dict):
            return None
        values = {}
        for field in dataclasses.fields(cls):
            value = raw.get(field.name, field.default)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return None
            values[field.name] = value
        return cls(**values)

    @property
    def enabled(self) -> bool:
        return bool(self.new_seconds) or bool(self.slowdown_percent)


def parse_times(text: str) -> dict[str, float]:
    """Seconds per module from a ``lake build`` log. A module, or a job number, that appears on more than
    one line is left out: Lake prints each once, so the other line is not Lake's."""
    entries = []
    for match in BUILT.finditer(text):
        value = float(match[3])
        entries.append((int(match[1]), match[2], value / 1000 if match[4] == "ms" else value))
    modules = collections.Counter(module for _, module, _ in entries)
    numbers = collections.Counter(number for number, _, _ in entries)
    return {module: seconds for number, module, seconds in entries if modules[module] == 1 and numbers[number] == 1}


def module_of(path: str) -> str | None:
    match = MODULE_PATH.match(path)
    return match[1].replace("/", ".") if match else None


def path_of(module: str) -> str:
    return module.replace(".", "/") + ".lean"


@dataclasses.dataclass(frozen=True)
class Tree:
    """A revision's library: each module's source blob, a digest of the build inputs, and each module's
    identity, a hash of its source and its imports' identities (so of everything it is built from)."""

    blobs: dict[str, str]
    inputs: str
    idents: dict[str, str]

    def key(self, module: str) -> str:
        """The history's key for the module at this revision: the same exactly when it would build the same."""
        return f"{self.idents[module]}:{self.inputs}"


def tree_of(clone: Path, revision: str, imports: Imports) -> Tree:
    out = chain_tool.git(clone, "ls-tree", "-r", "-z", revision)
    blobs: dict[str, str] = {}
    inputs = []
    for entry in out.split("\0"):
        if not entry:
            continue
        meta, _, path = entry.partition("\t")
        parts = meta.split()
        if len(parts) != 3 or parts[1] != "blob":
            continue
        if path in BUILD_INPUTS:
            inputs.append(f"{path} {parts[2]}")
        elif match := LEAN_PATH.match(path):
            blobs[match[1].replace("/", ".")] = parts[2]
    imports.load(blobs.values())
    idents: dict[str, str] = {}
    for root in blobs:
        # Depth first, each module after its imports. A module met again while one of its own imports
        # is being hashed (on the current path) is a cycle; met again elsewhere, it is simply done.
        stack, path = [(root, False)], set()
        while stack:
            module, expanded = stack.pop()
            if module in idents:
                continue
            if expanded:
                path.discard(module)
                parts = [blobs[module], *sorted(idents[d] for d in imports.direct(blobs, module))]
                idents[module] = hashlib.sha256(" ".join(parts).encode()).hexdigest()[:24]
                continue
            if module in path:
                raise ValueError(f"an import cycle through {module}")
            path.add(module)
            stack.append((module, True))
            stack.extend((d, False) for d in imports.direct(blobs, module) if d not in idents)
    return Tree(blobs, hashlib.sha256("\n".join(sorted(inputs)).encode()).hexdigest()[:16], idents)


def history_path(clone: Path) -> Path:
    common = chain_tool.git(clone, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    return Path(common) / HISTORY_FILE


class History:
    """The workers' shared module times (`HISTORY_FILE`), by module and `Tree.key`. Each call opens its
    own connection; a write holds the database's write lock from its first read."""

    def __init__(self, path: Path):
        self.path = path

    @contextlib.contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=SQLITE_TIMEOUT_SECONDS, isolation_level=None)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS samples (module TEXT NOT NULL, blob TEXT NOT NULL, "
                "times TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY (module, blob))"
            )
            yield connection
        finally:
            connection.close()

    def record(self, times: dict[str, float], tree: Tree, *, now: float | None = None) -> int:
        """Add one build's times; returns how many modules were recorded."""
        now = time.time() if now is None else now
        rows = [(module, tree.key(module), seconds) for module, seconds in times.items() if module in tree.blobs]
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                for module, key, seconds in rows:
                    found = db.execute("SELECT times FROM samples WHERE module=? AND blob=?", (module, key)).fetchone()
                    kept = [float(t) for t in found[0].split()] if found else []
                    kept = (kept + [seconds])[-SAMPLES:]
                    db.execute(
                        "INSERT OR REPLACE INTO samples (module, blob, times, updated) VALUES (?, ?, ?, ?)",
                        (module, key, " ".join(f"{t:g}" for t in kept), now),
                    )
                db.execute("DELETE FROM samples WHERE updated < ?", (now - HISTORY_RETENTION_SECONDS,))
            except BaseException:
                db.execute("ROLLBACK")
                raise
            db.execute("COMMIT")
        return len(rows)

    def baselines(self, keys: list[tuple[str, str]]) -> dict[tuple[str, str], tuple[float, int]]:
        """(median, sample count) for each (module, key) with samples."""
        found: dict[tuple[str, str], tuple[float, int]] = {}
        with self._connect() as db:
            for module, key in keys:
                row = db.execute("SELECT times FROM samples WHERE module=? AND blob=?", (module, key)).fetchone()
                if row:
                    kept = [float(t) for t in row[0].split()]
                    if kept:
                        found[(module, key)] = (statistics.median(kept), len(kept))
        return found


@dataclasses.dataclass
class Changes:
    """Who changes what in a chain: for each module some member's commit gives a new source, the
    ``Source-PR`` of the last such member; and whether any commit changes a build input."""

    owner: dict[str, str]
    inputs_changed: bool
    editors: dict[str, set[str]] = dataclasses.field(default_factory=dict)  # every member changing it


def member_changes(clone: Path, base: str, tip: str) -> Changes:
    owner: dict[str, str] = {}
    editors: dict[str, set[str]] = {}
    inputs_changed = False
    for commit in chain_tool.chain_commits(clone, base, tip):
        out = chain_tool.git(clone, "diff-tree", "-r", "-z", "--no-commit-id", "--no-renames", "--raw", commit.sha)
        fields = [f for f in out.split("\0") if f]
        for meta, path in zip(fields[::2], fields[1::2], strict=False):
            parts = meta.split()
            if len(parts) != 5 or parts[2] == parts[3]:
                continue  # a mode change alone gives no new source
            if path in BUILD_INPUTS:
                inputs_changed = True
            module = module_of(path)
            if module and commit.source_pr and parts[4][:1] in ("A", "M", "T"):
                owner[module] = commit.source_pr
                editors.setdefault(module, set()).add(commit.source_pr)
    return Changes(owner, inputs_changed, editors)


def read_blobs(clone: Path, shas: list[str]) -> dict[str, bytes]:
    """The contents of ``shas``, with one ``git cat-file --batch``."""
    if not shas:
        return {}
    out = subprocess.run(
        ["git", "cat-file", "--batch"],
        cwd=clone,
        input="".join(f"{sha}\n" for sha in shas).encode(),
        capture_output=True,
        check=True,
    ).stdout
    found: dict[str, bytes] = {}
    position = 0
    for sha in shas:
        end = out.index(b"\n", position)
        header = out[position:end].split()
        position = end + 1
        if len(header) == 3:
            size = int(header[2])
            found[sha] = out[position : position + size]
            position += size + 1
    return found


HEADER_WORDS = ("module", "prelude", "public", "private", "meta", "all")


def header_imports(text: str) -> list[str]:
    """The modules a Lean file's header imports, with Lean's «» quoting removed: its leading ``module``,
    ``prelude`` and ``import`` lines with their modifiers, line and (nested) block comments skipped, up to
    the first other token."""
    modules, expecting, i, n = [], False, 0, len(text)
    while i < n:
        if text[i].isspace():
            i += 1
        elif text.startswith("--", i):
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif text.startswith("/-", i):
            depth = 0
            while i < n:
                if text.startswith("/-", i):
                    depth, i = depth + 1, i + 2
                elif text.startswith("-/", i):
                    depth, i = depth - 1, i + 2
                    if depth == 0:
                        break
                else:
                    i += 1
        else:
            j = i
            while j < n and not text[j].isspace() and not text.startswith(("--", "/-"), j):
                j += 1
            token, i = text[i:j], j
            if expecting:
                if token != "all":
                    modules.append(token.replace("«", "").replace("»", ""))
                    expecting = False
            elif token == "import":
                expecting = True
            elif token not in HEADER_WORDS:
                break
    return modules


class Imports:
    """The library's direct imports by source blob, read with ``git cat-file`` and kept for the task."""

    def __init__(self, clone: Path):
        self.clone = clone
        self.by_blob: dict[str, list[str]] = {}

    def load(self, blobs: Iterable[str]) -> None:
        missing = [sha for sha in dict.fromkeys(blobs) if sha not in self.by_blob]
        found = read_blobs(self.clone, missing)
        for sha in missing:
            if sha not in found:
                raise ValueError(f"source blob {sha} is missing")
            self.by_blob[sha] = header_imports(found[sha].decode(errors="replace"))

    def direct(self, blobs: dict[str, str], module: str) -> list[str]:
        return [m for m in self.by_blob[blobs[module]] if m in blobs]  # a self-import is a cycle

    def closure(self, tree: Tree, module: str) -> set[str]:
        """The library modules ``module`` imports, directly or not."""
        seen: set[str] = set()
        layer = [module]
        while layer:
            following = []
            for current in layer:
                for imported in self.direct(tree.blobs, current):
                    if imported not in seen and imported != module:
                        seen.add(imported)
                        following.append(imported)
            layer = following
        return seen


@dataclasses.dataclass
class Measurement:
    """One build's times, with the factors that scale them to an estimate for a module built alone."""

    times: dict[str, float]
    tree: Tree
    factor: float
    references: int
    queue_factor: float

    def alone(self, module: str) -> float:
        return self.times[module] / self.factor / self.queue_factor


def queue_scale(limits: Limits) -> float:
    return (limits.queue_factor_percent or 100) / 100


def contention_factor(times: dict[str, float], tree: Tree, baselines: dict) -> tuple[float, int]:
    """The build's time against the history (median ratio over the modules with one), and how many
    modules gave it; 1.0 with fewer than `MIN_REFERENCES`."""
    ratios = []
    for module, seconds in times.items():
        if module not in tree.blobs:
            continue
        found = baselines.get((module, tree.key(module)))
        if found and found[0] >= REFERENCE_FLOOR_SECONDS:
            ratios.append(seconds / found[0])
    if len(ratios) < MIN_REFERENCES:
        return 1.0, len(ratios)
    low, high = FACTOR_BOUNDS
    return min(high, max(low, statistics.median(ratios))), len(ratios)


def measure(times: dict[str, float], tree: Tree, history: History | None, limits: Limits) -> Measurement:
    keys = [(m, tree.key(m)) for m in times if m in tree.blobs]
    baselines = history.baselines(keys) if history is not None and keys else {}
    factor, references = contention_factor(times, tree, baselines)
    # Scaled to typical prepare conditions (by the build's own factor, or as a prepare-sized build), the
    # time is then scaled to a module built alone; a small build without references is taken as alone.
    scaled = references >= MIN_REFERENCES or len(times) >= HISTORY_MIN_BUILT
    return Measurement(times, tree, factor, references, queue_scale(limits) if scaled else 1.0)


def assess(
    clone: Path,
    base: str,
    tip: str,
    measurements: list[Measurement],
    history: History | None,
    limits: Limits,
    imports: Imports,
    skip: set[str] = frozenset(),
) -> tuple[list[dict], dict]:
    """The modules the members of ``base..tip`` add or change (members in ``skip``, already removed, are
    left out), each with its limit (``threshold``, seconds alone) and the builds' estimate for it alone
    (``estimate``; None when no build or history has one at its source). Entries with a ``skipped``
    reason are not judged. Also the summary of the builds."""
    changes = member_changes(clone, base, tip)
    base_tree = tree_of(clone, base, imports)
    tip_tree = tree_of(clone, tip, imports)
    record = {
        "builds": [
            {
                "modules": len(m.times),
                "factor": round(m.factor, 3),
                "references": m.references,
                "queue_factor": m.queue_factor,
            }
            for m in measurements
        ]
    }
    if changes.inputs_changed:
        record["skipped"] = "a member changes the build inputs"
        return [], record
    changed = {
        m: pr
        for m, pr in changes.owner.items()
        if pr not in skip and m in tip_tree.blobs and tip_tree.blobs[m] != base_tree.blobs.get(m)
    }
    other = {m for m in tip_tree.blobs if tip_tree.blobs[m] != base_tree.blobs.get(m)}
    keys = [(m, base_tree.key(m)) for m in changed if m in base_tree.blobs]
    keys += [(m, tip_tree.key(m)) for m in changed]
    baselines = history.baselines(keys) if history is not None and keys else {}
    entries = []
    for module in sorted(changed):
        member = changed[module]
        entry: dict = {
            "module": module,
            "member": member,
            "kind": "new" if module not in base_tree.blobs else "changed",
        }
        entries.append(entry)
        if entry["kind"] == "new":
            if not limits.new_seconds:
                entry["skipped"] = "rule off"
                continue
            entry["threshold"] = float(limits.new_seconds)
        else:
            found = baselines.get((module, base_tree.key(module)))
            if not limits.slowdown_percent:
                entry["skipped"] = "rule off"
                continue
            if found is None:
                entry["skipped"] = "no earlier time"
                continue
            before = found[0] / queue_scale(limits)  # the history's builds are prepare-sized
            entry.update(baseline=round(before, 1), baseline_samples=found[1])
            entry["threshold"] = max(before * limits.slowdown_percent / 100, before + limits.slowdown_seconds)
        if len(changes.editors.get(module, ())) > 1:
            entry["skipped"] = "changed by " + ", ".join(sorted(changes.editors[module]))
            continue
        closure = imports.closure(tip_tree, module)
        others = sorted({changes.owner.get(d, "an unattributed change") for d in closure & other} - {member})
        if others:
            entry["skipped"] = "imports changes of " + ", ".join(others)
            continue
        entry["signature"] = tip_tree.key(module)  # its source and everything it imports
        # A build's time counts only for this very module: its source, its imports' and the build inputs.
        measured = next(
            (m for m in reversed(measurements) if module in m.times and m.tree.key(module) == tip_tree.key(module)),
            None,
        )
        if measured is not None:
            entry.update(seconds=round(measured.times[module], 1), estimate=round(measured.alone(module), 1))
        elif (found := baselines.get((module, tip_tree.key(module)))) is not None:
            entry["estimate"] = round(found[0] / queue_scale(limits), 1)
        else:
            entry["estimate"] = None
    return entries, record


def explanation(entry: dict, limits: Limits) -> str:
    """The note appended to the removed member's commit, which the author's withdrawal comment quotes."""
    took = f"more than {entry['alone']:g} s (stopped then)" if entry.get("timed_out") else f"{entry['alone']:g} s"
    measured = (
        f"`{entry['module']}` took {took} to elaborate on its own (`lake lean`, the faster of two runs after the "
        "batch's build)"
    )
    if entry["kind"] == "new":
        rule = f"this PR adds that module, and a new module may take at most {limits.new_seconds} s"
    else:
        rule = (
            f"this PR changes that module, which took about {entry['baseline']:g} s before, and a changed "
            f"module may be at most {limits.slowdown_percent / 100:g} times and {limits.slowdown_seconds} s "
            f"slower than before (here at most {round(entry['threshold'], 1):g} s)"
        )
    return (
        f"{MARKER} {measured}; {rule}. To bring the PR back, make the module faster (for example split it, or "
        "simplify its slowest proofs; `lake lean <file> -- -Dprofiler=true` shows where the time goes)."
    )


def time_alone(
    worktree: Path,
    env: dict,
    lake: tuple[str, ...],
    module: str,
    timeout: float,
    log: Path,
    cancel=None,
) -> float | None:
    """Seconds to elaborate ``module`` on its own in the built ``worktree`` (``lake lean``, with the
    package's Lean options, sandboxed like the builds); ``timeout`` when it is stopped then; None when it
    fails or ``cancel`` (a threading.Event) is set. A stopped run's whole process group is killed."""
    from tauceti_queue import repair_sandbox

    try:
        argv = repair_sandbox.sandboxed_lake([*lake, "lean", path_of(module)], worktree, env)
    except repair_sandbox.SandboxUnavailable:
        return None
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as handle:
        handle.write(f"$ {' '.join(argv)}\n".encode())
        handle.flush()
        started = time.monotonic()
        try:
            process = subprocess.Popen(
                argv, cwd=worktree, env=env, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True
            )
        except OSError as error:
            handle.write(f"{error}\n".encode())
            return None
        stopped = False
        while True:
            try:
                process.wait(timeout=1.0)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() - started >= timeout or (cancel is not None and cancel.is_set()):
                    stopped = True
                    with contextlib.suppress(ProcessLookupError, PermissionError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                    break
        seconds = time.monotonic() - started
        handle.write(
            f"# {module}: exit {process.returncode}, {seconds:.1f} s{' (stopped)' if stopped else ''}\n".encode()
        )
    if stopped:
        return None if cancel is not None and cancel.is_set() else float(timeout)
    return seconds if process.returncode == 0 else None


def eject(clone: Path, base: str, tip: str, explanations: dict[str, str]) -> str | None:
    """The chain ``base..tip`` with each member in ``explanations`` (by ``Source-PR``) reduced to an empty
    commit whose message gets that explanation appended, and the later members replayed onto it; None
    when a later member no longer applies (a conflict). Commits keep their authors and are dated like
    them, so the same input always gives the same chain."""
    commits = chain_tool.chain_commits(clone, base, tip)
    parent = chain_tool.resolve_commit(clone, base)
    parent_tree = chain_tool.tree_of(clone, parent)
    for commit in commits:
        note = explanations.get(commit.source_pr or "")
        if note is not None:
            tree = parent_tree
            message = commit.message.rstrip() + "\n\n" + note.strip() + "\n"
        else:
            merged = chain_tool.merge_trees(clone, parent, commit.sha, merge_base=commit.parents[0])
            if not merged.clean:
                return None
            tree, message = merged.tree, commit.message
        if tree == commit.tree and commit.parents[0] == parent and note is None:
            parent = commit.sha  # unchanged so far: keep the commit itself
        else:
            parent = chain_tool.commit_tree(
                clone,
                tree,
                parent,
                message,
                (commit.author_name, commit.author_email),
                author_date=commit.author_date,
                committer_date=commit.author_date,
            )
        parent_tree = tree
    return parent


def not_empty(clone: Path, base: str, tip: str, members: set[str]) -> list[str]:
    """The members of ``members`` whose commit in ``base..tip`` is not empty."""
    left = []
    for commit in chain_tool.chain_commits(clone, base, tip):
        if commit.source_pr in members and commit.tree != chain_tool.tree_of(clone, commit.parents[0]):
            left.append(commit.source_pr)
    return left


FAILURES = (OSError, sqlite3.Error, subprocess.SubprocessError, chain_tool.ChainError, RuntimeError, ValueError)
Timer = Callable[[str, float], "float | None"]


class Tracker:
    """One task's use of the module times: whole-library builds feed the shared history (`observe`), and
    a ``prepare`` with ``limits`` judges its chain after a green build (`check`), measuring the suspects
    alone with ``timer`` (module, timeout), and removes the members over the limit (`reject`). It fails
    open: an error is recorded in the summary and nothing is judged."""

    def __init__(self, clone: Path, base: str, limits: Limits | None, *, judging: bool, timer: Timer | None = None):
        self.clone = clone
        self.base = base
        self.limits = limits if limits is not None and limits.enabled and judging and timer is not None else None
        self.timer = timer
        self.imports = Imports(clone)
        self.measurements: list[Measurement] = []
        self.alone: dict[tuple[str, str], tuple[float, bool, list[float]]] = {}  # by (module, key): time, stopped, runs
        self.spent = 0.0
        self.rejected: dict[str, dict] = {}  # by Source-PR: the violation that removed it
        self.record: dict = {"limits": dataclasses.asdict(self.limits) if self.limits else None, "builds": []}
        try:
            self.history: History | None = History(history_path(clone))
        except FAILURES as error:
            self.history = None
            self.record["history_error"] = f"{type(error).__name__}: {error}"

    def observe(self, log: Path, revision: str, *, start: int = 0, end: int | None = None, green: bool = True) -> None:
        """Read the times of the build of ``revision`` that wrote bytes ``start`` to ``end`` of ``log``;
        record them in the history when the build was green (``green``) and prepare-sized, and keep them
        for `check` when judging."""
        try:
            if start > log.stat().st_size:
                self.record.setdefault("unread", []).append({"log": log.name, "revision": revision})
                return  # written anew since the offset was taken: not this build's lines
            with log.open("rb") as handle:
                handle.seek(start)
                data = handle.read() if end is None else handle.read(max(0, end - start))
            if end is not None:
                data = data[: data.rfind(b"\n") + 1]  # a live log may end mid-line
            times = parse_times(data.decode(errors="replace"))
            if not times:
                return
            tree = tree_of(self.clone, revision, self.imports)
            build = {"log": log.name, "revision": revision, "modules": len(times)}
            if self.limits is not None:
                measured = measure(times, tree, self.history, self.limits)
                self.measurements.append(measured)
                build.update(factor=round(measured.factor, 3), references=measured.references)
            if self.history is not None and green and len(times) >= HISTORY_MIN_BUILT:
                build["recorded"] = self.history.record(times, tree)
            self.record["builds"].append(build)
        except FAILURES as error:
            self.record["error"] = f"{type(error).__name__}: {error}"

    def check(self, tip: str) -> list[dict]:
        """The members of the chain at ``tip`` (checked out and built) not yet removed that add or change a
        module over the limit, one entry per member (its slowest module)."""
        if self.limits is None:
            return []
        try:
            entries, summary = assess(
                self.clone,
                self.base,
                tip,
                self.measurements,
                self.history,
                self.limits,
                self.imports,
                set(self.rejected),
            )
        except FAILURES as error:
            self.record["error"] = f"{type(error).__name__}: {error}"
            return []
        if "skipped" in summary:
            self.record["skipped"] = summary["skipped"]
        # Measure the suspects alone, the likeliest first: then the modules no build timed.
        due = [
            e
            for e in entries
            if "skipped" not in e and (e["estimate"] is None or e["estimate"] * 100 >= e["threshold"] * SCREEN_PERCENT)
        ]
        due.sort(key=lambda e: (e["estimate"] is None, -(e["estimate"] or 0) / e["threshold"]))
        violations = []
        for entry in due:
            key = (entry["module"], entry["signature"])
            if key not in self.alone:
                # One run under the limit clears the module; one over it is run again, and the faster counts.
                timeout = round(entry["threshold"] * 1.5 + 60)
                runs: list[float] = []
                while len(runs) < 2 and (not runs or runs[0] > entry["threshold"]):
                    if MEASURE_BUDGET_SECONDS - self.spent < timeout:
                        entry["skipped"] = "over the measuring budget"
                        break
                    started = time.monotonic()
                    try:
                        seconds = self.timer(entry["module"], timeout)
                    except FAILURES as error:
                        seconds = None
                        entry["error"] = f"{type(error).__name__}: {error}"
                    self.spent += time.monotonic() - started
                    if seconds is None:
                        entry["skipped"] = "could not be measured alone"
                        break
                    runs.append(seconds)
                if "skipped" in entry:
                    continue
                self.alone[key] = (min(runs), min(runs) >= timeout, runs)
            seconds, timed_out, runs = self.alone[key]
            entry.update(alone=round(seconds, 1), timed_out=timed_out, runs=[round(r, 1) for r in runs])
            if seconds > entry["threshold"]:
                entry["explanation"] = explanation(entry, self.limits)
                violations.append(entry)
        for entry in entries:
            entry.pop("signature", None)
            if "threshold" in entry:
                entry["threshold"] = round(entry["threshold"], 1)
        self.record["judged"] = entries
        self.record["measured_alone_seconds"] = round(self.spent, 1)
        worst: dict[str, dict] = {}
        for entry in violations:
            if entry["alone"] > worst.get(entry["member"], {}).get("alone", -1):
                worst[entry["member"]] = entry
        return list(worst.values())

    def reject(self, tip: str, violations: list[dict]) -> str | None:
        """The chain at ``tip`` with the members of ``violations`` emptied (`eject`), or None when a later
        member then conflicts. The members count as removed either way: the agent empties them when the
        worker cannot."""
        for entry in violations:
            self.rejected[entry["member"]] = entry
        self.record["rejected"] = list(self.rejected.values())
        try:
            return eject(self.clone, self.base, tip, {e["member"]: e["explanation"] for e in violations})
        except FAILURES as error:
            self.record["eject_error"] = f"{type(error).__name__}: {error}"
            return None

    def stamp(self, tip: str) -> str:
        """The chain at ``tip`` with the explanation appended to each removed member's empty commit that
        lacks it (the agent emptied it, after a conflict); ``tip`` itself when none does or it fails."""
        if not self.rejected:
            return tip
        try:
            missing = {}
            for commit in chain_tool.chain_commits(self.clone, self.base, tip):
                entry = self.rejected.get(commit.source_pr or "")
                if (
                    entry is not None
                    and commit.tree == chain_tool.tree_of(self.clone, commit.parents[0])
                    and not any(line.startswith(MARKER) for line in commit.message.splitlines())
                ):
                    missing[commit.source_pr] = entry["explanation"]
            return (eject(self.clone, self.base, tip, missing) or tip) if missing else tip
        except FAILURES as error:
            self.record["stamp_error"] = f"{type(error).__name__}: {error}"
            return tip

    def left_in(self, tip: str) -> list[str]:
        """Removed members whose commit at ``tip`` is not empty (an agent restored or kept them)."""
        if not self.rejected:
            return []
        try:
            return not_empty(self.clone, self.base, tip, set(self.rejected))
        except FAILURES:
            return []

    def agent_note(self) -> str:
        """What the agent must do with the removed members when the worker could not empty them."""
        lines = [
            "The queue's per-module elaboration limit removes these members. Reduce each one's commit to an "
            "empty commit (take out its whole change, and keep the later members building without it), and "
            "append exactly the explanation given here to that commit's message:",
        ]
        for pr, entry in self.rejected.items():
            lines += ["", f"- {pr}:", "", f"  {entry['explanation']}"]
        return "\n".join(lines)


def backfill(clone: Path, roots: list[Path], *, out=sys.stdout) -> int:
    """Seed the history from the workers' existing streamed builds (``<root>/tasks/<id>/logs/stream-build.log``),
    oldest first, each read at its task's retained input tip (``refs/tauceti-queue/task/<id>/input``,
    what the streamed build starts from). Logs whose tip is gone, or whose build failed or was small, are skipped.
    Returns how many builds were recorded."""
    history = History(history_path(clone))
    imports = Imports(clone)
    logs = sorted(
        (log for root in roots for log in root.glob("tasks/*/logs/stream-build.log")),
        key=lambda log: log.stat().st_mtime,
    )
    recorded = 0
    for log in logs:
        task_id = log.parent.parent.name
        try:
            tip = chain_tool.git(clone, "rev-parse", "--verify", "--quiet", f"refs/tauceti-queue/task/{task_id}/input")
            text = log.read_text(errors="replace")
            times = parse_times(text)
            if len(times) < HISTORY_MIN_BUILT or not re.search(r"^Build completed successfully", text, re.MULTILINE):
                continue  # small, or not green: only green prepare-sized builds feed the history
            count = history.record(times, tree_of(clone, tip.strip(), imports), now=log.stat().st_mtime)
        except FAILURES as error:
            print(f"{log}: skipped ({type(error).__name__}: {error})", file=out)
            continue
        recorded += 1
        print(f"{log}: {count} modules", file=out)
    return recorded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tauceti_queue.module_times", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    seed = sub.add_parser("backfill", help="seed the module-time history from the workers' existing build logs")
    seed.add_argument("--clone", type=Path, required=True, help="the repair workers' shared clone")
    seed.add_argument("roots", type=Path, nargs="+", help="the workers' task roots (TAUCETI_QUEUE_TASK_ROOT)")
    args = parser.parse_args(argv)
    recorded = backfill(args.clone, args.roots)
    print(f"recorded {recorded} builds into {history_path(args.clone)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
