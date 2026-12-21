"""Pruning a worker's private Lake store between rounds, without undoing the next preparation."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker import background_relink as background
from tauceti_worker import expanded_cache as cache
from tauceti_worker import lake_prune

DAY = 86400
NOW = time.time() + 3 * DAY  # Every fixture file is days old by this clock unless dated later.


def key(n):
    return f"{n:016x}"


def outputs(n, archive=True):
    """Module outputs as Lake describes them; a CI restore also names its archive ("l")."""
    data = {"m": True, "o": [f"{n:015x}a.olean"], "i": f"{n:015x}b.ilean"}
    if archive:
        data["l"] = f"{n:015x}c.ltar"
    return data


def names(data):
    return cache.descriptions(data)


class Prune(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(os.path.realpath(self.tmp.name))
        self.pool = self.root / "pool"
        self.state = self.root / "state" / "w1"
        self.store = self.state / "home/.cache/lake"
        self.outputs = self.store / "outputs/TauCeti"
        self.outputs.mkdir(parents=True)
        (self.store / "artifacts").mkdir()
        (self.pool / "revisions/TauCeti").mkdir(parents=True)
        (self.pool / "owner.json").write_text(json.dumps(dict(version=1, uid=os.getuid())))
        self.checkout = self.state / "sources" / "s1" / "checkout"
        self.lib = self.checkout / ".lake/build/lib/lean/TauCeti"
        self.lib.mkdir(parents=True)
        self.env = {"LAKE_CACHE_DIR": str(self.store), "TAUCETI_BUILD_CACHE_ROOT": str(self.pool)}
        isolation = patch.dict(os.environ, {"TAUCETI_BUILD_CACHE_ROOT": str(self.pool)})
        isolation.start()
        self.addCleanup(isolation.stop)

    def mapping(self, n, *, age=2 * DAY, archive=True, package="TauCeti"):
        data = outputs(n, archive)
        path = self.store / "outputs" / package / (key(n) + ".json")
        cache.atomic_json(path, dict(schemaVersion=cache.SCHEMA, service=None, data=data))
        os.utime(path, (NOW - age, NOW - age))
        for name in names(data):
            artifact = self.store / "artifacts" / name
            artifact.write_bytes(name.encode())
            os.utime(artifact, (NOW - age, NOW - age))
        return path

    def trace(self, n, module):
        (self.lib / (module + ".trace")).write_text(json.dumps(dict(depHash=key(n), outputs=outputs(n))))

    def revision(self, sha, keys, *, age):
        path = self.pool / "revisions/TauCeti" / (sha + ".jsonl")
        path.write_text('"2026-03-17"\n' + "".join(json.dumps([key(n), f"{n:015x}c.ltar"]) + "\n" for n in keys))
        os.utime(path, (NOW - age, NOW - age))
        return path

    def prune(self, **env):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return lake_prune.prune(self.state, dict(self.env, **env), now=NOW)

    def left(self):
        return sorted(p.stem for p in self.outputs.glob("*.json"))

    def test_keeps_what_trees_and_recent_revisions_use_and_young_or_local_work(self):
        self.revision("a" * 40, [1, 2], age=DAY)
        self.trace(3, "Traced")
        for n in (1, 2, 3, 4, 5):
            self.mapping(n)
        self.mapping(6, age=3600)  # restored within the grace
        self.mapping(7, age=6 * 3600, archive=False)  # built here today: a builder's next round
        self.mapping(8, age=2 * DAY, archive=False)  # built here two days ago
        self.mapping(9, age=6 * 3600)  # restored today, for a revision nobody will fetch
        self.mapping(10, package="mathlib")  # other packages are left alone
        report = self.prune()
        self.assertEqual(self.left(), [key(n) for n in (1, 2, 3, 6, 7)])
        self.assertEqual(report["mappings_deleted"], 4)
        self.assertEqual(report["mappings_left"], 5)
        self.assertEqual(report["mappings_examined"], 9)
        self.assertTrue((self.store / "outputs/mathlib" / (key(10) + ".json")).exists())
        # Artifacts of deleted mappings go; those a kept mapping, a trace or another package names stay.
        kept = set()
        for n in (1, 2, 3, 6, 7, 10):
            kept.update(names(outputs(n, n != 7)))
        self.assertEqual({p.name for p in (self.store / "artifacts").iterdir()}, kept)
        self.assertEqual(report["artifacts_deleted"], 3 * 3 + 2)  # 4, 5, 9 (3 names each), 8 (2)
        self.assertEqual(json.loads((self.state / lake_prune.STATE).read_text())["mappings_left"], 5)

    def test_the_next_preparation_hydrates_nothing_again(self):
        """Pruning what the next preparation installs again would add churn instead of removing it."""
        git = ["git", "-C", str(self.checkout), "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*git[:3], "init", "-q"], check=True)
        shas = []
        for message in ("base", "pr"):
            subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", message], check=True)
            shas.append(subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip())
        # The PR's merge base was published long ago: five newer revisions push it out of the newest few.
        merge_base = self.revision(shas[0], range(1, 41), age=2 * DAY)
        for i in range(5):
            self.revision(f"{i:040x}", [100 + 10 * i + j for j in range(10)], age=DAY - i)
        restored = [n for path in (self.pool / "revisions/TauCeti").glob("*.jsonl") for n in self.listed(path)]
        for n in restored + [500, 501]:
            self.mapping(n)
        # Pool entries the preparation hydrates from.
        for n in restored:
            entry = self.pool / "entries" / f"{n:015x}c"
            entry.mkdir(parents=True)
            data = outputs(n)
            cache.atomic_json(entry / "entry.json", dict(data=data))
            for name in names(data):
                (entry / name).write_bytes(name.encode())
        report = self.prune()
        self.assertEqual(self.left(), sorted(key(n) for n in restored if n < 100 or n >= 110))
        # What a fetch from this tree picks: the merge base on the HEAD walk, and the newest maps.
        picked = cache.likely_revisions(self.pool, self.checkout, self.env, recent=lake_prune.REVISIONS)
        self.assertIn(merge_base, picked)
        installed = {}
        for path in picked:
            for n in self.listed(path):
                cache.hydrate(self.pool / "entries" / f"{n:015x}c", self.store, key(n), report=installed)
        self.assertEqual(installed.get("written_mappings"), 0)
        self.assertEqual(installed.get("installed_artifacts"), 0)
        self.assertGreater(report["mappings_deleted"], 0)

    def listed(self, path):
        return [int(json.loads(line)[0], 16) for line in path.read_text().splitlines()[1:]]

    def test_each_pass_is_bounded_and_resumes(self):
        self.revision("a" * 40, [1], age=DAY)
        for n in range(2, 12):
            self.mapping(n)
        report = self.prune(TAUCETI_LAKE_PRUNE_PER_PASS="4")
        self.assertEqual(report["mappings_deleted"], 4)
        self.assertTrue(report["incomplete"])
        self.assertEqual(report["artifacts_deleted"], 0)  # Artifacts wait until no mapping is left to delete.
        self.assertEqual(len(list((self.store / "artifacts").iterdir())), 10 * 3)
        while (report := self.prune(TAUCETI_LAKE_PRUNE_PER_PASS="4")).get("incomplete"):
            self.assertLessEqual(report["mappings_deleted"] + report["artifacts_deleted"], 4)
        self.assertEqual(self.left(), [])
        self.assertEqual(list((self.store / "artifacts").iterdir()), [])
        # A converged store rests for REST_MIN; the artifact phase for ARTIFACT_HOURS.
        (self.store / "artifacts" / ("f" * 16 + ".olean")).write_bytes(b"x")
        os.utime(self.store / "artifacts" / ("f" * 16 + ".olean"), (NOW - DAY, NOW - DAY))
        self.assertIsNone(self.prune())
        with contextlib.redirect_stdout(io.StringIO()):
            later = lake_prune.prune(self.state, self.env, now=NOW + 3600)
        self.assertEqual(later["artifacts_deleted"], 0)
        with contextlib.redirect_stdout(io.StringIO()):
            later = lake_prune.prune(self.state, self.env, now=NOW + 7 * 3600)
        self.assertEqual(later["artifacts_deleted"], 1)

    def test_a_cut_short_pass_resumes_where_it_stopped(self):
        self.revision("a" * 40, range(1, 6), age=DAY)
        for n in range(1, 9):
            self.mapping(n)  # 1 to 5 kept and sorted first; 6 to 8 deletable
        cursors = []
        for _ in range(3):
            report = self.prune(TAUCETI_LAKE_PRUNE_PER_PASS="1")
            self.assertEqual(report["mappings_deleted"], 1)
            cursors.append(json.loads((self.state / lake_prune.STATE).read_text()).get("mapping_cursor"))
        self.assertEqual(cursors[:2], [key(6) + ".json", key(7) + ".json"])
        self.assertEqual(self.left(), [key(n) for n in range(1, 6)])

    def test_a_cycle_completes_across_passes_that_run_out_of_time(self):
        self.revision("a" * 40, range(1, 4), age=DAY)
        for n in range(1, 7):
            self.mapping(n)  # 1 to 3 kept, 4 to 6 deletable
        clock = [0.0]

        def monotonic():
            clock[0] += 1.0  # every look at the clock costs a second
            return clock[0]

        reports = []
        with patch.object(lake_prune.time, "monotonic", monotonic), patch.object(lake_prune, "CHECK_EVERY", 1):
            for _ in range(40):
                reports.append(self.prune(TAUCETI_LAKE_PRUNE_BUDGET_S="3"))
                if not reports[-1].get("incomplete"):
                    break
        self.assertFalse(reports[-1].get("incomplete"), reports)
        self.assertGreater(len(reports), 1)  # no single pass had the time
        self.assertEqual(self.left(), [key(n) for n in range(1, 4)])

    def test_a_skipped_pass_keeps_the_saved_progress(self):
        self.revision("a" * 40, range(1, 6), age=DAY)
        for n in range(1, 9):
            self.mapping(n)
        self.prune(TAUCETI_LAKE_PRUNE_PER_PASS="1")
        marker = self.checkout / ".lake/.tauceti-round-in-progress"
        marker.touch()
        os.utime(marker, (NOW, NOW))
        self.assertIn("interrupted", self.prune()["skipped"])
        marker.unlink()
        saved = json.loads((self.state / lake_prune.STATE).read_text())
        self.assertEqual(saved["mapping_cursor"], key(6) + ".json")

    def test_a_round_wanting_the_tree_stops_the_listing_too(self):
        self.revision("a" * 40, [1], age=DAY)
        for n in range(2, 6):
            self.mapping(n)
        calls = []

        def stop():
            calls.append(1)
            return len(calls) > 2  # after reading what to keep

        with contextlib.redirect_stdout(io.StringIO()), patch.object(lake_prune, "CHECK_EVERY", 1):
            report = lake_prune.prune(self.state, self.env, stop=stop, now=NOW)
        self.assertTrue(report.get("stopped"), (report, len(calls)))
        self.assertNotIn("mapping_cursor", report)
        self.assertEqual(self.left(), [key(n) for n in range(2, 6)])

    def test_a_stopped_scan_keeps_its_own_cursor(self):
        self.revision("a" * 40, range(1, 6), age=DAY)
        for n in range(1, 9):
            self.mapping(n)
        seen = []

        def stop():
            seen.append(1)
            return len(seen) > 13  # 2 revision checks, 8 listed names, then a few scanned

        with contextlib.redirect_stdout(io.StringIO()), patch.object(lake_prune, "CHECK_EVERY", 1):
            report = lake_prune.prune(self.state, self.env, stop=stop, now=NOW)
        self.assertTrue(report["stopped"])
        self.assertIn("mapping_cursor", report)
        self.assertLess(report["mapping_cursor"], key(8) + ".json")

    def test_a_round_asking_between_samples_stops_before_the_first_unlink(self):
        self.revision("a" * 40, [1], age=DAY)
        for n in range(1, 9):
            self.mapping(n)
        listed = []
        restart = lake_prune.Budget.restart

        def restarted(budget):
            listed.append(True)
            restart(budget)

        # The round asks once the listing is done, where the sampled checks would not see it.
        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch.object(lake_prune.Budget, "restart", restarted),
        ):
            report = lake_prune.prune(self.state, self.env, stop=lambda: bool(listed), now=NOW)
        self.assertTrue(report["stopped"])
        self.assertEqual(report["mappings_deleted"], 0)
        self.assertEqual(len(self.left()), 8)

    def test_an_unreadable_build_directory_deletes_nothing(self):
        self.revision("a" * 40, [1], age=DAY)
        for n in range(1, 4):
            self.mapping(n)
        self.trace(2, "Traced")
        real = os.walk

        def failing(top, **kw):
            kw["onerror"](PermissionError(13, "Permission denied", str(top)))
            yield from real(top, **{k: v for k, v in kw.items() if k != "onerror"})

        with patch.object(lake_prune.os, "walk", failing):
            report = self.prune()
        self.assertIn("PermissionError", report["error"])
        self.assertEqual(self.left(), [key(n) for n in range(1, 4)])

    def test_a_round_arriving_during_the_slot_wait_counts_as_a_stop(self):
        self.revision("a" * 40, [1], age=DAY)
        self.mapping(2)

        @contextlib.contextmanager
        def busy(*a, **k):
            yield False

        with contextlib.redirect_stdout(io.StringIO()), patch("tauceti_worker.canonical_store.slot", busy):
            report = lake_prune.prune(self.state, self.env, stop=lambda: True, now=NOW)
        self.assertTrue(report["stopped"])
        self.assertTrue(lake_prune.relink_first(self.state))
        with contextlib.redirect_stdout(io.StringIO()), patch("tauceti_worker.canonical_store.slot", busy):
            report = lake_prune.prune(self.state, self.env, stop=lambda: False, now=NOW)
        self.assertIn("prunes already running", report["skipped"])
        self.assertFalse(report.get("stopped"))

    def test_an_unlistable_sources_directory_defers_the_pass(self):
        self.revision("a" * 40, [1], age=DAY)
        self.mapping(2)
        (self.state / "sources").mkdir(exist_ok=True)
        real = Path.iterdir

        def iterdir(path):
            if path == self.state / "sources":
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        with patch.object(Path, "iterdir", iterdir), self.assertRaises(PermissionError):
            self.prune()
        self.assertEqual(self.left(), [key(2)])

    def test_a_native_object_built_here_keeps_the_local_age(self):
        self.revision("a" * 40, [1], age=DAY)
        for n, value in ((2, f"{2:015x}d.o"), (3, f"{3:015x}c.ltar")):
            path = self.outputs / (key(n) + ".json")
            cache.atomic_json(path, dict(schemaVersion=cache.SCHEMA, service=None, data=value))
            os.utime(path, (NOW - 6 * 3600, NOW - 6 * 3600))
        self.prune()
        self.assertEqual(self.left(), [key(2)])

    def test_an_artifact_linked_recently_is_kept(self):
        self.revision("a" * 40, [1], age=DAY)
        old = self.store / "artifacts" / ("e" * 16 + ".olean")
        source = self.root / "pool-object"
        source.write_bytes(b"x")
        os.utime(source, (time.time() - 3 * DAY, time.time() - 3 * DAY))
        os.link(source, old)  # an old file, linked into the store just now (its ctime is now)
        with contextlib.redirect_stdout(io.StringIO()):
            report = lake_prune.prune(self.state, self.env, now=time.time())
        self.assertEqual(report["artifacts_deleted"], 0)
        self.assertTrue(old.exists())
        self.assertTrue(source.exists())

    def test_the_artifact_phase_resumes_after_a_stop(self):
        self.revision("a" * 40, [1], age=DAY)
        for n in range(2, 6):
            for name in names(outputs(n)):
                path = self.store / "artifacts" / name
                path.write_bytes(b"x")
                os.utime(path, (NOW - DAY, NOW - DAY))
        report = self.prune(TAUCETI_LAKE_PRUNE_PER_PASS="5")
        self.assertEqual(report["artifacts_deleted"], 5)
        self.assertTrue(report["artifacts_pending"])
        cursor = report["artifact_cursor"]
        report = self.prune(TAUCETI_LAKE_PRUNE_PER_PASS="5")
        self.assertEqual(report["artifacts_deleted"], 5)
        self.assertGreater(report["artifact_cursor"], cursor)
        while self.prune(TAUCETI_LAKE_PRUNE_PER_PASS="5").get("incomplete"):
            pass
        self.assertEqual(list((self.store / "artifacts").iterdir()), [])

    def test_redirected_store_directories_are_never_pruned(self):
        self.revision("a" * 40, [1], age=DAY)
        self.mapping(2)
        shared = self.root / "shared"
        for name in ("artifacts", "outputs"):
            real = self.store / name
            moved = shared / name
            moved.parent.mkdir(exist_ok=True)
            real.rename(moved)
            real.symlink_to(moved)
            self.assertIsNone(self.prune())
            real.unlink()
            moved.rename(real)
        # A redirected ancestor of the store counts too.
        cache = self.state / "home/.cache"
        cache.rename(shared / ".cache")
        cache.symlink_to(shared / ".cache")
        self.assertIsNone(self.prune())
        cache.unlink()
        (shared / ".cache").rename(cache)
        self.assertEqual(self.left(), [key(2)])
        self.assertEqual(self.prune()["mappings_deleted"], 1)

    def test_a_slow_revision_walk_stops_for_the_next_round(self):
        self.revision("a" * 40, [1], age=DAY)
        (self.checkout / ".git").mkdir()
        self.mapping(2)
        budget = lake_prune.Budget(10, 10, lambda: True)
        started = time.monotonic()
        with self.assertRaises(lake_prune.Stopped):
            budget.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=60)
        self.assertLess(time.monotonic() - started, 5)

    def test_a_failed_revision_walk_skips_the_pass(self):
        self.revision("a" * 40, [1], age=DAY)
        (self.checkout / ".git").mkdir()
        self.mapping(2)
        with patch.object(cache, "likely_revisions", side_effect=subprocess.TimeoutExpired("git", 1)):
            report = self.prune()
        self.assertIn("revision walk failed", report["skipped"])
        self.assertEqual(self.left(), [key(2)])
        # A HEAD Git cannot walk (here: no repository at all) fails the same way.
        report = self.prune()
        self.assertIn("revision walk failed", report["skipped"])
        self.assertEqual(self.left(), [key(2)])

    def test_a_broken_base_branch_skips_the_pass(self):
        self.revision("a" * 40, [1], age=DAY)
        self.mapping(2)
        repo = self.checkout
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        for args in (
            ["init", "-q", "-b", "main"],
            ["-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "--allow-empty", "-m", "x"],
        ):
            subprocess.run(["git", *args], cwd=repo, check=True, env=env)
        # origin/main names an object the repository lacks: a broken walk, not an absent branch.
        (repo / ".git/refs/remotes/origin").mkdir(parents=True)
        (repo / ".git/refs/remotes/origin/main").write_text("1" * 40 + "\n")
        with patch.dict(os.environ, env):
            report = self.prune()
        self.assertIn("revision walk failed", report["skipped"])
        self.assertEqual(self.left(), [key(2)])
        # An absent base branch is an ordinary miss.
        (repo / ".git/refs/remotes/origin/main").unlink()
        with patch.dict(os.environ, env):
            self.assertNotIn("skipped", self.prune())

    def test_a_tree_parked_while_its_traces_are_read_skips_the_pass(self):
        self.revision("a" * 40, [1], age=DAY)
        self.mapping(2)
        lake = self.checkout / ".lake"
        real = lake_prune.traced

        def traced(lakes, budget):
            found = real(lakes, budget)
            lake.rename(self.checkout / "moved")
            return found

        with patch.object(lake_prune, "traced", traced):
            report = self.prune()
        self.assertIn("moved while their traces were read", report["skipped"])
        self.assertEqual(self.left(), [key(2)])

    def test_a_redirected_package_defers_the_artifacts(self):
        self.revision("a" * 40, [1], age=DAY)
        self.mapping(2)
        elsewhere = self.root / "mathlib-outputs"
        elsewhere.mkdir()
        (self.store / "outputs/mathlib").symlink_to(elsewhere)
        before = sorted(p.name for p in (self.store / "artifacts").iterdir())
        report = self.prune()
        self.assertEqual(report["mappings_deleted"], 1)
        self.assertIn("symbolic link", report["artifacts_deferred"])
        self.assertEqual(sorted(p.name for p in (self.store / "artifacts").iterdir()), before)
        # Deferred artifacts never hold up the mappings, even while an earlier sweep is pending.
        (self.state / lake_prune.STATE).write_text(json.dumps({"artifacts_pending": True}))
        report = self.prune(TAUCETI_LAKE_PRUNE_REST_MIN="0")
        self.assertTrue(report["artifacts_pending"])
        self.assertIn("artifacts_deferred", report)
        self.mapping(3)
        self.assertEqual(self.prune(TAUCETI_LAKE_PRUNE_REST_MIN="0")["mappings_deleted"], 1)
        self.assertEqual(self.left(), [])

    def test_an_unreadable_tree_defers_the_pass(self):
        self.revision("a" * 40, [1], age=DAY)
        self.mapping(2)
        real = os.lstat

        def lstat(path, *a, **k):
            if Path(path) == self.checkout / ".lake":
                raise PermissionError(13, "Permission denied", str(path))
            return real(path, *a, **k)

        with patch.object(lake_prune.os, "lstat", lstat), self.assertRaises(PermissionError):
            self.prune()
        self.assertEqual(self.left(), [key(2)])

    def test_a_skipped_pass_keeps_unfinished_work_scheduled(self):
        self.revision("a" * 40, [1], age=DAY)
        for n in range(2, 5):
            self.mapping(n)
        self.prune(TAUCETI_LAKE_PRUNE_PER_PASS="1")
        self.assertTrue(lake_prune.pending(self.state))

        @contextlib.contextmanager
        def busy(*a, **k):
            yield False

        with patch("tauceti_worker.canonical_store.slot", busy):
            self.assertIn("prunes already running", self.prune()["skipped"])
        self.assertTrue(lake_prune.pending(self.state))

    def test_a_round_already_waiting_stops_before_the_process_scan(self):
        self.revision("a" * 40, [1], age=DAY)
        self.mapping(2)
        with (
            contextlib.redirect_stdout(io.StringIO()),
            patch("tauceti_worker.canonical_store.writers", side_effect=AssertionError("scanned")),
        ):
            report = lake_prune.prune(self.state, self.env, stop=lambda: True, now=NOW)
        self.assertTrue(report["stopped"])
        self.assertEqual(self.left(), [key(2)])

    def test_artifacts_the_mappings_left_no_budget_for_come_next(self):
        self.revision("a" * 40, [1], age=DAY)
        self.mapping(2)
        report = self.prune(TAUCETI_LAKE_PRUNE_PER_PASS="1")
        self.assertEqual(report["mappings_deleted"], 1)
        self.assertTrue(report["artifacts_pending"])
        self.assertTrue(report["incomplete"])
        self.assertTrue(lake_prune.pending(self.state))
        report = self.prune(TAUCETI_LAKE_PRUNE_PER_PASS="10")
        self.assertEqual(report["artifacts_deleted"], 3)
        self.assertFalse(lake_prune.pending(self.state))

    def test_a_round_wanting_the_tree_stops_the_pass(self):
        self.revision("a" * 40, [1], age=DAY)
        for n in range(2, 2 + 2 * lake_prune.CHECK_EVERY):
            (self.outputs / (key(n) + ".json")).write_text("{}")
            os.utime(self.outputs / (key(n) + ".json"), (NOW - 2 * DAY, NOW - 2 * DAY))
        with contextlib.redirect_stdout(io.StringIO()):
            report = lake_prune.prune(self.state, self.env, stop=lambda: True, now=NOW)
        self.assertTrue(report["stopped"])
        self.assertEqual(report["mappings_deleted"], 0)

    def test_never_prunes_without_evidence_or_ownership(self):
        self.mapping(2)
        self.assertEqual(self.prune()["skipped"], "no pool revision index")
        # A pool nobody initialized stays empty: the prune makes no slot files there.
        (self.pool / "owner.json").unlink()
        self.revision("b" * 40, [1], age=DAY)
        self.assertEqual(self.prune()["skipped"], "no pool revision index")
        self.assertFalse((self.pool / "lake-prune").exists())
        (self.pool / "owner.json").write_text(json.dumps(dict(version=1, uid=os.getuid())))
        self.revision("a" * 40, [1], age=DAY)
        marker = self.lib.parent.parent.parent.parent / ".tauceti-round-in-progress"
        marker.touch()
        os.utime(marker, (NOW, NOW))
        self.assertIn("interrupted", self.prune()["skipped"])
        # A day later, a tree nobody went back to no longer holds up the shared store.
        os.utime(marker, (NOW - 2 * DAY, NOW - 2 * DAY))
        self.assertNotIn("skipped", self.prune(TAUCETI_LAKE_PRUNE_PER_PASS="0"))
        os.utime(marker, (NOW, NOW))
        (self.lib.parent.parent.parent.parent / ".tauceti-round-in-progress").unlink()
        self.assertIsNone(self.prune(LAKE_CACHE_DIR=str(self.root / "operator")))
        self.assertIsNone(self.prune(TAUCETI_LAKE_PRUNE="0"))
        self.assertEqual(self.left(), [key(2)])
        self.assertEqual(self.prune()["mappings_deleted"], 1)

    def test_main_and_requested_checkouts_count(self):
        self.revision("a" * 40, [1], age=DAY)
        main, other = self.root / "main" / "TauCeti", self.root / "elsewhere" / "TauCeti"
        for n, checkout in ((2, main), (3, other)):
            (checkout / ".lake/build/lib/lean").mkdir(parents=True)
            (checkout / ".lake/build/lib/lean/M.trace").write_text(json.dumps(dict(depHash=key(n))))
            self.mapping(n)
        self.mapping(4)
        with (
            patch.object(lake_prune, "primary_checkout", lambda state: main),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            lake_prune.prune(self.state, self.env, now=NOW, requested=[str(other)])
        self.assertEqual(self.left(), [key(2), key(3)])

    def test_parked_trees_count_even_without_their_checkout(self):
        self.revision("a" * 40, [1], age=DAY)
        released = self.state / "sources" / "s2" / "checkout"
        parked = background.parked(released) / "build/lib/lean"
        parked.mkdir(parents=True)
        (parked / "P.trace").write_text(json.dumps(dict(depHash=key(2), outputs=outputs(2))))
        self.mapping(2)
        self.mapping(3)
        self.prune()
        self.assertEqual(self.left(), [key(2)])


@unittest.skipUnless(background.supported(), "the between-rounds child is Linux only")
class Child(unittest.TestCase):
    def test_the_child_prunes_before_its_relinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(os.path.realpath(tmp)) / "w1"
            state.mkdir()
            (state / "round.lock").touch()
            rows = {"/nowhere": dict(env={"LAKE_CACHE_DIR": "/s"})}
            (state / background.REQUESTS).write_text(json.dumps(rows))
            calls = []
            with (
                patch.object(
                    lake_prune,
                    "prune",
                    lambda s, env, stop, requested: calls.append(("prune", env["LAKE_CACHE_DIR"], requested)),
                ),
                patch.object(background, "_idle_lake", lambda *a: calls.append(("relink",))),
            ):
                background.main(str(state))
            self.assertEqual(calls, [("prune", "/s", ["/nowhere"]), ("relink",)])
            # After a prune the next round stopped, the relinks go first.
            (state / lake_prune.STATE).write_text(json.dumps({"stopped": True}))
            (state / background.REQUESTS).write_text(json.dumps(rows))
            calls.clear()
            with (
                patch.object(lake_prune, "prune", lambda s, env, stop, requested: calls.append(("prune",))),
                patch.object(background, "_idle_lake", lambda *a: calls.append(("relink",))),
            ):
                background.main(str(state))
            self.assertEqual(calls, [("relink",), ("prune",)])
            # That window took the relinks' turn: even if the round stopped them, the next
            # window prunes first again.
            (state / background.REQUESTS).write_text(json.dumps(rows))
            calls.clear()
            with (
                patch.object(lake_prune, "prune", lambda s, env, stop, requested: calls.append(("prune",))),
                patch.object(background, "_idle_lake", lambda *a: calls.append(("relink",))),
            ):
                background.main(str(state))
            self.assertEqual(calls, [("prune",), ("relink",)])

    def test_unfinished_prune_work_starts_the_child_without_a_relink_request(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(os.path.realpath(tmp)) / "w1"
            state.mkdir()
            (state / "round.lock").touch()
            started = []
            with (
                patch.object(background, "enabled", lambda *a: True),
                patch.object(background.subprocess, "Popen", lambda *a, **k: started.append(a) or "child"),
            ):
                self.assertIsNone(background.start(state))
                (state / lake_prune.STATE).write_text(json.dumps({"incomplete": True}))
                self.assertEqual(background.start(state), "child")
                with patch.dict(os.environ, {"TAUCETI_LAKE_PRUNE": "0"}):
                    self.assertIsNone(background.start(state))
            self.assertEqual(len(started), 1)


if __name__ == "__main__":
    unittest.main()
