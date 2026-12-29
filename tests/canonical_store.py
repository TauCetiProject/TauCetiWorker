"""Canonical build outputs: one inode per host, sha256-checked convergence, and safe eviction."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import errno
import hashlib
import json
import os
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker import cache_storage
from tauceti_worker import canonical_store as canonical
from tauceti_worker import expanded_cache as cache


def lake_hash(data):
    return hashlib.sha256(data).hexdigest()[:16]


def fake_hashes(program, paths, directory):
    return {str(p): lake_hash(Path(p).read_bytes()) for p in paths}


def module(checkout, name, seed, *, setup=True, shared=False):
    """A completed module: trace outputs name each file by its (fake) Lake hash."""
    build = checkout / ".lake/build"
    parts = name.split(".")
    lib = build / "lib/lean" / Path(*parts[:-1]) if len(parts) > 1 else build / "lib/lean"
    ir = build / "ir" / Path(*parts[:-1]) if len(parts) > 1 else build / "ir"
    lib.mkdir(parents=True, exist_ok=True)
    ir.mkdir(parents=True, exist_ok=True)
    stem = parts[-1]
    outputs = {}
    for key, extension, directory in (
        ("o", "olean", lib),
        ("o", "olean.server", lib),
        ("i", "ilean", lib),
        ("rs", "ir.sig", lib),
        ("c", "c", ir),
    ):
        data = (f"{seed}:{extension}" if shared else f"{seed}:{name}:{extension}").encode() * 64
        descriptor = lake_hash(data) + "." + extension
        path = directory / (stem + "." + extension)
        path.unlink(missing_ok=True)  # Like Lake: replace, never write a (possibly shared) inode.
        path.write_bytes(data)
        if key == "o":
            outputs.setdefault("o", []).append(descriptor)
        else:
            outputs[key] = descriptor
    (lib / (stem + ".trace")).write_text(json.dumps(dict(depHash="0" * 16, outputs=outputs, log=[])))
    if setup:
        (ir / (stem + ".setup.json")).write_text("{}" * 1000)
    return outputs


def paths(checkout):
    modules, _ = canonical.outputs(checkout / ".lake/build")
    return [pair for pairs in modules.values() for pair in pairs]


class Canonical(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pool = self.root / "pool"
        # Never let a default root reach the host's real pool or activity store.
        isolation = patch.dict(
            os.environ,
            {
                "TAUCETI_BUILD_CACHE_ROOT": str(self.pool),
                "TAUCETI_ACTIVITY_DIR": str(self.root / "activity"),
                "TAUCETI_SHARED_MATHLIB_ROOT": str(self.root / "mathlib-builds"),
                "HOME": str(self.root / "home"),
                # Toolchains stay readable (elan resolves them from ELAN_HOME, not HOME).
                "ELAN_HOME": os.environ.get("ELAN_HOME") or str(Path(pwd.getpwuid(os.getuid()).pw_dir) / ".elan"),
            },
        )
        isolation.start()
        self.addCleanup(isolation.stop)
        from tauceti_worker import activity

        assert cache.root() == self.pool and activity.root() == self.root / "activity", "unisolated test"
        cache_storage.initialize(self.pool)
        if self._testMethodName.startswith("test_real_lake"):
            return  # The real toolchain computes the Lake hashes.
        for target, value in (("native", lambda *a, **k: Path("helper")), ("hashes", fake_hashes)):
            patcher = patch.object(cache, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def checkout(self, name, *modules, seed="same"):
        checkout = self.root / name
        for mod in modules:
            module(checkout, mod, seed)
        return checkout

    def relink(self, checkout, **kwargs):
        return canonical.relink(checkout, self.root / (checkout.name + "-store"), self.pool, **kwargs)

    def assert_one_inode(self, *checkouts):
        objects = canonical.store(self.pool) / "objects"
        for path, name in paths(checkouts[0]):
            inodes = {(c / path.relative_to(checkouts[0])).stat().st_ino for c in checkouts}
            self.assertEqual(inodes, {(objects / name).stat().st_ino}, path)

    def test_missing_or_empty_build_is_a_no_op(self):
        self.assertEqual(self.relink(self.root / "absent"), {})
        (self.root / "empty/.lake/build").mkdir(parents=True)
        self.assertEqual(self.relink(self.root / "empty"), {})
        self.assertFalse((self.pool / canonical.NAMESPACE).exists())

    def test_concurrent_identical_outputs_converge_on_one_inode(self):
        modules = [f"TauCeti.M{i}" for i in range(20)]
        checkouts = [self.checkout(f"w{n}", *modules) for n in range(4)]
        self.assertNotEqual(
            (checkouts[0] / ".lake/build/lib/lean/TauCeti/M0.olean").stat().st_ino,
            (checkouts[1] / ".lake/build/lib/lean/TauCeti/M0.olean").stat().st_ino,
        )
        barrier = threading.Barrier(len(checkouts))
        errors = []

        def run(checkout):
            try:
                barrier.wait()
                self.relink(checkout)
            except Exception as error:  # noqa: BLE001 - reported by the assertion below
                errors.append(error)

        threads = [threading.Thread(target=run, args=(c,)) for c in checkouts]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assert_one_inode(*checkouts)
        meta = json.loads(next((canonical.store(self.pool) / "meta").rglob("*.json")).read_text())
        self.assertEqual(meta["provenance"], "local")
        self.assertEqual(len(meta["sha256"]), 64)

    def test_losing_publisher_converges_on_the_winner(self):
        first = self.checkout("first", "TauCeti.A")
        second = self.checkout("second", "TauCeti.A")
        objects = canonical.store(self.pool) / "objects"
        real_link = os.link
        raced = []

        def concurrent_winner(source, target, **kwargs):
            target = Path(target)
            if target.parent == objects and not raced:
                raced.append(target)
                real_link(first / Path(source).relative_to(second), target)  # the other worker won
            return real_link(source, target, **kwargs)

        with patch.object(canonical.os, "link", concurrent_winner):
            report = self.relink(second)
        self.assertTrue(raced)
        self.assertGreaterEqual(report.get("relinked", 0), 1)
        winner = objects / raced[0].name
        path = next(p for p, n in paths(second) if n == raced[0].name)
        self.assertEqual(path.stat().st_ino, winner.stat().st_ino)
        self.assertEqual(winner.stat().st_ino, (first / path.relative_to(second)).stat().st_ino)

    def test_stale_bytes_beside_an_old_trace_are_rebuilt_not_shared(self):
        good = self.checkout("good", "TauCeti.A", "TauCeti.B")
        self.relink(good)
        bad = self.checkout("bad", "TauCeti.A", "TauCeti.B")
        # An interrupted rebuild: Lake wrote new bytes, then died before replacing the old trace.
        target = bad / ".lake/build/lib/lean/TauCeti/A.olean"
        target.write_bytes(bytes(reversed(target.read_bytes())))
        report = self.relink(bad)
        self.assertEqual(report["invalidated_outputs"], 1)
        lib = bad / ".lake/build/lib/lean/TauCeti"
        self.assertTrue((lib / "A.trace").exists())  # Kept: siblings stay listed.
        self.assertFalse(target.exists())
        # Verified siblings are never deleted; they converge like any other output.
        self.assertEqual((lib / "A.ilean").stat().st_ino, (good / ".lake/build/lib/lean/TauCeti/A.ilean").stat().st_ino)
        # The canonical object is untouched and the other module still converged.
        objects = canonical.store(self.pool) / "objects"
        name = next(n for p, n in paths(good) if p.name == "A.olean")
        self.assertEqual((objects / name).read_bytes(), (good / ".lake/build/lib/lean/TauCeti/A.olean").read_bytes())
        self.assertEqual((lib / "B.olean").stat().st_ino, (good / ".lake/build/lib/lean/TauCeti/B.olean").stat().st_ino)
        # The next round rebuilds the module (here: rewrites it) and relinks it normally.
        module(bad, "TauCeti.A", "same")
        report = self.relink(bad)
        self.assertNotIn("invalidated_outputs", report)
        self.assert_one_inode(good, bad)

    def test_corrupted_canonical_object_is_evicted_and_republished(self):
        good = self.checkout("good", "TauCeti.A")
        self.relink(good)
        objects = canonical.store(self.pool) / "objects"
        name = next(n for p, n in paths(good) if p.name == "A.olean")
        # Someone wrote the shared inode in place: every link now sees the bad bytes.
        os.chmod(objects / name, 0o644)
        (objects / name).write_bytes(b"x" * (objects / name).stat().st_size)
        fresh = self.checkout("fresh", "TauCeti.A")
        report = self.relink(fresh)
        self.assertEqual(report["integrity_failures"], [name])
        olean = fresh / ".lake/build/lib/lean/TauCeti/A.olean"
        self.assertEqual((objects / name).stat().st_ino, olean.stat().st_ino)
        self.assertEqual(lake_hash(olean.read_bytes()), name.split(".")[0])
        # The checkout still linking the corrupt inode is invalidated at its next relink.
        report = self.relink(good)
        self.assertEqual(report["invalidated_outputs"], 1)
        self.assertTrue((good / ".lake/build/lib/lean/TauCeti/A.trace").exists())  # Kept: siblings stay listed.

    def test_warm_in_place_corruption_is_noticed_by_the_fingerprint(self):
        checkout = self.checkout("w", "TauCeti.A")
        self.relink(checkout)
        objects = canonical.store(self.pool) / "objects"
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        self.assertEqual(olean.stat().st_ino, (objects / name).stat().st_ino)
        os.chmod(olean, 0o644)
        olean.write_bytes(b"x" * olean.stat().st_size)  # Writes the shared inode through the checkout.
        os.utime(olean, (time.time() - 60,) * 2)
        report = self.relink(checkout)
        self.assertEqual(report["integrity_failures"], [name])
        self.assertEqual(report["invalidated_outputs"], 1)
        self.assertFalse((objects / name).exists())
        self.assertFalse(olean.exists())

    def test_unverifiable_outputs_are_removed_not_kept_private(self):
        checkout = self.checkout("w", "TauCeti.A")
        target = checkout / ".lake/build/lib/lean/TauCeti/A.ilean"
        target.write_bytes(b"not what the trace hashed")
        name = next(n for p, n in paths(checkout) if p == target)
        report = self.relink(checkout)
        self.assertEqual(report["invalidated_outputs"], 1)
        self.assertFalse((canonical.store(self.pool) / "objects" / name).exists())
        self.assertFalse(target.exists())
        self.assertTrue((checkout / ".lake/build/lib/lean/TauCeti/A.trace").exists())  # Kept: siblings stay listed.

    def test_busy_or_changed_stale_files_are_never_deleted(self):
        good = self.checkout("good", "TauCeti.A")
        self.relink(good)
        for case in ("open", "changed"):
            bad = self.checkout("bad-" + case, "TauCeti.A")
            target = bad / ".lake/build/lib/lean/TauCeti/A.olean"
            target.write_bytes(bytes(reversed(target.read_bytes())))
            if case == "open":
                stream = open(target, "r+b")
                self.addCleanup(stream.close)
            else:
                os.utime(target, (time.time() + 3600,) * 2)
            report = self.relink(bad)
            self.assertNotIn("invalidated_outputs", report, case)
            self.assertTrue(target.exists() and (target.parent / "A.trace").exists(), case)
            self.assertGreaterEqual(report["deferred_busy"], 1, case)

    def test_damaged_pool_copy_never_deletes_a_verified_checkout_output(self):
        objects = canonical.store(self.pool) / "objects"
        (self.pool / "artifacts").mkdir()
        # Pool damaged, checkout good: quarantine the pool copy, publish the checkout's.
        good = self.checkout("good", "TauCeti.A")
        olean, name = next((p, n) for p, n in paths(good) if p.name == "A.olean")
        (self.pool / "artifacts" / name).write_bytes(b"damaged pool copy")
        report = self.relink(good)
        self.assertEqual(report["pool_quarantined"], 1)
        self.assertEqual((objects / name).stat().st_ino, olean.stat().st_ino)
        self.assertNotIn("invalidated_outputs", report)
        # Pool good, checkout damaged: adopt the pool copy, remove only the damaged file.
        other = self.checkout("other", "TauCeti.B", seed="b")
        b_olean, b_name = next((p, n) for p, n in paths(other) if p.name == "B.olean")
        shutil.copyfile(b_olean, self.pool / "artifacts" / b_name)
        b_olean.write_bytes(b"damaged checkout copy")
        report = self.relink(other)
        self.assertEqual(report["published_ci"], 1)
        self.assertEqual(report["invalidated_outputs"], 1)
        self.assertFalse(b_olean.exists())
        self.assertTrue((b_olean.parent / "B.ilean").exists())
        # Neither verifies: leave both and count it.
        third = self.checkout("third", "TauCeti.C", seed="c")
        c_olean, c_name = next((p, n) for p, n in paths(third) if p.name == "C.olean")
        c_olean.write_bytes(b"damaged checkout copy")
        (self.pool / "artifacts" / c_name).write_bytes(b"damaged pool copy")
        report = self.relink(third)
        self.assertEqual(report["unverifiable"], 1)
        self.assertTrue(c_olean.exists() and (self.pool / "artifacts" / c_name).exists())
        self.assertFalse((objects / c_name).exists())

    def test_limited_passes_make_strict_progress_to_zero(self):
        modules = [f"TauCeti.M{i}" for i in range(12)]
        checkout = self.checkout("w", *modules)
        objects = canonical.store(self.pool) / "objects"

        def unshared():
            return sum(1 for p, n in paths(checkout) if not (objects / n).exists())

        remaining = [unshared()]
        for _ in range(20):
            report = self.relink(checkout, limit=7)
            remaining.append(unshared())
            if not report.get("incomplete"):
                break
        self.assertEqual(remaining[-1], 0)
        self.assertTrue(all(a > b for a, b in zip(remaining, remaining[1:], strict=False)), remaining)
        self.assertGreater(len(remaining), 3)  # It really took several bounded passes.
        self.assertEqual(report["setup_removed"], 12)

    def test_two_names_on_one_inode_are_judged_separately(self):
        checkout = self.checkout("w", "TauCeti.X", "TauCeti.Y")
        lib = checkout / ".lake/build/lib/lean/TauCeti"
        good, name = next((p, n) for p, n in paths(checkout) if p.name == "X.olean")
        stale = lib / "Y.olean"
        stale.unlink()
        os.link(good, stale)  # Y's trace still names its own (now wrong) hash.
        report = self.relink(checkout)
        objects = canonical.store(self.pool) / "objects"
        self.assertTrue(good.exists())
        self.assertEqual((objects / name).stat().st_ino, good.stat().st_ino)
        self.assertFalse(stale.exists())
        self.assertEqual(report["invalidated_outputs"], 1)

    def test_busy_pool_files_are_never_adopted_quarantined_or_evicted(self):
        objects = canonical.store(self.pool) / "objects"
        (self.pool / "artifacts").mkdir()
        # Adoption: a verified pool copy someone holds open for writing.
        first = self.checkout("first", "TauCeti.A")
        olean, name = next((p, n) for p, n in paths(first) if p.name == "A.olean")
        pool_copy = self.pool / "artifacts" / name
        shutil.copyfile(olean, pool_copy)
        held = open(pool_copy, "r+b")
        self.addCleanup(held.close)
        report = self.relink(first)
        self.assertNotIn("published_ci", report)
        self.assertNotEqual(
            (objects / name).stat().st_ino if (objects / name).exists() else None, pool_copy.stat().st_ino
        )
        self.assertGreaterEqual(report["deferred_busy"], 1)
        # Quarantine: a damaged pool copy held open stays where it is.
        second = self.checkout("second", "TauCeti.B", seed="b")
        b_name = next(n for p, n in paths(second) if p.name == "B.olean")
        damaged = self.pool / "artifacts" / b_name
        damaged.write_bytes(b"damaged")
        held_damaged = open(damaged, "r+b")
        self.addCleanup(held_damaged.close)
        report = self.relink(second)
        self.assertTrue(damaged.exists())
        self.assertNotIn("pool_quarantined", report)
        # Eviction: a corrupt canonical object held open is neither evicted nor re-recorded.
        third = self.checkout("third", "TauCeti.C", seed="c")
        self.relink(third)
        c_olean, c_name = next((p, n) for p, n in paths(third) if p.name == "C.olean")
        os.chmod(c_olean, 0o644)
        writer = open(c_olean, "r+b")
        self.addCleanup(writer.close)
        writer.write(b"x")
        writer.flush()
        os.utime(c_olean, (time.time() - 60,) * 2)
        before = canonical.sidecar(canonical.store(self.pool), c_name).read_text()
        report = self.relink(third)
        self.assertNotIn("integrity_failures", report)
        self.assertTrue((objects / c_name).exists())
        self.assertEqual(canonical.sidecar(canonical.store(self.pool), c_name).read_text(), before)

    def test_many_copies_of_one_name_make_progress_under_a_limit(self):
        modules = [f"TauCeti.M{i}" for i in range(40)]
        checkout = self.root / "w"
        for mod in modules:
            module(checkout, mod, "same", shared=True)
        objects = canonical.store(self.pool) / "objects"
        self.assertEqual(len({n for _, n in paths(checkout)}), 5)  # 40 copies of each of 5 names

        def unshared():
            return sum(
                1
                for p, n in paths(checkout)
                if not (objects / n).exists() or p.stat().st_ino != (objects / n).stat().st_ino
            )

        def slow(program, paths, directory):
            time.sleep(0.01 * len(paths))  # Hashing dominates, as on a cold host.
            return fake_hashes(program, paths, directory)

        # The pass's `/proc` scans cost time in proportion to the host's processes (seconds on a
        # busy many-core host), and the open-for-writing one is inside the budget: left real, it
        # spends every pass's 0.2s, so each pass converges only its guaranteed first file. No
        # output here is open, so an empty scan is the truth, and only the hashing is slow.
        remaining = [unshared()]
        # Every pass gets a grace period for its first file, so one pass per file suffices unless a
        # single file stalls for the whole grace.
        for _ in range(remaining[0]):
            with (
                patch.object(cache, "hashes", slow),
                patch.object(canonical, "open_for_writing", set),
                patch.object(canonical, "writers", lambda checkout: []),
            ):
                report = self.relink(checkout, budget=0.2)
            remaining.append(unshared())
            if not report.get("incomplete"):
                break
        # The budget binds: a pass converges at most one batch, since its reserve outlasts 0.2s.
        self.assertGreaterEqual(remaining[1], remaining[0] - canonical.BATCH, remaining)
        self.assertEqual(remaining[-1], 0)
        self.assertTrue(all(a > b for a, b in zip(remaining, remaining[1:], strict=False)), remaining)

    def test_an_invalidated_output_leaves_its_siblings_listed_for_the_next_pass(self):
        checkout = self.checkout("w", "TauCeti.A")
        found = sorted(paths(checkout), key=lambda pair: pair[1])
        first_path = found[0][0]
        first_path.write_bytes(b"interrupted")
        report = self.relink(checkout, limit=1)
        self.assertEqual(report["invalidated_outputs"], 1)
        self.assertEqual(report["remaining"], len(found) - 1)
        report = self.relink(checkout)
        self.assertEqual(report["outputs"], len(found))
        self.assertEqual(report["published_local"], len(found) - 1)
        self.assertNotIn("incomplete", report)

    def test_reconcile_never_spreads_or_records_a_writable_inode(self):
        checkout = self.checkout("w", "TauCeti.A")
        self.relink(checkout)
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        alias = self.pool / "artifacts" / name
        alias.parent.mkdir(parents=True)
        shutil.copyfile(olean, alias)
        directory = canonical.store(self.pool)
        canonical.sidecar(directory, name).unlink()
        for target in (olean, alias):  # Either side held open for writing blocks it.
            os.chmod(target, 0o644)
            held = open(target, "r+b")
            try:
                self.assertFalse(canonical.reconcile(self.pool, name, alias))
            finally:
                held.close()
            self.assertNotEqual(alias.stat().st_ino, olean.stat().st_ino)
            self.assertFalse(canonical.sidecar(directory, name).exists())  # Not healed while writable.
        self.assertTrue(canonical.reconcile(self.pool, name, alias))
        self.assertEqual(alias.stat().st_ino, olean.stat().st_ino)

    def test_corrupt_shared_inode_also_loses_its_private_store_alias(self):
        checkout = self.checkout("w", "TauCeti.A")
        store = self.root / "w-store"
        (store / "artifacts").mkdir(parents=True)
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        os.link(olean, store / "artifacts" / name)  # As Lake's saveArtifact does.
        canonical.relink(checkout, store, self.pool, sweep_private=True)
        objects = canonical.store(self.pool) / "objects"
        self.assertEqual((store / "artifacts" / name).stat().st_ino, (objects / name).stat().st_ino)
        os.chmod(olean, 0o644)
        olean.write_bytes(b"x" * olean.stat().st_size)  # Corrupts all three names at once.
        os.utime(olean, (time.time() - 60,) * 2)
        report = canonical.relink(checkout, store, self.pool, sweep_private=True)
        self.assertEqual(report["integrity_failures"], [name])
        self.assertFalse((objects / name).exists())
        self.assertFalse(olean.exists())
        self.assertFalse((store / "artifacts" / name).exists())  # Lake cannot restore the bad bytes.
        self.assertTrue((olean.parent / "A.trace").exists())

    def test_sweep_protects_objects_held_open(self):
        from tauceti_worker import retention

        checkout = self.checkout("w", "TauCeti.A")
        self.relink(checkout)
        objects = canonical.store(self.pool) / "objects"
        name = paths(checkout)[0][1]
        shutil.rmtree(checkout)
        for lease in (canonical.store(self.pool) / "uses").glob("*"):
            lease.unlink()
        info = (objects / name).stat()

        def sweep(opened):
            canonical.sweep(
                self.pool, retention.fresh_report(time.time()), lifetime=1, remove=retention.remove, opened=opened
            )

        sweep({(info.st_dev, info.st_ino)})
        self.assertTrue((objects / name).exists())
        self.assertTrue(canonical.sidecar(canonical.store(self.pool), name).exists())
        sweep(set())
        self.assertFalse((objects / name).exists())

    def test_sweep_stops_at_its_deadline(self):
        from tauceti_worker import retention

        checkout = self.checkout("w", "TauCeti.A")
        self.relink(checkout)
        objects = canonical.store(self.pool) / "objects"
        name = paths(checkout)[0][1]
        shutil.rmtree(checkout)
        for lease in (canonical.store(self.pool) / "uses").glob("*"):
            lease.unlink()
        report = retention.fresh_report(time.time())
        freed = canonical.sweep(self.pool, report, lifetime=1, remove=retention.remove, deadline=time.monotonic() - 1)
        self.assertEqual(freed, 0)
        self.assertEqual(report["deferred"], ["canonical-objects"])
        self.assertTrue((objects / name).exists())

    def test_hashing_that_outlasts_the_grace_still_makes_progress(self):
        modules = [f"TauCeti.M{i}" for i in range(8)]
        checkout = self.checkout("w", *modules)
        objects = canonical.store(self.pool) / "objects"

        def slow(program, paths, directory):
            time.sleep(0.3)  # Each helper call outlasts the whole grace window.
            return fake_hashes(program, paths, directory)

        def unshared():
            return sum(1 for p, n in paths(checkout) if not (objects / n).exists())

        remaining = [unshared()]
        with patch.object(canonical, "GRACE", 0.2), patch.object(cache, "hashes", slow):
            for _ in range(40):
                report = self.relink(checkout, budget=0)
                remaining.append(unshared())
                if not report.get("incomplete"):
                    break
        self.assertEqual(remaining[-1], 0)
        self.assertTrue(all(a > b for a, b in zip(remaining, remaining[1:], strict=False)), remaining)

    def entry_for(self, checkout, key="e" * 16):
        """A pool entry whose payload names link the checkout's files, as expansion leaves them."""
        entry = self.pool / "entries" / key
        entry.mkdir(parents=True)
        trace = next((checkout / ".lake/build/lib/lean").rglob("*.trace"))
        for path, name in paths(checkout):
            if path.exists():
                os.link(path, entry / name)
        cache.atomic_json(entry / "entry.json", dict(data=json.loads(trace.read_text())["outputs"]))
        return entry

    def test_hydration_never_links_a_writable_payload(self):
        checkout = self.checkout("w", "TauCeti.A")
        entry = self.entry_for(checkout)
        name = paths(checkout)[0][1]
        os.chmod(entry / name, 0o644)
        held = open(entry / name, "r+b")
        self.addCleanup(held.close)
        private = self.root / "other-store"
        with self.assertRaises(cache.LinkDeferred):
            cache.hydrate(entry, private, "d" * 16)
        self.assertFalse((private / "outputs").exists())  # No mapping names unlinked artifacts.
        self.assertFalse((private / "artifacts" / name).exists())
        held.close()
        cache.hydrate(entry, private, "d" * 16)
        self.assertTrue((private / "outputs/TauCeti" / ("d" * 16 + ".json")).exists())

    def test_hydration_rescans_before_deferring_a_payload_written_earlier(self):
        """A scan taken while another round was still writing this entry's payload is stale."""
        checkout = self.checkout("w", "TauCeti.A")
        entry = self.entry_for(checkout)
        name = paths(checkout)[0][1]
        info = (entry / name).lstat()
        report = {}
        stale = canonical.Guard(writable={(info.st_dev, info.st_ino), (None, info.st_ino)}, report=report)
        private = self.root / "other-store"
        cache.hydrate(entry, private, "d" * 16, guard=stale)
        self.assertEqual((private / "artifacts" / name).stat().st_ino, info.st_ino)
        self.assertEqual(report.get("deferred_busy"), 1)  # The stale scan refused once.
        # A payload still open for writing is refused by the fresh scan too.
        other = self.root / "third-store"
        os.chmod(entry / name, 0o644)
        held = open(entry / name, "r+b")
        self.addCleanup(held.close)
        with self.assertRaises(cache.LinkDeferred):
            cache.hydrate(entry, other, "d" * 16, guard=canonical.Guard())
        self.assertFalse((other / "artifacts" / name).exists())

    def test_a_link_source_that_changed_is_refused_even_after_a_rescan(self):
        """The retry after a stale scan still compares against the first inspection."""

        class Editing(canonical.Guard):
            def link(self, source, before, target, **options):
                if not edited:
                    edited.append(1)
                    source.write_bytes(b"rewritten after inspection")
                return super().link(source, before, target, **options)

        source = self.root / "payload.c"
        for stale in (True, False):
            edited = []
            source.write_bytes(b"payload")
            info = source.lstat()
            writable = {(info.st_dev, info.st_ino)} if stale else set()
            guard = Editing(writable=writable)
            target = self.root / f"linked-{stale}" / "payload.c"
            with self.assertRaises(cache.LinkDeferred):
                cache.link(source, target, guard)
            self.assertFalse(target.exists())
            # Only a busy refusal rescans; a changed source is refused on the old scan.
            self.assertEqual(guard._writable is not writable, stale)

    def expander(self, checkout):
        """`(expand, archive)`: `expand()` runs one CI expansion of an archive of `checkout`'s build."""
        payload = b"archive of " + checkout.name.encode()
        archive = lake_hash(payload) + ".ltar"
        download = self.root / "download"
        (download / "artifacts").mkdir(parents=True)
        (download / "artifacts" / archive).write_bytes(payload)
        cache.atomic_json(download / "outputs/TauCeti" / ("d" * 16 + ".json"), dict(data=archive))
        build = checkout / ".lake/build"

        def run(args, *, input, **kwargs):  # leantar: fresh inodes of the archived outputs
            for job in json.loads(input):
                shutil.copytree(build / "lib/lean", job["base"][0], dirs_exist_ok=True)
                shutil.copytree(build / "ir", job["base"][1], dirs_exist_ok=True)

        tools = SimpleNamespace(check_output=lambda *a, **k: str(self.root / "toolchain"), run=run)

        def expand():
            report = dict(hits=0, expanded=0)
            with patch.object(cache, "subprocess", tools):
                cache.expand(download, self.root / "private", self.root, {}, self.pool, report)
            return report["hits"], report["expanded"]

        return expand, archive

    def test_restored_outputs_beside_a_stale_trace_are_removed_not_rejected(self):
        # CI's and a local build of one Lake input differ only in `.olean.private`.
        builds = {}
        for seed in ("ci", "w"):
            checkout = self.checkout(seed, "TauCeti.A", seed="same")
            lib = checkout / ".lake/build/lib/lean/TauCeti"
            data = seed.encode() * 64
            (lib / "A.olean.private").write_bytes(data)
            trace = json.loads((lib / "A.trace").read_text())
            trace["outputs"]["o"].append(lake_hash(data) + ".olean.private")
            (lib / "A.trace").write_text(json.dumps(trace))
            builds[seed] = checkout
        checkout = builds["w"]
        self.relink(checkout)  # The local build was published first.
        expand, _ = self.expander(builds["ci"])
        self.assertEqual(expand(), (0, 1))
        # Lake restores CI's outputs from the hydrated store but keeps the stale local trace.
        private = self.root / "private"
        for (path, _), (_, theirs) in zip(paths(checkout), paths(builds["ci"]), strict=True):
            path.unlink()
            os.link(private / "artifacts" / theirs, path)
        report = canonical.relink(checkout, private, self.pool)  # the round-end relink
        self.assertEqual(report["invalidated_outputs"], 1)
        self.assertFalse((checkout / ".lake/build/lib/lean/TauCeti/A.olean.private").exists())  # Lake rebuilds A.
        self.assertEqual(canonical.rejected(self.pool), set())
        self.assertEqual(expand(), (1, 0))  # The next round hydrates CI's entry.
        self.assertEqual(canonical.rejected(self.pool), set())

    def test_rejected_bytes_are_never_rehydrated_or_kept_privately(self):
        checkout = self.checkout("w", "TauCeti.A")
        self.relink(checkout)
        entry = self.entry_for(checkout)
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        os.chmod(olean, 0o644)
        olean.write_bytes(b"x" * olean.stat().st_size)  # Corrupts the object and the entry alias.
        os.utime(olean, (time.time() - 60,) * 2)
        bad = (entry / name).lstat()
        report = self.relink(checkout)
        self.assertEqual(report["integrity_failures"], [name])
        self.assertIn(canonical.fingerprint(bad), canonical.rejected(self.pool))
        private = self.root / "w-store"
        with self.assertRaisesRegex(ValueError, "rejected"):  # Expansion then re-expands the entry.
            cache.hydrate(entry, private, "d" * 16)
        self.assertFalse((private / "artifacts" / name).exists())
        # A later pass (fresh `suspect` set) still removes a private alias of the rejected bytes.
        (private / "artifacts").mkdir(parents=True, exist_ok=True)
        os.link(entry / name, private / "artifacts" / name)
        report = canonical.relink(checkout, private, self.pool, sweep_private=True)
        self.assertEqual(report["stale_store_files"], 1)
        self.assertFalse((private / "artifacts" / name).exists())

    def rejected_pool_alias(self):
        """A pool whose `artifacts/` alias, canonical object and entry share one rejected inode.

        The bytes are even correct, so only the rejection keeps them from being adopted. Returns
        `(expand, name, bad)`, where `expand()` runs one CI expansion of the module's archive.
        """
        checkout = self.checkout("w", "TauCeti.A")
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        expand, archive = self.expander(checkout)
        shared = self.pool / "artifacts" / name
        shared.parent.mkdir(parents=True)
        shutil.copyfile(olean, shared)
        directory = canonical.store(self.pool)
        (directory / "objects").mkdir(parents=True, exist_ok=True)
        os.link(shared, directory / "objects" / name)
        canonical.record(directory, name, *canonical.digest(shared), "test")
        bad = shared.lstat()
        canonical.reject(self.pool, bad)
        entry = self.pool / "entries" / archive[:-5]
        entry.mkdir(parents=True)
        outputs = json.loads((checkout / ".lake/build/lib/lean/TauCeti/A.trace").read_text())["outputs"]
        for path, descriptor in paths(checkout):
            if descriptor == name:
                os.link(shared, entry / descriptor)
            else:
                shutil.copyfile(path, entry / descriptor)
        os.link(self.root / "download/artifacts" / archive, entry / archive)
        cache.atomic_json(entry / "entry.json", dict(data=dict(outputs, l=archive)))
        return expand, name, bad

    def assert_fresh_publication(self, name, bad):
        entry = next((self.pool / "entries").iterdir()) / name
        fresh = entry.lstat()
        self.assertNotEqual(fresh.st_ino, bad.st_ino)
        self.assertEqual(stat.S_IMODE(fresh.st_mode), 0o444)
        self.assertEqual((self.root / "private/artifacts" / name).lstat().st_ino, fresh.st_ino)
        # The rejected pool names linger, but no entry or store adopts them.
        self.assertEqual((self.pool / "artifacts" / name).lstat().st_ino, bad.st_ino)
        self.assertEqual((canonical.store(self.pool) / "objects" / name).lstat().st_ino, bad.st_ino)

    def test_reexpansion_never_adopts_a_rejected_shared_alias_or_canonical_object(self):
        expand, name, bad = self.rejected_pool_alias()
        self.assertEqual(expand(), (0, 1))
        self.assertEqual(expand(), (1, 0))  # The next round simply hydrates.
        self.assert_fresh_publication(name, bad)

    def test_reexpansion_publishes_read_only_bytes_beside_a_busy_rejected_alias(self):
        expand, name, bad = self.rejected_pool_alias()
        shared = self.pool / "artifacts" / name
        os.chmod(shared, 0o644)
        with open(shared, "r+b"):  # Busy as well as rejected.
            self.assertEqual(expand(), (0, 1))
            self.assertEqual(expand(), (1, 0))
        self.assert_fresh_publication(name, bad)

    def test_private_alias_is_dropped_only_while_it_is_the_rejected_snapshot(self):
        checkout = self.checkout("w", "TauCeti.A")
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        private = self.root / "w-store/artifacts"
        private.mkdir(parents=True)
        os.link(olean, private / name)
        snapshot = olean.lstat()
        # Repaired in place after verification: same inode, new bytes and mtime.
        os.chmod(olean, 0o644)
        olean.write_bytes(olean.read_bytes())
        os.utime(olean, ns=(snapshot.st_mtime_ns + 10**9,) * 2)
        work = canonical.Pass(
            checkout,
            self.pool,
            private.parent,
            dict(os.environ),
            {},
            deadline=time.monotonic() + 30,
            not_after=time.time() + 60,
        )
        work.drop_private_alias(name, snapshot)
        self.assertTrue((private / name).exists())
        # Still exactly the rejected snapshot: dropped.
        work.drop_private_alias(name, (private / name).lstat())
        self.assertFalse((private / name).exists())

    def test_a_file_whose_sha256_never_fits_does_not_pin_later_work(self):
        good = self.checkout("good", *[f"TauCeti.M{i}" for i in range(6)])
        self.relink(good)  # Canonical objects exist, so convergence needs sha256.
        checkout = self.checkout("w", *[f"TauCeti.M{i}" for i in range(6)])
        objects = canonical.store(self.pool) / "objects"
        stuck = sorted(paths(checkout), key=lambda pair: pair[1])[0][0]
        real_digest = canonical.digest

        def slow(path, deadline=None):
            if Path(path) == stuck and deadline is not None:
                raise TimeoutError("hashing reached the relink deadline")  # Always too slow.
            return real_digest(path, deadline)

        def unshared():
            return sum(1 for p, n in paths(checkout) if p.stat().st_ino != (objects / n).stat().st_ino)

        remaining = [unshared()]
        with patch.object(canonical, "digest", slow):
            for _ in range(40):
                report = self.relink(checkout, budget=0)
                remaining.append(unshared())
                if remaining[-1] == 1:
                    break
        self.assertEqual(remaining[-1], 1)  # Everything but the stuck file converged.
        self.assertTrue(all(a > b for a, b in zip(remaining, remaining[1:], strict=False)), remaining)
        self.assertGreaterEqual(report.get("deferred_slow", 0), 1)
        cursor = next((canonical.store(self.pool) / "cursors").glob("*.json"))
        self.assertIn(str(stuck), json.loads(cursor.read_text())["slow"])

    def test_a_deferred_last_file_leaves_the_pass_incomplete(self):
        checkout = self.checkout("w", "TauCeti.A")
        objects = canonical.store(self.pool) / "objects"
        held, held_name = max(paths(checkout), key=lambda pair: (pair[1], str(pair[0])))
        setup = checkout / ".lake/build/ir/TauCeti/A.setup.json"

        def unknown(program, paths, directory):
            return {k: v for k, v in fake_hashes(program, paths, directory).items() if k != str(held)}

        with patch.object(cache, "hashes", unknown):
            first = self.relink(checkout)
        self.assertTrue(first.get("incomplete"), first)
        self.assertFalse((objects / held_name).exists())
        self.assertTrue(setup.exists())
        second = self.relink(checkout)
        self.assertNotIn("incomplete", second)
        self.assertEqual(held.stat().st_ino, (objects / held_name).stat().st_ino)
        self.assertFalse(setup.exists())

    def test_every_exhausted_slow_file_lets_a_pass_complete(self):
        good = self.checkout("good", "TauCeti.A")
        self.relink(good)  # Canonical objects exist, so convergence needs sha256.
        checkout = self.checkout("w", "TauCeti.A")
        stuck = {str(p) for p, _ in sorted(paths(checkout), key=lambda pair: pair[1])[:2]}
        real_digest = canonical.digest

        def slow(path, deadline=None):
            if str(path) in stuck and deadline is not None:
                raise TimeoutError("hashing reached the relink deadline")  # Always too slow.
            return real_digest(path, deadline)

        with patch.object(canonical, "digest", slow):
            reports = [self.relink(checkout) for _ in range(5)]
        # One long retry per pass: each stuck file gets one before the passes complete.
        self.assertEqual([bool(r.get("incomplete")) for r in reports], [True, True, False, False, False], reports)
        self.assertEqual(reports[-1]["deferred_slow"], 2)
        cursor = next((canonical.store(self.pool) / "cursors").glob("*.json"))
        self.assertEqual(set(json.loads(cursor.read_text())["exhausted"]), stuck)

    def test_a_rebuilt_output_does_not_inherit_an_exhausted_retry(self):
        good = self.checkout("good", "TauCeti.A")
        self.relink(good)
        checkout = self.checkout("w", "TauCeti.A")
        objects = canonical.store(self.pool) / "objects"
        # Relinking orders work by name: the first exhausted file is the one a long retry goes back to.
        (first, _), (rebuilt, rebuilt_name) = sorted(paths(checkout), key=lambda pair: (pair[1], str(pair[0])))[:2]
        real_digest = canonical.digest
        needs = {first: None, rebuilt: None}  # Seconds of allowance; None never fits.

        def slow(path, deadline=None):
            if Path(path) in needs and deadline is not None:
                if needs[Path(path)] is None:
                    raise TimeoutError("hashing reached the relink deadline")
                finish = time.monotonic() + needs[Path(path)]
                while time.monotonic() < finish:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("hashing reached the relink deadline")
                    time.sleep(0.01)
            return real_digest(path, deadline)

        cursor = canonical.store(self.pool) / "cursors"
        with patch.object(canonical, "GRACE", 0.2), patch.object(canonical, "digest", slow):
            for _ in range(40):
                if not self.relink(checkout, budget=0).get("incomplete"):
                    break
            exhausted = json.loads(next(cursor.glob("*.json")).read_text())["exhausted"]
            self.assertEqual(set(exhausted), {str(first), str(rebuilt)})
            data = rebuilt.read_bytes()
            rebuilt.unlink()  # Like Lake: a new inode, which now fits only a long retry.
            rebuilt.write_bytes(data)
            os.chmod(rebuilt, 0o444)
            needs[rebuilt] = 0.4  # Longer than GRACE, shorter than 3 * GRACE.
            report = self.relink(checkout, budget=0)
        self.assertEqual(rebuilt.stat().st_ino, (objects / rebuilt_name).stat().st_ino, report)

    def test_a_suspect_private_alias_with_an_unknown_verdict_stays_pending(self):
        checkout = self.checkout("w", "TauCeti.A")
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        olean.write_bytes(b"x" * olean.stat().st_size)  # Fails its Lake hash: the name turns suspect.
        store = self.root / "w-store"
        (store / "artifacts").mkdir(parents=True)
        alias = store / "artifacts" / name
        shutil.copyfile(olean, alias)  # The same bad bytes in Lake's private store.

        def unknown(program, paths, directory):
            return {k: v for k, v in fake_hashes(program, paths, directory).items() if k != str(alias)}

        with patch.object(cache, "hashes", unknown):
            first = canonical.relink(checkout, store, self.pool, sweep_private=True)
        self.assertTrue(first.get("incomplete"), first)
        self.assertTrue(alias.exists())
        second = canonical.relink(checkout, store, self.pool, sweep_private=True)
        self.assertFalse(alias.exists(), second)

    def test_a_busy_private_alias_of_a_published_name_keeps_the_pass_incomplete(self):
        checkout = self.checkout("w", "TauCeti.A")
        objects = canonical.store(self.pool) / "objects"
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        store = self.root / "w-store"
        (store / "artifacts").mkdir(parents=True)
        alias = store / "artifacts" / name
        shutil.copyfile(olean, alias)  # Lake's own copy, decided again once the name is published.
        os.chmod(alias, 0o444)
        setup = checkout / ".lake/build/ir/TauCeti/A.setup.json"
        info = alias.stat()
        with patch.object(canonical, "open_for_writing", lambda: {(info.st_dev, info.st_ino)}):
            first = canonical.relink(checkout, store, self.pool, sweep_private=True)
        self.assertTrue(first.get("incomplete"), first)
        self.assertTrue(setup.exists())
        second = canonical.relink(checkout, store, self.pool, sweep_private=True)
        self.assertNotIn("incomplete", second)
        self.assertEqual(alias.stat().st_ino, (objects / name).stat().st_ino)

    def test_a_retried_slow_file_that_is_busy_keeps_the_pass_incomplete(self):
        good = self.checkout("good", "TauCeti.A")
        self.relink(good)
        checkout = self.checkout("w", "TauCeti.A")
        objects = canonical.store(self.pool) / "objects"
        stuck, stuck_name = sorted(paths(checkout), key=lambda pair: pair[1])[0]
        setup = checkout / ".lake/build/ir/TauCeti/A.setup.json"
        real_digest = canonical.digest

        def slow(path, deadline=None):
            if Path(path) == stuck and deadline is not None:
                raise TimeoutError("hashing reached the relink deadline")
            return real_digest(path, deadline)

        with patch.object(canonical, "digest", slow):
            self.assertTrue(self.relink(checkout).get("incomplete"))
        info = stuck.stat()
        with patch.object(canonical, "open_for_writing", lambda: {(info.st_dev, info.st_ino)}):
            second = self.relink(checkout)  # The retry, now open for writing.
        self.assertTrue(second.get("incomplete"), second)
        self.assertTrue(setup.exists())
        self.assertNotEqual(stuck.stat().st_ino, (objects / stuck_name).stat().st_ino)

    def test_retried_slow_file_keeps_its_longer_allowance(self):
        good = self.checkout("good", "TauCeti.A")
        self.relink(good)
        checkout = self.checkout("w", "TauCeti.A")
        objects = canonical.store(self.pool) / "objects"
        stuck, stuck_name = sorted(paths(checkout), key=lambda pair: pair[1])[0]
        real_digest = canonical.digest

        def slow(path, deadline=None):
            if Path(path) == stuck and deadline is not None:
                finish = time.monotonic() + 0.4  # Longer than GRACE, shorter than 3 * GRACE.
                while time.monotonic() < finish:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("hashing reached the relink deadline")
                    time.sleep(0.01)
            return real_digest(path)

        with patch.object(canonical, "GRACE", 0.2), patch.object(canonical, "digest", slow):
            first = self.relink(checkout, budget=0)  # Budget exhausted before any work.
            self.assertEqual(first["deferred_slow"], 1)
            second = self.relink(checkout, budget=0)  # The retry gets 3 * GRACE and finishes.
        self.assertNotIn("deferred_slow", second)
        self.assertEqual(stuck.stat().st_ino, (objects / stuck_name).stat().st_ino)

    def test_operator_switches_disable_relinking_immediately(self):
        checkout = self.checkout("w", "TauCeti.A")
        env = dict(os.environ, LAKE_CACHE_DIR=str(self.root / "w-store"))
        (canonical.store(self.pool)).mkdir(parents=True, exist_ok=True)
        (canonical.store(self.pool) / "disabled").touch()
        self.assertIsNone(canonical.boundary(checkout, env, phase="prepare"))
        (canonical.store(self.pool) / "disabled").unlink()
        self.assertIsNone(canonical.boundary(checkout, dict(env, TAUCETI_CANONICAL_RELINK="0"), phase="round-end"))
        self.assertFalse((canonical.store(self.pool) / "objects").exists())
        self.assertIsNotNone(canonical.boundary(checkout, env, phase="round-end"))

    def test_sweep_skips_busy_shards_instead_of_waiting(self):
        from tauceti_worker import retention

        checkout = self.checkout("w", "TauCeti.A")
        self.relink(checkout)
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        (self.pool / "artifacts").mkdir(exist_ok=True)
        shutil.copyfile(olean, self.pool / "artifacts" / name)  # A second inode to reconcile.
        directory = canonical.store(self.pool)
        with canonical.object_lock(directory, name, exclusive=True):
            started = time.monotonic()
            canonical.sweep(self.pool, retention.fresh_report(time.time()), lifetime=86400, remove=retention.remove)
            self.assertLess(time.monotonic() - started, 5)
        self.assertNotEqual((self.pool / "artifacts" / name).stat().st_ino, olean.stat().st_ino)
        canonical.sweep(self.pool, retention.fresh_report(time.time()), lifetime=86400, remove=retention.remove)
        self.assertEqual((self.pool / "artifacts" / name).stat().st_ino, olean.stat().st_ino)

    def test_files_still_open_for_writing_or_changed_are_not_published(self):
        checkout = self.checkout("w", "TauCeti.A")
        found = paths(checkout)
        held = found[0][0]
        stream = open(held, "r+b")  # A writer the process scan cannot see.
        self.addCleanup(stream.close)
        later = found[1][0]
        os.utime(later, (time.time() + 3600,) * 2)  # Changed after the boundary began.
        report = self.relink(checkout)
        objects = canonical.store(self.pool) / "objects"
        self.assertEqual(report["deferred_busy"], 2)
        self.assertFalse((objects / found[0][1]).exists())
        self.assertFalse((objects / found[1][1]).exists())
        self.assertTrue(held.exists() and later.exists())
        self.assertEqual(report["published_local"], len(found) - 2)

    def test_a_reused_descriptor_never_charges_its_flags_to_another_file(self):
        # A fake /proc/<pid> whose fd 7 is a symlink, like the real one; `_pin` follows it.
        process = self.root / "proc"
        (process / "fd").mkdir(parents=True)
        (process / "fdinfo").mkdir()
        output = self.root / "A.olean"
        output.write_bytes(b"read-only output")
        (process / "fd/7").symlink_to(output)
        dev, ino = output.stat().st_dev, output.stat().st_ino
        with open(output, "rb") as stream:
            mount = canonical._fdinfo("/proc/self", str(stream.fileno()))["mnt_id"]
        scan = SimpleNamespace(inodes=True, internal={"14"})

        def fd(info):
            (process / "fdinfo/7").write_text(info)
            return canonical._descriptor(str(process), "7", scan)

        def busy(found, key):
            return canonical.Guard(writable=found).busy(SimpleNamespace(st_dev=key[0], st_ino=key[1]))

        def pins(*observed):
            # What fd 7 names at the pin before the fdinfo read and at the pin after it.
            files = [
                None
                if o is None
                else (o[0], o[1] and str(o[1]), SimpleNamespace(st_dev=o[2], st_ino=o[3], st_mode=stat.S_IFREG))
                for o in observed
            ]
            return patch.object(canonical, "_pin", side_effect=files)

        writable = "flags:\t0100002\nmnt_id:\t{}\nino:\t{}\n"
        self.assertEqual(fd(f"flags:\t0100000\nmnt_id:\t{mount}\nino:\t{ino}\n"), set())  # Read-only.
        # A regular file stays busy on any device: overlayfs shows one file with two `st_dev`s.
        self.assertEqual(fd(writable.format(mount, ino)), {(dev, ino), (None, ino)})
        self.assertEqual(fd(writable.format("14", ino)), set())  # Pipes and sockets never count.
        # The original false positive: read-only output O (inode 5) before the read, writable lock
        # L (inode 6) at the read and after it. Only L is busy.
        with pins((mount, 5, 10, 5), (mount, 6, 10, 6)):
            found = fd(writable.format(mount, 6))
        self.assertFalse(busy(found, (10, 5)))
        self.assertTrue(busy(found, (10, 6)))
        # Writable A before and at the read, then A moves to an already-scanned fd and B, sharing
        # A's kernel inode in one overlayfs mount, takes this one: A stays busy.
        with pins((mount, 42, 10, 42), (mount, 42, 20, 42)):
            found = fd(writable.format(mount, 42))
        self.assertTrue(busy(found, (10, 42)))
        self.assertTrue(busy(found, (20, 42)))
        # NFS without 64-bit inode numbers: the kernel inode is not the reported `st_ino`, and the
        # pin supplies the reported one.
        kernel = (1 << 32) + 3
        with pins((mount, kernel, 10, 3), None):
            found = fd(writable.format(mount, kernel))
        self.assertIn((None, kernel), found)  # Remapped inode: the device is not settled.
        self.assertTrue(busy(found, (10, 3)))
        # Out of descriptors: a pin is a plain stat of unknown identity, which still counts.
        with pins((None, None, 10, 3), None):
            found = fd(writable.format(mount, kernel))
        self.assertTrue(busy(found, (10, 3)))
        with pins((None, None, 10, 3)):
            self.assertTrue(busy(fd("pos:\t0\n"), (10, 3)))
        # Writable, then closed before either pin could see it: busy by inode.
        with patch.object(canonical, "_pin", return_value=None):
            self.assertEqual(fd(writable.format(mount, 6)), {(None, 6)})
        self.assertEqual(fd("pos:\t0\n"), {(dev, ino)})  # Unreadable flags: the file pinned before.
        (process / "fdinfo/7").unlink()  # Closed since listed.
        self.assertEqual(canonical._descriptor(str(process), "7", scan), set())
        # Kernels whose fdinfo names no inode judge each fd as main always did: stat first, and a
        # file whose flags then cannot be read counts as writable.
        scan.inodes = False
        self.assertEqual(fd("flags:\t0100000\n"), set())
        self.assertEqual(fd("flags:\t0100002\n"), {(dev, ino)})
        (process / "fdinfo/7").unlink()
        self.assertEqual(canonical._descriptor(str(process), "7", scan), {(dev, ino)})

    def test_the_memfd_mount_is_learned_even_when_another_probe_is_refused(self):
        if not hasattr(os, "memfd_create"):
            self.skipTest("os.memfd_create unavailable")
        with patch.object(os, "eventfd", side_effect=PermissionError("fixture syscall policy")):
            scan = canonical._Scan()
        mem = os.memfd_create("probe")
        self.addCleanup(os.close, mem)
        fields = canonical._fdinfo(f"/proc/{os.getpid()}", str(mem))
        if not fields.get("mnt_id", "").isdigit():
            self.skipTest("fdinfo names no mount")
        self.assertIn(fields["mnt_id"], scan.internal)

    def test_a_python_without_memfd_create_still_learns_the_memfd_mount(self):
        # uv's CPython 3.14.6 is built without `os.memfd_create` on some Linux hosts. The scan's own
        # memfd probe then never ran, and any memfd a process held read as busy on every device.
        native = getattr(os, "memfd_create", None)
        if native is not None:
            os.close(native("probe", 0))  # The kernel has memfds: the fallback must make one too.
            del os.memfd_create
            self.addCleanup(setattr, os, "memfd_create", native)
        try:
            mem = canonical._memfd_create("desktop", 0)
        except OSError as error:
            if native is not None:
                raise
            self.skipTest(f"no memfd_create in this libc or kernel: {error}")
        self.addCleanup(os.close, mem)
        scan = canonical._Scan()
        fields = canonical._fdinfo(f"/proc/{os.getpid()}", str(mem))
        if not fields.get("mnt_id", "").isdigit():
            self.skipTest("fdinfo names no mount on this kernel")
        self.assertIn(fields["mnt_id"], scan.internal)
        self.assertEqual(canonical._descriptor(f"/proc/{os.getpid()}", str(mem), scan), set())

    def test_a_pty_or_other_devices_inode_does_not_defer_a_staged_output(self):
        # ext4 hands a new output a small inode. The writer scan used to publish that kernel
        # inode as `(None, ino)`, busy on every device, so tmux's `/dev/ptmx` or a desktop memfd
        # deferred the output ("in use or changed") and the agent never started. A pty is proven
        # a device node; a memfd is on the kernel's internal shmem mount, like a pipe.
        output = self.root / "Basic.olean"
        output.write_bytes(b"staged")
        dev, ino = output.stat().st_dev, output.stat().st_ino
        try:
            master, slave = os.openpty()
        except FileNotFoundError:
            # Only where the system has no pty multiplexer at all: TauCetiFleet's native CI guest
            # (`native_runner.py`) builds a minimal /dev with no /dev/ptmx or devpts mount. Any
            # other failure to open a pty still fails the test.
            if os.path.lexists("/dev/ptmx"):
                raise
            self.skipTest("no /dev/ptmx on this system (TauCetiFleet's native runner mounts no devpts)")
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        mem = canonical._memfd_create("desktop", 0)  # also where this Python lacks os.memfd_create
        self.addCleanup(os.close, mem)
        scan = canonical._Scan()
        self.assertTrue(scan.inodes)  # The false positive is the fdinfo-inode path.

        def colliding(found, foreign):
            return canonical.Guard(writable=found).busy(SimpleNamespace(st_dev=dev, st_ino=foreign))

        # Live fds: a fake entry is unnecessary when `/proc/self/fd` already points at the pty
        # and the memfd. Force the collision the guard would see if the staged inode matched.
        saw_pty = False
        for fd in (master, slave):
            fields = canonical._fdinfo(f"/proc/{os.getpid()}", str(fd))
            flags = int(fields["flags"], 8)
            if not flags & (os.O_WRONLY | os.O_RDWR) or fields["mnt_id"] in scan.internal:
                continue
            info = os.fstat(fd)
            self.assertFalse(stat.S_ISREG(info.st_mode))
            self.assertNotEqual(info.st_dev, dev)
            found = canonical._descriptor(f"/proc/{os.getpid()}", str(fd), scan)
            self.assertNotIn((None, info.st_ino), found)
            self.assertFalse(colliding(found, info.st_ino))
            saw_pty = True
        self.assertTrue(saw_pty)

        info = os.fstat(mem)
        fields = canonical._fdinfo(f"/proc/{os.getpid()}", str(mem))
        self.assertTrue(int(fields["flags"], 8) & (os.O_WRONLY | os.O_RDWR))
        self.assertIn(fields["mnt_id"], scan.internal)
        self.assertTrue(stat.S_ISREG(info.st_mode))
        self.assertNotEqual(info.st_dev, dev)
        found = canonical._descriptor(f"/proc/{os.getpid()}", str(mem), scan)
        self.assertEqual(found, set())
        self.assertFalse(colliding(found, info.st_ino))

        # The same collision, injected: the fd entry points at the pty, and its proven pin
        # reuses the staged output's inode number on another device.
        process = self.root / "proc-pty"
        (process / "fd").mkdir(parents=True)
        (process / "fdinfo").mkdir()
        (process / "fd/7").symlink_to(os.ttyname(slave))
        mount = next(str(n) for n in range(1, 100) if str(n) not in scan.internal)
        writable = f"flags:\t0100002\nmnt_id:\t{mount}\nino:\t{ino}\n"

        def pinned(mode, device):
            stat_result = SimpleNamespace(st_dev=device, st_ino=ino, st_mode=mode)
            return patch.object(canonical, "_pin", return_value=(mount, str(ino), stat_result))

        def describe():
            (process / "fdinfo/7").write_text(writable)
            return canonical._descriptor(str(process), "7", scan)

        with pinned(stat.S_IFCHR, dev + 1):
            found = describe()
        self.assertNotIn((None, ino), found)
        self.assertFalse(canonical.Guard(writable=found).busy(output.stat()))
        # A device fd reused into a regular file we could not pin still defers that file.
        unknown = (None, None, SimpleNamespace(st_dev=dev, st_ino=ino, st_mode=stat.S_IFREG))
        with patch.object(
            canonical,
            "_pin",
            side_effect=[(mount, str(ino), SimpleNamespace(st_dev=dev + 1, st_ino=ino, st_mode=stat.S_IFCHR)), unknown],
        ):
            found = describe()
        self.assertNotIn((None, ino), found)
        self.assertTrue(canonical.Guard(writable=found).busy(output.stat()))
        # A proven regular file elsewhere keeps the wildcard: an overlayfs file has one `st_dev`
        # through its merged path and another through the layer it lives on.
        with pinned(stat.S_IFREG, dev + 1):
            found = describe()
        self.assertEqual(found, {(dev + 1, ino), (None, ino)})
        self.assertTrue(canonical.Guard(writable=found).busy(output.stat()))
        # No proven device: stay cautious, including for the staged output.
        with patch.object(canonical, "_pin", return_value=None):
            found = describe()
        self.assertEqual(found, {(None, ino)})
        self.assertTrue(canonical.Guard(writable=found).busy(output.stat()))

        writer = os.open(output, os.O_RDWR)
        self.addCleanup(os.close, writer)
        found = canonical._descriptor(f"/proc/{os.getpid()}", str(writer), scan)
        guard = canonical.Guard(writable=found)
        self.assertTrue(guard.busy(output.stat()))
        self.assertFalse(guard.link(output, output.lstat(), self.root / "spread", recent_ok=True))
        self.assertFalse((self.root / "spread").exists())

    def test_a_writer_handed_to_an_already_scanned_descriptor_stays_busy(self):
        output = self.root / "A.olean"
        output.write_bytes(b"being written")
        writer = os.open(output, os.O_WRONLY)
        spare = os.open(os.devnull, os.O_RDONLY)
        self.addCleanup(os.close, spare)
        scan = canonical._Scan()
        fdinfo = canonical.Path.read_text

        def hand_off(path, *args, **kwargs):
            text = fdinfo(path, *args, **kwargs)
            if path.name == str(writer):
                os.dup2(writer, spare)  # The writer moves to a descriptor already scanned...
                os.close(writer)  # ...and this one closes.
            return text

        with patch.object(canonical.Path, "read_text", hand_off):
            found = canonical._descriptor(f"/proc/{os.getpid()}", str(writer), scan)
        self.assertTrue(canonical.Guard(writable=set(found)).busy(output.stat()))

    def test_the_live_scan_sees_our_writer_and_not_our_pipes(self):
        output = self.root / "A.olean"
        output.write_bytes(b"being written")
        with open(output, "r+b"):
            reader, writer = os.pipe()
            self.addCleanup(os.close, reader)
            self.addCleanup(os.close, writer)
            found = canonical.open_for_writing()
            self.assertTrue(canonical.Guard(writable=found).busy(output.stat()))
        self.assertNotIn((None, os.fstat(writer).st_ino), found)

    def test_budget_and_host_slots_bound_relinking_and_it_resumes(self):
        modules = [f"TauCeti.M{i}" for i in range(4)]
        checkout = self.checkout("w", *modules)
        report = self.relink(checkout, budget=0)
        self.assertTrue(report["incomplete"])
        self.assertNotIn("setup_removed", report)  # Setup files go only with a complete pass.
        self.assertEqual(report["published_local"], 1)  # Even an exhausted budget finishes one file.
        directory = canonical.store(self.pool)
        with canonical.slot(directory, count=1, wait=0) as held:
            self.assertTrue(held)
            report = self.relink(checkout, slots=1, slot_wait=0.2)
            self.assertIn("relinks already running", report["skipped"])
        report = self.relink(checkout, slots=1)
        self.assertEqual(report["published_local"], len(paths(checkout)) - 1)
        self.assertEqual(report["setup_removed"], 4)

    def test_legacy_copy_collected_mid_adoption_is_a_retryable_miss(self):
        checkout = self.checkout("w", "TauCeti.A")
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        legacy = self.pool / "artifacts" / name
        legacy.parent.mkdir(parents=True)
        shutil.copyfile(olean, legacy)
        real_digest = canonical.digest

        def collected(path, deadline=None):
            if Path(path) == legacy:
                legacy.unlink()  # Pool GC won the race.
                raise FileNotFoundError(path)
            return real_digest(path, deadline)

        with patch.object(canonical, "digest", collected):
            report = self.relink(checkout)
        # A lost race is a retry, not a failure: the checkout's verified bytes are published.
        self.assertEqual(report["published_local"], len(paths(checkout)))
        self.assertEqual((canonical.store(self.pool) / "objects" / name).stat().st_ino, olean.stat().st_ino)

    def test_legacy_gc_waits_for_the_object_lock(self):
        name = "a" * 16 + ".olean"
        legacy = self.pool / "artifacts" / name
        legacy.parent.mkdir(parents=True)
        legacy.write_bytes(b"pool copy")
        os.utime(legacy, (0, 0))
        from tauceti_worker import retention

        self.assertEqual(cache.root(), self.pool)
        with (
            patch.object(retention, "open_files", return_value=set()),
            canonical.object_lock(canonical.store(self.pool), name, exclusive=True),
        ):
            cache_storage.collect([], opened=set())
        self.assertTrue(legacy.exists())
        cache_storage.collect([], opened=set())
        self.assertFalse(legacy.exists())

    def test_local_first_then_ci_expansion_keeps_one_inode(self):
        checkout = self.checkout("w", "TauCeti.A")
        self.relink(checkout)
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        # CI later publishes the same bytes as a second inode: a pool alias and an entry alias.
        entry = self.pool / "entries" / ("e" * 16)
        entry.mkdir(parents=True)
        outputs = json.loads((checkout / ".lake/build/lib/lean/TauCeti/A.trace").read_text())["outputs"]
        for path, descriptor in paths(checkout):
            shutil.copyfile(path, entry / descriptor)
        (self.pool / "artifacts").mkdir(exist_ok=True)
        shutil.copyfile(olean, self.pool / "artifacts" / name)
        cache.atomic_json(entry / "entry.json", dict(data=outputs))
        private = self.root / "other-store"
        # Hydration never hashes under its batch locks; the collector's sweep merges the copies.
        cache.hydrate(entry, private, "d" * 16)
        inode = olean.stat().st_ino
        self.assertTrue((private / "artifacts" / name).is_file())
        from tauceti_worker import retention

        canonical.sweep(self.pool, retention.fresh_report(time.time()), lifetime=3 * 86400, remove=retention.remove)
        self.assertEqual((self.pool / "artifacts" / name).stat().st_ino, inode)
        # The entry's own alias keeps its CI inode until the entry expires; merging entry aliases
        # in the background collector is a follow-up. Hydration itself must stay cheap.

    def test_idempotent_and_deletes_setup_files(self):
        checkout = self.checkout("w", "TauCeti.A", "TauCeti.B")
        self.assertTrue(list(checkout.rglob("*.setup.json")))
        first = self.relink(checkout)
        self.assertEqual(first["setup_removed"], 2)
        self.assertFalse(list(checkout.rglob("*.setup.json")))
        self.assertEqual(first["published_local"], len(paths(checkout)))
        for path, _ in paths(checkout):
            self.assertEqual(path.stat().st_mode & 0o777, 0o444)
        with (
            patch.object(cache, "native", side_effect=AssertionError("warm relink needs no Lake hashing")),
            patch.object(canonical, "digest", side_effect=AssertionError("warm relink needs no sha256")),
            patch.object(canonical, "object_lock", side_effect=AssertionError("warm relink takes no lock")),
        ):
            second = self.relink(checkout)
        self.assertEqual(second["in_place"], len(paths(checkout)))
        self.assertNotIn("relinked", second)
        lease = next((canonical.store(self.pool) / "uses").glob("*.list")).read_text().split()
        self.assertEqual(sorted(lease), sorted(n for _, n in paths(checkout)))

    def test_private_store_and_pool_copies_adopt_one_inode(self):
        checkout = self.checkout("w", "TauCeti.A")
        store = self.root / "w-store"
        (store / "artifacts").mkdir(parents=True)
        found = paths(checkout)
        # The pool already holds a CI-verified copy of the olean; the private store a third copy.
        olean, name = next((p, n) for p, n in found if p.name == "A.olean")
        legacy = self.pool / "artifacts" / name
        legacy.parent.mkdir(parents=True)
        shutil.copyfile(olean, legacy)
        shutil.copyfile(olean, store / "artifacts" / name)
        # A private-store-only file with no canonical copy is left to Lake.
        (store / "artifacts" / ("f" * 16 + ".olean")).write_bytes(b"private")
        report = canonical.relink(checkout, store, self.pool, sweep_private=True)
        objects = canonical.store(self.pool) / "objects"
        inode = legacy.stat().st_ino
        self.assertEqual((objects / name).stat().st_ino, inode)
        self.assertEqual(olean.stat().st_ino, inode)
        self.assertEqual((store / "artifacts" / name).stat().st_ino, inode)
        self.assertEqual(report["published_ci"], 1)
        self.assertEqual(report["relinked_private"], 1)
        self.assertEqual((store / "artifacts" / ("f" * 16 + ".olean")).stat().st_nlink, 1)
        self.assertEqual(
            json.loads(canonical.sidecar(canonical.store(self.pool), name).read_text())["provenance"], "ci"
        )

    def test_corrupt_private_store_file_is_removed(self):
        checkout = self.checkout("w", "TauCeti.A")
        self.relink(checkout)
        store = self.root / "w-store"
        name = paths(checkout)[0][1]
        (store / "artifacts").mkdir(parents=True, exist_ok=True)
        (store / "artifacts" / name).write_bytes(b"forged")
        report = canonical.relink(checkout, store, self.pool, sweep_private=True)
        self.assertEqual(report["stale_store_files"], 1)
        self.assertFalse((store / "artifacts" / name).exists())

    def test_prepare_only_probes_and_between_rounds_relinks_the_parked_tree(self):
        checkout = self.checkout("w", "TauCeti.A")
        env = dict(os.environ, LAKE_CACHE_DIR=str(self.root / "w-store"))
        objects = canonical.store(self.pool) / "objects"
        self.assertEqual(canonical.boundary(checkout, env, phase="prepare"), {})
        self.assertFalse(objects.is_dir() and any(objects.iterdir()))  # The agent does not wait for it.
        # Release parks `.lake` beside the worktree and removes the worktree itself.
        parked = checkout.with_name(checkout.name + ".lake-between-rounds")
        os.rename(checkout / ".lake", parked)
        shutil.rmtree(checkout)
        report = canonical.between_rounds(checkout, parked, env)
        self.assertEqual(report["published_local"], 5)
        self.assertEqual(report["setup_removed"], 1)  # The tree is idle: a boundary.
        modules, _ = canonical.outputs(parked / "build")
        for path, name in (pair for pairs in modules.values() for pair in pairs):
            self.assertEqual(path.stat().st_ino, (objects / name).stat().st_ino)
        # The next round unparks it: everything is already shared there.
        checkout.mkdir()
        os.rename(parked, checkout / ".lake")
        report = canonical.boundary(checkout, env, phase="round-end")
        self.assertEqual(report["in_place"], 5)

    def test_stores_into_the_cache_check_the_free_space_floor(self):
        from tauceti_worker import background_relink

        env = dict(os.environ, LAKE_CACHE_DIR=str(self.root / "w-store"))
        checkout = self.checkout("w", "TauCeti.A")
        with (
            patch.object(background_relink, "will_follow", return_value=False),
            patch.object(cache_storage, "keep_floor") as kept,
        ):
            self.assertEqual(canonical.boundary(checkout, env, phase="round-end")["published_local"], 5)
            # The round waits for its round-end pass: it only asks the collector.
            kept.assert_called_once_with(self.pool, prune=False)
            kept.reset_mock()
            canonical.boundary(checkout, env, phase="round-end")
            kept.assert_not_called()  # nothing published
        other = self.checkout("v", "TauCeti.B")
        parked = other.with_name(other.name + ".lake-between-rounds")
        os.rename(other / ".lake", parked)
        with patch.object(cache_storage, "keep_floor") as kept:
            canonical.between_rounds(other, parked, env)
        kept.assert_not_called()  # its child prunes once it has let the build-tree lock go

    def test_a_stopped_pass_keeps_its_cursor_and_the_next_one_finishes(self):
        checkout = self.checkout("w", "TauCeti.A", "TauCeti.B")
        report = self.relink(checkout, stop=lambda: True)
        self.assertTrue(report["stopped"] and report["incomplete"])
        self.assertNotIn("published_local", report)
        decided = []
        real = canonical.Pass.decide

        def decide(work, *args):
            real(work, *args)
            decided.append(args)

        with patch.object(canonical.Pass, "decide", decide):
            report = self.relink(checkout, stop=lambda: bool(decided))
        self.assertTrue(report["stopped"] and report["incomplete"])
        self.assertEqual((len(decided), report["published_local"]), (1, 1))  # It stops at the next file.
        report = self.relink(checkout)
        self.assertFalse(report.get("incomplete"))
        self.assertEqual(report["published_local"], 9)

    def test_private_only_names_are_not_work_items_unless_their_name_turns_suspect(self):
        checkout = self.checkout("w", "TauCeti.A")
        store = self.root / "w-store"
        self.relink(checkout)
        (store / "artifacts").mkdir(parents=True)
        others = [store / "artifacts" / (f"{i:016x}" + ".olean") for i in range(50)]
        for path in others:
            path.write_bytes(b"lake metadata")
        report = canonical.relink(checkout, store, self.pool, sweep_private=True, limit=1)
        self.assertFalse(report.get("incomplete"), report)  # Nothing to do, so the pass completes.
        self.assertTrue(all(path.stat().st_nlink == 1 for path in others))
        # Stale bytes beside B's trace, and a private copy of them Lake could restore.
        module(checkout, "TauCeti.B", "same")
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "B.olean")
        olean.write_bytes(b"interrupted rebuild")
        os.utime(olean, (time.time() - 60,) * 2)
        copy = store / "artifacts" / name
        shutil.copyfile(olean, copy)
        os.utime(copy, (time.time() - 60,) * 2)
        report = canonical.relink(checkout, store, self.pool, sweep_private=True)
        self.assertFalse(olean.exists())
        self.assertFalse(copy.exists())
        self.assertEqual(report["stale_store_files"], 1)

    def incremental(self, checkout, **kwargs):
        return canonical.relink(
            checkout, self.root / (checkout.name + "-store"), self.pool, sweep_private=True, incremental=True, **kwargs
        )

    def test_an_unchanged_tree_is_not_read_again(self):
        checkout = self.checkout("w", "TauCeti.A", "TauCeti.Sub.B")
        (self.root / "w-store/artifacts").mkdir(parents=True)
        first = self.incremental(checkout)
        self.assertTrue(first["full"])
        self.assertEqual(first["published_local"], 10)
        lease = next((canonical.store(self.pool) / "uses").glob("*.list"))
        os.utime(lease, (1, 1))
        second = self.incremental(checkout)  # Setup removal changed the `ir` directories: read once more.
        self.assertFalse(second["full"])
        self.assertEqual(second["in_place"], 10)
        with (
            patch.object(cache, "native", side_effect=AssertionError("no Lake hashing")),
            patch.object(canonical, "recorded", side_effect=AssertionError("no sidecar reads")),
            patch.object(canonical, "read_json", wraps=canonical.read_json) as reads,
        ):
            third = self.incremental(checkout)
        self.assertEqual((third["directories_read"], third["outputs"], third["outputs_carried"]), (0, 0, 0))
        self.assertFalse(third["private_scanned"])
        self.assertFalse(third.get("incomplete"))
        # No trace is read: only the manifest, the cursor and the hash cache.
        self.assertFalse([c for c in reads.call_args_list if str(c.args[0]).endswith(".trace")])
        self.assertGreater(lease.stat().st_mtime, 1)  # The lease stays fresh for the collector.
        self.assertEqual(sorted(lease.read_text().split()), sorted(n for _, n in paths(checkout)))
        # Parking the `.lake` beside a removed worktree keeps every stamp.
        parked = checkout.with_name(checkout.name + ".lake-between-rounds")
        os.rename(checkout / ".lake", parked)
        report = canonical.relink(
            checkout, self.root / "w-store", self.pool, sweep_private=True, incremental=True, lake=parked
        )
        self.assertEqual((report["full"], report["directories_read"]), (False, 0))

    def test_only_changed_directories_are_read(self):
        checkout = self.checkout("w", "TauCeti.A", "TauCeti.Sub.B")
        self.incremental(checkout)
        self.incremental(checkout)
        module(checkout, "TauCeti.Sub.C", "new")
        report = self.incremental(checkout)
        self.assertFalse(report["full"])
        # lib/lean/TauCeti/Sub and ir/TauCeti/Sub; A's directories are not read.
        self.assertEqual(report["directories_read"], 2)
        self.assertEqual(report["published_local"], 5)
        self.assertEqual(report["in_place"], 5)  # B, read again beside C.
        self.assert_one_inode(checkout)
        lease = next((canonical.store(self.pool) / "uses").glob("*.list")).read_text().split()
        self.assertEqual(sorted(lease), sorted(n for _, n in paths(checkout)))
        # A rebuilt `ir` output (Lake removes it first) re-reads its library directory's traces.
        self.incremental(checkout)
        c_file = checkout / ".lake/build/ir/TauCeti/A.c"
        c_file.unlink()
        c_file.write_bytes(b"interrupted rebuild")
        report = self.incremental(checkout)
        self.assertEqual(report["invalidated_outputs"], 1)
        self.assertFalse(c_file.exists())

    def test_outputs_left_unshared_are_examined_again_while_their_directory_is_unchanged(self):
        checkout = self.root / "w"
        module(checkout, "TauCeti.A", "same", setup=False)  # Removing it would change the directory.
        with patch.object(cache, "native", side_effect=OSError("no helper")):
            first = self.incremental(checkout)
        self.assertNotIn("published_local", first)
        self.assertFalse(first.get("incomplete"))
        report = self.incremental(checkout)
        self.assertEqual((report["directories_read"], report["outputs_carried"]), (0, 5))
        self.assertEqual(report["published_local"], 5)
        self.assert_one_inode(checkout)
        report = self.incremental(checkout)
        self.assertEqual(report["outputs_carried"], 0)

    def test_a_full_pass_runs_daily_after_a_rejection_and_without_a_lease(self):
        checkout = self.checkout("w", "TauCeti.A")
        self.incremental(checkout)
        self.assertFalse(self.incremental(checkout)["full"])
        manifest = next((canonical.store(self.pool) / "manifests").glob("*.json"))
        row = json.loads(manifest.read_text())
        manifest.write_text(json.dumps(dict(row, full_at=time.time() - 25 * 3600)))
        self.assertTrue(self.incremental(checkout)["full"])
        self.assertFalse(self.incremental(checkout)["full"])
        with patch.dict(os.environ, TAUCETI_RELINK_FULL_HOURS="0"):
            self.assertTrue(self.incremental(checkout, env=dict(os.environ))["full"])
        self.assertFalse(self.incremental(checkout)["full"])
        canonical.reject(
            self.pool, (self.root / "w-store").stat() if (self.root / "w-store").exists() else manifest.stat()
        )
        self.assertTrue(self.incremental(checkout)["full"])
        self.assertFalse(self.incremental(checkout)["full"])
        next((canonical.store(self.pool) / "uses").glob("*.list")).unlink()
        self.assertTrue(self.incremental(checkout)["full"])
        manifest.write_text("{")
        self.assertTrue(self.incremental(checkout)["full"])

    def test_a_changed_private_store_skips_entries_already_settled(self):
        checkout = self.checkout("w", "TauCeti.A")
        artifacts = self.root / "w-store/artifacts"
        artifacts.mkdir(parents=True)
        (artifacts / ("f" * 16 + ".olean")).write_bytes(b"lake metadata")
        self.incremental(checkout)
        name = next(n for p, n in paths(checkout) if p.name == "A.olean")
        os.link(canonical.store(self.pool) / "objects" / name, artifacts / name)
        self.incremental(checkout)  # The store changed: scanned, and both entries settled.
        # A new private copy of a published name, written by Lake (a new file).
        ilean = next(n for p, n in paths(checkout) if p.name == "A.ilean")
        shutil.copyfile(canonical.store(self.pool) / "objects" / ilean, artifacts / ilean)
        stats = []
        real = canonical._private_item

        def item(work, entry_name, info, by_name):
            stats.append(entry_name)
            return real(work, entry_name, info, by_name)

        with patch.object(canonical, "_private_item", item):
            report = self.incremental(checkout)
        self.assertTrue(report["private_scanned"])
        # The shared entry was skipped by name and inode; Lake's private-only metadata is examined.
        self.assertEqual(sorted(stats), sorted([ilean, "f" * 16 + ".olean"]))
        self.assertEqual(report["relinked_private"], 1)
        self.assertEqual(
            (artifacts / ilean).stat().st_ino, (canonical.store(self.pool) / "objects" / ilean).stat().st_ino
        )
        self.assertEqual((artifacts / ("f" * 16 + ".olean")).stat().st_nlink, 1)
        # Unchanged since: not listed at all.
        os.utime(artifacts, ns=(time.time_ns(),) * 2)  # Only mtime: the ctime still moves.
        report = self.incremental(checkout)
        self.assertTrue(report["private_scanned"])
        report = self.incremental(checkout)
        self.assertFalse(report["private_scanned"])
        # Private-only metadata may gain an object from another worker: rescanned within hours.
        manifest = next((canonical.store(self.pool) / "manifests").glob("*.json"))
        row = json.loads(manifest.read_text())
        row["private"]["at"] -= canonical.PRIVATE_RESCAN_HOURS * 3600 + 1
        manifest.write_text(json.dumps(row))
        self.assertTrue(self.incremental(checkout)["private_scanned"])
        self.assertFalse(self.incremental(checkout)["private_scanned"])

    def test_a_rejection_appended_while_a_pass_reads_the_set_forces_the_next_full_pass(self):
        checkout = self.checkout("w", "TauCeti.A")
        self.incremental(checkout)
        self.assertFalse(self.incremental(checkout)["full"])
        real = canonical.rejected

        def racing(pool):
            found = real(pool)
            canonical.reject(pool, (self.root / "w").stat())  # Another worker, just after the read.
            return found

        with patch.object(canonical, "rejected", racing):
            self.assertFalse(self.incremental(checkout)["full"])
        self.assertTrue(self.incremental(checkout)["full"])  # It saved the stamp it read under.
        self.assertFalse(self.incremental(checkout)["full"])

    def test_a_malformed_manifest_means_a_full_pass(self):
        checkout = self.checkout("w", "TauCeti.A")
        self.incremental(checkout)
        manifest = next((canonical.store(self.pool) / "manifests").glob("*.json"))
        good = json.loads(manifest.read_text())
        self.assertFalse(self.incremental(checkout)["full"])
        good = json.loads(manifest.read_text())
        broken = [
            lambda row: row["dirs"][""].pop("d"),
            lambda row: row["dirs"]["lib/lean"].update(p=[["../x", "0" * 16 + ".olean", "lib/lean/A.trace"]]),
            lambda row: row["dirs"]["lib/lean"].update(s=["1", 2, 3]),
            lambda row: row["dirs"].update({"/abs": row["dirs"][""]}),
            lambda row: row.update(private=dict(s=[1, 2, 3], p=[])),
            lambda row: row["dirs"][""]["d"].append("bad\0name"),
            lambda row: row["dirs"]["lib/lean"].update(p=[["lib/lean/A.olean", "0" * 16 + ".olean", "."]]),
        ]
        for damage in broken:
            row = json.loads(json.dumps(good))
            damage(row)
            manifest.write_text(json.dumps(row))
            self.assertTrue(self.incremental(checkout)["full"], damage)
            self.assertFalse(self.incremental(checkout)["full"])
            good = json.loads(manifest.read_text())

    def test_between_rounds_is_incremental_unless_switched_off(self):
        checkout = self.checkout("w", "TauCeti.A")
        env = dict(os.environ, LAKE_CACHE_DIR=str(self.root / "w-store"))
        self.assertTrue(canonical.between_rounds(checkout, checkout / ".lake", env)["full"])
        self.assertFalse(canonical.between_rounds(checkout, checkout / ".lake", env)["full"])
        report = canonical.between_rounds(checkout, checkout / ".lake", dict(env, TAUCETI_RELINK_INCREMENTAL="0"))
        self.assertNotIn("full", report)
        self.assertEqual(report["in_place"], 5)

    def test_an_interrupted_round_gets_the_full_pass_before_the_next_agent(self):
        checkout = self.checkout("w", "TauCeti.A")
        env = dict(os.environ, LAKE_CACHE_DIR=str(self.root / "w-store"))
        marker = checkout / ".lake" / canonical.IN_PROGRESS
        self.assertEqual(canonical.boundary(checkout, env, phase="prepare"), {})
        self.assertTrue(marker.exists() and canonical.interrupted(checkout / ".lake"))
        # The round is killed: no round-end. The next round checks the tree before its agent.
        report = canonical.boundary(checkout, env, phase="prepare")
        self.assertEqual(report["published_local"], 5)
        self.assertTrue(marker.exists())
        canonical.boundary(checkout, env, phase="round-end")
        self.assertFalse(marker.exists())
        self.assertEqual(canonical.boundary(checkout, env, phase="prepare"), {})
        # A round end that found the tree busy is not quiescent: the marker stays.
        with patch.object(canonical, "writers", lambda path: [1]):
            canonical.boundary(checkout, env, phase="round-end")
        self.assertTrue(marker.exists())

    def test_a_suspect_private_copy_is_rechecked_even_after_an_interrupted_pass(self):
        checkout = self.checkout("w", "TauCeti.A")
        store = self.root / "w-store"
        self.relink(checkout)
        module(checkout, "TauCeti.B", "same")
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "B.olean")
        olean.write_bytes(b"interrupted rebuild")
        os.utime(olean, (time.time() - 60,) * 2)
        (store / "artifacts").mkdir(parents=True)
        copy = store / "artifacts" / name
        shutil.copyfile(olean, copy)
        os.utime(copy, (time.time() - 60,) * 2)
        report = {}
        canonical.relink(
            checkout,
            store,
            self.pool,
            sweep_private=True,
            report=report,
            stop=lambda: report.get("invalidated_outputs", 0) > 0,
        )
        self.assertFalse(olean.exists())
        self.assertTrue(copy.exists() and report["incomplete"])
        # The checkout output is gone, so only the saved cursor can make the name suspect again.
        report = canonical.relink(checkout, store, self.pool, sweep_private=True)
        self.assertFalse(copy.exists())
        self.assertEqual(report["stale_store_files"], 1)
        self.assertFalse(report.get("incomplete"))

    def test_a_private_copy_of_an_output_published_in_the_same_pass_converges(self):
        checkout = self.checkout("w", "TauCeti.A")
        store = self.root / "w-store"
        (store / "artifacts").mkdir(parents=True)
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        shutil.copyfile(olean, store / "artifacts" / name)  # Lake's private copy, a separate inode.
        os.utime(store / "artifacts" / name, (time.time() - 60,) * 2)
        report = canonical.relink(checkout, store, self.pool, sweep_private=True)
        objects = canonical.store(self.pool) / "objects"
        self.assertEqual((store / "artifacts" / name).stat().st_ino, (objects / name).stat().st_ino)
        self.assertEqual(report["relinked_private"], 1)

    def test_round_end_only_marks_the_tree_when_a_between_rounds_pass_follows(self):
        from tauceti_worker import background_relink

        checkout = self.checkout("w", "TauCeti.A")
        state = self.root / "state" / "w"
        state.mkdir(parents=True)
        (state / "round.lock").touch()
        env = dict(os.environ, LAKE_CACHE_DIR=str(self.root / "w-store"))
        canonical.boundary(checkout, env, phase="prepare")
        marker = checkout / ".lake" / canonical.IN_PROGRESS
        requests = state / background_relink.REQUESTS
        held = patch.dict(background_relink._HELD, {str(state): -1}, clear=True)
        held.start()
        self.addCleanup(held.stop)
        passes = []
        no_pass = patch.object(canonical, "relink", lambda *a, **k: passes.append(1) or {})
        with patch.dict(os.environ, {background_relink.LOOP_ROUND: "1"}):
            with no_pass, patch.object(canonical, "writers", lambda path: [1]):
                self.assertEqual(canonical.boundary(checkout, env, phase="round-end"), {"skipped": "busy"})
            self.assertTrue(marker.exists())  # Not quiescent: the next round checks the tree.
            self.assertEqual(passes, [])
            with no_pass, patch.object(background_relink, "request", lambda *a, **k: False):
                canonical.boundary(checkout, env, phase="round-end")  # No request on disk: relink now.
            self.assertEqual(passes, [1])
            marker.touch()
            passes.clear()
            for count in range(1, background_relink.MAX_DEFERRED + 1):
                with no_pass:
                    self.assertEqual(canonical.boundary(checkout, env, phase="round-end"), {"deferred": True})
                self.assertFalse(marker.exists())
                self.assertEqual(json.loads(requests.read_text())[str(checkout.absolute())]["deferred"], count)
                marker.touch()
            self.assertEqual(passes, [])
            # Deferred too often without a pass completing it: this round end relinks itself.
            report = canonical.boundary(checkout, env, phase="round-end")
            self.assertEqual(report["published_local"], 5)
            self.assertFalse(marker.exists())
        # A one-off round (not the loop's) has no pass to follow it.
        self.assertFalse(background_relink.will_follow(env, checkout))

    def test_a_round_end_pass_that_deferred_a_file_resets_the_deferral_count(self):
        from tauceti_worker import background_relink

        checkout = self.checkout("w", "TauCeti.A")
        held_path = max(paths(checkout), key=lambda pair: (pair[1], str(pair[0])))[0]
        state = self.root / "state" / "w"
        state.mkdir(parents=True)
        env = dict(os.environ, LAKE_CACHE_DIR=str(self.root / "w-store"))
        canonical.boundary(checkout, env, phase="prepare")
        marker = checkout / ".lake" / canonical.IN_PROGRESS
        requests = state / background_relink.REQUESTS
        held = patch.dict(background_relink._HELD, {str(state): -1}, clear=True)
        held.start()
        self.addCleanup(held.stop)

        def unknown(program, paths, directory):
            return {k: v for k, v in fake_hashes(program, paths, directory).items() if k != str(held_path)}

        counts = []
        with patch.dict(os.environ, {background_relink.LOOP_ROUND: "1"}), patch.object(cache, "hashes", unknown):
            for _ in range(6):
                marker.touch()
                report = canonical.boundary(checkout, env, phase="round-end")
                background_relink.after_round_end(checkout, env, report)  # As the agent's round end.
                counts.append(json.loads(requests.read_text())[str(checkout.absolute())]["deferred"])
        # The fourth round end relinks itself; its pass defers one file and still resets the count.
        self.assertEqual(counts, [1, 2, 3, 0, 1, 2])

    def test_link_failure_is_fatal(self):
        first = self.checkout("first", "TauCeti.A")
        self.relink(first)
        second = self.checkout("second", "TauCeti.A")
        before = {p: p.stat().st_ino for p, _ in paths(second)}
        with patch.object(canonical.os, "link", side_effect=OSError(errno.EXDEV, "Invalid cross-device link")):
            with self.assertRaisesRegex(canonical.Unavailable, "cross-device"):
                self.relink(second)
        self.assertEqual({p: p.stat().st_ino for p, _ in paths(second)}, before)
        self.assertFalse(list(second.rglob(".relink-*")))

    def test_probe_failure_is_unavailable(self):
        checkout = self.checkout("w", "TauCeti.A")
        canonical.probe(checkout, self.root / "store", canonical.store(self.pool))
        self.assertFalse(list(checkout.rglob(".link-probe-*")))
        with patch.object(canonical.os, "link", side_effect=OSError(errno.EXDEV, "Invalid cross-device link")):
            with self.assertRaisesRegex(canonical.Unavailable, "hard links unavailable"):
                canonical.probe(checkout, self.root / "store", canonical.store(self.pool))
        # Through a namespace prefix too: here a plain `env` command that runs the probe.
        canonical.probe(checkout, self.root / "store", canonical.store(self.pool), prefix=["env"], env=dict(os.environ))
        self.assertFalse(list((self.root / "store/artifacts").glob(".link-probe-*")))

    @unittest.skipUnless(sys.platform == "linux", "process discovery uses /proc")
    def test_lake_writers_skip_relinking_but_servers_do_not(self):
        checkout = self.checkout("w", "TauCeti.A")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()

        def named(name, *args, cwd):
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    f"import time, ctypes; ctypes.CDLL(None).prctl(15, b'{name}', 0, 0, 0); time.sleep(30)",
                    *args,
                ],
                cwd=cwd,
            )
            self.addCleanup(process.wait)
            self.addCleanup(process.kill)
            return process

        server = named("lean", "--server", cwd=checkout)
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], cwd=checkout)
        self.addCleanup(bystander.wait)
        self.addCleanup(bystander.kill)
        time.sleep(0.3)
        self.assertEqual(canonical.writers(checkout), [])
        self.assertNotIn("skipped", self.relink(checkout))
        # `lake -d <checkout>` from elsewhere names the checkout by argument, not cwd.
        builder = named("lake", "-d", str(checkout), "build", cwd=elsewhere)
        for _ in range(100):
            if builder.pid in canonical.writers(checkout):
                break
            time.sleep(0.05)
        self.assertNotIn(server.pid, canonical.writers(checkout))
        module(checkout, "TauCeti.B", "same")
        report = self.relink(checkout)
        self.assertIn("name the checkout", report["skipped"])
        self.assertFalse(any(n.startswith(lake_hash(b"")) for n in os.listdir(canonical.store(self.pool) / "objects")))

    def test_eviction_respects_links_leases_and_the_object_lock(self):
        from tauceti_worker import retention

        live = self.checkout("live", "TauCeti.A")
        self.relink(live)
        gone = self.checkout("gone", "TauCeti.B", seed="other")
        self.relink(gone)
        shutil.rmtree(gone)
        objects = canonical.store(self.pool) / "objects"
        b_names = {n for n in os.listdir(objects)} - {n for _, n in paths(live)}
        report = retention.fresh_report(time.time())

        def sweep(**kwargs):
            return canonical.sweep(self.pool, report, lifetime=3 * 86400, remove=retention.remove, **kwargs)

        sweep()  # The removed checkout's lease still protects its names.
        self.assertTrue(all((objects / n).exists() for n in b_names))
        with canonical.object_lock(canonical.store(self.pool), sorted(b_names)[0]):
            sweep(urgent=True)  # A relink holding the shared lock wins against eviction.
        self.assertTrue((objects / sorted(b_names)[0]).exists())
        sweep(urgent=True)
        self.assertFalse(any((objects / n).exists() for n in b_names))
        self.assertFalse(any(canonical.sidecar(canonical.store(self.pool), n).exists() for n in b_names))
        # Objects a live checkout links are never evicted, under pressure or not.
        self.assertTrue(all((objects / n).exists() for _, n in paths(live)))

    def test_gc_counts_the_namespace_once_and_evicts_adopted_aliases(self):
        checkout = self.checkout("w", "TauCeti.A")
        olean, name = next((p, n) for p, n in paths(checkout) if p.name == "A.olean")
        legacy = self.pool / "artifacts" / name
        legacy.parent.mkdir(parents=True)
        shutil.copyfile(olean, legacy)
        self.relink(checkout)
        details = {}
        totals = cache_storage.inventory([self.pool, checkout / ".lake"], details=details)
        row = details[(legacy.stat().st_dev, legacy.stat().st_ino)]
        self.assertEqual(row[1], 3)  # objects/, artifacts/ and the checkout: counted once.
        # details keeps only hard-linked inodes; single-link files are totalled without being kept.
        singles = sum(
            info.st_blocks * 512
            for root in (self.pool, checkout / ".lake")
            for path in root.rglob("*")
            if not path.is_symlink() and path.is_file() and (info := path.stat()).st_nlink == 1
        )
        self.assertEqual(
            sum(r["managed_bytes"] for r in totals.values()), sum(r[0] for r in details.values()) + singles
        )
        shutil.rmtree(checkout)
        for lease in (canonical.store(self.pool) / "uses").glob("*"):
            lease.unlink()
        from tauceti_worker import retention

        canonical.sweep(self.pool, retention.fresh_report(time.time()), lifetime=1, remove=retention.remove)
        self.assertFalse(legacy.exists())
        self.assertFalse((canonical.store(self.pool) / "objects" / name).exists())

    @unittest.skipUnless(shutil.which("lean") and shutil.which("lake"), "Lean/Lake needed for native fixture")
    def test_real_lake_stays_up_to_date_after_relinking(self):
        # Pin the production toolchain where elan has it, so this exercises the deployed Lake.
        toolchain = os.environ.get("TAUCETI_TEST_LEAN_TOOLCHAIN", "leanprover/lean4:v4.36.0-rc2")
        try:
            prefix = Path(
                subprocess.check_output(
                    ["lean", "+" + toolchain, "--print-prefix"], text=True, stderr=subprocess.DEVNULL, timeout=60
                ).strip()
            )
        except (OSError, subprocess.SubprocessError):
            self.skipTest(f"toolchain {toolchain} unavailable")
        env = dict(os.environ, PATH=str(prefix / "bin") + ":" + os.environ["PATH"], LAKE_ARTIFACT_CACHE="1")

        def project(name):
            path = self.root / name
            (path / "Fx").mkdir(parents=True)
            (path / "lakefile.toml").write_text('name = "fx"\n[[lean_lib]]\nname = "Fx"\n')
            (path / "lean-toolchain").write_text(toolchain + "\n")
            (path / "Fx/A.lean").write_text("module\npublic def a : Nat := 1\n")
            (path / "Fx.lean").write_text("module\npublic import Fx.A\npublic def b : Nat := a + 1\n")
            return path

        def lake(path, *args):
            return subprocess.run(
                [str(prefix / "bin/lake"), *args],
                cwd=path,
                env=dict(env, LAKE_CACHE_DIR=str(self.root / (path.name + "-store"))),
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )

        first, second = project("first"), project("second")
        for path in (first, second):
            result = lake(path, "build", "Fx")
            self.assertEqual(result.returncode, 0, result.stdout)
        try:
            # Relinking defers every decision without the helper, so there is nothing to check.
            cache.native(first, env, self.pool)
        except (OSError, subprocess.SubprocessError) as error:
            self.skipTest(f"Lake hash helper cannot be built with {toolchain}: {error}")
        self.assertTrue(list(first.rglob("*.setup.json")))
        self.assertNotEqual(
            (first / ".lake/build/lib/lean/Fx/A.olean").stat().st_ino,
            (second / ".lake/build/lib/lean/Fx/A.olean").stat().st_ino,
        )
        for path in (first, second):
            report = canonical.relink(path, self.root / (path.name + "-store"), self.pool, env=env, sweep_private=True)
            self.assertNotIn("unverified", report)
        self.assertFalse(list(first.rglob("*.setup.json")))
        self.assert_one_inode(first, second)
        store_copy = self.root / "second-store/artifacts" / paths(second)[0][1]
        self.assertEqual(store_copy.stat().st_ino, paths(second)[0][0].stat().st_ino)
        for path in (first, second):
            result = lake(path, "build", "--no-build", "Fx")
            self.assertEqual(result.returncode, 0, result.stdout)
            result = lake(path, "build", "Fx")
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertNotIn("Built", result.stdout)
            self.assertNotIn("Unpacked", result.stdout)
        # A rebuild in one checkout never writes the shared inode in place.
        olean = second / ".lake/build/lib/lean/Fx/A.olean"
        before = (first / ".lake/build/lib/lean/Fx/A.olean").read_bytes()
        (second / "Fx/A.lean").write_text("module\npublic def a : Nat := 1\npublic def changed : Nat := 2\n")
        result = lake(second, "build", "Fx")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertTrue(olean.read_bytes() != before, "the rebuild must produce a different olean")
        self.assertTrue((first / ".lake/build/lib/lean/Fx/A.olean").read_bytes() == before)


if __name__ == "__main__":
    unittest.main()
