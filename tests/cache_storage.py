"""Storage policy fixtures: no real fleet paths, service calls, or GitHub requests."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tauceti_worker import cache_storage as storage
from tauceti_worker import config, retention
from tauceti_worker import expanded_cache as cache
from tauceti_worker.runtime_status import atomic_json


class Storage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.pool = self.root / "pool"
        self.env = patch.dict(
            os.environ,
            {
                "TAUCETI_BUILD_CACHE_ROOT": str(self.pool),
                "TAUCETI_ACTIVITY_DIR": str(self.root / "activity"),
                "TAUCETI_SHARED_MATHLIB_ROOT": str(self.root / "mathlib-builds"),
                "HOME": str(self.root / "home"),
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("TAUCETI_CACHE_FREE_FLOOR_GIB", None)  # the default floor, on the mocked disk below
        from tauceti_worker import activity

        assert cache.root() == self.pool and activity.root() == self.root / "activity", "unisolated test"
        storage.initialize(self.pool)
        real_usage = shutil.disk_usage(self.root)
        usage = shutil._ntuple_diskusage(real_usage.total, real_usage.total // 2, real_usage.total // 2)
        mock_usage = patch.object(storage.shutil, "disk_usage", return_value=usage)
        mock_usage.start()
        self.addCleanup(mock_usage.stop)

    def entry(self, key="a" * 16, age=0):
        path = self.pool / "entries" / key
        path.mkdir(parents=True)
        (path / "data").write_bytes(b"x" * 8192)
        atomic_json(path / "entry.json", {"data": {}})
        os.utime(path / "entry.json", (time.time() - age,) * 2)
        return path

    def working_set(self):
        """A just-reused entry: the pool's working set, which urgent collection above critical
        headroom keeps, is the entries reused within ``WORKING_SET`` of it."""
        self.entry("9" * 16, age=storage.WORKING_SET_SETTLED + 60)  # no hydration under way
        return self.entry("f" * 16)

    @property
    def inventory_record(self):
        return self.root / "activity/cache-inventory.json"

    def age_inventory(self, **seconds):
        record = json.loads(self.inventory_record.read_text())
        atomic_json(self.inventory_record, dict(record, **{key: record[key] - value for key, value in seconds.items()}))

    def test_ownership_and_symlinks(self):
        foreign = self.root / "operator"
        foreign.mkdir()
        (foreign / "unrelated").write_text("keep")
        with self.assertRaises(ValueError):
            storage.initialize(foreign)
        alias = self.root / "alias"
        alias.symlink_to(foreign)
        with self.assertRaises(ValueError):
            storage.initialize(alias)
        self.assertFalse((foreign / "owner.json").exists())

    def test_inventory_counts_hardlinks_once_and_never_follows_symlinks(self):
        first = self.root / "a"
        first.mkdir()
        source = first / "payload"
        source.write_bytes(b"x" * 8192)
        second = self.root / "b"
        second.mkdir()
        os.link(source, second / "copy")
        (first / "outside").symlink_to("/etc")
        row = storage.inventory([first, second])[source.stat().st_dev]
        self.assertEqual(row["managed_bytes"], source.stat().st_blocks * 512)
        self.assertEqual(row["externally_linked_bytes"], 0)

    def test_inventory_remembers_only_hard_linked_inodes(self):
        mine, theirs, busy = (self.root / name for name in ("mine", "theirs", "busy"))
        for directory in (mine, theirs, busy):
            (directory / "deep" / "er").mkdir(parents=True)
        single = mine / "deep" / "er" / "single"
        single.write_bytes(b"s" * 12288)
        shared = mine / "shared"
        shared.write_bytes(b"h" * 8192)
        os.link(shared, theirs / "deep" / "shared")
        (busy / "deep" / "held").write_bytes(b"b" * 4096)
        (mine / "deep" / "link").symlink_to(single)
        (mine / "dirlink").symlink_to(busy)
        details, private = {}, {}
        totals = storage.inventory(
            [mine, theirs, busy],
            protected={busy},
            owners={mine: "w1", theirs: "w2"},
            details=details,
            private=private,
        )
        device = single.stat().st_dev
        size = lambda path: path.stat().st_blocks * 512  # noqa: E731
        row = totals[device]
        self.assertEqual(row["managed_bytes"], size(single) + size(shared) + size(busy / "deep" / "held"))
        self.assertEqual(row["named_bytes"], size(single) + 2 * size(shared) + size(busy / "deep" / "held"))
        self.assertEqual(row["unique_inodes"], 3)
        self.assertEqual(row["protected_bytes"], size(busy / "deep" / "held"))
        self.assertEqual(list(details), [(device, shared.stat().st_ino)])  # single links are not kept
        self.assertEqual(details[(device, shared.stat().st_ino)][4], {"w1": 1, "w2": 1})
        self.assertEqual(private, {(device, "w1"): size(single)})

    def test_a_walk_past_the_deadline_defers_and_deletes_nothing(self):
        old = self.entry(age=4 * 86400)
        with self.assertRaises(storage.InventoryDeferred):
            storage.inventory([self.pool], deadline=time.monotonic() - 1)
        result = storage.collect([], deadline=time.monotonic() - 1)  # a small pool, default interval
        self.assertEqual(result["deferred"], ["shared-cache-inventory", "shared-cache-deletion"])
        self.assertEqual(result["removed"], [])
        self.assertTrue(old.exists())
        self.assertEqual(json.loads(self.inventory_record.read_text())["deferrals"], 1)
        self.age_inventory(attempted_at=storage.INVENTORY_RETRY)  # the next attempt waits an hour
        self.assertFalse(storage.collect([], deadline=time.monotonic() + 600).get("deferred"))
        self.assertFalse(old.exists())
        self.assertNotIn("deferrals", json.loads(self.inventory_record.read_text()))

    def test_a_deferred_walk_still_deletes_expired_entries(self):
        old = self.entry(age=4 * 86400)
        with patch.object(storage, "inventory", side_effect=storage.InventoryDeferred("inventory deadline")):
            result = storage.collect([], deadline=time.monotonic() + 600)
        self.assertEqual(result["deferred"], ["shared-cache-inventory"])
        self.assertFalse(old.exists())

    def test_an_expired_entry_reused_before_its_lock_is_taken_is_kept(self):
        old = self.entry(age=4 * 86400)
        real = cache.locked

        def reused_first(pool, key, **kwargs):
            # A round hydrated the entry (refreshing its stamp) after the collector sorted it as
            # expired but before the collector's exclusive lock.
            if key == old.name:
                os.utime(old / "entry.json", None)
            return real(pool, key, **kwargs)

        with patch.object(cache, "locked", reused_first):
            result = storage.collect([], deadline=time.monotonic() + 600)
        self.assertTrue((old / "entry.json").is_file())
        self.assertNotIn(str(old), result["removed"])

    def test_overlapping_roots_still_count_each_file_once(self):
        outer = self.root / "outer"
        inner = outer / "inner"
        inner.mkdir(parents=True)
        (inner / "single").write_bytes(b"s" * 8192)
        details, private = {}, {}
        totals = storage.inventory(
            [outer, inner], protected={inner}, owners={outer: "w1"}, details=details, private=private
        )
        info = (inner / "single").stat()
        row = totals[info.st_dev]
        self.assertEqual(row["managed_bytes"], info.st_blocks * 512)
        self.assertEqual(row["unique_inodes"], 1)
        self.assertEqual(row["named_bytes"], 2 * info.st_blocks * 512)
        self.assertEqual(row["protected_bytes"], info.st_blocks * 512)
        self.assertTrue(details[(info.st_dev, info.st_ino)][3])  # protected through the inner root
        self.assertEqual(private, {})

    def test_overlap_is_found_past_siblings_and_repeated_spellings(self):
        base = self.root / "x"
        for name in ("a/inner", "a-aux"):
            (base / name).mkdir(parents=True)
        (base / "alias").symlink_to(base / "a")
        self.assertTrue(storage._overlapping([base / "a", base / "a-aux", base / "a/inner"]))
        self.assertTrue(storage._overlapping([base / "a", base / "alias"]))
        self.assertFalse(storage._overlapping([base / "a", base / "a-aux"]))

    def test_an_aggregation_finishing_past_the_deadline_defers(self):
        (self.root / "many").mkdir()
        for index in range(3):
            (self.root / "many" / f"f{index}").write_bytes(b"x")
            os.link(self.root / "many" / f"f{index}", self.root / "many" / f"g{index}")
        moments = iter([0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 10.0, 10.0, 10.0, 10.0])
        with (
            patch.object(storage, "INVENTORY_CHECK_EVERY", 1),
            patch.object(storage.time, "monotonic", side_effect=lambda: next(moments, 10.0)),
        ):
            details = {}
            with self.assertRaises(storage.InventoryDeferred):
                storage.inventory([self.root / "many"], details=details, deadline=5.0)
        self.assertEqual(details, {})  # nothing handed back from a deferred inventory

    def test_a_directory_swapped_for_a_link_mid_walk_is_not_followed(self):
        root, outside = self.root / "walked", self.root / "outside"
        (root / "sub").mkdir(parents=True)
        (root / "file").write_bytes(b"f" * 4096)
        outside.mkdir()
        (outside / "foreign").write_bytes(b"x" * 4096)
        walk = storage._scan(root, storage._Clock(None))
        first = next(walk)  # the root's own listing; sub/ is opened only afterwards
        (root / "sub").rmdir()
        (root / "sub").symlink_to(outside)
        rest = list(walk)
        self.assertEqual([info.st_ino for info in [first, *rest]], [(root / "file").stat().st_ino])

    def test_age_cleanup_keeps_recent_and_busy_entries(self):
        recent = self.entry()
        old = self.entry("b" * 16, age=4 * 86400)
        busy = self.entry("c" * 16, age=4 * 86400)
        with cache.locked(self.pool, busy.name):
            result = storage.collect([])
        self.assertTrue(recent.exists())
        self.assertFalse(old.exists())
        self.assertTrue(busy.exists())
        self.assertFalse(result["errors"])

    def test_pressure_evicts_without_waiting_for_age(self):
        old = self.entry(age=3600)
        with patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001"}):
            result = storage.collect([])
        self.assertFalse(old.exists())
        self.assertIn("managed_bytes", result)
        self.assertIn("free_bytes", result["filesystems"][0])

    def test_pressure_reclaims_payloads_linked_only_by_pool_names(self):
        from tauceti_worker import canonical_store

        for disabled in (False, True):
            key = ("b" if disabled else "a") * 16
            name = ("d" if disabled else "c") * 16 + ".olean"
            entry = self.pool / "entries" / key
            entry.mkdir(parents=True)
            (entry / name).write_bytes(b"x" * 8192)
            atomic_json(entry / "entry.json", {"data": {}})
            os.utime(entry / "entry.json", (time.time() - storage.WORKING_SET - 4 * 3600,) * 2)  # colder
            for key, age in (
                ((("6", "7") if disabled else ("8", "9"))[0] * 16, storage.WORKING_SET_SETTLED + 60),
                (
                    (("6", "7") if disabled else ("8", "9"))[1] * 16,
                    0,
                ),
            ):
                self.entry(key, age=age)  # the working set, which an estimate never deletes for the cap
            legacy = self.pool / "artifacts" / name
            canonical = canonical_store.store(self.pool) / "objects" / name
            for alias in (legacy, canonical):
                alias.parent.mkdir(parents=True, exist_ok=True)
                os.link(entry / name, alias)  # Entry, legacy copy and canonical object: 3 links.
            if disabled:
                (canonical_store.store(self.pool) / "disabled").touch()  # Must not strand links.
            self.assertEqual(legacy.stat().st_nlink, 3)
            with patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001"}):
                storage.collect([], opened=set())
            self.assertFalse(entry.exists(), disabled)
            self.assertFalse(legacy.exists(), disabled)
            self.assertFalse(canonical.exists(), disabled)

    def test_pool_names_survive_while_a_worker_links_the_payload(self):
        from tauceti_worker import canonical_store

        entry = self.pool / "entries" / ("a" * 16)
        entry.mkdir(parents=True)
        name = "c" * 16 + ".olean"
        (entry / name).write_bytes(b"x" * 8192)
        atomic_json(entry / "entry.json", {"data": {}})
        os.utime(entry / "entry.json", (time.time() - 4 * 86400,) * 2)
        legacy = self.pool / "artifacts" / name
        canonical = canonical_store.store(self.pool) / "objects" / name
        for alias in (legacy, canonical):
            alias.parent.mkdir(parents=True, exist_ok=True)
            os.link(entry / name, alias)
        worker = self.root / "worker-store/artifacts"
        worker.mkdir(parents=True)
        os.link(entry / name, worker / name)
        storage.collect([], opened=set())
        self.assertFalse(entry.exists())  # The aged entry goes,
        self.assertTrue(canonical.exists() and legacy.exists())  # but a linked object stays.

    def test_dry_run_does_not_create_locks_or_change_files(self):
        self.entry(age=4 * 86400)

        def snapshot():
            return {str(p.relative_to(self.pool)): p.read_bytes() for p in self.pool.rglob("*") if p.is_file()}

        before = snapshot()
        storage.collect([], dry=True)
        self.assertEqual(snapshot(), before)

    def test_deleting_pool_links_does_not_claim_worker_bytes_freed(self):
        entry = self.entry(age=4 * 86400)
        private = self.root / "private"
        os.link(entry / "data", private)
        result = storage.collect([])
        self.assertFalse(entry.exists())
        self.assertEqual(private.read_bytes(), b"x" * 8192)
        self.assertGreaterEqual(result["reclaimed_bytes"], 0)

    def test_critical_hysteresis_recovers_without_human_and_preserves_active_rounds(self):
        cfg = SimpleNamespace(state=self.root)
        usage = shutil._ntuple_diskusage
        with (
            patch.object(storage.shutil, "disk_usage", return_value=usage(1000, 960, 40)),
            patch.object(retention, "request_cleanup"),
        ):
            with self.assertRaises(config.AdmissionUnavailable) as error:
                storage.admit(cfg)
            self.assertEqual(error.exception.state, "waiting-storage")
        with patch.object(storage.shutil, "disk_usage", return_value=usage(1000, 900, 100)):
            with self.assertRaises(config.AdmissionUnavailable):
                storage.admit(cfg)
        with patch.object(storage.shutil, "disk_usage", return_value=usage(1000, 800, 200)):
            storage.admit(cfg)
        self.assertFalse(list(self.pool.glob("critical-*.json")))

    def test_large_disk_recovers_old_latch_with_hundreds_of_gib_free(self):
        gib = 1024**3
        marker = self.root / "activity" / f"critical-{self.root.stat().st_dev}.json"
        atomic_json(marker, dict(active=True))
        with patch.object(
            storage.shutil, "disk_usage", return_value=shutil._ntuple_diskusage(3500 * gib, 3220 * gib, 280 * gib)
        ):
            storage.admit(SimpleNamespace(state=self.root))
        self.assertFalse(marker.exists())
        self.assertEqual(storage.headroom(3500 * gib, storage.CRITICAL), 20 * gib)
        self.assertEqual(storage.headroom(3500 * gib, storage.LOW, scaled=False), 40 * gib)

    def test_collection_reserves_grow_on_very_large_disks_but_admission_keeps_its_floor(self):
        # A 60 GiB host disk alarm must not fire before a large host's collector reclaims
        # anything (chungus2, decision 411); smaller disks keep the fixed and percentage reserves.
        gib = 1024**3
        for total, low, target in ((3500, 87.5, 105), (1000, 40, 60), (1600, 40, 60), (200, 30, 40)):
            self.assertEqual(storage.headroom(total * gib, storage.LOW), int(low * gib), total)
            self.assertEqual(storage.headroom(total * gib, storage.TARGET), int(target * gib), total)
            self.assertEqual(storage.headroom(total * gib, storage.CRITICAL), min(20 * gib, int(total * gib * 0.05)))
            self.assertEqual(storage.headroom(total * gib, storage.LOW, scaled=False), min(40, low) * gib, total)
        self.assertGreater(storage.headroom(3500 * gib, storage.LOW), 60 * gib)
        self.assertLess(storage.headroom(1599 * gib, storage.LOW), 41 * gib)

    def test_large_disk_admits_and_asks_for_collection_between_the_floors(self):
        gib = 1024**3
        marker = self.root / "activity" / f"critical-{self.root.stat().st_dev}.json"
        atomic_json(marker, dict(active=True))
        usage = shutil._ntuple_diskusage(3500 * gib, 3430 * gib, 70 * gib)
        with (
            patch.object(storage.shutil, "disk_usage", return_value=usage),
            patch.object(retention, "request_cleanup") as requested,
        ):
            storage.admit(SimpleNamespace(state=self.root))  # 70 GiB free: above the 40 GiB recovery
        requested.assert_called_once_with()  # and below the 87.5 GiB collection reserve
        self.assertFalse(marker.exists())

    def test_large_disk_collects_below_its_scaled_reserve(self):
        gib = 1024**3
        young = self.entry(age=storage.WORKING_SET + 4 * 3600)  # outside the working set
        self.working_set()
        usage = shutil._ntuple_diskusage(3500 * gib, 3430 * gib, 70 * gib)
        with patch.object(storage.shutil, "disk_usage", return_value=usage):
            result = storage.collect([])
        self.assertFalse(young.exists(), "70 GiB free on 3.5 TiB is pressure: no waiting for age")
        self.assertTrue(result["pressure"])
        kept = self.entry("b" * 16, age=3600)
        usage = shutil._ntuple_diskusage(3500 * gib, 3390 * gib, 110 * gib)
        with patch.object(storage.shutil, "disk_usage", return_value=usage):
            result = storage.collect([])
        self.assertTrue(kept.exists(), "110 GiB free is above the 105 GiB target")
        self.assertFalse(result["pressure"])

    def test_large_disk_collects_from_the_last_inventory_above_the_fixed_walk_trigger(self):
        gib = 1024**3
        usage = shutil._ntuple_diskusage(3500 * gib, 3430 * gib, 70 * gib)
        with patch.object(storage.shutil, "disk_usage", return_value=usage):
            storage.collect([])  # a fresh full inventory
            young = self.entry(age=storage.WORKING_SET + 4 * 3600)
            self.working_set()
            with patch.object(storage, "inventory", wraps=storage.inventory) as walked:
                result = storage.collect([])
        walked.assert_not_called()  # a walk waits for 60 GiB free, as on any fleet disk
        self.assertEqual(result["inventory"]["mode"], "estimated")
        self.assertFalse(young.exists())

    def test_the_canonical_sweep_is_not_urgent_once_bundle_deletion_restores_the_target(self):
        from tauceti_worker import canonical_store

        gib = 1024**3
        self.entry(age=storage.WORKING_SET + 4 * 3600)
        self.working_set()
        low = shutil._ntuple_diskusage(3500 * gib, 3430 * gib, 70 * gib)
        high = shutil._ntuple_diskusage(3500 * gib, 3390 * gib, 110 * gib)
        state = dict(usage=low)
        real_remove = retention.remove

        def remove(*args, **kwargs):
            state["usage"] = high
            return real_remove(*args, **kwargs)

        with (
            patch.object(storage.shutil, "disk_usage", side_effect=lambda path: state["usage"]),
            patch.object(retention, "remove", side_effect=remove),
            patch.object(canonical_store, "sweep", return_value=0) as sweep,
        ):
            storage.collect([])
        self.assertIs(state["usage"], high)
        self.assertFalse(sweep.call_args.kwargs["urgent"])

    def test_live_checkout_hardlinks_do_not_flush_pool_or_request_recycle(self):
        entry = self.entry()
        canonical = self.pool / "artifacts/data"
        canonical.parent.mkdir()
        os.link(entry / "data", canonical)
        state = self.root / "worker"
        current = state / "checkout/.lake"
        private = state / "home/.cache/lake"
        current.mkdir(parents=True)
        private.mkdir(parents=True)
        os.link(canonical, current / "data")
        os.link(canonical, private / "data")
        cfg = SimpleNamespace(wid="one", state=state, checkout=state / "checkout")
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001"}),
            patch.object(retention, "workspace_idle", return_value=False),
        ):
            storage.collect([cfg])
        self.assertTrue(entry.exists())
        request = json.loads((self.root / "activity/cache-pressure.json").read_text())
        self.assertFalse(request["workers"])
        self.assertEqual((current / "data").read_bytes(), b"x" * 8192)

    def module_entry(self, key, olean, shared):
        """An entry with its own .olean and a .c that is one inode with other entries' .c."""
        entry = self.pool / "entries" / key
        entry.mkdir(parents=True)
        (entry / olean).write_bytes(key.encode() * 512)
        os.link(shared, entry / shared.name)
        atomic_json(entry / "entry.json", {"data": {"o": [olean], "i": [], "c": shared.name}})
        return entry

    def busy_checkout(self, *paths):
        state = self.root / "worker"
        build = state / "checkout/.lake/build"
        build.mkdir(parents=True, exist_ok=True)
        for path in paths:
            os.link(path, build / path.name)
        return SimpleNamespace(wid="one", state=state, checkout=state / "checkout")

    def test_a_busy_checkout_protects_the_entry_it_uses_not_older_versions_sharing_a_file(self):
        shared = self.root / ("c" * 16 + ".c")
        shared.write_bytes(b"c" * 4096)
        current = self.module_entry("a" * 16, "1" * 16 + ".olean", shared)
        older = self.module_entry("b" * 16, "2" * 16 + ".olean", shared)
        cfg = self.busy_checkout(current / ("1" * 16 + ".olean"), shared)
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001"}),
            patch.object(retention, "workspace_idle", return_value=False),
        ):
            result = storage.collect([cfg])
        self.assertEqual(result["inventory"]["mode"], "full")
        self.assertTrue(current.exists())  # the checkout links its olean: in use
        self.assertFalse(older.exists())  # only its .c is the checkout's: not in use
        self.assertEqual((cfg.checkout / ".lake/build" / shared.name).read_bytes(), b"c" * 4096)

    def collect_busy(self, cfg, inventory=None):
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001"}),
            patch.object(retention, "workspace_idle", return_value=False),
            patch.object(storage, "inventory", inventory or storage.inventory),
        ):
            return storage.collect([cfg])

    def test_a_busy_checkout_linking_an_entrys_own_archive_protects_it(self):
        shared = self.root / ("c" * 16 + ".c")
        shared.write_bytes(b"c" * 4096)
        entry = self.module_entry("a" * 16, "1" * 16 + ".olean", shared)
        archive = entry / ("e" * 16 + ".ltar")
        archive.write_bytes(b"l" * 4096)
        data = json.loads((entry / "entry.json").read_text())["data"]
        atomic_json(entry / "entry.json", {"data": dict(data, l=archive.name)})
        self.collect_busy(self.busy_checkout(archive, shared))
        self.assertTrue(entry.exists())

    def test_an_entry_missing_a_listed_output_is_judged_by_every_file(self):
        shared = self.root / ("c" * 16 + ".c")
        shared.write_bytes(b"c" * 4096)
        entry = self.module_entry("a" * 16, "1" * 16 + ".olean", shared)
        data = json.loads((entry / "entry.json").read_text())["data"]
        atomic_json(entry / "entry.json", {"data": dict(data, o=data["o"] + ["2" * 16 + ".olean"])})
        self.collect_busy(self.busy_checkout(shared))
        self.assertTrue(entry.exists())

    def test_an_output_linked_after_the_walk_keeps_its_entry(self):
        shared = self.root / ("c" * 16 + ".c")
        shared.write_bytes(b"c" * 4096)
        olean = "1" * 16 + ".olean"
        entry = self.module_entry("a" * 16, olean, shared)
        cfg = self.busy_checkout(shared)
        walk = storage.inventory

        def walk_then_restore(*args, **kwargs):
            result = walk(*args, **kwargs)
            os.link(entry / olean, cfg.checkout / ".lake/build" / olean)  # a build restores it now
            return result

        self.collect_busy(cfg, walk_then_restore)
        self.assertTrue(entry.exists())

    def test_an_estimated_collection_decides_on_an_entrys_outputs_alone(self):
        storage.collect([])
        shared = self.root / ("c" * 16 + ".c")
        shared.write_bytes(b"c" * 4096)
        current = self.module_entry("a" * 16, "1" * 16 + ".olean", shared)
        older = self.module_entry("b" * 16, "2" * 16 + ".olean", shared)
        for entry in (current, older):
            os.utime(entry / "entry.json", (time.time() - 4 * 86400,) * 2)
        self.busy_checkout(current / ("1" * 16 + ".olean"), shared)
        result = storage.collect([])
        self.assertEqual(result["inventory"]["mode"], "estimated")
        self.assertTrue(current.exists())  # its olean is linked outside the pool: the inventory decides
        self.assertFalse(older.exists())

    def test_pressure_requests_one_old_worker_and_obeys_cooldown(self):
        configs = []
        for index in (1, 2, 3):
            state = self.root / str(index)
            private = state / "home/.cache/lake"
            private.mkdir(parents=True)
            (private / "unused").write_bytes(b"x" * 8192)
            atomic_json(state / "cache-generation.json", dict(started_at=index))
            configs.append(SimpleNamespace(wid=str(index), state=state, checkout=state / "checkout"))
        with (
            # Every collection here is a full inventory, as on a host whose cap is not yet confirmed.
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001", "TAUCETI_CACHE_CAP_INVENTORY_HOURS": "0"}),
            patch.object(storage, "MIN_PRIVATE_RECLAIM", 4096),
        ):
            with (
                retention.locked(configs[0].state / "round.lock"),
                retention.locked(configs[1].state / "round.lock"),
            ):
                self.assertEqual(storage.collect(configs)["private_reclamation_worker"], "3")
                # Without open-file observations no worker is known to have no loop: a loop keeps
                # its Lake store, so those bytes select nobody.
                self.assertIsNone(storage.collect(configs, opened=None)["private_reclamation_worker"])
                with retention.locked(configs[2].state / "round.lock"):
                    self.assertEqual(storage.collect(configs)["private_reclamation_worker"], "1")
            first = storage.collect(configs)
            self.assertEqual(first["private_reclamation_worker"], "1")
            atomic_json(configs[0].state / "cache-generation.json", dict(started_at=1, last_pressure_at=time.time()))
            second = storage.collect(configs)
        self.assertEqual(second["private_reclamation_worker"], "2")

    def test_pressure_never_asks_a_live_loop_for_its_lake_store(self):
        configs = []
        for index in (1, 2):
            state = self.root / str(index)
            private = state / "home/.cache/lake"
            private.mkdir(parents=True)
            (private / "unused").write_bytes(b"x" * 8192)
            (state / "instance.lock").touch()
            atomic_json(state / "cache-generation.json", dict(started_at=index))
            configs.append(SimpleNamespace(wid=str(index), state=state, checkout=state / "checkout"))
        info = (configs[0].state / "instance.lock").stat()
        live = {(info.st_dev, info.st_ino)}  # worker 1's loop holds its instance lock
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001", "TAUCETI_CACHE_CAP_INVENTORY_HOURS": "0"}),
            patch.object(storage, "MIN_PRIVATE_RECLAIM", 4096),
        ):
            # Worker 1 started first, so it would be asked; its loop would refetch the store.
            self.assertEqual(storage.collect(configs, opened=live)["private_reclamation_worker"], "2")
            info = (configs[1].state / "instance.lock").stat()
            live.add((info.st_dev, info.st_ino))
            self.assertIsNone(storage.collect(configs, opened=live)["private_reclamation_worker"])

    def test_private_pressure_collection_works_without_shared_cache(self):
        shutil.rmtree(self.pool)
        state = self.root / "worker"
        private = state / "home/.cache/lake"
        private.mkdir(parents=True)
        payload = private / "payload"
        payload.write_bytes(b"x" * 8192)
        cfg = SimpleNamespace(wid="one", state=state, checkout=state / "checkout")
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001"}),
            patch.object(storage, "MIN_PRIVATE_RECLAIM", 4096),
        ):
            result = storage.collect([cfg])
        request = json.loads((self.root / "activity/cache-pressure.json").read_text())
        self.assertGreater(request["until"], time.time())
        self.assertTrue(payload.exists())  # The worker reclaims it at its safe boundary.
        self.assertGreater(result["managed_bytes"], 0)
        self.assertFalse(self.pool.exists())

    def test_full_checkout_filesystem_defers_even_when_state_filesystem_has_space(self):
        checkout = self.root / "scratch-checkout"
        checkout.mkdir()
        real_stat = Path.stat

        def metadata(path, *args, **kwargs):
            info = real_stat(path, *args, **kwargs)
            if path == checkout:
                return SimpleNamespace(st_dev=info.st_dev + 1)
            return info

        def usage(path):
            return (
                shutil._ntuple_diskusage(1000, 960, 40)
                if path == checkout
                else shutil._ntuple_diskusage(1000, 500, 500)
            )

        cfg = SimpleNamespace(state=self.root, checkout=checkout)
        with (
            patch.object(Path, "stat", metadata),
            patch.object(storage.shutil, "disk_usage", side_effect=usage),
            patch.object(retention, "request_cleanup"),
        ):
            with self.assertRaises(config.AdmissionUnavailable) as error:
                storage.admit(cfg)
        self.assertEqual(error.exception.state, "waiting-storage")

    def test_resume_interrupted_delete_and_preserve_operator_cache(self):
        entry = self.entry(age=4 * 86400)
        pending = entry.with_name(entry.name + ".retention-deleting")
        entry.rename(pending)
        operator = self.root / "operator-cache"
        operator.mkdir()
        (operator / "old.ltar").write_text("keep")
        storage.collect([])
        self.assertFalse(pending.exists())
        self.assertEqual((operator / "old.ltar").read_text(), "keep")

    def test_collections_between_full_inventories_reuse_the_last_one(self):
        storage.collect([])
        record = json.loads((self.root / "activity/cache-inventory.json").read_text())
        self.assertEqual(record["pool"], str(self.pool))
        with patch.object(storage, "inventory", side_effect=AssertionError("walked")):
            result = storage.collect([])
        self.assertEqual(result["inventory"]["mode"], "estimated")
        self.assertIn("managed_bytes", result)
        later = time.time() + storage.INVENTORY_INTERVAL
        with patch.object(storage, "inventory", wraps=storage.inventory) as walked:
            result = storage.collect([], now=later)
        self.assertEqual((walked.call_count, result["inventory"]["reason"]), (1, "interval"))

    def test_low_free_space_or_growth_past_the_cap_takes_a_full_inventory(self):
        storage.collect([])
        total = shutil.disk_usage(self.root).total
        near = shutil._ntuple_diskusage(total, total - storage.headroom(total, storage.TARGET, scaled=False) + 1, 0)
        near = near._replace(free=storage.headroom(total, storage.TARGET, scaled=False) - 1)
        with (
            patch.object(storage.shutil, "disk_usage", return_value=near),
            patch.object(storage, "inventory", wraps=storage.inventory) as walked,
        ):
            result = storage.collect([])
        self.assertEqual((walked.call_count, result["inventory"]["reason"]), (1, "free space"))
        record = json.loads((self.root / "activity/cache-inventory.json").read_text())
        row = next(iter(record["devices"].values()))
        usage, cap = storage.limits(self.pool)
        row["used_bytes"] = usage.total - usage.free - cap  # as if the device had since grown by the cap
        atomic_json(self.root / "activity/cache-inventory.json", record)
        with patch.object(storage, "inventory", wraps=storage.inventory) as walked:
            result = storage.collect([])
        self.assertEqual((walked.call_count, result["inventory"]["reason"]), (1, "cap"))

    def test_an_estimated_collection_keeps_entries_linked_outside_the_pool(self):
        storage.collect([])
        entry = self.entry(age=4 * 86400)
        lone = self.entry("b" * 16, age=4 * 86400)
        private = self.root / "private"
        os.link(entry / "data", private)
        result = storage.collect([])
        self.assertEqual(result["inventory"]["mode"], "estimated")
        self.assertTrue(entry.exists())  # a checkout may still be using it: the full inventory decides
        self.assertFalse(lone.exists())  # expiry of unlinked entries does not wait
        storage.collect([], now=time.time() + storage.INVENTORY_INTERVAL)
        self.assertFalse(entry.exists())
        self.assertEqual(private.read_bytes(), b"x" * 8192)

    def test_a_deferred_full_inventory_is_retried_after_a_growing_pause(self):
        storage.collect([])
        self.age_inventory(at=storage.INVENTORY_INTERVAL, attempted_at=storage.INVENTORY_INTERVAL)
        deferred = patch.object(storage, "inventory", side_effect=storage.InventoryDeferred("inventory deadline"))
        with deferred:
            self.assertEqual(storage.collect([])["inventory"]["mode"], "deferred")
        with patch.object(storage, "inventory", side_effect=AssertionError("walked")):
            self.assertEqual(storage.collect([])["inventory"]["mode"], "estimated")
        self.age_inventory(attempted_at=storage.INVENTORY_RETRY)
        with deferred:
            self.assertEqual(storage.collect([])["inventory"]["mode"], "deferred")
        self.age_inventory(attempted_at=storage.INVENTORY_RETRY)  # the second wait is two hours
        with patch.object(storage, "inventory", side_effect=AssertionError("walked")):
            storage.collect([])
        self.age_inventory(attempted_at=storage.INVENTORY_RETRY)
        with patch.object(storage, "inventory", wraps=storage.inventory) as walked:
            storage.collect([])
        self.assertEqual(walked.call_count, 1)

    def test_entries_linked_outside_the_pool_still_expire_without_a_recent_inventory(self):
        with patch.object(storage, "inventory", side_effect=storage.InventoryDeferred("inventory deadline")):
            storage.collect([])  # never a complete inventory, as on a host whose walk never fits
        entry = self.entry(age=4 * 86400)
        os.link(entry / "data", self.root / "private")
        with patch.object(storage, "inventory", side_effect=AssertionError("walked")):
            result = storage.collect([])
        self.assertEqual(result["inventory"]["mode"], "unknown")
        self.assertFalse(entry.exists())
        self.inventory_record.unlink()
        storage.collect([])  # a complete inventory, then only deferred ones for a day
        self.age_inventory(at=2 * storage.INVENTORY_INTERVAL)
        atomic_json(self.inventory_record, dict(json.loads(self.inventory_record.read_text()), deferrals=1))
        stale = self.entry("b" * 16, age=4 * 86400)
        os.link(stale / "data", self.root / "private2")
        with patch.object(storage, "inventory", side_effect=AssertionError("walked")):
            self.assertEqual(storage.collect([])["inventory"]["mode"], "estimated")
        self.assertFalse(stale.exists())

    def test_after_a_deferred_inventory_the_walk_may_use_the_whole_run(self):
        start = time.monotonic()
        with patch.object(storage, "inventory", wraps=storage.inventory) as walked:
            storage.collect([], deadline=start + 400, run_deadline=start + 1000)
        self.assertLess(walked.call_args.kwargs["deadline"], start + 400)  # half the collection's slice
        with patch.object(storage, "inventory", side_effect=storage.InventoryDeferred("inventory deadline")):
            storage.collect([], now=time.time() + storage.INVENTORY_INTERVAL)
        self.age_inventory(attempted_at=storage.INVENTORY_RETRY)
        with patch.object(storage, "inventory", wraps=storage.inventory) as walked:
            result = storage.collect(
                [], now=time.time() + storage.INVENTORY_INTERVAL, deadline=start + 400, run_deadline=start + 1000
            )
        self.assertGreaterEqual(walked.call_args.kwargs["deadline"], start + 940)
        self.assertEqual(result["inventory"]["mode"], "full")
        with patch.object(storage, "inventory", side_effect=storage.InventoryDeferred("inventory deadline")):
            storage.collect([], now=time.time() + 2 * storage.INVENTORY_INTERVAL)
        total = shutil.disk_usage(self.root).total
        low = shutil._ntuple_diskusage(total, total, storage.headroom(total, storage.TARGET, scaled=False) - 1)
        with (
            patch.object(storage.shutil, "disk_usage", return_value=low),
            patch.object(storage, "inventory", wraps=storage.inventory) as walked,
        ):
            storage.collect([], deadline=start + 400, run_deadline=start + 1000)
        self.assertLess(walked.call_args.kwargs["deadline"], start + 400)  # deletion is urgent: no extension

    def test_a_deferred_walk_for_the_cap_alone_may_use_the_whole_run(self):
        start = time.monotonic()
        with patch.object(storage, "_plan", return_value=("full", "cap")):
            with patch.object(storage, "inventory", wraps=storage.inventory) as walked:
                storage.collect([], deadline=start + 400, run_deadline=start + 1000)
            self.assertLess(walked.call_args.kwargs["deadline"], start + 400)  # no deferral yet: half the slice
            with patch.object(storage, "inventory", side_effect=storage.InventoryDeferred("inventory deadline")):
                storage.collect([], deadline=start + 400, run_deadline=start + 1000)
            # After a deferral, with no long walk yet, the first one is due at once.
            with patch.object(
                storage, "inventory", side_effect=storage.InventoryDeferred("inventory deadline")
            ) as walked:
                storage.collect([], deadline=start + 400, run_deadline=start + 1000)
            self.assertGreaterEqual(walked.call_args.kwargs["deadline"], start + 940)
            # A long walk that missed: short walks, so deletion keeps its time, until the backoff
            # from it has elapsed, however often they rewrite attempted_at.
            for _ in range(3):
                with patch.object(
                    storage, "inventory", side_effect=storage.InventoryDeferred("inventory deadline")
                ) as walked:
                    storage.collect([], deadline=start + 400, run_deadline=start + 1000)
                self.assertLess(walked.call_args.kwargs["deadline"], start + 400)
            wait = storage._retry_wait(json.loads(self.inventory_record.read_text()))
            self.age_inventory(extended_at=wait)
            with patch.object(storage, "inventory", wraps=storage.inventory) as walked:
                result = storage.collect([], deadline=start + 400, run_deadline=start + 1000)
        self.assertGreaterEqual(walked.call_args.kwargs["deadline"], start + 940)
        self.assertNotIn("extended_at", json.loads(self.inventory_record.read_text()))
        self.assertTrue(storage._retry_due(dict(deferrals=1, extended_at=10**400), time.time()))
        self.assertIsNotNone(walked.call_args.kwargs["abort"])  # space running short still stops it
        self.assertEqual(result["inventory"]["mode"], "full")

    def test_space_running_short_stops_a_long_walk_and_gives_deletion_the_run(self):
        storage.collect([])
        with patch.object(storage, "inventory", side_effect=storage.InventoryDeferred("inventory deadline")):
            storage.collect([], now=time.time() + storage.INVENTORY_INTERVAL)
        self.age_inventory(attempted_at=storage.INVENTORY_RETRY)
        old = self.entry(age=4 * 86400)
        total = shutil.disk_usage(self.root).total
        low = shutil._ntuple_diskusage(total, total, storage.headroom(total, storage.TARGET, scaled=False) - 1)
        seen = {}

        def walk(*args, abort=None, **kwargs):
            with patch.object(storage.shutil, "disk_usage", return_value=low):
                seen["aborted"] = abort is not None and abort()
            raise storage.InventoryDeferred("disk pressure")

        start = time.monotonic()
        with (
            patch.object(storage, "INVENTORY_PRESSURE_CHECK", 0),
            patch.object(storage, "inventory", side_effect=walk),
        ):
            # The collection's own slice is already over, as after a long walk; the run's is not.
            result = storage.collect(
                [], now=time.time() + storage.INVENTORY_INTERVAL, deadline=start - 1, run_deadline=start + 600
            )
        self.assertTrue(seen["aborted"])
        self.assertEqual(result["inventory"]["mode"], "deferred")
        self.assertNotIn("shared-cache-deletion", result["deferred"])
        self.assertFalse(old.exists())

    def test_a_cap_already_found_exceeded_is_rewalked_only_after_a_pause(self):
        tiny = patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001"})
        with tiny:
            first = storage.collect([])
            self.assertEqual(first["inventory"]["mode"], "full")
            self.assertGreater(first["inventory"]["names_walked"], 0)
            for _ in range(3):  # every round start asks for a collection
                with patch.object(storage, "inventory", side_effect=AssertionError("walked")):
                    result = storage.collect([])
                self.assertEqual(result["inventory"]["mode"], "estimated")
                self.assertTrue(result["pressure"])  # still over the cap: deletion stays urgent
                self.assertNotIn("names_walked", result["inventory"])
            self.age_inventory(at=storage.CAP_INVENTORY_INTERVAL)
            with patch.object(storage, "inventory", wraps=storage.inventory) as walked:
                result = storage.collect([])
            self.assertEqual((walked.call_count, result["inventory"]["reason"]), (1, "cap"))
            self.age_inventory(at=3600)
            with (
                patch.dict(os.environ, {"TAUCETI_CACHE_CAP_INVENTORY_HOURS": "1"}),
                patch.object(storage, "inventory", wraps=storage.inventory) as walked,
            ):
                result = storage.collect([])
            self.assertEqual((walked.call_count, result["inventory"]["reason"]), (1, "cap"))

    def test_low_free_space_still_walks_at_once_while_the_cap_waits(self):
        with patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001"}):
            storage.collect([])
            total = shutil.disk_usage(self.root).total
            low = shutil._ntuple_diskusage(total, total, storage.headroom(total, storage.TARGET, scaled=False) - 1)
            with (
                patch.object(storage.shutil, "disk_usage", return_value=low),
                patch.object(storage, "inventory", wraps=storage.inventory) as walked,
            ):
                result = storage.collect([])
        self.assertEqual((walked.call_count, result["inventory"]["reason"]), (1, "free space"))

    def test_an_estimated_collection_over_the_cap_still_deletes_what_only_the_pool_holds(self):
        with patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001"}):
            storage.collect([])
            young = self.entry(age=storage.WORKING_SET + 4 * 3600)  # over the cap, unexpired entries go too
            kept = self.working_set()  # but not the working set: an estimate may overstate the cap's overage
            linked = self.entry("b" * 16, age=4 * 86400)
            os.link(linked / "data", self.root / "private")
            with patch.object(storage, "inventory", side_effect=AssertionError("walked")):
                result = storage.collect([])
        self.assertEqual(result["inventory"]["mode"], "estimated")
        self.assertFalse(young.exists())
        self.assertTrue(kept.exists())
        self.assertTrue(linked.exists())  # a checkout may be using it: the next full inventory decides

    def test_an_estimated_collection_keeps_the_last_full_inventorys_reclamation_request(self):
        state = self.root / "1"
        private = state / "home/.cache/lake"
        private.mkdir(parents=True)
        (private / "unused").write_bytes(b"x" * 8192)
        atomic_json(state / "cache-generation.json", dict(started_at=1))
        cfg = SimpleNamespace(wid="1", state=state, checkout=state / "checkout")
        request = self.root / "activity/cache-pressure.json"
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001"}),
            patch.object(storage, "MIN_PRIVATE_RECLAIM", 4096),
        ):
            self.assertEqual(storage.collect([cfg])["private_reclamation_worker"], "1")
            asked = json.loads(request.read_text())
            with patch.object(storage, "inventory", side_effect=AssertionError("walked")):
                result = storage.collect([cfg])
        self.assertEqual(result["inventory"]["mode"], "estimated")
        kept = json.loads(request.read_text())
        self.assertEqual((kept["requested_at"], kept["workers"]), (asked["requested_at"], ["1"]))
        self.assertGreaterEqual(kept["until"], asked["until"])
        later = time.time() + 5400  # the selected worker is still in a long round
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001"}),
            patch.object(storage, "inventory", side_effect=AssertionError("walked")),
        ):
            storage.collect([cfg], now=later)
        renewed = json.loads(request.read_text())
        self.assertEqual((renewed["requested_at"], renewed["workers"]), (asked["requested_at"], ["1"]))
        self.assertGreaterEqual(renewed["until"], later + 7200)
        storage.collect([cfg])  # under the cap again: the estimate clears the request
        self.assertEqual(json.loads(request.read_text())["workers"], [])

    def test_a_cap_met_by_deletion_is_not_pressure_in_the_next_estimate(self):
        old = self.entry(age=4 * 86400)
        (old / "data").write_bytes(b"x" * 4 * 1024**2)
        with patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": str(1 / 1024)}):  # 1 MiB
            first = storage.collect([])
            self.assertEqual(first["inventory"]["mode"], "full")
            self.assertFalse(old.exists())
            self.assertFalse(first["pressure"])
            row = next(iter(json.loads(self.inventory_record.read_text())["devices"].values()))
            self.assertLessEqual(row["managed_bytes"], 1024**2)
            with patch.object(storage, "inventory", side_effect=AssertionError("walked")):
                second = storage.collect([])
        self.assertEqual(second["inventory"]["mode"], "estimated")
        self.assertFalse(second["pressure"])

    def test_inventory_intervals_come_from_the_environment(self):
        self.assertEqual(
            (storage.inventory_interval(), storage.cap_inventory_interval()),
            (storage.INVENTORY_INTERVAL, storage.CAP_INVENTORY_INTERVAL),
        )
        with patch.dict(os.environ, {"TAUCETI_CACHE_INVENTORY_HOURS": "24", "TAUCETI_CACHE_CAP_INVENTORY_HOURS": "48"}):
            self.assertEqual((storage.inventory_interval(), storage.cap_inventory_interval()), (86400, 86400))
        for bad in ("-1", "nan", "soon"):
            with patch.dict(os.environ, {"TAUCETI_CACHE_INVENTORY_HOURS": bad}):
                self.assertEqual(storage.inventory_interval(), storage.INVENTORY_INTERVAL)
        self.assertIn("TAUCETI_CACHE_CAP_INVENTORY_HOURS", retention.COLLECTOR_ENV)

    def test_reclaim_cooldown_comes_from_the_environment(self):
        self.assertEqual(storage.reclaim_cooldown(), storage.RECLAIM_COOLDOWN)
        with patch.dict(os.environ, {"TAUCETI_CACHE_RECLAIM_COOLDOWN_HOURS": "3"}):
            self.assertEqual(storage.reclaim_cooldown(), 3 * 3600)
        with patch.dict(os.environ, {"TAUCETI_CACHE_RECLAIM_COOLDOWN_HOURS": "0"}):
            self.assertEqual(storage.reclaim_cooldown(), 0)
        for bad in ("-1", "nan", "soon"):
            with patch.dict(os.environ, {"TAUCETI_CACHE_RECLAIM_COOLDOWN_HOURS": bad}):
                self.assertEqual(storage.reclaim_cooldown(), storage.RECLAIM_COOLDOWN)
        self.assertIn("TAUCETI_CACHE_RECLAIM_COOLDOWN_HOURS", retention.COLLECTOR_ENV)

    def test_a_shorter_reclaim_cooldown_allows_the_same_worker_again(self):
        configs = []
        for index in (1, 2):
            state = self.root / str(index)
            private = state / "home/.cache/lake"
            private.mkdir(parents=True)
            (private / "unused").write_bytes(b"x" * 8192)
            generation = dict(started_at=index)
            if index == 1:
                generation["last_pressure_at"] = time.time() - 4 * 3600
            atomic_json(state / "cache-generation.json", generation)
            configs.append(SimpleNamespace(wid=str(index), state=state, checkout=state / "checkout"))
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001", "TAUCETI_CACHE_CAP_INVENTORY_HOURS": "0"}),
            patch.object(storage, "MIN_PRIVATE_RECLAIM", 4096),
        ):
            self.assertEqual(storage.collect(configs)["private_reclamation_worker"], "2")
            with patch.dict(os.environ, {"TAUCETI_CACHE_RECLAIM_COOLDOWN_HOURS": "3"}):
                self.assertEqual(storage.collect(configs)["private_reclamation_worker"], "1")

    def test_a_dry_run_records_no_inventory(self):
        storage.collect([], dry=True)
        self.assertFalse((self.root / "activity/cache-inventory.json").exists())

    # -- Below the low-water mark: idle workers' build trees go, then the entries they linked ------

    def free(self, bytes_free):
        total = shutil.disk_usage(self.root).total
        return patch.object(
            storage.shutil, "disk_usage", return_value=shutil._ntuple_diskusage(total, total, bytes_free)
        )

    def low_water(self, delta):
        return storage.headroom(shutil.disk_usage(self.root).total, storage.LOW, scaled=False) + delta

    def worker(self, wid, entry, *, parked=True):
        """A worker between rounds whose build tree (parked, as on a worktree host, or in its
        checkout) and Lake store link ``entry``'s payload, with a dependency checkout beside it."""
        state = self.root / "workers" / wid
        checkout = state / "checkout"
        lake = checkout.with_name("checkout.lake-between-rounds") if parked else checkout / ".lake"
        build, store = lake / "build", state / "home/.cache/lake"
        for directory in (build / "lib", store, lake / "packages/mathlib/.lake/build"):
            directory.mkdir(parents=True, exist_ok=True)
        os.link(entry / "data", build / "lib" / "data")
        os.link(entry / "data", store / "data")
        (lake / "packages/mathlib/.lake/build/Mathlib.olean").write_bytes(b"m" * 4096)
        (state / "round.lock").touch()
        return SimpleNamespace(wid=wid, state=state, checkout=checkout)

    def test_below_the_low_water_mark_idle_build_trees_go_and_free_their_pool_entries(self):
        idle_entry, in_checkout_entry, busy_entry = (
            self.entry(key, age=storage.WORKING_SET + 4 * 3600) for key in ("a" * 16, "b" * 16, "c" * 16)
        )
        self.working_set()
        idle = self.worker("idle", idle_entry)
        in_checkout = self.worker("in-checkout", in_checkout_entry, parked=False)
        busy = self.worker("busy", busy_entry)
        held = busy.state / "round.lock"
        opened = {(held.stat().st_dev, held.stat().st_ino)}  # its round holds round.lock open
        with (
            self.free(self.low_water(-1)),
            patch.object(storage, "inventory", side_effect=AssertionError("walked")),
        ):
            result = storage.collect([idle, in_checkout, busy], opened=opened)
        for cfg in (idle, in_checkout):
            lake = cfg.checkout.with_name("checkout.lake-between-rounds") if cfg is idle else cfg.checkout / ".lake"
            self.assertFalse((lake / "build").exists())
            self.assertEqual([path.name for path in cfg.state.glob("*retention-deleting")], [])
            self.assertFalse((cfg.state / "home/.cache/lake").exists())
            self.assertTrue((lake / "packages/mathlib/.lake/build/Mathlib.olean").exists())
        self.assertFalse(idle_entry.exists())  # only the pool linked it once the trees went
        self.assertFalse(in_checkout_entry.exists())
        busy_build = busy.checkout.with_name("checkout.lake-between-rounds") / "build/lib/data"
        self.assertEqual(busy_build.read_bytes(), b"x" * 8192)  # a round is running: untouched
        self.assertTrue((busy.state / "home/.cache/lake/data").exists())
        self.assertEqual(result["idle_build_trees"]["workers"], [str(idle.state), str(in_checkout.state)])
        self.assertEqual(result["inventory"]["mode"], "skipped")  # no walk this far below
        self.assertEqual(result["inventory"]["reason"], "low free space")
        self.assertNotIn("deferred", result)

    def test_a_worker_whose_round_lock_is_taken_keeps_its_build_tree(self):
        cfg = self.worker("one", self.entry())
        with self.free(self.low_water(-1)), retention.locked(cfg.state / "round.lock"):
            result = storage.collect([cfg], opened=set())
        self.assertTrue((cfg.checkout.with_name("checkout.lake-between-rounds") / "build/lib/data").exists())
        self.assertNotIn("idle_build_trees", result)
        self.assertIn(f"{cfg.state}: a round is running", result["protected"])

    def test_a_build_tree_a_process_uses_is_kept(self):
        cfg = self.worker("one", self.entry())
        build = cfg.checkout.with_name("checkout.lake-between-rounds") / "build"
        store = cfg.state / "home/.cache/lake"

        def users(self, path, *, after=None):
            return ["4242 lean"] if path == build else []

        with self.free(self.low_water(-1)), patch.object(retention.ProcessReferences, "users", users):
            result = storage.collect([cfg], opened=set())
        self.assertTrue((build / "lib/data").exists())
        self.assertTrue(store.exists())  # the store serves the checkout in use
        self.assertIn(f"{build}: in use", result["protected"])

    def test_a_process_working_in_the_checkout_keeps_its_build_tree(self):
        cfg = self.worker("one", self.entry(), parked=False)
        (cfg.checkout / "README.md").write_text("source")
        process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], cwd=cfg.checkout)
        self.addCleanup(process.wait)
        self.addCleanup(process.kill)
        with self.free(self.low_water(-1)):
            result = storage.collect([cfg], opened=set())
        self.assertTrue((cfg.checkout / ".lake/build/lib/data").exists())
        self.assertTrue((cfg.state / "home/.cache/lake/data").exists())
        self.assertNotIn("idle_build_trees", result)

    def test_a_parked_source_build_tree_goes_without_its_worktree(self):
        entry = self.entry(age=storage.WORKING_SET + 4 * 3600)
        self.working_set()
        cfg = self.worker("one", self.entry("b" * 16))
        parked = cfg.state / "sources/forgejo/checkout.lake-between-rounds/build"
        parked.mkdir(parents=True)
        os.link(entry / "data", parked / "data")
        with self.free(self.low_water(-1)):
            storage.collect([cfg], opened=set())
        self.assertFalse(parked.exists())
        self.assertFalse(entry.exists())

    def test_a_tree_two_configurations_claim_is_left(self):
        cfg = self.worker("one", self.entry())
        alias = SimpleNamespace(wid="one", state=self.root / "other-root/one", checkout=cfg.checkout)
        alias.state.mkdir(parents=True)
        with self.free(self.low_water(-1)):
            storage.collect([cfg, alias], opened=set())
        self.assertTrue((cfg.checkout.with_name("checkout.lake-between-rounds") / "build/lib/data").exists())
        self.assertFalse((cfg.state / "home/.cache/lake").exists())  # its own: one owner

    def test_an_estimate_is_not_used_once_build_trees_went(self):
        with patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": "0.000001"}):
            storage.collect([])
            cfg = self.worker("one", self.entry())
            young = self.entry("b" * 16, age=3600)
            calls = []

            def reclaim(configs, report, **kwargs):
                calls.append(configs)
                report["idle_build_trees"] = dict(workers=[str(cfg.state)], freed_bytes=0)
                return 0

            with patch.object(retention, "reclaim_idle_build_trees", reclaim):
                result = storage.collect([cfg], opened=set())
        self.assertEqual(calls, [[cfg]])
        self.assertEqual(
            (result["inventory"]["mode"], result["inventory"]["reason"]), ("skipped", "build trees reclaimed")
        )
        self.assertTrue(young.exists())  # not urgent from a stale estimate

    def test_without_open_file_observations_no_build_tree_goes(self):
        cfg = self.worker("one", self.entry())
        with self.free(self.low_water(-1)):
            storage.collect([cfg], opened=None)
        self.assertTrue((cfg.checkout.with_name("checkout.lake-between-rounds") / "build/lib/data").exists())

    def test_above_the_low_water_mark_build_trees_stay(self):
        entry = self.entry()
        cfg = self.worker("one", entry)
        with self.free(self.low_water(1)):
            result = storage.collect([cfg], opened=set())
        self.assertTrue((cfg.checkout.with_name("checkout.lake-between-rounds") / "build/lib/data").exists())
        self.assertTrue((cfg.state / "home/.cache/lake/data").exists())
        self.assertNotIn("idle_build_trees", result)
        self.assertEqual(result["inventory"]["mode"], "full")  # under the target: a walk decides

    def test_a_refilled_pool_survives_urgent_collection_while_its_worker_runs_and_after_it_stops(self):
        # chungus2, 26 December 2026 (ref 571): about 58 GiB refilled into the pool on a host with
        # 72 GB free and a 100 GiB floor. One run below the 40 GiB low-water mark used to drop the
        # idle worker's tree and then the whole pool, since no run could get back over the floor.
        refill = [self.entry(f"{index:016x}", age=7200 + index) for index in range(3)]  # 2 hours ago
        older = self.entry("e" * 16, age=storage.WORKING_SET + 5 * 3600)  # an earlier build's
        cfg = self.worker("one", refill[0])
        build = cfg.checkout.with_name("checkout.lake-between-rounds") / "build/lib/data"
        lock = cfg.state / "instance.lock"
        lock.touch()
        loop = {(lock.stat().st_dev, lock.stat().st_ino)}
        with patch.object(storage.shutil, "disk_usage", return_value=self.disk(67)):  # 72 GB
            result = storage.collect([cfg], opened=loop)  # its loop runs
            self.assertTrue(all(entry.exists() for entry in refill))
            self.assertTrue(build.exists())
            self.assertFalse(older.exists(), "outside the working set, under the floor: it goes")
            self.assertEqual(result["working_set_kept"], 3)
            for entry in refill:  # an hour later
                os.utime(entry / "entry.json", (time.time() - 4200,) * 2)
            storage.collect([cfg], opened=set())  # its loop has stopped
        self.assertTrue(all(entry.exists() for entry in refill))
        self.assertTrue(build.exists())  # above the low-water mark
        with patch.object(storage.shutil, "disk_usage", return_value=self.disk(36)):  # under 40 GiB
            result = storage.collect([cfg], opened=set())
        self.assertFalse(build.exists())
        self.assertEqual(result["idle_build_trees"]["workers"], [str(cfg.state)])
        self.assertTrue(all(entry.exists() for entry in refill), "the cliff: the working set stays")

    def test_critically_short_space_deletes_the_working_set_until_the_low_water_mark(self):
        # Admission's latch holds rounds back from 20 GiB free until 40 GiB: collection that kept the
        # working set again at 20 GiB would leave the host waiting for an operator.
        entries = [self.entry(f"{index:016x}", age=600 - index) for index in range(4)]
        state = dict(free=19)
        real_remove = retention.remove

        def remove(*args, **kwargs):
            state["free"] += 11
            return real_remove(*args, **kwargs)

        with (
            patch.object(storage.shutil, "disk_usage", side_effect=lambda path: self.disk(state["free"])),
            patch.object(retention, "remove", side_effect=remove),
        ):
            storage.collect([])
        self.assertEqual([entry.exists() for entry in entries], [False, False, True, True])  # 41 GiB
        self.assertEqual(state["free"], 41)

    def test_a_hydration_after_a_lull_keeps_the_build_it_is_reusing(self):
        built = [self.entry(f"{index:016x}", age=storage.WORKING_SET + 4 * 3600) for index in range(3)]
        self.entry("f" * 16, age=60)  # the first entries a new round's hydration reused
        with patch.object(storage.shutil, "disk_usage", return_value=self.disk(67)):
            storage.collect([])
        self.assertTrue(all(entry.exists() for entry in built))

    def test_a_hydration_under_way_past_the_hour_keeps_the_last_complete_build(self):
        # The build last hydrated in full, 11 hours ago, and a slow hydration that began 61 minutes
        # ago and has reused two batches since: its first batch must not count as the last build.
        for recorded in (True, False):
            with self.subTest(recorded=recorded), contextlib.ExitStack() as stack:
                shutil.rmtree(self.pool / "entries", ignore_errors=True)
                (self.pool / cache.HYDRATED).unlink(missing_ok=True)
                complete = [self.entry(f"{index:016x}", age=11 * 3600 + index) for index in range(3)]
                if recorded:
                    with patch.object(cache.time, "time", return_value=time.time() - 11 * 3600 - 60):
                        with cache.hydrating(self.pool):
                            pass
                    self.assertTrue((self.pool / cache.HYDRATED).is_file())
                with patch.object(cache.time, "time", return_value=time.time() - 3700):
                    stack.enter_context(cache.hydrating(self.pool))
                batches = [self.entry("e" * 16, age=3660), self.entry("f" * 16, age=60)]
                with patch.object(storage.shutil, "disk_usage", return_value=self.disk(67)):
                    result = storage.collect([])
                self.assertTrue(all(entry.exists() for entry in complete + batches))
                self.assertEqual(result["working_set_kept"], 5)

    def test_a_later_completion_does_not_displace_the_build_a_slow_hydration_reuses(self):
        complete = [self.entry(f"{index:016x}", age=11 * 3600 + index) for index in range(3)]
        with patch.object(cache.time, "time", return_value=time.time() - 11 * 3600 - 60), cache.hydrating(self.pool):
            pass
        with contextlib.ExitStack() as stack:
            with patch.object(cache.time, "time", return_value=time.time() - 3600):
                stack.enter_context(cache.hydrating(self.pool))  # slow: reusing the 11-hour build
            with patch.object(cache.time, "time", return_value=time.time() - 1800), cache.hydrating(self.pool):
                pass  # another round's build, completed half an hour ago
            self.entry("e" * 16, age=1800)
            with patch.object(storage.shutil, "disk_usage", return_value=self.disk(67)):
                storage.collect([])
        self.assertTrue(all(entry.exists() for entry in complete))

    def test_a_hydration_whose_record_cannot_be_written_still_succeeds(self):
        import errno

        real_fdopen = os.fdopen

        class Full:
            def __init__(self, fd, mode):
                self.stream = real_fdopen(fd, mode)

            def fileno(self):
                return self.stream.fileno()

            def write(self, text):
                return len(text)

            def flush(self):
                raise OSError(errno.ENOSPC, "No space left on device")

            close = flush

        with patch.object(cache.os, "fdopen", Full), cache.hydrating(self.pool):
            pass
        self.assertTrue((self.pool / cache.HYDRATED).is_file())

    def test_the_first_completion_does_not_displace_a_slow_hydration_that_began_before_it(self):
        # A live upgrade: no completion recorded yet, a slow hydration reusing the 11-hour build,
        # then another round's hydration completes.
        complete = [self.entry(f"{index:016x}", age=11 * 3600 + index) for index in range(3)]
        with contextlib.ExitStack() as stack:
            with patch.object(cache.time, "time", return_value=time.time() - 3600):
                stack.enter_context(cache.hydrating(self.pool))
            with patch.object(cache.time, "time", return_value=time.time() - 1800), cache.hydrating(self.pool):
                pass
            self.assertTrue((self.pool / cache.HYDRATED).is_file())
            self.entry("e" * 16, age=1800)
            with patch.object(storage.shutil, "disk_usage", return_value=self.disk(67)):
                storage.collect([])
        self.assertTrue(all(entry.exists() for entry in complete))

    def test_an_older_completion_published_last_does_not_move_the_anchor_back(self):
        with contextlib.ExitStack() as stack:
            with patch.object(cache.time, "time", return_value=time.time() - 7200):
                older = stack.enter_context(contextlib.ExitStack())
                older.enter_context(cache.hydrating(self.pool))
            with patch.object(cache.time, "time", return_value=time.time() - 3600), cache.hydrating(self.pool):
                pass
            older.close()  # the hydration that began first finishes last
        self.assertAlmostEqual(cache.hydrations(self.pool)[0], time.time() - 3600, delta=60)

    def test_a_hydration_that_recorded_nothing_keeps_the_build_it_reuses(self):
        # An upgrade: another round's hydration completed, recorded, half an hour ago, while a
        # round on the older runtime, which records nothing, began reusing the 11-hour build.
        complete = [self.entry(f"{index:016x}", age=11 * 3600 + index) for index in range(3)]
        with patch.object(cache.time, "time", return_value=time.time() - 1800), cache.hydrating(self.pool):
            pass
        self.entry("e" * 16, age=1800)
        self.entry("f" * 16, age=600)  # the unrecorded hydration's first batch
        with patch.object(storage.shutil, "disk_usage", return_value=self.disk(55)):
            storage.collect([])
        self.assertTrue(all(entry.exists() for entry in complete))

    def test_a_dead_hydrations_record_is_ignored_and_pruned(self):
        directory = self.pool / cache.HYDRATIONS
        directory.mkdir()
        (directory / "dead.json").write_text(json.dumps(dict(started_at=time.time() - 20 * 3600)))
        old = self.entry(age=storage.WORKING_SET + 4 * 3600)
        self.working_set()
        with patch.object(storage.shutil, "disk_usage", return_value=self.disk(67)):
            storage.collect([])
        self.assertFalse(old.exists(), "no hydration under way since 20 hours ago")
        self.assertEqual([path.name for path in directory.iterdir()], [".lock"])

    def test_a_hydration_that_fails_records_no_completion(self):
        with self.assertRaises(RuntimeError), cache.hydrating(self.pool):
            self.assertEqual(cache.hydrations(self.pool)[1:], ([cache.hydrations(self.pool)[1][0]], True))
            raise RuntimeError("expansion failed")
        self.assertEqual(cache.hydrations(self.pool), (None, [], False))
        with cache.hydrating(self.pool):
            pass
        last, active, _ = cache.hydrations(self.pool)
        self.assertAlmostEqual(last, time.time(), delta=60)
        self.assertEqual(active, [])

    def test_a_reuse_between_the_look_and_the_entry_lock_keeps_the_entry(self):
        entry = self.entry(age=storage.WORKING_SET + 4 * 3600)
        self.working_set()
        real_locked = cache.locked

        def locked(pool, key, **kwargs):
            if key == entry.name:
                os.utime(entry / "entry.json")  # a hydration reused it, under its shared lock
            return real_locked(pool, key, **kwargs)

        with (
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(67)),
            patch.object(cache, "locked", locked),
        ):
            result = storage.collect([])
        self.assertTrue(entry.exists())
        self.assertEqual(result["working_set_kept"], 3)

    def test_critical_collection_ends_at_the_low_water_mark_even_if_space_falls_again(self):
        # Back over 40 GiB admission releases its latch: a round storing a build then takes free
        # space to 39 GiB, which is not critically short, so the working set stays.
        entries = [self.entry(f"{index:016x}", age=600 - index) for index in range(5)]
        state = dict(free=19)
        real_remove = retention.remove

        def remove(*args, **kwargs):
            state["free"] += 11
            return real_remove(*args, **kwargs)

        def usage(path):
            free = state["free"]
            if free == 41:
                state["free"] = 39
            return self.disk(free)

        with (
            patch.object(storage.shutil, "disk_usage", side_effect=usage),
            patch.object(retention, "remove", side_effect=remove),
        ):
            storage.collect([])
        self.assertEqual([entry.exists() for entry in entries], [False, False, True, True, True])

    def test_an_estimate_made_before_idle_trees_went_does_not_delete_the_working_set(self):
        entries = [self.entry(f"{index:016x}", age=7200 + index) for index in range(3)]
        cfg = self.worker("one", entries[0])
        (cfg.checkout.with_name("checkout.lake-between-rounds") / "build/lib/big").write_bytes(b"b" * 4 * 1024**2)
        disk = self.disk(67)
        device = str(self.pool.stat().st_dev)
        row = dict.fromkeys(storage._INVENTORY_KEYS, 0)
        # The last full inventory counted the idle tree: 8 MiB against a 1 MiB cap.
        row.update(managed_bytes=8 * 1024**2, used_bytes=disk.total - disk.free)
        atomic_json(
            self.inventory_record,
            dict(at=time.time() - 60, attempted_at=time.time() - 60, pool=str(self.pool), devices={device: row}),
        )
        with patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": str(1 / 1024)}):
            with patch.object(storage.shutil, "disk_usage", return_value=self.disk(36)):  # under 40 GiB
                result = storage.collect([cfg], opened=set())
            self.assertEqual(result["idle_build_trees"]["workers"], [str(cfg.state)])
            self.assertTrue(all(entry.exists() for entry in entries))
            with patch.object(storage.shutil, "disk_usage", return_value=disk):
                result = storage.collect([cfg], opened=set())
        self.assertEqual(result["inventory"]["mode"], "estimated")  # as on main: no walk forced
        self.assertTrue(all(entry.exists() for entry in entries), "an estimate never spends the working set")

    def test_an_estimate_over_the_cap_never_deletes_the_working_set(self):
        # A full walk found the pool over its cap; a round's own cache cleanup has since brought it
        # under, which the estimate cannot see for up to 6 hours.
        cold = self.entry("c" * 16, age=storage.WORKING_SET + 4 * 3600)
        entries = [self.entry(f"{index:016x}", age=7200 + index) for index in range(3)]
        disk = self.disk(110)
        row = dict.fromkeys(storage._INVENTORY_KEYS, 0)
        row.update(managed_bytes=8 * 1024**2, used_bytes=disk.total - disk.free)
        now = time.time() - 60
        record = dict(at=now, attempted_at=now, pool=str(self.pool), devices={str(self.pool.stat().st_dev): row})
        atomic_json(self.inventory_record, record)
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": str(1 / 1024)}),
            patch.object(storage.shutil, "disk_usage", return_value=disk),
        ):
            result = storage.collect([], opened=set())
        self.assertEqual(result["inventory"]["mode"], "estimated")
        self.assertFalse(cold.exists(), "colder entries still go for the estimated cap")
        self.assertTrue(all(entry.exists() for entry in entries))

    def test_legacy_copies_deleted_for_the_cap_count_before_the_canonical_sweep(self):
        from tauceti_worker import canonical_store

        directory = canonical_store.store(self.pool)
        orphan = self.pool / "artifacts" / ("a" * 16 + ".olean")
        orphan.parent.mkdir(parents=True)
        orphan.write_bytes(b"o" * 4 * 1024**2)
        leased = self.canonical_object("b" * 16 + ".olean")
        (directory / "uses").mkdir(parents=True, exist_ok=True)
        (directory / "uses" / "checkout.list").write_text(leased.name + "\n")
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": str(1 / 1024)}),  # 1 MiB
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(150)),
        ):
            storage.collect([], opened=set())
        self.assertFalse(orphan.exists())
        self.assertTrue(leased.exists(), "the pool was back under its cap once the orphan went")

    def test_a_sweep_that_began_without_urgency_never_turns_urgent(self):
        # As on main: a sweep that starts keeping leases keeps them, even if free space falls under
        # the floor meanwhile; the next run is urgent from its start.
        from tauceti_worker import canonical_store

        directory = canonical_store.store(self.pool)
        objects = [self.canonical_object(c * 16 + ".olean") for c in "abcd"]
        (directory / "uses").mkdir(parents=True, exist_ok=True)
        (directory / "uses" / "checkout.list").write_text("".join(path.name + "\n" for path in objects))
        real_limits, real_sweep = storage.limits, canonical_store.sweep
        state = dict(sweeping=False, judged=0)

        def limits(path):
            usage, cap = real_limits(path)
            if state["sweeping"]:
                state["judged"] += 1  # the sweep's pressure check: 110 GiB at the first, then 95
                return self.disk(110 if state["judged"] == 1 else 95), cap
            return usage, cap

        def sweep(*args, **kwargs):
            state["sweeping"] = True
            return real_sweep(*args, **kwargs)

        with (
            patch.object(canonical_store, "PRESSURE_CHECK_SECONDS", 0),
            patch.object(canonical_store, "sweep", sweep),
            patch.object(storage, "limits", limits),
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(110)),
        ):
            storage.collect([], opened=set())
        self.assertGreater(state["judged"], 1)
        self.assertTrue(all(path.exists() for path in objects), "the leases still protect them")

    def test_expired_leases_the_sweep_removes_count_against_the_cap(self):
        from tauceti_worker import canonical_store

        directory = canonical_store.store(self.pool)
        leased = self.canonical_object("b" * 16 + ".olean")
        (directory / "uses").mkdir(parents=True, exist_ok=True)
        (directory / "uses" / "checkout.list").write_text(leased.name + "\n")
        expired = directory / "uses" / "gone.list"
        expired.write_bytes(b"g" * 4 * 1024**2)
        os.utime(expired, (0, 0))
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": str(1 / 1024)}),  # 1 MiB
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(150)),
        ):
            storage.collect([], opened=set())
        self.assertFalse(expired.exists())
        self.assertTrue(leased.exists(), "the pool was back under its cap once the expired lease went")

    def test_expired_helper_files_the_collector_removes_count_against_the_cap(self):
        from tauceti_worker import canonical_store

        directory = canonical_store.store(self.pool)
        helper = self.pool / "helpers" / "old-helper"
        helper.parent.mkdir(parents=True)
        helper.write_bytes(b"h" * 4 * 1024**2)
        os.utime(helper, (0, 0))
        leased = self.canonical_object("b" * 16 + ".olean")
        (directory / "uses").mkdir(parents=True, exist_ok=True)
        (directory / "uses" / "checkout.list").write_text(leased.name + "\n")
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": str(1 / 1024)}),  # 1 MiB
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(150)),
        ):
            storage.collect([], opened=set())
        self.assertFalse(helper.exists())
        self.assertTrue(leased.exists(), "the pool was back under its cap once the helper went")

    def test_an_estimate_over_the_cap_does_not_make_the_sweep_evict_leased_objects(self):
        from tauceti_worker import canonical_store

        directory = canonical_store.store(self.pool)
        leased = self.canonical_object("b" * 16 + ".olean")
        (directory / "uses").mkdir(parents=True, exist_ok=True)
        (directory / "uses" / "checkout.list").write_text(leased.name + "\n")
        disk = self.disk(110)
        row = dict.fromkeys(storage._INVENTORY_KEYS, 0)
        row.update(managed_bytes=8 * 1024**2, used_bytes=disk.total - disk.free)
        now = time.time() - 60
        record = dict(at=now, attempted_at=now, pool=str(self.pool), devices={str(self.pool.stat().st_dev): row})
        atomic_json(self.inventory_record, record)
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_MAX_GIB": str(1 / 1024)}),
            patch.object(storage.shutil, "disk_usage", return_value=disk),
        ):
            result = storage.collect([], opened=set())
        self.assertEqual(result["inventory"]["mode"], "estimated")
        self.assertTrue(leased.exists(), "only a full inventory holds the sweep urgent for the cap")

    def test_an_evicted_objects_sidecar_counts_as_freed(self):
        from tauceti_worker import canonical_store

        directory = canonical_store.store(self.pool)
        for name in ("a" * 16 + ".olean", "b" * 16 + ".olean"):
            self.canonical_object(name)
            meta = canonical_store.sidecar(directory, name)
            meta.parent.mkdir(parents=True, exist_ok=True)
            meta.write_bytes(b"m" * 64 * 1024)
        sizes = {
            name: (directory / "objects" / name).stat().st_blocks * 512
            + canonical_store.sidecar(directory, name).stat().st_blocks * 512
            for name in ("a" * 16 + ".olean", "b" * 16 + ".olean")
        }
        freed = canonical_store.release(self.pool, "a" * 16 + ".olean", canonical_store.Guard(opened=()))
        self.assertEqual(freed, sizes["a" * 16 + ".olean"])  # the bundle path's cap accounting
        report = {}
        freed = canonical_store.sweep(
            self.pool, report, now=time.time(), lifetime=retention.LIFETIME, remove=retention.remove
        )
        self.assertEqual(freed, sizes["b" * 16 + ".olean"])  # the sweep's
        self.assertEqual(report["evicted_objects"], 1)

    def test_a_sweep_reads_the_leases_again_once_urgency_ends(self):
        from tauceti_worker import canonical_store

        directory = canonical_store.store(self.pool)
        objects = [self.canonical_object(c * 16 + ".olean") for c in "abcd"]
        (directory / "uses").mkdir(parents=True, exist_ok=True)
        lease = directory / "uses" / "checkout.list"
        lease.write_text("")
        answers = [False, True, False]  # not urgent; under the floor after one eviction; back over it

        def pressure(freed):
            answer = answers.pop(0) if answers else False
            if answer:
                lease.write_text("".join(path.name + "\n" for path in objects))  # a relink meanwhile
            return answer

        canonical_store.sweep(
            self.pool, {}, now=time.time(), lifetime=retention.LIFETIME, remove=retention.remove, pressure=pressure
        )
        self.assertEqual(sum(path.exists() for path in objects), 2, "the relink's lease protects the rest")

    def test_keeping_the_working_set_never_moves_deletion_onto_a_younger_mathlib_archive(self):
        entries = [self.entry(f"{index:016x}", age=7200 + index) for index in range(3)]
        archive = self.pool / "mathlib" / "Mathlib.ltar"
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b"l" * 8192)
        os.utime(archive, (time.time() - 3600,) * 2)
        with patch.object(storage.shutil, "disk_usage", return_value=self.disk(95)):
            result = storage.collect([], opened=set())
        self.assertTrue(all(entry.exists() for entry in entries))
        self.assertTrue(archive.exists(), "reused since the working set began: kept with it")
        self.assertEqual(result["working_set_kept"], 4)

    def test_an_expired_entry_linked_outside_the_pool_waits_for_a_walk_after_idle_trees_went(self):
        # As on main: after idle trees went, the next run still uses its recent estimate, which keeps
        # an entry a checkout outside the configured roots links until a full inventory decides.
        cfg = self.worker("one", self.entry("a" * 16, age=7200))
        disk = self.disk(105)
        row = dict.fromkeys(storage._INVENTORY_KEYS, 0)
        row.update(used_bytes=disk.total - disk.free)
        now = time.time() - 60
        record = dict(at=now, attempted_at=now, pool=str(self.pool), devices={str(self.pool.stat().st_dev): row})
        atomic_json(self.inventory_record, record)
        with patch.object(storage.shutil, "disk_usage", return_value=self.disk(36)):
            result = storage.collect([cfg], opened=set())
        self.assertEqual(result["idle_build_trees"]["workers"], [str(cfg.state)])
        expired = self.entry("e" * 16, age=retention.LIFETIME + 3600)
        (expired / "archive").write_bytes(b"u" * 8192)  # only the entry holds it
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        os.link(expired / "data", elsewhere / "data")
        with patch.object(storage.shutil, "disk_usage", return_value=disk):
            result = storage.collect([cfg], opened=set())
        self.assertEqual(result["inventory"]["mode"], "estimated")
        self.assertTrue(expired.exists())

    def test_a_status_file_refreshed_during_its_type_checks_is_kept(self):
        status = self.pool / "status" / "round.json"
        status.parent.mkdir(parents=True)
        status.write_text("{}")
        os.utime(status, (0, 0))
        real_is_file = Path.is_file

        def is_file(path):
            if path == status:
                os.utime(status)  # a round replaces it meanwhile
            return real_is_file(path)

        with patch.object(Path, "is_file", is_file):
            storage.collect([], opened=set())
        self.assertTrue(status.exists())

    def test_space_turning_critical_after_the_working_set_was_skipped_reclaims_it_in_the_same_run(self):
        # Codex's scenario: 20.5 GiB free, a reclaimable 25 GiB bundle in the working set, and a
        # concurrent 1 GiB write once it has been skipped. Main ends at 44.5 GiB; a single pass that
        # kept the bundle would end at 19.5 GiB, under admission's threshold.
        bundle = self.entry("a" * 16, age=7200)
        later = self.entry("b" * 16, age=3600)
        state = dict(free=20.5, looks=0)
        real_remove, real_past = retention.remove, retention.past

        def past(deadline):
            state["looks"] += 1
            if state["looks"] == 2:
                state["free"] -= 1  # a round wrote 1 GiB after the bundle was skipped
            return real_past(deadline)

        def remove(path, *args, **kwargs):
            if path == bundle:
                state["free"] += 25
            return real_remove(path, *args, **kwargs)

        with (
            patch.object(storage.shutil, "disk_usage", side_effect=lambda path: self.disk(state["free"])),
            patch.object(retention, "remove", side_effect=remove),
            patch.object(retention, "past", side_effect=past),
        ):
            result = storage.collect([], opened=set())
        self.assertFalse(bundle.exists())
        self.assertFalse(later.exists())
        self.assertEqual(state["free"], 44.5)
        self.assertEqual(result["working_set_second_pass"], 1)

    def test_pressure_only_the_working_set_holds_keeps_leases_and_asks_no_worker(self):
        from tauceti_worker import canonical_store

        directory = canonical_store.store(self.pool)
        leased = self.canonical_object("b" * 16 + ".olean")
        (directory / "uses").mkdir(parents=True, exist_ok=True)
        (directory / "uses" / "checkout.list").write_text(leased.name + "\n")
        self.entry("a" * 16, age=7200)  # the working set
        state = self.root / "1"
        (state / "home/.cache/lake").mkdir(parents=True)
        (state / "home/.cache/lake/unused").write_bytes(b"x" * 8192)
        atomic_json(state / "cache-generation.json", dict(started_at=1))
        cfg = SimpleNamespace(wid="1", state=state, checkout=state / "checkout")
        for spared, held in ((30 * 1024**3, True), (0, False)):
            with (
                self.subTest(held=held),
                patch.object(storage, "MIN_PRIVATE_RECLAIM", 4096),
                patch.object(storage, "_kept_bytes", return_value=spared),
                patch.object(storage.shutil, "disk_usage", return_value=self.disk(80)),  # under 87.5 GiB
            ):
                self.inventory_record.unlink(missing_ok=True)  # a full inventory each time
                result = storage.collect([cfg], opened=set())
                self.assertEqual(result.get("pressure_held_by_working_set", False), held)
                self.assertEqual(result["private_reclamation_worker"], None if held else "1")
                self.assertEqual(leased.exists(), held, "the sweep keeps leases only if the working set holds it")

    def test_the_canonical_sweep_stops_evicting_leased_objects_once_back_over_the_floor(self):
        from tauceti_worker import canonical_store

        directory = canonical_store.store(self.pool)
        objects = [self.canonical_object(c * 16 + ".olean") for c in "ab"]
        (directory / "uses").mkdir(parents=True, exist_ok=True)
        (directory / "uses" / "checkout.list").write_text("".join(path.name + "\n" for path in objects))
        with patch.object(
            storage.shutil,
            "disk_usage",
            side_effect=lambda path: self.disk(95 if all(o.exists() for o in objects) else 102),
        ):
            result = storage.collect([], opened=set())
        self.assertEqual(sum(path.exists() for path in objects), 1, "102 GiB free is back over the floor")
        self.assertEqual(result["evicted_objects"], 1)

    def test_an_urgent_skip_of_an_entry_with_no_reclaimable_payload_is_reported(self):
        entry = self.entry(age=storage.WORKING_SET + 4 * 3600)
        self.working_set()
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        for name in ("data", "copy"):  # beyond the one link a canonical object may add
            os.link(entry / "data", elsewhere / name)
        with patch.object(storage.shutil, "disk_usage", return_value=self.disk(30)):  # no walk this low
            result = storage.collect([])
        self.assertTrue(entry.exists())
        self.assertEqual(result["no_reclaimable_payload"], 1)

    def test_a_dry_run_below_the_low_water_mark_changes_nothing(self):
        entry = self.entry()
        cfg = self.worker("one", entry)
        with self.free(self.low_water(-1)):
            result = storage.collect([cfg], opened=set(), dry=True)
        build = cfg.checkout.with_name("checkout.lake-between-rounds") / "build"
        self.assertTrue((build / "lib/data").exists())
        self.assertIn(str(build), result["removed"])
        self.assertFalse((cfg.state / "build-tree.lock").exists())
        self.assertTrue(entry.exists())

    def test_a_build_tree_deletion_left_behind_is_finished(self):
        cfg = self.worker("one", self.entry())
        lake = cfg.checkout.with_name("checkout.lake-between-rounds")
        staged = cfg.state / ("checkout.parked-build" + retention.IDLE_TRASH)
        store = cfg.state / ("home/.cache/lake" + retention.IDLE_TRASH)
        (lake / "build").rename(staged)
        (cfg.state / "home/.cache/lake").rename(store)
        with self.free(self.low_water(-1)), retention.locked(cfg.state / "round.lock"):
            storage.collect([cfg], opened=set())  # its round runs: only the leftovers go
        self.assertFalse(staged.exists())
        self.assertFalse(store.exists())

    def test_a_walk_missed_under_short_space_is_not_repeated_every_run(self):
        storage.collect([])
        between = (
            self.low_water(0) + storage.headroom(shutil.disk_usage(self.root).total, storage.TARGET, scaled=False)
        ) // 2
        with self.free(between):
            with patch.object(storage, "inventory", side_effect=storage.InventoryDeferred("inventory deadline")):
                self.assertEqual(storage.collect([])["inventory"]["mode"], "deferred")
            with patch.object(storage, "inventory", side_effect=AssertionError("walked")):
                result = storage.collect([])
            self.assertEqual(result["inventory"]["mode"], "unknown")  # deletion goes on without one
            self.age_inventory(attempted_at=storage.INVENTORY_RETRY)
            with patch.object(storage, "inventory", wraps=storage.inventory) as walked:
                self.assertEqual(storage.collect([])["inventory"]["reason"], "free space")
        self.assertEqual(walked.call_count, 1)

    # The free-space floor (FREE_FLOOR_GIB): a shared 3.5 TiB disk that often has 60 to 120 GiB free.

    def disk(self, free_gib, total_gib=3500):
        gib = 1024**3
        return shutil._ntuple_diskusage(total_gib * gib, (total_gib - free_gib) * gib, free_gib * gib)

    def canonical_object(self, name, *, linked=False):
        from tauceti_worker import canonical_store

        path = canonical_store.store(self.pool) / "objects" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 8192)
        if linked:  # a checkout's build output, hard-linked to the object
            checkout = self.root / "checkout" / name
            checkout.parent.mkdir(parents=True, exist_ok=True)
            os.link(path, checkout)
        return path

    def test_the_floor_is_a_fixed_size_set_per_host(self):
        gib = 1024**3
        self.assertEqual(storage.free_floor(3500 * gib), 100 * gib)  # not 5% (175 GiB) of a large disk
        self.assertEqual(storage.free_floor(1000 * gib), 100 * gib)
        self.assertEqual(storage.free_floor(200 * gib), 30 * gib)  # never above 15% of a small disk
        for raw, expected in (("150", 150 * gib), ("0", 0), ("0.5", gib // 2), ("-1", 100 * gib), ("soon", 100 * gib)):
            with patch.dict(os.environ, {"TAUCETI_CACHE_FREE_FLOOR_GIB": raw}):
                self.assertEqual(storage.free_floor(3500 * gib), expected, raw)
        self.assertIn("TAUCETI_CACHE_FREE_FLOOR_GIB", retention.COLLECTOR_ENV)  # the timer's unit sees it

    def test_below_the_floor_collection_is_urgent_above_the_low_water_mark(self):
        young = self.entry(age=storage.WORKING_SET + 4 * 3600)
        self.working_set()
        with patch.object(storage.shutil, "disk_usage", return_value=self.disk(95)):
            result = storage.collect([])
        self.assertFalse(young.exists(), "95 GiB free is under the 100 GiB floor: no waiting for age")
        self.assertEqual(result["filesystems"][0]["floor_bytes"], 100 * 1024**3)
        kept = self.entry("b" * 16, age=3600)
        with (
            patch.dict(os.environ, {"TAUCETI_CACHE_FREE_FLOOR_GIB": "0"}),
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(95)),
        ):
            storage.collect([])
        self.assertTrue(kept.exists(), "without a floor 95 GiB is above the 87.5 GiB low-water mark")

    def test_a_collection_turns_urgent_once_free_space_falls_below_the_floor(self):
        from tauceti_worker import canonical_store

        old = self.entry(age=retention.LIFETIME + 3600)
        young = self.entry("b" * 16, age=storage.WORKING_SET + 4 * 3600)
        self.working_set()
        state = dict(usage=self.disk(110))
        real_remove = retention.remove

        def remove(*args, **kwargs):
            state["usage"] = self.disk(90)  # rounds stored builds meanwhile
            return real_remove(*args, **kwargs)

        with (
            patch.object(storage.shutil, "disk_usage", side_effect=lambda path: state["usage"]),
            patch.object(retention, "remove", side_effect=remove),
            patch.object(canonical_store, "sweep", return_value=0) as sweep,
        ):
            storage.collect([])
        self.assertFalse(old.exists())
        self.assertFalse(young.exists(), "the next candidate saw free space under the floor")
        self.assertTrue(sweep.call_args.kwargs["urgent"])

    def test_urgent_collection_stops_at_the_floor_not_the_scaled_target(self):
        # On a 3.5 TiB disk the scaled target (105 GiB) is above the 100 GiB floor: a run that
        # could not get back over the target used to delete every entry (ref 571).
        first = self.entry(age=storage.WORKING_SET + 5 * 3600)
        second = self.entry("b" * 16, age=storage.WORKING_SET + 4 * 3600)
        self.working_set()
        state = dict(usage=self.disk(95))
        real_remove = retention.remove

        def remove(*args, **kwargs):
            state["usage"] = self.disk(102)
            return real_remove(*args, **kwargs)

        with (
            patch.object(storage.shutil, "disk_usage", side_effect=lambda path: state["usage"]),
            patch.object(retention, "remove", side_effect=remove),
        ):
            storage.collect([])
        self.assertFalse(first.exists())
        self.assertTrue(second.exists(), "102 GiB free is back over the floor")

    def test_admission_asks_for_collection_under_the_floor(self):
        with (
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(95)),
            patch.object(retention, "request_cleanup") as requested,
        ):
            storage.admit(SimpleNamespace(state=self.root))
        requested.assert_called_once_with()

    def test_a_store_above_the_floor_costs_one_statvfs(self):
        orphan = self.canonical_object("a" * 16 + ".olean")
        with (
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(150)),
            patch.object(retention, "request_cleanup") as requested,
            patch.object(retention, "open_files", side_effect=AssertionError("scanned")),
        ):
            self.assertIsNone(storage.keep_floor(self.pool))
        requested.assert_not_called()
        self.assertTrue(orphan.exists())

    def test_a_store_the_round_waits_for_only_asks_the_collector(self):
        orphan = self.canonical_object("a" * 16 + ".olean")
        with (
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(80)),
            patch.object(retention, "request_cleanup") as requested,
        ):
            self.assertIsNone(storage.keep_floor(self.pool, prune=False))
        requested.assert_called_once_with()
        self.assertTrue(orphan.exists())

    def test_under_the_floor_a_store_prunes_only_objects_nothing_uses(self):
        from tauceti_worker import canonical_store

        directory = canonical_store.store(self.pool)
        orphan = self.canonical_object("a" * 16 + ".olean")
        linked = self.canonical_object("b" * 16 + ".olean", linked=True)
        leased = self.canonical_object("c" * 16 + ".olean")
        held = self.canonical_object("d" * 16 + ".olean")
        (directory / "uses").mkdir(parents=True, exist_ok=True)
        (directory / "uses" / "checkout.list").write_text(leased.name + "\n")
        info = held.stat()
        with (
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(80)),
            patch.object(retention, "request_cleanup") as requested,
            patch.object(retention, "open_files", return_value={(info.st_dev, info.st_ino)}),
        ):
            report = storage.keep_floor(self.pool)
        requested.assert_called_once_with()
        self.assertFalse(orphan.exists())
        self.assertTrue(linked.exists(), "a checkout links it")
        self.assertTrue(leased.exists(), "a checkout recorded it at its last relink")
        self.assertTrue(held.exists(), "a process holds it open")
        self.assertEqual(report["evicted_objects"], 1)
        self.assertEqual(report["free_before"], 80 * 1024**3)
        recorded = json.loads((directory / "floor-prune.json").read_text())
        self.assertEqual(recorded["evicted_objects"], 1)
        # One prune per host per FLOOR_PRUNE_SPACING: the next store only asks the collector.
        again = self.canonical_object("e" * 16 + ".olean")
        with (
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(80)),
            patch.object(retention, "request_cleanup"),
            patch.object(retention, "open_files", return_value=set()),
        ):
            self.assertIsNone(storage.keep_floor(self.pool))
        self.assertTrue(again.exists())

    def test_a_floor_prune_stops_once_free_space_is_back_above_the_floor(self):
        from tauceti_worker import canonical_store

        directory = canonical_store.store(self.pool)
        objects = [self.canonical_object(c * 16 + ".olean") for c in "abcdef"]
        expired = directory / "uses" / "gone.list"
        expired.parent.mkdir(parents=True, exist_ok=True)
        expired.write_text("")
        os.utime(expired, (0, 0))
        state = dict(usage=self.disk(80))
        real_unlink = canonical_store.Guard.unlink

        def unlink(guard, path, before, **kwargs):
            state["usage"] = self.disk(120)  # the first eviction restores the floor
            return real_unlink(guard, path, before, **kwargs)

        with (
            patch.object(storage, "FLOOR_CHECK_SECONDS", 0),
            patch.object(storage.shutil, "disk_usage", side_effect=lambda path: state["usage"]),
            patch.object(canonical_store.Guard, "unlink", unlink),
            patch.object(retention, "request_cleanup"),
            patch.object(retention, "open_files", return_value=set()),
        ):
            report = storage.keep_floor(self.pool)
        self.assertEqual(report["evicted_objects"], 1)
        self.assertEqual(sum(path.exists() for path in objects), 5)
        self.assertTrue(expired.exists(), "lease expiry is the collector's: it can race a relink renewing it")

    def test_a_floor_prune_keeps_out_of_a_pool_it_does_not_own(self):
        from tauceti_worker import canonical_store

        orphan = self.canonical_object("a" * 16 + ".olean")
        atomic_json(self.pool / "owner.json", dict(version=1, uid=os.getuid() + 1))
        with (
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(80)),
            patch.object(retention, "request_cleanup") as requested,
            patch.object(retention, "open_files", return_value=set()),
        ):
            self.assertIsNone(storage.keep_floor(self.pool))
        requested.assert_not_called()
        self.assertTrue(orphan.exists())
        atomic_json(self.pool / "owner.json", dict(version=1, uid=os.getuid()))
        elsewhere = self.root / "elsewhere"
        os.rename(canonical_store.store(self.pool) / "objects", elsewhere)
        (canonical_store.store(self.pool) / "objects").symlink_to(elsewhere)
        with (
            patch.object(storage.shutil, "disk_usage", return_value=self.disk(80)),
            patch.object(retention, "request_cleanup"),
            patch.object(retention, "open_files", return_value=set()),
        ):
            self.assertIsNone(storage.keep_floor(self.pool))
        self.assertTrue((elsewhere / orphan.name).exists())

    def test_a_floor_prune_never_runs_blind_waits_or_raises(self):
        orphan = self.canonical_object("a" * 16 + ".olean")
        low = patch.object(storage.shutil, "disk_usage", return_value=self.disk(80))
        with low, patch.object(retention, "request_cleanup"), patch.object(retention, "open_files", return_value=None):
            self.assertIsNone(storage.keep_floor(self.pool))  # open files unknown
        self.assertTrue(orphan.exists())
        with low, patch.object(retention, "request_cleanup"), patch.object(retention, "open_files", return_value=set()):
            self.assertIsNone(storage.keep_floor(self.pool, stop=lambda: True))  # the next round wants the tree
        self.assertTrue(orphan.exists())
        with low, patch.object(retention, "request_cleanup", side_effect=RuntimeError("boom")):
            self.assertIsNone(storage.keep_floor(self.pool))
        self.assertTrue(orphan.exists())


if __name__ == "__main__":
    unittest.main()
