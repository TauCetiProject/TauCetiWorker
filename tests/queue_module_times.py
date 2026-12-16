#!/usr/bin/env python3
"""The per-module elaboration limit of the queue's prepare (tauceti_queue.module_times, decision 395 B).

Lake's per-module times are parsed from a build log, kept per module and source blob in a SQLite
history, scaled by the build's contention factor and the queue factor, and judged for the modules a
batch's members add or change; ``eject`` empties a member's commit and replays the later ones.
"""

from __future__ import annotations

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tauceti_queue import chain as chain_tool  # noqa: E402
from tauceti_queue import module_times as mt  # noqa: E402

PROJECT = "TauCetiProject/TauCeti"


def sh(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def commit(repo: Path, message: str, files: dict[str, str | None]) -> str:
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    sh(repo, "add", "--all")
    sh(repo, "commit", "--quiet", "--allow-empty", "-m", message)
    return sh(repo, "rev-parse", "HEAD")


def member(number: int) -> str:
    return f"feat: member {number}\n\nSource-PR: {PROJECT}#{number}\nAccepted-Head: {'%040x' % number}"


def log_of(times: dict[str, float]) -> str:
    lines = ["$ lake build --iofail"]
    for index, (module, seconds) in enumerate(times.items(), 1):
        shown = f"{int(seconds * 1000)}ms" if seconds < 1 else f"{seconds:g}s"
        lines.append(f"✔ [{index}/{len(times)}] Built {module} ({shown})")
    return "\n".join(lines) + "\n"


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="module-times-"))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.tmp)], check=False)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        sh(self.repo, "init", "--quiet", "-b", "main")
        sh(self.repo, "config", "user.name", "Fixture")
        sh(self.repo, "config", "user.email", "fixture@example.invalid")
        files = {f"TauCeti/Old{i}.lean": f"theorem old{i} : True := trivial\n" for i in range(30)}
        files["TauCeti/Slow.lean"] = "theorem slow : True := trivial\n"
        self.base = commit(self.repo, "base", files)
        # Member 1 adds a module, member 2 changes Slow, member 3 changes Old0, member 4 adds another.
        self.one = commit(self.repo, member(1), {"TauCeti/New.lean": "theorem new : True := trivial\n"})
        self.two = commit(self.repo, member(2), {"TauCeti/Slow.lean": "theorem slow : True := by trivial\n"})
        self.three = commit(self.repo, member(3), {"TauCeti/Old0.lean": "theorem old0 : True := by trivial\n"})
        self.four = commit(self.repo, member(4), {"TauCeti/Other.lean": "theorem other : True := trivial\n"})
        self.tip = self.four
        self.history = mt.History(mt.history_path(self.repo))
        self.limits = mt.Limits()

    def base_history(self, scale: float = 1.0) -> None:
        """Prepare-sized history for the base: Old* at 20 s, Slow at 100 s."""
        blobs = mt.tree_blobs(self.repo, self.base)
        times = {f"TauCeti.Old{i}": 20.0 * scale for i in range(30)} | {"TauCeti.Slow": 100.0 * scale}
        for _ in range(3):
            self.history.record(times, blobs)


class Parsing(Fixture):
    def test_times_and_modules(self):
        text = log_of({"TauCeti.A.B": 412, "TauCeti.C": 0.986}) + "⚠ [3/3] Built TauCeti.D (1.5s)\n"
        text += "✔ [4/4] Built Mathlib.X (3s)\n✔ [5/5] Unpacked TauCeti.E\n"
        self.assertEqual(mt.parse_times(text), {"TauCeti.A.B": 412.0, "TauCeti.C": 0.986, "TauCeti.D": 1.5})
        self.assertEqual(mt.module_of("TauCeti/A/B.lean"), "TauCeti.A.B")
        self.assertIsNone(mt.module_of("README.md"))
        self.assertEqual(mt.path_of("TauCeti.A.B"), "TauCeti/A/B.lean")

    def test_limits_from_the_claim(self):
        self.assertIsNone(mt.Limits.from_extra({}))
        self.assertIsNone(mt.Limits.from_extra({"module_time_limits": {"new_seconds": -1}}))
        self.assertIsNone(mt.Limits.from_extra({"module_time_limits": {"new_seconds": True}}))
        limits = mt.Limits.from_extra({"module_time_limits": {"new_seconds": 120}})
        self.assertEqual((limits.new_seconds, limits.slowdown_percent, limits.queue_factor_percent), (120, 150, 150))
        off = mt.Limits.from_extra({"module_time_limits": {"new_seconds": 0, "slowdown_percent": 0}})
        self.assertFalse(off.enabled)

    def test_history_keeps_the_latest_samples_per_blob(self):
        blobs = {"TauCeti.A": "a" * 40}
        for seconds in (1, 2, 3, 4, 5, 6, 100):
            self.history.record({"TauCeti.A": seconds, "TauCeti.Unknown": 9}, blobs, now=1000.0)
        self.assertEqual(self.history.baselines([("TauCeti.A", "a" * 40)]), {("TauCeti.A", "a" * 40): (5.0, 5)})
        self.assertEqual(self.history.baselines([("TauCeti.A", "b" * 40)]), {})
        # Old entries are pruned by the next write.
        self.history.record({"TauCeti.B": 1}, {"TauCeti.B": "c" * 40}, now=1000.0 + mt.HISTORY_RETENTION_SECONDS + 1)
        self.assertEqual(self.history.baselines([("TauCeti.A", "a" * 40)]), {})


class Judging(Fixture):
    def measured(self, times: dict[str, float], revision: str | None = None) -> mt.Measurement:
        return mt.measure(times, mt.tree_blobs(self.repo, revision or self.tip), self.history, self.limits)

    def test_new_and_changed_modules_over_the_limit(self):
        self.base_history()
        # A typical prepare build: references as in the history (factor 1), so the queue factor alone scales.
        times = {f"TauCeti.Old{i}": 20.0 for i in range(1, 30)}
        times |= {"TauCeti.New": 600.0, "TauCeti.Slow": 400.0, "TauCeti.Old0": 21.0, "TauCeti.Other": 30.0}
        measured = self.measured(times)
        self.assertEqual((measured.factor, measured.references, measured.queue_factor), (1.0, 29, 1.5))
        verdict = mt.judge(self.repo, self.base, self.tip, [measured], self.history, self.limits)
        by_module = {e["module"]: e for e in verdict["judged"]}
        self.assertEqual(set(by_module), {"TauCeti.New", "TauCeti.Slow", "TauCeti.Old0", "TauCeti.Other"})
        self.assertEqual(
            [(v["module"], v["member"], v["kind"]) for v in verdict["violations"]],
            [("TauCeti.New", f"{PROJECT}#1", "new"), ("TauCeti.Slow", f"{PROJECT}#2", "changed")],
        )
        new, slow = verdict["violations"]
        self.assertEqual((new["seconds"], new["alone"], new["limit"]), (600.0, 400.0, 300))
        self.assertEqual((slow["alone"], slow["baseline"], slow["baseline_samples"]), (266.7, 66.7, 3))
        self.assertTrue(new["explanation"].startswith(mt.MARKER))
        self.assertIn("`TauCeti.New` took 600 s", new["explanation"])
        self.assertIn("a new module may take at most 300 s", new["explanation"])
        self.assertIn("at most 1.5 times and 60 s slower", slow["explanation"])
        self.assertIn("about 66.7 s before", slow["explanation"])

    def test_a_contended_build_is_scaled_down_by_its_own_factor(self):
        self.base_history()
        # Everything ran three times slower (memory pressure): the 600 s new module is 200 s typical.
        times = {f"TauCeti.Old{i}": 60.0 for i in range(1, 30)} | {"TauCeti.New": 600.0, "TauCeti.Slow": 300.0}
        measured = self.measured(times)
        self.assertEqual(measured.factor, 3.0)
        verdict = mt.judge(self.repo, self.base, self.tip, [measured], self.history, self.limits)
        self.assertEqual(verdict["violations"], [])
        new = next(e for e in verdict["judged"] if e["module"] == "TauCeti.New")
        self.assertEqual(new["alone"], 133.3)

    def test_a_small_build_without_references_counts_as_alone(self):
        measured = self.measured({"TauCeti.New": 310.0})
        self.assertEqual((measured.factor, measured.queue_factor), (1.0, 1.0))
        verdict = mt.judge(self.repo, self.base, self.tip, [measured], self.history, self.limits)
        self.assertEqual([v["module"] for v in verdict["violations"]], ["TauCeti.New"])

    def test_a_changed_module_without_history_is_not_judged(self):
        measured = self.measured({"TauCeti.Slow": 5000.0})
        verdict = mt.judge(self.repo, self.base, self.tip, [measured], self.history, self.limits)
        self.assertEqual(verdict["violations"], [])
        self.assertEqual(verdict["judged"][0]["baseline"], None)

    def test_unchanged_and_removed_members_are_not_judged(self):
        self.base_history()
        measured = self.measured({"TauCeti.Old5": 9000.0, "TauCeti.New": 9000.0})
        verdict = mt.judge(self.repo, self.base, self.tip, [measured], self.history, self.limits, skip={f"{PROJECT}#1"})
        self.assertEqual((verdict["judged"], verdict["violations"]), ([], []))

    def test_a_time_measured_for_another_text_is_not_used(self):
        measured = self.measured({"TauCeti.New": 900.0}, revision=self.base)  # no New at the base
        verdict = mt.judge(self.repo, self.base, self.tip, [measured], self.history, self.limits)
        self.assertEqual(verdict["judged"], [])

    def test_rules_turned_off(self):
        self.base_history()
        self.limits = mt.Limits(new_seconds=0, slowdown_percent=0)
        measured = self.measured({"TauCeti.New": 9000.0, "TauCeti.Slow": 9000.0})
        self.assertEqual(
            mt.judge(self.repo, self.base, self.tip, [measured], self.history, self.limits)["violations"], []
        )


class Ejecting(Fixture):
    def test_the_member_is_emptied_and_the_later_ones_replayed(self):
        ejected = mt.eject(self.repo, self.base, self.tip, {f"{PROJECT}#2": "Removed by the limit."})
        commits = chain_tool.chain_commits(self.repo, self.base, ejected)
        self.assertEqual([c.source_pr for c in commits], [f"{PROJECT}#{n}" for n in (1, 2, 3, 4)])
        self.assertEqual(commits[0].sha, self.one, "the members before it are kept as they are")
        two = commits[1]
        self.assertEqual(two.tree, chain_tool.tree_of(self.repo, two.parents[0]), "emptied")
        self.assertTrue(two.message.startswith(chain_tool.read_commit(self.repo, self.two).message.rstrip()))
        self.assertTrue(two.message.rstrip().endswith("Removed by the limit."))
        self.assertEqual(sh(self.repo, "show", f"{ejected}:TauCeti/Slow.lean"), "theorem slow : True := trivial")
        self.assertIn("TauCeti/Other.lean", sh(self.repo, "ls-tree", "-r", "--name-only", ejected))
        self.assertEqual(
            mt.not_empty(self.repo, self.base, ejected, {f"{PROJECT}#2", f"{PROJECT}#3"}), [f"{PROJECT}#3"]
        )
        again = mt.eject(self.repo, self.base, self.tip, {f"{PROJECT}#2": "Removed by the limit."})
        self.assertEqual(again, ejected, "the same input gives the same chain")
        report = chain_tool.compare(self.repo, self.base, self.tip, self.base, ejected)
        provenance = {m.source_pr: m.provenance for m in report.members}
        self.assertTrue(report.ok, report)
        self.assertEqual(provenance[f"{PROJECT}#2"], chain_tool.EDITED)
        self.assertEqual(provenance[f"{PROJECT}#3"], chain_tool.CLEAN)

    def test_a_later_member_that_conflicts_gives_none(self):
        five = commit(self.repo, member(5), {"TauCeti/New.lean": "theorem new : True := by trivial\n"})
        self.assertIsNone(mt.eject(self.repo, self.base, five, {f"{PROJECT}#1": "Removed."}))


class Tracking(Fixture):
    def test_the_tracker_records_judges_rejects_and_fails_open(self):
        self.base_history()
        logs = self.tmp / "logs"
        logs.mkdir()
        log = logs / "stream-build.log"
        log.write_text(log_of({"TauCeti.New": 900.0, **{f"TauCeti.Old{i}": 20.0 for i in range(1, 30)}}))
        tracker = mt.Tracker(self.repo, self.base, self.limits, judging=True)
        tracker.observe(log, self.tip)
        [found] = tracker.check(self.tip)
        self.assertEqual((found["member"], found["module"]), (f"{PROJECT}#1", "TauCeti.New"))
        ejected = tracker.reject(self.tip, [found])
        self.assertIsNotNone(ejected)
        self.assertEqual(tracker.left_in(ejected), [])
        self.assertEqual(tracker.left_in(self.tip), [f"{PROJECT}#1"])
        self.assertEqual(tracker.check(ejected), [], "a removed member is not judged again")
        self.assertIn(f"- {PROJECT}#1:", tracker.agent_note())
        self.assertEqual(tracker.record["rejected"][0]["module"], "TauCeti.New")
        self.assertNotIn("recorded", tracker.record["builds"][0], "a small build does not feed the history")
        # Not judging (another kind, or no limits): times are only recorded.
        quiet = mt.Tracker(self.repo, self.base, None, judging=True)
        quiet.observe(log, self.tip)
        self.assertEqual(quiet.check(self.tip), [])
        # A broken history fails open.
        broken = mt.Tracker(self.repo, self.base, self.limits, judging=True)
        broken.history = mt.History(self.tmp / "missing" / "dir" / "history.sqlite")
        broken.observe(log, self.tip)
        self.assertEqual(broken.check(self.tip), [])
        self.assertIn("error", broken.record)

    def test_prepare_sized_builds_feed_the_history(self):
        logs = self.tmp / "logs"
        logs.mkdir()
        log = logs / "verify-build.log"
        times = {f"TauCeti.Old{i}": 20.0 for i in range(30)}
        log.write_text(log_of(times))
        tracker = mt.Tracker(self.repo, self.base, None, judging=False)
        original = mt.HISTORY_MIN_BUILT
        mt.HISTORY_MIN_BUILT = 10
        self.addCleanup(setattr, mt, "HISTORY_MIN_BUILT", original)
        tracker.observe(log, self.base)
        self.assertEqual(tracker.record["builds"][0]["recorded"], 30)
        blob = mt.tree_blobs(self.repo, self.base)["TauCeti.Old3"]
        self.assertEqual(self.history.baselines([("TauCeti.Old3", blob)]), {("TauCeti.Old3", blob): (20.0, 1)})

    def test_backfill_seeds_the_history_from_existing_streamed_builds(self):
        original = mt.HISTORY_MIN_BUILT
        mt.HISTORY_MIN_BUILT = 10
        self.addCleanup(setattr, mt, "HISTORY_MIN_BUILT", original)
        root = self.tmp / "repair"
        for task_id, seconds in (("7", 20.0), ("8", 30.0), ("9", 40.0)):
            logs = root / "tasks" / task_id / "logs"
            logs.mkdir(parents=True)
            (logs / "stream-build.log").write_text(log_of({f"TauCeti.Old{i}": seconds for i in range(30)}))
            if task_id != "9":  # task 9's input is gone
                sh(self.repo, "update-ref", f"refs/tauceti-queue/task/{task_id}/input", self.base)
        small = root / "tasks" / "10" / "logs"
        small.mkdir(parents=True)
        (small / "stream-build.log").write_text(log_of({"TauCeti.Old1": 99.0}))
        sh(self.repo, "update-ref", "refs/tauceti-queue/task/10/input", self.base)
        out = io.StringIO()
        self.assertEqual(mt.backfill(self.repo, [root], out=out), 2)
        self.assertIn("tasks/9/logs/stream-build.log: skipped", out.getvalue())
        blob = mt.tree_blobs(self.repo, self.base)["TauCeti.Old1"]
        self.assertEqual(self.history.baselines([("TauCeti.Old1", blob)]), {("TauCeti.Old1", blob): (25.0, 2)})


if __name__ == "__main__":
    unittest.main()
