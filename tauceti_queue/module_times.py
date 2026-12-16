"""The per-module elaboration limit of the queue's prepare (decision 395 B).

Lake prints each module it compiles with its time (``✔ [12/345] Built TauCeti.Foo (412s)``). After a
green build of a ``prepare`` task the worker reads those times for the modules the batch's members
add or change and removes the member responsible for a module over the limit:

- a new module (no file at the batch's base) slower than ``new_seconds`` (300 s);
- a changed module more than ``slowdown_percent`` (150 %) of its earlier time and more than
  ``slowdown_seconds`` (60 s) slower than it.

Modules no member adds or changes are never judged: existing slow modules are grandfathered. A module
two members change is attributed to the last of them, whose commit leaves its final text.

**Calibration.** The prepare builds about 10,000 modules with 32 Lean jobs, and a module takes longer
there than alone. Over the repair workers' build logs on tauchonki2 to 16 Dec 2026, the 76 modules of
at least 60 s built both in prepare-sized builds (over 5,000 modules) and in small ones (under 400)
took a median 1.54 times as long in the large builds (quartiles 1.16 and 1.84), and some single builds
took several times as long under memory pressure. So each time is first scaled to typical prepare
conditions by the build's own contention factor: the median ratio of the build's times to the
history's, over the modules with a history at the same blob (`contention_factor`). Then
``queue_factor_percent`` (150) converts typical prepare conditions to a module built alone, which is
what the limits mean. A small build without such references is taken as alone.

**History.** Earlier times come from the workers' own builds, kept in a SQLite file in the shared
clone's Git directory (`HISTORY_FILE`): for each module and source blob, its latest `SAMPLES` times from
builds of at least `HISTORY_MIN_BUILT` modules. A changed module's earlier time is the median of its
samples at the base's blob; without one the module is not judged (it fails open), and neither is any
module when the history cannot be read.

**Removal.** The worker empties the member's commit itself, replaying the later members onto it
(`eject`), and appends an explanation that starts with `MARKER` and names the module, its time and the
limit. The controller then withdraws the emptied member and comments with that explanation, through
the same path as a member a repair reduced to an empty commit (``withdraw_emptied_at_adoption``).
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import re
import sqlite3
import statistics
import subprocess
import sys
import time
from pathlib import Path

from tauceti_queue import chain as chain_tool

# What every removal's explanation starts with; the controller recognises it (`Controller._module_limit`).
MARKER = "Removed by the merge queue's per-module elaboration limit."
BUILT = re.compile(r"\] Built (TauCeti(?:\.[^\s(]+)+) \((\d+(?:\.\d+)?)(ms|s)\)")
MODULE_PATH = re.compile(r"^(TauCeti/[^\s]+)\.lean$")
HISTORY_FILE = "tauceti-module-times.sqlite"
SAMPLES = 5  # the latest times kept per module and blob; the baseline is their median
HISTORY_MIN_BUILT = 1000  # only prepare-sized builds feed the history
HISTORY_RETENTION_SECONDS = 30 * 86400
REFERENCE_FLOOR_SECONDS = 10.0  # faster modules are too noisy to measure the build's contention by
MIN_REFERENCES = 20
FACTOR_BOUNDS = (0.25, 10.0)
SQLITE_TIMEOUT_SECONDS = 60.0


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
    """Seconds per module from a ``lake build`` log; a module built twice keeps its last time."""
    times: dict[str, float] = {}
    for match in BUILT.finditer(text):
        value = float(match[2])
        times[match[1]] = value / 1000 if match[3] == "ms" else value
    return times


def module_of(path: str) -> str | None:
    match = MODULE_PATH.match(path)
    return match[1].replace("/", ".") if match else None


def path_of(module: str) -> str:
    return module.replace(".", "/") + ".lean"


def tree_blobs(clone: Path, revision: str) -> dict[str, str]:
    """Module name to source blob, for every ``TauCeti/**.lean`` at ``revision``."""
    out = chain_tool.git(clone, "ls-tree", "-r", "-z", revision, "--", "TauCeti")
    blobs = {}
    for entry in out.split("\0"):
        if not entry:
            continue
        meta, _, path = entry.partition("\t")
        parts = meta.split()
        module = module_of(path)
        if module and len(parts) == 3 and parts[1] == "blob":
            blobs[module] = parts[2]
    return blobs


def history_path(clone: Path) -> Path:
    common = chain_tool.git(clone, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    return Path(common) / HISTORY_FILE


class History:
    """The workers' shared module times (`HISTORY_FILE`). Each call opens its own connection."""

    def __init__(self, path: Path):
        self.path = path

    @contextlib.contextmanager
    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=SQLITE_TIMEOUT_SECONDS)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS samples (module TEXT NOT NULL, blob TEXT NOT NULL, "
                "times TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY (module, blob))"
            )
            with connection:
                yield connection
        finally:
            connection.close()

    def record(self, times: dict[str, float], blobs: dict[str, str], *, now: float | None = None) -> int:
        """Add one build's times; returns how many modules were recorded."""
        now = time.time() if now is None else now
        rows = [(module, blobs[module], seconds) for module, seconds in times.items() if module in blobs]
        with self._connect() as db:
            for module, blob, seconds in rows:
                found = db.execute("SELECT times FROM samples WHERE module=? AND blob=?", (module, blob)).fetchone()
                kept = [float(t) for t in found[0].split()] if found else []
                kept = (kept + [seconds])[-SAMPLES:]
                db.execute(
                    "INSERT OR REPLACE INTO samples (module, blob, times, updated) VALUES (?, ?, ?, ?)",
                    (module, blob, " ".join(f"{t:g}" for t in kept), now),
                )
            db.execute("DELETE FROM samples WHERE updated < ?", (now - HISTORY_RETENTION_SECONDS,))
        return len(rows)

    def baselines(self, keys: list[tuple[str, str]]) -> dict[tuple[str, str], tuple[float, int]]:
        """(median, sample count) for each (module, blob) with samples."""
        found: dict[tuple[str, str], tuple[float, int]] = {}
        with self._connect() as db:
            for module, blob in keys:
                row = db.execute("SELECT times FROM samples WHERE module=? AND blob=?", (module, blob)).fetchone()
                if row:
                    kept = [float(t) for t in row[0].split()]
                    if kept:
                        found[(module, blob)] = (statistics.median(kept), len(kept))
        return found


def member_changes(clone: Path, base: str, tip: str) -> tuple[dict[str, str], list[chain_tool.ChainCommit]]:
    """For each module some member's commit adds or changes, the ``Source-PR`` of the last such member;
    and the chain's commits."""
    commits = chain_tool.chain_commits(clone, base, tip)
    owner: dict[str, str] = {}
    for commit in commits:
        if not commit.source_pr:
            continue
        out = chain_tool.git(
            clone, "diff-tree", "-r", "-z", "--no-commit-id", "--no-renames", "--name-status", commit.sha
        )
        fields = [f for f in out.split("\0") if f]
        for status, path in zip(fields[::2], fields[1::2], strict=False):
            module = module_of(path)
            if module and status[:1] in ("A", "M", "T"):
                owner[module] = commit.source_pr
    return owner, commits


@dataclasses.dataclass
class Measurement:
    """One build's times, scaled to a module built alone (``alone``) with the build's factors."""

    times: dict[str, float]
    blobs: dict[str, str]
    factor: float
    references: int
    queue_factor: float

    def alone(self, module: str) -> float:
        return self.times[module] / self.factor / self.queue_factor


def queue_scale(limits: Limits) -> float:
    return (limits.queue_factor_percent or 100) / 100


def contention_factor(
    times: dict[str, float], blobs: dict[str, str], baselines: dict, exclude: set[str]
) -> tuple[float, int]:
    """The build's time against the history for modules no member changed (median ratio), and how
    many modules gave it; 1.0 with fewer than `MIN_REFERENCES`."""
    ratios = []
    for module, seconds in times.items():
        if module in exclude or module not in blobs:
            continue
        found = baselines.get((module, blobs[module]))
        if found and found[0] >= REFERENCE_FLOOR_SECONDS:
            ratios.append(seconds / found[0])
    if len(ratios) < MIN_REFERENCES:
        return 1.0, len(ratios)
    low, high = FACTOR_BOUNDS
    return min(high, max(low, statistics.median(ratios))), len(ratios)


def measure(times: dict[str, float], blobs: dict[str, str], history: History | None, limits: Limits) -> Measurement:
    keys = [(m, blobs[m]) for m in times if m in blobs]
    baselines = history.baselines(keys) if history is not None and keys else {}
    factor, references = contention_factor(times, blobs, baselines, set())
    # Scaled to typical prepare conditions (by the build's own factor, or as a prepare-sized build), the
    # time is then scaled to a module built alone; a small build without references is taken as alone.
    scaled = references >= MIN_REFERENCES or len(times) >= HISTORY_MIN_BUILT
    queue_factor = queue_scale(limits) if scaled else 1.0
    return Measurement(times, blobs, factor, references, queue_factor)


def judge(
    clone: Path,
    base: str,
    tip: str,
    measurements: list[Measurement],
    history: History | None,
    limits: Limits,
    skip: set[str] = frozenset(),
) -> dict:
    """The modules the members of ``base..tip`` add or change, judged against ``limits`` with their
    latest measured time at their blob at ``tip``. Returns the record for the outcome, whose
    ``violations`` name the module, the member and the explanation; members in ``skip`` (already
    removed) are not judged."""
    owner, _ = member_changes(clone, base, tip)
    base_blobs = tree_blobs(clone, base)
    tip_blobs = tree_blobs(clone, tip)
    changed = {
        m for m, pr in owner.items() if pr not in skip and tip_blobs.get(m) and tip_blobs[m] != base_blobs.get(m)
    }
    keys = [(m, base_blobs[m]) for m in changed if m in base_blobs]
    baselines = history.baselines(keys) if history is not None and keys else {}
    judged: list[dict] = []
    violations: list[dict] = []
    for module in sorted(changed):
        measured = next(
            (m for m in reversed(measurements) if module in m.times and m.blobs.get(module) == tip_blobs[module]),
            None,
        )
        if measured is None:
            continue
        entry = {
            "module": module,
            "member": owner[module],
            "seconds": round(measured.times[module], 1),
            "alone": round(measured.alone(module), 1),
            "kind": "new" if module not in base_blobs else "changed",
        }
        if entry["kind"] == "new":
            if limits.new_seconds and entry["alone"] > limits.new_seconds:
                entry["limit"] = limits.new_seconds
                violations.append(entry)
        else:
            found = baselines.get((module, base_blobs[module]))
            if found is None:
                entry["baseline"] = None
            else:
                before = found[0] / queue_scale(limits)  # the history's builds are prepare-sized
                entry["baseline"] = round(before, 1)
                entry["baseline_samples"] = found[1]
                if (
                    limits.slowdown_percent
                    and entry["alone"] * 100 > before * limits.slowdown_percent
                    and entry["alone"] - before > limits.slowdown_seconds
                ):
                    violations.append(entry)
        judged.append(entry)
    for entry in violations:
        entry["explanation"] = explanation(entry, limits)
    return {
        "judged": judged,
        "violations": violations,
        "builds": [
            {
                "modules": len(m.times),
                "factor": round(m.factor, 3),
                "references": m.references,
                "queue_factor": m.queue_factor,
            }
            for m in measurements
        ],
    }


def explanation(entry: dict, limits: Limits) -> str:
    """The note appended to the removed member's commit, which the author's withdrawal comment quotes."""
    measured = (
        f"`{entry['module']}` took {entry['seconds']:g} s to elaborate in the batch's build, "
        f"about {entry['alone']:g} s for a module built alone"
    )
    if entry["kind"] == "new":
        rule = f"this PR adds that module, and a new module may take at most {limits.new_seconds} s"
    else:
        rule = (
            f"this PR changes that module, which took about {entry['baseline']:g} s before, and a changed "
            f"module may be at most {limits.slowdown_percent / 100:g} times and {limits.slowdown_seconds} s "
            "slower than before"
        )
    return (
        f"{MARKER} {measured}; {rule}. Times are scaled from the queue's parallel build to a module built "
        "alone. To bring the PR back, make the module faster (for example split it, or simplify its "
        "slowest proofs; `lake env lean -Dprofiler=true <file>` shows where the time goes)."
    )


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


class Tracker:
    """One task's use of the module times: every whole-library build feeds the shared history
    (`observe`), and a ``prepare`` with ``limits`` judges its chain after a green build (`check`) and
    removes the members over the limit (`reject`). It fails open: an error is recorded in the summary
    and nothing is judged."""

    def __init__(self, clone: Path, base: str, limits: Limits | None, *, judging: bool):
        self.clone = clone
        self.base = base
        self.limits = limits if limits is not None and limits.enabled and judging else None
        self.measurements: list[Measurement] = []
        self.rejected: dict[str, dict] = {}  # by Source-PR: the violation that removed it
        self.record: dict = {"limits": dataclasses.asdict(self.limits) if self.limits else None, "builds": []}
        try:
            self.history: History | None = History(history_path(clone))
        except FAILURES as error:
            self.history = None
            self.record["history_error"] = f"{type(error).__name__}: {error}"

    def observe(self, log: Path, revision: str) -> None:
        """Read the times of the build of ``revision`` whose log is ``log``; record them in the history
        when the build was prepare-sized, and keep them for `check` when judging."""
        try:
            times = parse_times(log.read_text(errors="replace"))
            if not times:
                return
            blobs = tree_blobs(self.clone, revision)
            build = {"log": log.name, "revision": revision, "modules": len(times)}
            if self.limits is not None:
                measured = measure(times, blobs, self.history, self.limits)
                self.measurements.append(measured)
                build.update(factor=round(measured.factor, 3), references=measured.references)
            if self.history is not None and len(times) >= HISTORY_MIN_BUILT:
                build["recorded"] = self.history.record(times, blobs)
            self.record["builds"].append(build)
        except FAILURES as error:
            self.record["error"] = f"{type(error).__name__}: {error}"

    def check(self, tip: str) -> list[dict]:
        """The members of the chain at ``tip`` not yet removed that add or change a module over the
        limit (one entry per member: its slowest module), judged on the builds observed so far."""
        if self.limits is None or not self.measurements:
            return []
        try:
            verdict = judge(
                self.clone, self.base, tip, self.measurements, self.history, self.limits, set(self.rejected)
            )
        except FAILURES as error:
            self.record["error"] = f"{type(error).__name__}: {error}"
            return []
        self.record["judged"] = verdict["judged"]
        worst: dict[str, dict] = {}
        for entry in verdict["violations"]:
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
    what the streamed build starts from). Logs whose tip is gone or whose build was small are skipped.
    Returns how many builds were recorded."""
    history = History(history_path(clone))
    logs = sorted(
        (log for root in roots for log in root.glob("tasks/*/logs/stream-build.log")),
        key=lambda log: log.stat().st_mtime,
    )
    recorded = 0
    for log in logs:
        task_id = log.parent.parent.name
        try:
            tip = chain_tool.git(clone, "rev-parse", "--verify", "--quiet", f"refs/tauceti-queue/task/{task_id}/input")
            times = parse_times(log.read_text(errors="replace"))
            if len(times) < HISTORY_MIN_BUILT:
                continue
            count = history.record(times, tree_blobs(clone, tip.strip()), now=log.stat().st_mtime)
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
