#!/usr/bin/env python3
"""The per-module elaboration limit of the queue's prepare (tauceti_queue.module_times, decision 395 B).

Lake's per-module times are parsed from a build log and kept per module and source in a SQLite
history; scaled by the build's contention factor and the queue factor they pick the modules a batch's
members add or change that are measured alone, and only that time removes a member. ``eject`` empties a
member's commit and replays the later ones.
"""

from __future__ import annotations

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import fcntl
import io
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tauceti_queue import chain as chain_tool  # noqa: E402
from tauceti_queue import module_times as mt  # noqa: E402
from tauceti_queue import repair_sandbox  # noqa: E402

PROJECT = "TauCetiProject/TauCeti"
LAKEFILE = (
    'name = "TauCeti"\n\n[[lean_lib]]\nname = "TauCeti"\nglobs = ["TauCeti.*"]\n\n'
    '[[lean_lib]]\nname = "Scripts"\nglobs = ["scripts.+"]\n'
)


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


def log_of(times: dict[str, float], *, done: bool = False) -> str:
    lines = ["$ lake build --iofail"]
    for index, (module, seconds) in enumerate(times.items(), 1):
        shown = f"{int(seconds * 1000)}ms" if seconds < 1 else f"{seconds:g}s"
        lines.append(f"✔ [{index}/{len(times)}] Built {module} ({shown})")
    if done:
        lines.append(f"Build completed successfully ({len(times)} jobs).")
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
        files["lean-toolchain"] = "leanprover/lean4:v4.30.0\n"
        files["lakefile.toml"] = LAKEFILE
        self.base = commit(self.repo, "base", files)
        # Member 1 adds a module, member 2 changes Slow, member 3 changes Old0, member 4 adds another.
        self.one = commit(self.repo, member(1), {"TauCeti/New.lean": "theorem new : True := trivial\n"})
        self.two = commit(self.repo, member(2), {"TauCeti/Slow.lean": "theorem slow : True := by trivial\n"})
        self.three = commit(self.repo, member(3), {"TauCeti/Old0.lean": "theorem old0 : True := by trivial\n"})
        self.four = commit(self.repo, member(4), {"TauCeti/Other.lean": "theorem other : True := trivial\n"})
        self.tip = self.four
        self.history = mt.History(mt.history_path(self.repo))
        self.limits = mt.Limits()
        self.alone: dict[str, float] = {}
        self.timed: list[tuple[str, float]] = []

    def timer(self, module: str, timeout: float) -> float | None:
        self.timed.append((module, timeout))
        seconds = self.alone.get(module)
        return None if seconds is None else min(seconds, timeout)

    def base_history(self, scale: float = 1.0) -> None:
        """Prepare-sized history for the base: Old* at 20 s, Slow at 100 s."""
        tree = self.tree(self.base)
        times = {f"TauCeti.Old{i}": 20.0 * scale for i in range(30)} | {"TauCeti.Slow": 100.0 * scale}
        for _ in range(3):
            self.history.record(times, tree)

    def tree(self, revision: str) -> mt.Tree:
        return mt.tree_of(self.repo, revision, mt.Imports(self.repo))

    def tracker(self, limits: mt.Limits | None = None) -> mt.Tracker:
        return mt.Tracker(self.repo, self.base, limits or self.limits, judging=True, timer=self.timer)

    def observe(self, tracker: mt.Tracker, times: dict[str, float], revision: str | None = None, **kw) -> None:
        log = self.tmp / "logs" / "build.log"
        log.parent.mkdir(exist_ok=True)
        log.write_text(log_of(times))
        tracker.observe(log, revision or self.tip, **kw)


class Parsing(Fixture):
    def test_times_and_modules(self):
        text = log_of({"TauCeti.A.B": 412, "TauCeti.C": 0.986}) + "⚠ [3/3] Built TauCeti.D (1.5s)\n"
        text += "✔ [4/4] Built Mathlib.X (3s)\n✔ [5/5] Unpacked TauCeti.E\n"
        self.assertEqual(mt.parse_times(text), {"TauCeti.A.B": 412.0, "TauCeti.C": 0.986, "TauCeti.D": 1.5})
        self.assertEqual(mt.module_of("TauCeti/A/B.lean"), "TauCeti.A.B")
        self.assertIsNone(mt.module_of("README.md"))
        self.assertEqual(mt.path_of("TauCeti.A.B"), "TauCeti/A/B.lean")

    def test_only_lakes_own_lines_count(self):
        text = "✔ [1/9] Built TauCeti.A (400s)\n"
        # A diagnostic quoting a line mid-line, or repeating a module or a job number, is not Lake's.
        text += "warning: see ✔ [2/9] Built TauCeti.B (1s)\n"
        text += "✔ [3/9] Built TauCeti.A (1s)\n"
        text += "✔ [4/9] Built TauCeti.C (500s)\n✔ [4/9] Built TauCeti.D (2s)\n"
        text += "✔ [5/9] Built TauCeti.E (7s)\n"
        self.assertEqual(mt.parse_times(text), {"TauCeti.E": 7.0})

    def test_limits_from_the_claim(self):
        self.assertIsNone(mt.Limits.from_extra({}))
        self.assertIsNone(mt.Limits.from_extra({"module_time_limits": {"new_seconds": -1}}))
        self.assertIsNone(mt.Limits.from_extra({"module_time_limits": {"new_seconds": True}}))
        limits = mt.Limits.from_extra({"module_time_limits": {"new_seconds": 120}})
        self.assertEqual((limits.new_seconds, limits.slowdown_percent, limits.queue_factor_percent), (120, 150, 150))
        off = mt.Limits.from_extra({"module_time_limits": {"new_seconds": 0, "slowdown_percent": 0}})
        self.assertFalse(off.enabled)

    def test_history_keeps_the_latest_samples_per_source_and_build_inputs(self):
        tree = mt.Tree({"TauCeti.A": "a" * 40}, "inputs", {"TauCeti.A": "id-a"})
        for seconds in (1, 2, 3, 4, 5, 6, 100):
            self.history.record({"TauCeti.A": seconds, "TauCeti.Unknown": 9}, tree, now=1000.0)
        key = tree.key("TauCeti.A")
        self.assertEqual(self.history.baselines([("TauCeti.A", key)]), {("TauCeti.A", key): (5.0, 5)})
        other = mt.Tree({"TauCeti.A": "a" * 40}, "another toolchain", {"TauCeti.A": "id-a"})
        self.assertEqual(self.history.baselines([("TauCeti.A", other.key("TauCeti.A"))]), {})
        # Old entries are pruned by the next write.
        self.history.record(
            {"TauCeti.B": 1},
            mt.Tree({"TauCeti.B": "c" * 40}, "x", {"TauCeti.B": "id-b"}),
            now=1000.0 + mt.HISTORY_RETENTION_SECONDS + 1,
        )
        self.assertEqual(self.history.baselines([("TauCeti.A", key)]), {})

    def test_identities_through_shared_imports_and_cycles(self):
        # A diamond: Top imports Left and Right, which both import Old1 (and Left also Right).
        tip = commit(
            self.repo,
            member(5),
            {
                "TauCeti/Left.lean": "import TauCeti.Old1\nimport TauCeti.Right\n",
                "TauCeti/Right.lean": "import TauCeti.Old1\n",
                "TauCeti/Top.lean": "import TauCeti.Left\nimport TauCeti.Right\n",
            },
        )
        tree = self.tree(tip)
        changed = self.tree(commit(self.repo, member(6), {"TauCeti/Old1.lean": "theorem old1 : True := by trivial\n"}))
        self.assertNotEqual(tree.key("TauCeti.Top"), changed.key("TauCeti.Top"), "a change two levels down")
        self.assertEqual(tree.key("TauCeti.Old2"), changed.key("TauCeti.Old2"))
        cycle = commit(self.repo, member(7), {"TauCeti/Old1.lean": "import TauCeti.Top\n"})
        with self.assertRaises(ValueError):
            self.tree(cycle)
        with self.assertRaises(ValueError):
            self.tree(commit(self.repo, member(8), {"TauCeti/Old1.lean": "import TauCeti.Old1\n"}))

    def test_imports_outside_the_library_and_nested_comments(self):
        self.assertEqual(
            mt.header_imports(
                "/- a /- nested -/ import TauCeti.No -/ import TauCeti.Yes/- c -/\nimport TauCeti.Z--x\n"
            ),
            [("TauCeti", "Yes"), ("TauCeti", "Z")],
        )
        tip = commit(
            self.repo,
            member(5),
            {"scripts/DocRoles.lean": "def x := 1\n", "TauCeti/Uses.lean": "import scripts.DocRoles\n"},
        )
        later = commit(self.repo, "chore: scripts", {"scripts/DocRoles.lean": "def x := 2\n"})
        self.assertNotEqual(self.tree(tip).key("TauCeti.Uses"), self.tree(later).key("TauCeti.Uses"))

    def test_a_file_the_library_does_not_reach_is_not_read(self):
        # A scratch file importing itself (Lake never builds it) beside a healthy module importing a script.
        tip = commit(
            self.repo,
            member(5),
            {
                "scratch/Unused.lean": "import scratch.Unused\n",
                "scratch/Cycle.lean": "import scripts.Roles\nimport scratch.Cycle\n",
                "scripts/Roles.lean": "def r := 1\n",
                "TauCeti/Uses.lean": "import scripts.Roles\nimport TauCeti.Old1\n",
            },
        )
        tree = self.tree(tip)
        self.assertNotIn("scratch.Unused", tree.files)
        self.assertNotIn("scratch.Cycle", tree.files)
        self.assertIn("scripts.Roles", tree.files)
        self.assertNotIn("scripts.Roles", tree.blobs, "only the library's modules are judged or recorded")
        self.assertEqual(tree.closure("TauCeti.Uses"), {"scripts.Roles", "TauCeti.Old1"})
        self.assertEqual(tree.key("TauCeti.Old2"), self.tree(self.tip).key("TauCeti.Old2"))
        # A script that imports back into the library closes a real cycle.
        with self.assertRaises(ValueError):
            self.tree(commit(self.repo, "chore: cycle", {"scripts/Roles.lean": "import TauCeti.Uses\n"}))

    def test_quoted_names_keep_their_components(self):
        self.assertEqual(
            mt.header_imports("module\npublic import«scripts».DocRoles\nimport scripts.«A--B»\nimport «A.B».C\n"),
            [("scripts", "DocRoles"), ("scripts", "A--B"), ("A.B", "C")],
        )
        self.assertEqual(mt.header_imports("import «import»\nimport X\n"), [("import",), ("X",)])
        with self.assertRaises(ValueError):
            mt.header_imports("import A.B.\ndef x := 1\n")
        self.assertEqual(mt.name_of(("TauCeti", "A.B")), "TauCeti.«A.B»")
        self.assertEqual(mt.name_of(("TauCeti", "Aα₁'")), "TauCeti.Aα₁'")
        self.assertEqual(mt.path_of("TauCeti.«A.B»"), "TauCeti/A.B.lean")
        self.assertEqual(mt.module_of("TauCeti/A.B.lean"), "TauCeti.«A.B»")
        # `scripts.«A.B»` is the file scripts/A.B.lean, not scripts/A/B.lean.
        tip = commit(
            self.repo,
            member(5),
            {
                "scripts/A.B.lean": "def x := 1\n",
                "scripts/A/B.lean": "def y := 1\n",
                "TauCeti/Uses.lean": "import scripts.«A.B»\n",
            },
        )
        tree = self.tree(tip)
        self.assertEqual(tree.closure("TauCeti.Uses"), {"scripts.«A.B»"})
        dotted = commit(self.repo, "chore: dotted", {"scripts/A/B.lean": "def y := 2\n"})
        self.assertEqual(tree.key("TauCeti.Uses"), self.tree(dotted).key("TauCeti.Uses"))
        quoted = commit(self.repo, "chore: quoted", {"scripts/A.B.lean": "def x := 2\n"})
        self.assertNotEqual(tree.key("TauCeti.Uses"), self.tree(quoted).key("TauCeti.Uses"))

    def test_lean_letters_and_unreadable_imports(self):
        self.assertEqual(
            mt.header_imports("import TauCeti.Café\nimport TauCeti.Ωμ₁\n"), [("TauCeti", "Café"), ("TauCeti", "Ωμ₁")]
        )
        self.assertEqual(mt.name_of(("TauCeti", "Café")), "TauCeti.Café")
        self.assertEqual(mt.name_of(("TauCeti", "A×B")), "TauCeti.«A×B»")
        # A character no pinned rule reads, glued to an import: not trusted, rather than cut short.
        with self.assertRaises(ValueError):
            mt.header_imports("import TauCeti.A×B\n")
        for odd in ("TauCeti.«..».Alias", "TauCeti.«a/b»", "TauCeti.«».A", "TauCeti.«.»"):
            with self.assertRaises(ValueError, msg=odd):
                mt.header_imports(f"import {odd}\n")
        with self.assertRaises(ValueError):
            mt.buildable('[[lean_lib]]\nname = "A"\nroots = ["«..».B"]\n')
        self.assertEqual(
            mt.parse_times("✔ [1/2] Built TauCeti.«A B» (3s)\n✔ [2/2] Built TauCeti.«A(B» (4s)\n"),
            {"TauCeti.«A B»": 3.0, "TauCeti.«A(B»": 4.0},
        )

    def test_only_the_packages_own_modules_are_followed(self):
        lakefile = (
            '[[lean_lib]]\nname = "TauCeti"\nglobs = ["TauCeti.*"]\n\n[[lean_lib]]\nname = "Roles"\n'
            'roots = ["scripts.Roles"]\n\n[[lean_lib]]\nname = "Sub"\nglobs = ["Sub.+"]\n\n'
            '[[lean_exe]]\nname = "tool"\nroot = "scripts.Tool"\n'
        )
        check = mt.buildable(lakefile)
        self.assertTrue(check(("TauCeti",)) and check(("TauCeti", "A", "B")))
        self.assertTrue(check(("scripts", "Roles")) and check(("scripts", "Roles", "X")))
        self.assertFalse(check(("scripts", "Tool")), "an executable's root is not importable")
        self.assertFalse(check(("Sub",)), "`.+` leaves its base out")
        self.assertTrue(check(("Sub", "A")))
        self.assertFalse(check(("Mathlib", "Data", "X")))
        with self.assertRaises(ValueError):
            mt.buildable('srcDir = "src"\n')
        with self.assertRaises(ValueError):
            mt.buildable('[[lean_lib]]\nname = "A"\nsrcDir = "src"\n')
        with self.assertRaises(ValueError):
            mt.buildable("lean_lib = 3\n")
        tip = commit(
            self.repo,
            member(5),
            {
                "lakefile.toml": lakefile,
                # Mathlib's module, as Lake resolves it, whatever a stray file at the root says.
                "Mathlib/Data/X.lean": "import Mathlib.Data.X\n",
                "scripts/Roles.lean": "def r := 1\n",
                "scripts/Other.lean": "import scripts.Other\n",
                "TauCeti/Uses.lean": "import Mathlib.Data.X\nimport scripts.Roles\nimport scripts.Other\n",
            },
        )
        tree = self.tree(tip)
        self.assertEqual(tree.closure("TauCeti.Uses"), {"scripts.Roles"})
        self.assertNotIn("Mathlib.Data.X", tree.files)

    def test_layouts_it_cannot_follow_fail_open(self):
        with self.assertRaises(ValueError):
            self.tree(commit(self.repo, "chore: lean lakefile", {"lakefile.lean": "import Lake\n"}))
        sh(self.repo, "rm", "--quiet", "lakefile.lean")
        sh(self.repo, "commit", "--quiet", "-m", "chore: back")
        with self.assertRaises(ValueError):
            self.tree(commit(self.repo, "chore: no lakefile", {"lakefile.toml": None}))
        commit(self.repo, "chore: lakefile again", {"lakefile.toml": LAKEFILE})
        # A symbolic link Lake reads through: its blob is the target's path, not the source.
        (self.repo / "scripts").mkdir(exist_ok=True)
        (self.repo / "scripts" / "Target.lean").write_text("def t := 1\n")
        (self.repo / "scripts" / "Link.lean").symlink_to("Target.lean")
        tip = commit(self.repo, member(5), {"TauCeti/Uses.lean": "import scripts.Link\n"})
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            self.tree(tip)
        sh(self.repo, "rm", "--quiet", "scripts/Link.lean")
        sh(self.repo, "commit", "--quiet", "-m", "chore: no link")
        # A directory link inside the library: Git lists the link alone, not the sources behind it.
        (self.repo / "Elsewhere").mkdir()
        (self.repo / "Elsewhere" / "Helper.lean").write_text("def h := 1\n")
        (self.repo / "TauCeti" / "Alias").symlink_to("../Elsewhere")
        tip = commit(self.repo, member(6), {"TauCeti/Uses.lean": "import TauCeti.Alias.Helper\n"})
        with self.assertRaisesRegex(ValueError, "TauCeti/Alias is a symbolic link"):
            self.tree(tip)
        # A directory link named like a source, under a library root.
        sh(self.repo, "rm", "--quiet", "TauCeti/Alias")
        (self.repo / "TauCeti" / "Dir.lean").symlink_to("../Elsewhere")
        tip = commit(self.repo, member(7), {"TauCeti/Uses.lean": "import TauCeti.«Dir.lean».Helper\n"})
        with self.assertRaisesRegex(ValueError, "symbolic link"):
            self.tree(tip)
        sh(self.repo, "rm", "--quiet", "TauCeti/Dir.lean")
        # A link nowhere near the package's sources is harmless.
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "refs.bib").symlink_to("../README")
        self.tree(commit(self.repo, "chore: docs link", {"TauCeti/Uses.lean": "import TauCeti.Old1\n"}))

    def test_swapping_two_imports_changes_the_importer(self):
        tip = commit(self.repo, member(5), {"TauCeti/Top.lean": "import all TauCeti.Old1\nimport TauCeti.Old2\n"})
        swapped = commit(
            self.repo,
            "chore: swap",
            {
                "TauCeti/Old1.lean": "theorem old2 : True := trivial\n",
                "TauCeti/Old2.lean": "theorem old1 : True := trivial\n",
            },
        )
        self.assertNotEqual(self.tree(tip).key("TauCeti.Top"), self.tree(swapped).key("TauCeti.Top"))

    def test_history_under_another_key_format_is_pruned(self):
        tree = self.tree(self.base)
        self.assertTrue(tree.key("TauCeti.Old1").startswith(mt.KEY_FORMAT + ":"))
        db = sqlite3.connect(mt.history_path(self.repo))
        db.execute(
            "CREATE TABLE IF NOT EXISTS samples (module TEXT NOT NULL, blob TEXT NOT NULL, "
            "times TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY (module, blob))"
        )
        db.execute("INSERT INTO samples VALUES ('TauCeti.Old1', 'abc:def', '9', ?)", (__import__("time").time(),))
        db.commit()
        self.history.record({"TauCeti.Old1": 20.0}, tree)
        self.assertEqual([r[0] for r in db.execute("SELECT blob FROM samples")], [tree.key("TauCeti.Old1")])
        db.close()

    def test_an_older_sample_does_not_displace_newer_ones(self):
        tree = mt.Tree({"TauCeti.A": "a" * 40}, "x", {"TauCeti.A": "id-a"})
        self.history.record({"TauCeti.A": 7.0}, tree, now=2000.0)
        self.assertEqual(self.history.record({"TauCeti.A": 1.0}, tree, now=1000.0), 0)
        key = tree.key("TauCeti.A")
        self.assertEqual(self.history.baselines([("TauCeti.A", key)]), {("TauCeti.A", key): (7.0, 1)})

    def test_a_failed_feed_does_not_hang(self):
        class Unwritable(str):
            def __format__(self, spec):
                raise OSError("no")

        shas = sh(self.repo, "ls-tree", "-r", "--object-only", self.base).split()
        with self.assertRaises(ValueError):
            mt.scan_blobs(self.repo, [shas[0], Unwritable(shas[1]), shas[2]], len)

    def test_blobs_are_streamed(self):
        shas = sh(self.repo, "ls-tree", "-r", "--object-only", self.base).split()
        many = shas * 400  # far more output than a pipe holds
        sizes = mt.scan_blobs(self.repo, many, len)
        self.assertEqual(set(sizes), set(shas))
        self.assertEqual(mt.scan_blobs(self.repo, ["0" * 40, shas[0]], len), {shas[0]: sizes[shas[0]]})

    def test_the_build_inputs_are_part_of_the_tree(self):
        before = self.tree(self.tip)
        bumped = commit(self.repo, "toolchain", {"lean-toolchain": "leanprover/lean4:v4.31.0\n"})
        after = self.tree(bumped)
        self.assertEqual(before.blobs, after.blobs)
        self.assertNotEqual(before.inputs, after.inputs)


class Judging(Fixture):
    def test_suspects_are_measured_alone_and_only_that_time_removes(self):
        self.base_history()
        tracker = self.tracker()
        # A typical prepare build: references as in the history (factor 1), so the queue factor alone scales.
        times = {f"TauCeti.Old{i}": 20.0 for i in range(1, 30)}
        times |= {"TauCeti.New": 600.0, "TauCeti.Slow": 400.0, "TauCeti.Old0": 21.0, "TauCeti.Other": 340.0}
        self.observe(tracker, times)
        self.assertEqual(tracker.record["builds"][0]["references"], 29)
        self.alone = {"TauCeti.New": 450.0, "TauCeti.Slow": 240.0, "TauCeti.Other": 200.0}
        found = tracker.check(self.tip)
        # Old0's estimate (14 s against 126.7 s) is far below its limit: not measured.
        # Over the limit, New and Slow are run twice; Other once, under it.
        self.assertEqual(
            sorted(m for m, _ in self.timed),
            ["TauCeti.New", "TauCeti.New", "TauCeti.Other", "TauCeti.Slow", "TauCeti.Slow"],
        )
        self.assertEqual(
            sorted((v["module"], v["member"], v["kind"]) for v in found),
            [("TauCeti.New", f"{PROJECT}#1", "new"), ("TauCeti.Slow", f"{PROJECT}#2", "changed")],
        )
        by_module = {e["module"]: e for e in tracker.record["judged"]}
        new, slow, other = by_module["TauCeti.New"], by_module["TauCeti.Slow"], by_module["TauCeti.Other"]
        self.assertEqual(
            (new["seconds"], new["estimate"], new["alone"], new["threshold"]), (600.0, 400.0, 450.0, 300.0)
        )
        self.assertEqual((slow["baseline"], slow["baseline_samples"], slow["threshold"]), (66.7, 3, 126.7))
        self.assertEqual((other["estimate"], other["alone"]), (226.7, 200.0), "measured, and under the limit")
        self.assertNotIn("alone", by_module["TauCeti.Old0"])
        explanation = next(v for v in found if v["module"] == "TauCeti.New")["explanation"]
        self.assertTrue(explanation.startswith(mt.MARKER))
        self.assertIn("`TauCeti.New` took 450 s to elaborate on its own", explanation)
        self.assertIn("a new module may take at most 300 s", explanation)
        slow_note = next(v for v in found if v["module"] == "TauCeti.Slow")["explanation"]
        self.assertIn("at most 1.5 times and 60 s slower", slow_note)
        self.assertIn("about 66.7 s before", slow_note)
        self.assertIn("(here at most 126.7 s)", slow_note)
        # Measured once per source and imports.
        self.timed.clear()
        tracker.check(self.tip)
        self.assertEqual(self.timed, [])

    def test_a_noisy_build_does_not_remove_a_member_that_is_fast_alone(self):
        tracker = self.tracker()
        self.observe(tracker, {"TauCeti.New": 330.0})  # a small build: taken as alone
        self.alone = {"TauCeti.New": 210.0}
        self.assertEqual(tracker.check(self.tip), [])
        self.assertEqual([m for m, _ in self.timed].count("TauCeti.New"), 1, "under the limit: one run")

    def test_one_slow_run_is_not_enough(self):
        tracker = self.tracker()
        self.observe(tracker, {"TauCeti.New": 330.0})
        runs = iter([350.0, 280.0])
        tracker.timer = lambda module, timeout: next(runs) if module == "TauCeti.New" else None
        self.assertEqual(tracker.check(self.tip), [])
        new = next(e for e in tracker.record["judged"] if e["module"] == "TauCeti.New")
        self.assertEqual((new["alone"], new["runs"]), (280.0, [350.0, 280.0]))

    def test_a_module_stopped_at_its_timeout_is_over_the_limit(self):
        tracker = self.tracker()
        self.observe(tracker, {"TauCeti.New": 2000.0})
        self.alone = {"TauCeti.New": 10_000.0}
        [found] = tracker.check(self.tip)
        self.assertEqual((found["alone"], found["timed_out"]), (510.0, True))
        self.assertIn("took more than 510 s (stopped then)", found["explanation"])
        self.assertEqual(found["runs"], [510.0, 510.0], "confirmed by a second run")

    def test_a_contended_build_is_scaled_down_by_its_own_factor(self):
        self.base_history()
        tracker = self.tracker()
        # Everything ran three times slower (memory pressure): the 600 s new module is 133 s alone.
        self.observe(tracker, {f"TauCeti.Old{i}": 60.0 for i in range(1, 30)} | {"TauCeti.New": 600.0})
        self.assertEqual(tracker.measurements[0].factor, 3.0)
        self.assertEqual(tracker.check(self.tip), [])
        self.assertNotIn("TauCeti.New", [m for m, _ in self.timed], "far under the limit: not measured")
        new = next(e for e in tracker.record["judged"] if e["module"] == "TauCeti.New")
        self.assertEqual(new["estimate"], 133.3)

    def test_an_unmeasured_module_is_measured_alone_and_a_failed_run_judges_nothing(self):
        tracker = self.tracker()
        self.alone = {"TauCeti.New": 400.0}
        [found] = tracker.check(self.tip)  # no build at all timed New
        self.assertEqual(found["module"], "TauCeti.New")
        self.assertEqual(found["estimate"], None)
        self.assertIn("TauCeti.Other", [m for m, _ in self.timed])
        other = next(e for e in tracker.record["judged"] if e["module"] == "TauCeti.Other")
        self.assertEqual(other["skipped"], "could not be measured alone")

    def test_the_measuring_budget_leaves_the_rest_unjudged(self):
        original = mt.MEASURE_BUDGET_SECONDS
        mt.MEASURE_BUDGET_SECONDS = 0
        self.addCleanup(setattr, mt, "MEASURE_BUDGET_SECONDS", original)
        tracker = self.tracker()
        self.alone = {"TauCeti.New": 400.0}
        self.assertEqual(tracker.check(self.tip), [])
        self.assertEqual(self.timed, [])
        self.assertTrue(all(e.get("skipped") for e in tracker.record["judged"]))

    def test_a_changed_module_without_history_is_not_judged(self):
        tracker = self.tracker()
        self.observe(tracker, {"TauCeti.Slow": 5000.0})
        self.alone = {"TauCeti.Slow": 5000.0}
        tracker.check(self.tip)
        slow = next(e for e in tracker.record["judged"] if e["module"] == "TauCeti.Slow")
        self.assertEqual(slow["skipped"], "no earlier time")
        self.assertNotIn("TauCeti.Slow", [m for m, _ in self.timed])

    def test_removed_members_are_not_judged(self):
        tracker = self.tracker()
        tracker.rejected = {f"{PROJECT}#{n}": {} for n in (1, 2, 3, 4)}
        self.assertEqual(tracker.check(self.tip), [])
        self.assertEqual(tracker.record["judged"], [])

    def test_a_module_importing_another_members_change_is_not_judged(self):
        # Member 5 changes Old1; member 6 adds a module importing Old2, which imports Old1.
        commit(self.repo, "chore: base import", {})
        five = commit(self.repo, member(5), {"TauCeti/Old1.lean": "theorem old1 : True := by trivial\n"})
        six = commit(
            self.repo,
            member(6),
            {
                "TauCeti/Uses.lean": "import TauCeti.Old2\ntheorem uses : True := trivial\n",
                "TauCeti/Old2.lean": "import TauCeti.Old1\ntheorem old2 : True := trivial\n",
            },
        )
        tracker = mt.Tracker(self.repo, self.tip, self.limits, judging=True, timer=self.timer)
        self.alone = {"TauCeti.Uses": 900.0}
        self.assertEqual(tracker.check(six), [])
        uses = next(e for e in tracker.record["judged"] if e["module"] == "TauCeti.Uses")
        self.assertEqual(uses["skipped"], f"imports changes of {PROJECT}#5")
        # Without member 5's change it is judged.
        alone = mt.Tracker(self.repo, five, self.limits, judging=True, timer=self.timer)
        [found] = alone.check(six)
        self.assertEqual(found["module"], "TauCeti.Uses")

    def test_a_time_from_before_an_import_changed_is_not_used(self):
        # Member 5 adds Uses, importing Old2; member 6 (later) is Uses' own change, and member 7 changes Old2.
        five = commit(
            self.repo, member(5), {"TauCeti/Uses.lean": "import TauCeti.Old2\ntheorem uses : True := trivial\n"}
        )
        tracker = mt.Tracker(self.repo, self.tip, self.limits, judging=True, timer=self.timer)
        self.observe(tracker, {"TauCeti.Uses": 30.0}, five)  # fast, with the old Old2
        self.assertEqual(tracker.check(five), [])
        self.assertEqual(self.timed, [], "estimate far under the limit")
        old2 = commit(self.repo, member(5), {"TauCeti/Old2.lean": "theorem old2 : True := by trivial\n"})
        self.alone = {"TauCeti.Uses": 400.0}
        [found] = tracker.check(old2)  # the same member changed Old2 too: Uses is its, and timed anew
        self.assertEqual((found["module"], found["estimate"], found["alone"]), ("TauCeti.Uses", None, 400.0))

    def test_a_shared_dependency_is_charged_to_every_member_changing_it(self):
        # Member 5 slows Old1; member 6 makes another change to Old1 and adds Uses, importing it.
        commit(self.repo, member(5), {"TauCeti/Old1.lean": "theorem old1 : True := by trivial\n"})
        six = commit(
            self.repo,
            member(6),
            {
                "TauCeti/Old1.lean": "theorem old1 : True := by exact trivial\n",
                "TauCeti/Uses.lean": "import TauCeti.Old1\n",
            },
        )
        tracker = mt.Tracker(self.repo, self.tip, self.limits, judging=True, timer=self.timer)
        self.alone = {"TauCeti.Uses": 900.0, "TauCeti.Old1": 900.0}
        self.assertEqual(tracker.check(six), [])
        uses = next(e for e in tracker.record["judged"] if e["module"] == "TauCeti.Uses")
        self.assertEqual(uses["skipped"], f"imports changes of {PROJECT}#5")

    def test_a_members_own_change_outside_the_library_does_not_stop_its_judging(self):
        six = commit(
            self.repo,
            member(6),
            {"scripts/Roles.lean": "def r := 1\n", "TauCeti/Uses.lean": "import scripts.Roles\n"},
        )
        tracker = mt.Tracker(self.repo, self.tip, self.limits, judging=True, timer=self.timer)
        self.alone = {"TauCeti.Uses": 900.0}
        [found] = tracker.check(six)
        self.assertEqual((found["module"], found["member"]), ("TauCeti.Uses", f"{PROJECT}#6"))
        # Another member's change to the script stops it.
        seven = commit(self.repo, member(7), {"scripts/Roles.lean": "def r := 2\n"})
        tracker = mt.Tracker(self.repo, self.tip, self.limits, judging=True, timer=self.timer)
        self.assertEqual(tracker.check(seven), [])
        uses = next(e for e in tracker.record["judged"] if e["module"] == "TauCeti.Uses")
        self.assertEqual(uses["skipped"], f"imports changes of {PROJECT}#7")
        self.assertNotIn("scripts.Roles", [e["module"] for e in tracker.record["judged"]], "only the library is judged")

    def test_quoted_imports_count(self):
        self.assertEqual(
            mt.header_imports(
                "/- c -/\nmodule\n-- x\npublic import TauCeti.«Old1»\nimport all TauCeti.B\ndef x := 1\nimport TauCeti.C\n"
            ),
            [("TauCeti", "Old1"), ("TauCeti", "B")],
        )
        five = commit(self.repo, member(5), {"TauCeti/Old1.lean": "theorem old1 : True := by trivial\n"})
        six = commit(
            self.repo, member(6), {"TauCeti/Uses.lean": "import TauCeti.«Old1»\ntheorem uses : True := trivial\n"}
        )
        tracker = mt.Tracker(self.repo, self.tip, self.limits, judging=True, timer=self.timer)
        self.alone = {"TauCeti.Uses": 900.0}
        self.assertEqual(tracker.check(six), [])
        uses = next(e for e in tracker.record["judged"] if e["module"] == "TauCeti.Uses")
        self.assertEqual(uses["skipped"], f"imports changes of {PROJECT}#5")
        self.assertNotEqual(self.tree(five).key("TauCeti.Old1"), self.tree(self.tip).key("TauCeti.Old1"))

    def test_a_run_that_cannot_fit_the_budget_is_not_started(self):
        original = mt.MEASURE_BUDGET_SECONDS
        mt.MEASURE_BUDGET_SECONDS = 600
        self.addCleanup(setattr, mt, "MEASURE_BUDGET_SECONDS", original)
        tracker = self.tracker()
        tracker.spent = 100  # 500 s left, a new module's run may take 510
        self.alone = {"TauCeti.New": 400.0}
        self.assertEqual(tracker.check(self.tip), [])
        self.assertEqual(self.timed, [])

    def test_a_member_changing_the_build_inputs_stops_the_judging(self):
        bumped = commit(self.repo, member(5), {"lean-toolchain": "leanprover/lean4:v4.31.0\n"})
        tracker = self.tracker()
        self.alone = {"TauCeti.New": 900.0}
        self.assertEqual(tracker.check(bumped), [])
        self.assertEqual(tracker.record["skipped"], "a member changes the build inputs")

    def test_a_module_several_members_change_is_not_judged(self):
        five = commit(self.repo, member(5), {"TauCeti/New.lean": "theorem new : True := by trivial\n"})
        tracker = self.tracker()
        self.alone = {"TauCeti.New": 900.0}
        self.assertNotIn("TauCeti.New", [v["module"] for v in tracker.check(five)])
        new = next(e for e in tracker.record["judged"] if e["module"] == "TauCeti.New")
        self.assertEqual(new["skipped"], f"changed by {PROJECT}#1, {PROJECT}#5")

    def test_a_mode_change_does_not_take_a_module_over(self):
        sh(self.repo, "update-index", "--chmod=+x", "TauCeti/New.lean")
        sh(self.repo, "commit", "--quiet", "-m", member(5))
        tip = sh(self.repo, "rev-parse", "HEAD")
        self.assertEqual(mt.member_changes(self.repo, self.base, tip).owner["TauCeti.New"], f"{PROJECT}#1")

    def test_rules_turned_off(self):
        self.base_history()
        tracker = self.tracker(mt.Limits(new_seconds=0, slowdown_percent=0))
        self.assertIsNone(tracker.limits, "nothing to judge")
        tracker = self.tracker(mt.Limits(new_seconds=0))
        self.alone = {"TauCeti.New": 9000.0, "TauCeti.Slow": 90.0}
        self.assertEqual(tracker.check(self.tip), [])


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

    def test_an_emptied_member_without_its_explanation_gets_it(self):
        tracker = self.tracker()
        tracker.rejected[f"{PROJECT}#2"] = {"explanation": mt.MARKER + " Slow is too slow."}
        # As an agent would empty it after a conflict: the change taken out, a note of its own.
        sh(self.repo, "checkout", "--quiet", "--detach", self.tip)
        emptied = mt.eject(self.repo, self.base, self.tip, {f"{PROJECT}#2": "Taken out for the queue."})
        stamped = tracker.stamp(emptied)
        two = chain_tool.chain_commits(self.repo, self.base, stamped)[1]
        self.assertTrue(two.message.rstrip().endswith(mt.MARKER + " Slow is too slow."))
        self.assertEqual(tracker.stamp(stamped), stamped, "nothing left to append")
        self.assertEqual(tracker.stamp(self.tip), self.tip, "not empty: left to local validation")


class Tracking(Fixture):
    def test_the_tracker_records_judges_rejects_and_fails_open(self):
        self.base_history()
        tracker = self.tracker()
        self.observe(tracker, {"TauCeti.New": 900.0, **{f"TauCeti.Old{i}": 20.0 for i in range(1, 30)}})
        self.alone = {"TauCeti.New": 700.0}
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
        # Not judging (another kind, no limits or no timer): times are only recorded.
        for quiet in (
            mt.Tracker(self.repo, self.base, None, judging=True, timer=self.timer),
            mt.Tracker(self.repo, self.base, self.limits, judging=False, timer=self.timer),
            mt.Tracker(self.repo, self.base, self.limits, judging=True),
        ):
            self.observe(quiet, {"TauCeti.New": 900.0})
            self.assertEqual(quiet.check(self.tip), [])
        # A broken history fails open.
        broken = self.tracker()
        broken.history = mt.History(self.tmp / "missing" / "dir" / "history.sqlite")
        self.observe(broken, {"TauCeti.New": 900.0})
        self.assertEqual(broken.check(self.tip), [])
        self.assertIn("error", broken.record)

    def test_green_prepare_sized_builds_feed_the_history(self):
        original = mt.HISTORY_MIN_BUILT
        mt.HISTORY_MIN_BUILT = 10
        self.addCleanup(setattr, mt, "HISTORY_MIN_BUILT", original)
        times = {f"TauCeti.Old{i}": 20.0 for i in range(30)}
        tracker = mt.Tracker(self.repo, self.base, None, judging=False)
        self.observe(tracker, times, self.base, green=False)
        self.assertNotIn("recorded", tracker.record["builds"][0], "a failed build does not")
        self.observe(tracker, times, self.base)
        self.assertEqual(tracker.record["builds"][1]["recorded"], 30)
        key = self.tree(self.base).key("TauCeti.Old3")
        self.assertEqual(self.history.baselines([("TauCeti.Old3", key)]), {("TauCeti.Old3", key): (20.0, 1)})

    def test_a_cafe_import_charges_the_member_changing_it(self):
        commit(self.repo, "chore: cafe", {"TauCeti/Café.lean": "theorem c : True := trivial\n"})
        base = sh(self.repo, "rev-parse", "HEAD")
        commit(self.repo, member(5), {"TauCeti/Café.lean": "theorem c : True := by trivial\n"})
        six = commit(self.repo, member(6), {"TauCeti/Uses.lean": "import TauCeti.Café\n"})
        tracker = mt.Tracker(self.repo, base, self.limits, judging=True, timer=self.timer)
        self.alone = {"TauCeti.Uses": 900.0}
        self.assertEqual(tracker.check(six), [])
        uses = next(e for e in tracker.record["judged"] if e["module"] == "TauCeti.Uses")
        self.assertEqual(uses["skipped"], f"imports changes of {PROJECT}#5")
        # An import no rule reads fails open.
        seven = commit(self.repo, member(7), {"TauCeti/Odd.lean": "import TauCeti.Caf×\n"})
        tracker = mt.Tracker(self.repo, base, self.limits, judging=True, timer=self.timer)
        self.assertEqual(tracker.check(seven), [])
        self.assertIn("cannot read the import", tracker.record["error"])

    def test_a_build_neither_judged_nor_recorded_reads_no_sources(self):
        calls = []
        original = mt.tree_of
        mt.tree_of = lambda *a: calls.append(a) or original(*a)
        self.addCleanup(setattr, mt, "tree_of", original)
        tracker = mt.Tracker(self.repo, self.base, None, judging=False)
        self.observe(tracker, {"TauCeti.New": 900.0})  # small: not recorded
        self.observe(tracker, {"TauCeti.New": 900.0}, green=False)
        self.assertEqual(calls, [])
        self.assertEqual(len(tracker.record["builds"]), 2)
        self.observe(self.tracker(), {"TauCeti.New": 900.0})  # judged
        self.assertEqual(len(calls), 1)

    def test_a_slice_of_an_appended_log(self):
        log = self.tmp / "verify-build.log"
        log.write_text(log_of({"TauCeti.New": 5.0}))
        start = log.stat().st_size
        with log.open("a") as handle:
            handle.write(log_of({"TauCeti.Other": 7.0}))
        tracker = self.tracker()
        tracker.observe(log, self.tip, start=start)
        self.assertEqual(tracker.measurements[0].times, {"TauCeti.Other": 7.0})
        tracker.observe(log, self.tip, end=start)
        self.assertEqual(tracker.measurements[1].times, {"TauCeti.New": 5.0})
        tracker.observe(log, self.tip, start=10 * start)  # written anew since: not this build's lines
        self.assertEqual(len(tracker.measurements), 2)
        self.assertEqual(tracker.record["unread"], [{"log": "verify-build.log", "revision": self.tip}])
        # A live log's last line may be incomplete.
        with log.open("a") as handle:
            handle.write("✔ [9/9] Built TauCeti.Slow (5s")
        tracker.observe(log, self.tip, start=start, end=log.stat().st_size)
        self.assertEqual(tracker.measurements[2].times, {"TauCeti.Other": 7.0})

    def test_concurrent_writers_keep_every_sample(self):
        tree = mt.Tree({"TauCeti.A": "a" * 40}, "x", {"TauCeti.A": "id-a"})
        db = sqlite3.connect(self.history.path)
        db.execute("PRAGMA journal_mode=WAL")
        self.history.record({"TauCeti.A": 1.0}, tree)
        # A second connection holding the write lock makes `record` wait rather than read stale samples.
        db.execute("BEGIN IMMEDIATE")
        done = threading.Event()
        thread = threading.Thread(target=lambda: (self.history.record({"TauCeti.A": 3.0}, tree), done.set()))
        thread.start()
        self.assertFalse(done.wait(0.3), "record waits for the write lock")
        db.execute("UPDATE samples SET times = times || ' 2'")
        db.execute("COMMIT")
        thread.join(10)
        db.close()
        key = tree.key("TauCeti.A")
        self.assertEqual(self.history.baselines([("TauCeti.A", key)]), {("TauCeti.A", key): (2.0, 3)})

    def test_backfill_seeds_the_history_from_existing_green_streamed_builds(self):
        original = mt.HISTORY_MIN_BUILT
        mt.HISTORY_MIN_BUILT = 10
        self.addCleanup(setattr, mt, "HISTORY_MIN_BUILT", original)
        root = self.tmp / "repair"
        for task_id, seconds in (("7", 20.0), ("8", 30.0), ("9", 40.0)):
            logs = root / "tasks" / task_id / "logs"
            logs.mkdir(parents=True)
            (logs / "stream-build.log").write_text(log_of({f"TauCeti.Old{i}": seconds for i in range(30)}, done=True))
            if task_id != "9":  # task 9's input is gone
                sh(self.repo, "update-ref", f"refs/tauceti-queue/task/{task_id}/input", self.base)
        small = root / "tasks" / "10" / "logs"
        small.mkdir(parents=True)
        (small / "stream-build.log").write_text(log_of({"TauCeti.Old1": 99.0}, done=True))
        failed = root / "tasks" / "11" / "logs"
        failed.mkdir(parents=True)
        (failed / "stream-build.log").write_text(log_of({f"TauCeti.Old{i}": 99.0 for i in range(30)}))  # stopped
        for task_id in ("10", "11"):
            sh(self.repo, "update-ref", f"refs/tauceti-queue/task/{task_id}/input", self.base)
        out = io.StringIO()
        self.assertEqual(mt.backfill(self.repo, [root], out=out), 2)
        self.assertIn("tasks/9/logs/stream-build.log: skipped", out.getvalue())
        key = self.tree(self.base).key("TauCeti.Old1")
        self.assertEqual(self.history.baselines([("TauCeti.Old1", key)]), {("TauCeti.Old1", key): (25.0, 2)})


class MeasuringAlone(Fixture):
    """`time_alone` with real processes and the real lock of the compiler wrapper's huge files."""

    HUGE = "TauCeti.GroupTheory.SpecificGroups.Sporadic.Rudvalis.Order"
    # Stands for `lake lean <file>`: the wrapper's own turn on a 16 GiB host, then a compiler that ends at once.
    LAKE = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tauceti_queue import repair_sandbox
gate = repair_sandbox.pressure_gate()
gate.memory = lambda: (16 * 1024**3, 15 * 1024**3)
gate.huge_turn(Path(sys.argv[2]), [sys.argv[4]])
"""

    def setUp(self):
        super().setUp()
        toolchain = "leanprover/lean4:v4.38.0-rc2"
        (self.repo / "lean-toolchain").write_text(toolchain + "\n")
        self.lean = self.tmp / "elan/toolchains/leanprover--lean4---v4.38.0-rc2/bin/lean"
        self.lean.parent.mkdir(parents=True)
        self.lean.write_bytes(b"compiler")
        script = self.tmp / "lake.py"
        script.write_text(self.LAKE)
        self.lake = (sys.executable, str(script), str(REPO), str(self.lean))
        self.env = {**os.environ, "ELAN_HOME": str(self.tmp / "elan")}
        self.extra: list[dict | None] = []
        sandbox = patch.object(repair_sandbox, "sandboxed_lake", self.sandboxed_lake)
        sandbox.start()
        self.addCleanup(sandbox.stop)
        original_gate = repair_sandbox.pressure_gate
        test = self
        self.floor_host = True

        def pressure_gate():
            gate = original_gate()
            size = 16 if test.floor_host else 64
            gate.memory = lambda: (size * 1024**3, size * 1024**3)
            return gate

        gate_patch = patch.object(repair_sandbox, "pressure_gate", pressure_gate)
        gate_patch.start()
        self.addCleanup(gate_patch.stop)

    def sandboxed_lake(self, argv, worktree, env, *, extra_env=None):
        self.extra.append(extra_env)
        return argv

    def hold(self) -> int:
        holder = os.open(self.lean, os.O_RDONLY)
        fcntl.flock(holder, fcntl.LOCK_EX)
        return holder

    def time_alone(self, module: str, timeout: float, cancel=None) -> float | None:
        return mt.time_alone(self.repo, self.env, self.lake, module, timeout, self.tmp / "alone.log", cancel)

    def test_waiting_for_the_turn_is_not_part_of_the_time(self):
        holder = self.hold()
        timer = threading.Timer(2.0, os.close, (holder,))
        started = time.monotonic()
        timer.start()
        seconds = self.time_alone(self.HUGE, 60)
        elapsed = time.monotonic() - started
        timer.join()
        self.assertIsNotNone(seconds, (self.tmp / "alone.log").read_text())
        self.assertGreater(elapsed - seconds, 1.9, "the other build's two seconds are not this module's")
        self.assertEqual(self.extra, [{"TAUCETI_LEAN_HUGE_TURN_HELD": "1"}])
        # The turn ends with the measurement.
        os.close(self.hold())

    def test_a_module_that_gets_no_turn_is_not_measured(self):
        holder = self.hold()
        try:
            self.assertIsNone(self.time_alone(self.HUGE, 1))
            cancelled = threading.Event()
            cancelled.set()
            self.assertIsNone(self.time_alone(self.HUGE, 60, cancelled))
        finally:
            os.close(holder)
        self.lean.unlink()
        self.assertIsNotNone(
            self.time_alone(self.HUGE, 60), "a compiler that cannot be locked is measured without a turn"
        )
        self.assertEqual(self.extra, [None])

    def test_a_host_above_the_floor_measures_without_a_turn(self):
        holder = self.hold()
        try:
            self.floor_host = False
            with patch.object(mt, "take_turn", side_effect=AssertionError("took a turn above the floor")):
                self.assertIsNotNone(self.time_alone(self.HUGE, 60))
            self.assertEqual(self.extra, [None])
        finally:
            os.close(holder)

    def test_a_lock_error_measures_without_a_turn(self):
        with patch.object(mt.fcntl, "flock", side_effect=OSError("locks are not supported here")):
            self.assertIsNotNone(self.time_alone(self.HUGE, 60))
            cancelled = threading.Event()
            cancelled.set()
            self.assertIsNone(self.time_alone(self.HUGE, 60, cancelled))
        self.assertEqual(self.extra, [None])

    def test_floor_builds_do_not_record_serialized_modules(self):
        path = mt.path_of(self.HUGE)
        revision = commit(self.repo, "add huge file", {path: "theorem huge : True := trivial" + chr(10)})
        times = {f"TauCeti.Old{i}": 20.0 for i in range(30)}
        times[self.HUGE] = 300.0
        tree = self.tree(revision)
        keys = [(module, tree.key(module)) for module in (self.HUGE, "TauCeti.Old1")]
        with patch.object(mt, "HISTORY_MIN_BUILT", 10):
            tracker = mt.Tracker(self.repo, self.base, None, judging=False)
            self.observe(tracker, times, revision)
            self.assertEqual(tracker.record["builds"][-1]["recorded"], 30)
            root = self.tmp / "repair"
            logs = root / "tasks" / "7" / "logs"
            logs.mkdir(parents=True)
            (logs / "stream-build.log").write_text(log_of(times, done=True))
            sh(self.repo, "update-ref", "refs/tauceti-queue/task/7/input", revision)
            self.assertEqual(mt.backfill(self.repo, [root], out=io.StringIO()), 1)
            found = self.history.baselines(keys)
            self.assertNotIn(keys[0], found)
            self.assertEqual(found[keys[1]], (20.0, 2))
            self.floor_host = False
            self.assertEqual(mt.history_times(times), times)
            self.observe(tracker, times, revision)
            self.assertEqual(self.history.baselines(keys)[keys[0]], (300.0, 1))

    def test_other_modules_are_measured_without_a_turn(self):
        holder = self.hold()
        try:
            self.assertIsNotNone(self.time_alone("TauCeti.Slow", 60))
        finally:
            os.close(holder)
        self.assertEqual(self.extra, [None])


if __name__ == "__main__":
    unittest.main()
