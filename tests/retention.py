"""Local storage-reclamation fixtures; never inspect or mutate the real worker fleet."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import os
import shutil
import signal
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
from tauceti_worker import activity, config, live_use, processes, retention, shared_mathlib
from tauceti_worker import round as round_
from tauceti_worker.runtime_status import atomic_json, read_json

REAL_WORKER_CONFIGS = retention.worker_configs


class Retention(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="tauceti-retention-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.state = self.root / "state" / "retired"
        self.state.mkdir(parents=True)
        self.checkout = self.root / "checkouts" / "retired" / "TauCeti"
        self.checkout.mkdir(parents=True)
        self.cfg = config.Config(
            wid="retired",
            home=self.root / "login",
            data_home=self.state / "home",
            state=self.state,
            checkout=self.checkout,
            store_dir=self.state / "review",
            sbcache=self.state / "cache",
            logdir=self.root / "logs" / "retired",
            quota_cache=self.state / "cache",
        )
        self.clock = 1_000_000.0
        actual = shutil.disk_usage(self.root)
        balanced = shutil._ntuple_diskusage(actual.total, actual.total // 2, actual.total // 2)
        for item in (
            patch.object(retention.shutil, "disk_usage", return_value=balanced),
            patch.dict(
                os.environ,
                {
                    "TAUCETI_ACTIVITY_DIR": str(self.root / "activity"),
                    "TAUCETI_BUILD_CACHE_ROOT": str(self.root / "build-cache"),
                    "TAUCETI_REVIEW_MATHLIB_CACHE": str(self.root / "review-sources"),
                    "TAUCETI_SHARED_MATHLIB_ROOT": str(self.root / "pool"),
                    "TAUCETI_WORKERS_STATE_DIR": str(self.root / "managed"),
                    # Never the host's real legacy ledger.
                    "TAUCETI_VERIFY_STORAGE_DIR": str(self.root / "ledger" / "verification-storage"),
                },
            ),
            patch.object(retention, "worker_configs", return_value=[self.cfg]),
            patch.object(retention, "worker_state_root", return_value=self.state.parent),
            patch.object(retention, "legacy_project", return_value=True),
            patch("tauceti_worker.build_caches.mathlib_pool", return_value=self.root / "archives"),
        ):
            item.start()
            self.addCleanup(item.stop)
        # Rounds start the fallback collector; fixtures must never launch a real one.
        # run() retires other data roots; on a Fleet host that would find the host's real runtimes.
        retire = patch.object(retention, "retired_roots", return_value=[])
        retire.start()
        self.addCleanup(retire.stop)
        self.spawn = patch.object(retention, "_fallback_collector")
        self.fallback = self.spawn.start()
        self.addCleanup(self.spawn.stop)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "fixture")
        self.git("config", "user.email", "fixture@example.com")
        self.git("config", "commit.gpgsign", "false")
        (self.checkout / "Source.lean").write_text("original\n")
        (self.checkout / ".gitignore").write_text(".lake/\n")
        self.git("add", ".")
        self.git("commit", "-qm", "seed")

    def test_older_review_install_does_not_abort_other_cleanup(self):
        with patch.dict(sys.modules, {"runner.source_cache": None}):
            result = retention.sweep(now=self.clock)
        self.assertTrue(any("review source cleanup:" in row for row in result["errors"]))
        self.assertIn("removed_count", result)
        self.assertIn("protected_count", result)

    def test_expired_deadline_defers_every_sweep_phase(self):
        from tauceti_worker import cache_storage

        with (
            patch.object(retention, "purge_legacy_host") as host,
            patch.object(cache_storage, "collect") as collect,
            patch.object(retention, "recycle") as recycle,
        ):
            report = retention.sweep(now=self.clock, deadline=time.monotonic() - 1)
        for call in (host, collect, recycle):
            call.assert_not_called()
        self.assertEqual(report["deferred"], ["legacy-host-ledger", "shared-caches", "worker retired"])

    def test_run_all_starts_no_sweep_work_after_its_deadline(self):
        from tauceti_worker import cache_storage

        with (
            patch.object(retention, "data_roots", return_value=[self.root]),
            patch.object(cache_storage, "collect") as collect,
        ):
            report = retention.run_all(deadline=time.monotonic() - 1)
        collect.assert_not_called()
        self.assertIn("shared-caches", report["roots"][0]["deferred"])

    def test_review_source_collection_is_wired_to_sweep_and_dry_run(self):
        from runner import source_cache

        directory = Path(os.environ["TAUCETI_REVIEW_MATHLIB_CACHE"])
        root = source_cache._root(directory, create=True)
        pin = "a" * 40
        with source_cache._lock(root, pin, write=True):
            stage = root / (pin + ".staging")
            stage.mkdir()
            (stage / "partial").write_text("interrupted source publication")
        report = retention.sweep(now=self.clock, dry=True)
        self.assertTrue(stage.exists())
        self.assertIn(str(stage), report["removed"])
        report = retention.sweep(now=self.clock)
        self.assertFalse(stage.exists())
        self.assertIn(str(stage), report["removed"])
        self.assertTrue((root / "locks" / pin).exists())

    @unittest.skipUnless(sys.platform == "linux", "systemd unit fixture")
    def test_cleanup_unit_preserves_review_source_overrides(self):
        from tauceti_worker import worker_manager

        unit = self.root / "systemd/worker.service"
        environment = {
            "TAUCETI_REVIEW_MATHLIB_CACHE": "/custom/review-cache",
            "TAUCETI_SHARED_REPOSITORIES_DIR": "/custom/repositories",
            "TAUCETI_GITHUB_SHARED_DIR": "/custom/github",
        }
        with (
            patch.object(retention, "self_env", return_value=environment),
            patch.object(worker_manager, "_service_path", return_value=unit),
            patch.object(retention.subprocess, "run"),
        ):
            retention.install_timer()
        text = (unit.parent / "tauceti-cleanup.service").read_text()
        for key, value in environment.items():
            self.assertIn(key + "=" + value, text)

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.checkout), *args], check=True, capture_output=True, text=True
        ).stdout

    def cache(self):
        target = self.checkout / ".lake" / "build" / "Main.olean"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("generated")
        return target

    def old(self):
        atomic_json(self.state / "cache-generation.json", dict(started_at=self.clock - retention.LIFETIME))

    def snapshot(self):
        return {
            str(p.relative_to(self.root)): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in self.root.rglob("*")
            if p.is_file() and not p.is_symlink()
        }

    def test_three_days_discards_an_idle_checkout_without_saving_it(self):
        self.old()
        cache = self.cache()
        (self.checkout / "Source.lean").write_text("unfinished\n")
        journal = self.state / "usage.jsonl"
        journal.write_text("authoritative\n")
        preserved = [self.state / name for name in ("budget/accounting.json", "review-outbox/pending.json")]
        for path in preserved:
            path.parent.mkdir(parents=True)
            path.write_text("must survive")
        result = retention.sweep(now=self.clock)
        self.assertFalse(cache.exists())
        self.assertFalse(self.checkout.exists())
        self.assertEqual(journal.read_text(), "authoritative\n")
        for path in preserved:
            self.assertEqual(path.read_text(), "must survive")
        self.assertFalse((self.state / "recovery").exists())
        self.assertFalse((self.checkout.parent / "retained-checkouts").exists())
        self.assertFalse(result["errors"])

    def test_pressure_request_recycles_each_old_generation_once(self):
        build = self.cache()
        private = self.cfg.state / "home/.cache/lake/payload"
        private.parent.mkdir(parents=True)
        private.write_text("old artifact")
        atomic_json(
            activity.root() / "cache-pressure.json",
            dict(requested_at=self.clock + 10, until=self.clock + 200, workers=[self.cfg.wid]),
        )
        retention.recycle(self.cfg, now=self.clock + 20)
        self.assertFalse(private.exists())
        self.assertTrue(build.exists())  # Pressure does not make the current build cold.
        private.parent.mkdir(parents=True)
        private.write_text("new artifact")
        retention.recycle(self.cfg, now=self.clock + 30)
        self.assertTrue(private.exists())

    def test_pressure_on_a_live_loop_keeps_its_lake_store(self):
        # Its next round fetches the whole store again (chungus2, 24 Dec 2026: 7.5 GiB a time).
        build = self.cache()
        lake = self.cfg.state / "home/.cache/lake/artifacts/0123456789abcdef.olean"
        mathlib = self.cfg.state / "home/.cache/mathlib/archive.ltar"
        for path in (lake, mathlib):
            path.parent.mkdir(parents=True)
            path.write_text("artifact")
        atomic_json(
            activity.root() / "cache-pressure.json",
            dict(requested_at=self.clock + 10, until=self.clock + 200, workers=[self.cfg.wid]),
        )
        retention.recycle(self.cfg, now=self.clock + 20, live=True)
        self.assertTrue(lake.exists())
        self.assertFalse(mathlib.exists())
        self.assertTrue(build.exists())
        # The same request on a worker with no loop running (the collector's own pass) clears it.
        atomic_json(
            activity.root() / "cache-pressure.json",
            dict(requested_at=self.clock + 30, until=self.clock + 200, workers=[self.cfg.wid]),
        )
        retention.recycle(self.cfg, now=self.clock + 40)
        self.assertFalse(lake.exists())

    def lake_store(self, size=64 * 1024):
        """A young generation whose private Lake store holds one file of its own."""
        atomic_json(self.state / "cache-generation.json", dict(started_at=self.clock))
        own = self.state / "home/.cache/lake/artifacts/0123456789abcdef.olean"
        own.parent.mkdir(parents=True, exist_ok=True)
        own.write_bytes(b"x" * size)
        return own

    def cap(self, gib):
        atomic_json(self.root / "managed" / retention.LAKE_STORE_POLICY, dict(cap_gib=gib))

    def test_lake_store_past_the_host_cap_is_cleared_keeping_the_build_tree(self):
        build = self.cache()
        own = self.lake_store()
        self.cap(16 * 1024 / retention.GIB)  # 16 KiB
        retention.recycle(self.cfg, now=self.clock + 10)
        self.assertFalse(own.exists())
        self.assertFalse((self.state / "home/.cache/lake").exists())
        self.assertTrue(build.exists())  # The warm build tree is not this cap's business.
        marker = read_json(self.state / retention.LAKE_STORE_MARKER)
        self.assertEqual(marker["verdict"], "over")
        self.assertEqual(marker["checked_at"], self.clock + 10)
        # The generation is unchanged: only the store was over its cap.
        self.assertEqual(read_json(self.state / "cache-generation.json")["started_at"], self.clock)

    def test_lake_store_without_a_cap_or_under_it_is_kept(self):
        own = self.lake_store()
        for policy in (
            None,
            {"cap_gib": 0},
            {"cap_gib": "off"},
            {"cap_gib": "many"},
            {"cap_gib": True},
            {"cap_gib": 1},
        ):
            with self.subTest(policy=policy):
                path = self.root / "managed" / retention.LAKE_STORE_POLICY
                path.unlink(missing_ok=True)
                (self.state / retention.LAKE_STORE_MARKER).unlink(missing_ok=True)
                if policy is not None:
                    atomic_json(path, policy)
                retention.recycle(self.cfg, now=self.clock + 10)
                self.assertTrue(own.exists())
        self.assertEqual(read_json(self.state / retention.LAKE_STORE_MARKER)["verdict"], "under")

    def test_environment_cap_overrides_the_host_file(self):
        own = self.lake_store()
        self.cap(16 * 1024 / retention.GIB)
        with patch.dict(os.environ, {"TAUCETI_LAKE_STORE_CAP_GIB": "off"}):
            retention.recycle(self.cfg, now=self.clock + 10)
        self.assertTrue(own.exists())
        self.cap(1)
        with patch.dict(os.environ, {"TAUCETI_LAKE_STORE_CAP_GIB": str(16 * 1024 / retention.GIB)}):
            retention.recycle(self.cfg, now=self.clock + 10)
        self.assertFalse(own.exists())

    def test_lake_store_links_into_shared_stores_do_not_count_against_the_cap(self):
        own = self.lake_store()
        pool = self.root / "build-cache/canonical-v1/objects/fedcba9876543210.olean"
        pool.parent.mkdir(parents=True)
        pool.write_bytes(b"y" * (256 * 1024))
        linked = own.with_name(pool.name)
        os.link(pool, linked)
        # Two names inside the store for one inode: what deleting the store frees, so it counts.
        inner = own.with_name("aaaaaaaaaaaaaaaa.ilean")
        os.link(own, inner)
        own.unlink()
        own.write_bytes(b"z" * 1024)
        os.link(inner, own.with_name("bbbbbbbbbbbbbbbb.ilean"))
        measured, verdict = retention.private_bytes(
            self.state / "home/.cache/lake", limit=10 * retention.GIB, deadline=time.monotonic() + 60
        )
        self.assertEqual(verdict, "under")
        self.assertGreaterEqual(measured, 64 * 1024 + 1024)
        self.assertLess(measured, 256 * 1024)
        self.cap(128 * 1024 / retention.GIB)  # Below the pool file, above what the store alone holds.
        retention.recycle(self.cfg, now=self.clock + 10)
        self.assertTrue(linked.exists())
        self.assertTrue(pool.exists())

    def test_lake_store_is_measured_at_most_every_check_interval(self):
        own = self.lake_store()
        self.cap(1)
        retention.recycle(self.cfg, now=self.clock + 10)
        self.cap(16 * 1024 / retention.GIB)
        retention.recycle(self.cfg, now=self.clock + 10 + retention.LAKE_STORE_CHECK_SECONDS - 1)
        self.assertTrue(own.exists())  # Measured under the old cap moments ago.
        retention.recycle(self.cfg, now=self.clock + 10 + retention.LAKE_STORE_CHECK_SECONDS)
        self.assertFalse(own.exists())

    def test_lake_store_walk_past_its_deadline_decides_nothing(self):
        self.lake_store()
        measured, verdict = retention.private_bytes(
            self.state / "home/.cache/lake", limit=1, deadline=time.monotonic() - 1
        )
        self.assertEqual((measured, verdict), (0, "unknown"))
        self.cap(16 * 1024 / retention.GIB)
        with patch.object(retention, "LAKE_STORE_WALK_SECONDS", -1):
            retention.recycle(self.cfg, now=self.clock + 10)
        self.assertTrue((self.state / "home/.cache/lake").exists())
        self.assertEqual(read_json(self.state / retention.LAKE_STORE_MARKER)["verdict"], "unknown")

    def test_lake_store_walk_checks_its_deadline_inside_a_flat_directory(self):
        store = self.state / "home/.cache/lake/artifacts"
        store.mkdir(parents=True)
        for index in range(3000):
            (store / f"{index:016x}.olean").write_bytes(b"x")
        # 100 s per clock read: both directories start in time, only a check inside one can stop it.
        ticks = iter(range(0, 10**8, 100))
        with patch.object(retention.time, "monotonic", side_effect=lambda: next(ticks)):
            measured, verdict = retention.private_bytes(store.parent, limit=10 * retention.GIB, deadline=150)
        self.assertEqual(verdict, "unknown")

    def test_sparse_files_count_their_allocated_bytes_not_their_length(self):
        store = self.state / "home/.cache/lake/artifacts"
        store.mkdir(parents=True)
        sparse = store / "0123456789abcdef.olean"
        with sparse.open("wb") as stream:
            stream.truncate(64 * 1024**2)
        if sparse.stat().st_blocks:
            self.skipTest("this filesystem allocates blocks for an unwritten file")
        measured, verdict = retention.private_bytes(store.parent, limit=1024, deadline=time.monotonic() + 60)
        self.assertEqual((measured, verdict), (0, "under"))

    def test_isolated_standalone_worker_reads_the_login_users_policy(self):
        import pwd

        login = self.root / "login-home"
        with (
            patch.dict(os.environ, {"HOME": str(self.root / "isolated")}),
            patch.object(retention.sys, "platform", "linux"),
            patch.object(pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(login))),
        ):
            os.environ.pop("TAUCETI_WORKERS_STATE_DIR", None)
            os.environ.pop("XDG_STATE_HOME", None)
            atomic_json(login / ".local/state/tauceti/workers" / retention.LAKE_STORE_POLICY, dict(cap_gib=3))
            self.assertEqual(retention.lake_store_cap({}), 3 * retention.GIB)

    def test_dry_run_reports_an_over_cap_store_without_clearing_it(self):
        own = self.lake_store()
        self.cap(16 * 1024 / retention.GIB)
        report = retention.recycle(self.cfg, now=self.clock + 10, dry=True)
        self.assertTrue(own.exists())
        self.assertFalse((self.state / retention.LAKE_STORE_MARKER).exists())
        self.assertIn(str(self.state / "home/.cache/lake"), report["removed"])

    def test_only_a_loops_round_recycles_as_live(self):
        # A one-shot round holds no instance lock, so pressure may choose it for its Lake store.
        self.cfg.state.mkdir(parents=True, exist_ok=True)
        for value, live in ((None, False), ("1", True)):
            with self.subTest(loop_round=value):
                calls = []

                def recycle(cfg, calls=calls, **kwargs):
                    calls.append(kwargs)
                    return retention.fresh_report(time.time())

                with (
                    patch.dict(os.environ, {} if value is None else {"TAUCETI_LOOP_ROUND": value}),
                    patch.object(retention, "recycle", side_effect=recycle),
                    patch("tauceti_worker.retention.request_cleanup"),
                ):
                    if value is None:
                        os.environ.pop("TAUCETI_LOOP_ROUND", None)
                    with round_.RoundContext(self.cfg):
                        pass
                self.assertEqual(calls, [dict(live=live)])

    def test_critical_space_recovers_independently_and_through_hysteresis(self):
        self.clock = time.time()
        cache = self.cache()
        self.cfg.state.mkdir(parents=True, exist_ok=True)
        atomic_json(self.cfg.state / "cache-generation.json", dict(started_at=self.clock))
        private = self.cfg.state / "home/.cache/lake/payload"
        private.parent.mkdir(parents=True)
        private.write_text("artifact")
        atomic_json(
            activity.root() / "cache-pressure.json",
            dict(requested_at=self.clock, until=0, workers=[]),
        )
        usage = shutil._ntuple_diskusage(1000, 960, 40)
        with (
            patch.object(retention.shutil, "disk_usage", return_value=usage),
            patch("tauceti_worker.retention.request_cleanup"),
        ):
            with self.assertRaises(config.AdmissionUnavailable):
                with round_.RoundContext(self.cfg):
                    self.fail("critical storage must defer new work")
        self.assertFalse(cache.exists())
        self.assertFalse(private.exists())
        cache = self.cache()
        private.parent.mkdir(parents=True, exist_ok=True)
        private.write_text("artifact")
        # Timed from the clock: the payload just written carries the real time, which a loaded
        # runner can carry seconds past self.clock, and the request must follow it.
        later = max(self.clock, time.time())
        atomic_json(
            activity.root() / "cache-pressure.json",
            dict(requested_at=later + 1, until=later + 200, workers=[]),
        )
        with patch.object(retention.shutil, "disk_usage", return_value=shutil._ntuple_diskusage(1000, 900, 100)):
            retention.recycle(self.cfg, now=later + 301)
        self.assertFalse(private.exists())
        self.assertFalse(cache.exists())
        # Deferral released the round lock, and does not need an activity/paid round.
        with retention.locked(self.cfg.state / "round.lock"):
            pass

    def test_critical_recovery_does_not_require_a_healthy_collector(self):
        for request in ({}, {"requested_at": self.clock - 7201}, {"devices": 1, "until": "damaged"}):
            with self.subTest(request=request):
                cache = self.cache()
                atomic_json(
                    self.cfg.state / "cache-generation.json", dict(started_at=self.clock, last_pressure_at="damaged")
                )
                atomic_json(activity.root() / "cache-pressure.json", request)
                with patch.object(retention.shutil, "disk_usage", return_value=shutil._ntuple_diskusage(1000, 960, 40)):
                    retention.recycle(self.cfg, now=self.clock + 1)
                self.assertFalse(cache.exists())

    def test_short_rounds_do_not_renew_generation(self):
        cache = self.cache()
        retention.recycle(self.cfg, now=self.clock)
        retention.recycle(self.cfg, now=self.clock + retention.LIFETIME - 1)
        self.assertTrue(cache.exists())
        self.assertEqual(read_json(self.state / "cache-generation.json")["started_at"], self.clock)
        retention.recycle(self.cfg, now=self.clock + retention.LIFETIME)
        self.assertFalse(cache.exists())

    def test_legacy_generation_gets_one_grace_period(self):
        cache = self.cache()
        os.utime(cache, (0, 0))
        retention.sweep(now=self.clock)
        self.assertTrue(cache.exists())
        retention.sweep(now=self.clock + retention.LIFETIME)
        self.assertFalse(cache.exists())

    def test_dry_run_does_not_write_any_files(self):
        self.old()
        self.cache()
        before = self.snapshot()
        report = retention.run(dry=True)
        self.assertTrue(report["removed"])
        self.assertEqual(before, self.snapshot())

    def test_round_lock_protects_replacement_workspace(self):
        self.old()
        cache = self.cache()
        with retention.locked(self.state / "round.lock"):
            report = retention.sweep(now=self.clock)
        self.assertTrue(cache.exists())
        self.assertIn(str(self.state), report["protected"])

    def test_retention_never_signals_an_aged_active_round(self):
        self.old()
        cache = self.cache()
        atomic_json(self.state / "round-owner.json", dict(pid=os.getpid(), started_at=0))
        with (
            retention.locked(self.state / "round.lock"),
            patch.object(os, "kill", side_effect=AssertionError("retention must not terminate work")),
            patch.object(os, "killpg", side_effect=AssertionError("retention must not terminate work")),
        ):
            retention.sweep(now=self.clock)
        self.assertTrue(cache.exists())

    def test_busy_round_does_not_block_closed_logs_or_unrelated_attempts(self):
        self.old()
        cache = self.cache()
        self.cfg.logdir.mkdir(parents=True)
        log = self.cfg.logdir / "old.log"
        log.write_text("closed diagnostic")
        attempt = self.state / "verification/old"
        attempt.mkdir(parents=True)
        os.utime(log, (0, 0))
        os.utime(attempt, (0, 0))
        with retention.locked(self.state / "round.lock"):
            retention.sweep(now=self.clock)
        self.assertTrue(cache.exists())
        self.assertFalse(log.exists())
        self.assertFalse(attempt.exists())

    def test_worker_progress_without_namespaces_or_valid_containment_markers(self):
        self.old()
        cache = self.cache()
        (self.checkout / "Source.lean").write_text("unpublished work")
        markers = [
            self.state / "round-boundaries/stale.json",
            self.state / "quiescence.json",
            self.root / "activity/containment-unconfirmed/stale.json",
            self.state / "retention-expired.json",
        ]
        for marker in markers:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("malformed historical evidence")
        original = subprocess.Popen

        def without_namespaces(argv, *args, **kwargs):
            self.assertNotIn(Path(argv[0]).name, ("bwrap", "unshare"))
            return original(argv, *args, **kwargs)

        signals = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            with (
                patch.dict(os.environ, {"TAUCETI_PROCESS_CONTAINMENT": "required"}),
                patch.object(subprocess, "Popen", side_effect=without_namespaces),
                patch("tauceti_worker.resources.RoundResources.start"),
            ):
                with round_.RoundContext(self.cfg):
                    self.assertFalse(cache.exists())
                    self.assertEqual((self.checkout / "Source.lean").read_text(), "unpublished work")
                    result = processes.run(
                        [
                            sys.executable,
                            "-c",
                            "from pathlib import Path; Path('next-action').write_text('useful progress')",
                        ],
                        cwd=self.checkout,
                        capture_output=True,
                        timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                with round_.RoundContext(self.cfg):
                    self.assertEqual((self.checkout / "next-action").read_text(), "useful progress")
        finally:
            for sig, handler in signals.items():
                signal.signal(sig, handler)
        for marker in markers:
            self.assertEqual(marker.read_text(), "malformed historical evidence")

    def test_live_supervisor_recycles_only_at_its_own_round_boundary(self):
        self.old()
        cache = self.cache()
        with retention.locked(self.state / "instance.lock"):
            retention.sweep(now=self.clock)
        self.assertTrue(self.checkout.exists())
        self.assertTrue(cache.exists())
        self.assertFalse((self.state / "round.lock").exists())
        with retention.locked(self.state / "round.lock"):
            retention.recycle(self.cfg, now=self.clock)
        self.assertFalse(cache.exists())

    def test_open_instance_lock_protects_workspace_without_proc_lock_device_matching(self):
        self.old()
        cache = self.cache()
        with (self.state / "instance.lock").open("w"):
            report = retention.sweep(now=self.clock)
        self.assertTrue(cache.exists())
        self.assertIn(str(self.state), report["protected"])
        self.assertFalse((self.state / "round.lock").exists())

    def test_first_sweep_gives_old_round_locks_the_generation_grace_period(self):
        cache = self.cache()
        lock = self.state / "round.lock"
        lock.touch()
        os.utime(lock, (0, 0))
        retention.sweep(now=self.clock)
        self.assertTrue(self.checkout.exists())
        self.assertTrue(cache.exists())
        retention.sweep(now=self.clock + retention.LIFETIME - 1)
        self.assertTrue(self.checkout.exists())
        retention.sweep(now=self.clock + retention.LIFETIME)
        self.assertFalse(self.checkout.exists())

    def test_missing_open_file_observations_protect_diagnostics_locally(self):
        self.old()
        cache = self.cache()
        self.cfg.logdir.mkdir(parents=True)
        diagnostic = self.cfg.logdir / "old.log"
        diagnostic.write_text("possibly still open")
        os.utime(diagnostic, (0, 0))
        with patch.object(retention, "open_files", return_value=None):
            report = retention.sweep(now=self.clock)
        self.assertTrue(diagnostic.exists())
        self.assertTrue(cache.exists())
        self.assertTrue(report["protected"])

    def test_vanishing_diagnostic_does_not_skip_other_logs_or_attempts(self):
        self.cfg.logdir.mkdir(parents=True)
        vanished = self.cfg.logdir / "vanishing.log"
        old = self.cfg.logdir / "old.log"
        old.write_text("remove me")
        os.utime(old, (0, 0))
        attempt = self.state / "verification/old"
        attempt.mkdir(parents=True)
        os.utime(attempt, (0, 0))
        original = Path.iterdir

        def entries(path):
            if path == self.cfg.logdir:
                return iter((vanished, old))
            return original(path)

        with patch.object(Path, "iterdir", entries):
            report = retention.sweep(now=self.clock)
        self.assertFalse(old.exists())
        self.assertFalse(attempt.exists())
        self.assertFalse(report["errors"])

    def test_unreadable_managed_logs_does_not_prevent_cleanup_receipt(self):
        root = self.root / "managed/logs"
        original = Path.iterdir

        def entries(path):
            if path == root:
                raise PermissionError("managed logs unavailable")
            return original(path)

        with patch.object(Path, "iterdir", entries):
            report = retention.sweep(now=self.clock)
        self.assertTrue(report["errors"])
        self.assertEqual(read_json(activity.root() / "cleanup.json")["at"], self.clock)

    def test_disabled_absent_shared_pool_is_not_created_by_cleanup(self):
        retention.sweep(now=self.clock)
        self.assertFalse(shared_mathlib.root().exists())

    def test_retired_worker_private_archives_are_reclaimed_without_touching_credentials(self):
        self.old()
        private = self.state / "home/.cache/lake" / "artifact"
        private.parent.mkdir(parents=True)
        private.write_text("generated")
        credentials = self.state / "home/.codex/auth.json"
        credentials.parent.mkdir(parents=True)
        credentials.write_text("protected")
        retention.sweep(now=self.clock)
        self.assertFalse(private.exists())
        self.assertEqual(credentials.read_text(), "protected")

    def test_operator_archive_pool_and_private_hardlink_are_untouched(self):
        pool = self.root / "archives"
        pool.mkdir()
        archive = pool / "old.ltar"
        archive.write_text("immutable")
        os.utime(archive, (0, 0))
        reader = self.root / "reader.ltar"
        os.link(archive, reader)
        retention.sweep(now=self.clock)
        self.assertTrue(archive.exists())
        self.assertEqual(reader.read_text(), "immutable")

    def test_symlinked_worker_home_cannot_delete_external_cache(self):
        self.old()
        outside = self.root / "outside"
        target = outside / ".cache" / "lake" / "keep"
        target.parent.mkdir(parents=True)
        target.write_text("outside")
        (self.state / "home").symlink_to(outside, target_is_directory=True)
        retention.sweep(now=self.clock)
        self.assertTrue(target.exists())

    def test_symlinked_checkout_parent_is_skipped(self):
        self.old()
        outside = self.root / "outside"
        self.checkout.parent.rename(outside)
        self.checkout.parent.symlink_to(outside, target_is_directory=True)
        cache = outside / "TauCeti" / ".lake"
        cache.mkdir()
        retention.sweep(now=self.clock)
        self.assertTrue(cache.exists())

    def test_hardlinks_preserve_other_workers_artifacts(self):
        self.old()
        cache = self.cache()
        other = self.root / "other-worker.olean"
        os.link(cache, other)
        retention.sweep(now=self.clock)
        self.assertFalse(cache.exists())
        self.assertEqual(other.read_text(), "generated")

    def test_interrupted_delete_is_reclaimed(self):
        self.old()
        trash = self.checkout / ".lake.retention-deleting"
        trash.mkdir()
        (trash / "partial").write_text("leftover")
        retention.sweep(now=self.clock)
        self.assertFalse(trash.exists())

    def test_inaccessible_generated_directory_can_be_removed(self):
        target = self.checkout / ".lake"
        target.mkdir()
        child = target / "overlay-work"
        child.mkdir()
        child.chmod(0)
        report = retention.fresh_report()
        retention.remove(target, self.checkout.parent.parent, report)
        self.assertFalse(target.exists())
        self.assertFalse(report["errors"])

    def test_interrupted_full_checkout_delete_preserves_young_replacement(self):
        self.old()
        (self.checkout / "Source.lean").write_text("saved before removal")
        original = shutil.rmtree

        def interrupted(path, *args, **kwargs):
            if Path(path).name == "TauCeti.retention-deleting":
                raise OSError("interrupted deletion")
            return original(path, *args, **kwargs)

        with patch.object(shutil, "rmtree", side_effect=interrupted):
            result = retention.sweep(now=self.clock)
        self.assertTrue(result["errors"])
        trash = self.checkout.with_name("TauCeti.retention-deleting")
        self.assertTrue(trash.exists())
        self.assertFalse((self.state / "recovery").exists())
        self.checkout.mkdir()
        young = self.cache()
        atomic_json(self.state / "cache-generation.json", dict(started_at=self.clock))
        retention.recycle(self.cfg, now=self.clock + 1)
        self.assertFalse(trash.exists())
        self.assertTrue(young.exists())

    def test_logs_age_and_attempt_lease(self):
        self.cfg.logdir.mkdir(parents=True)
        old = self.cfg.logdir / "old.log"
        new = self.cfg.logdir / "new.log"
        old.write_text("old")
        new.write_text("new")
        usage = self.cfg.logdir / "usage.jsonl"
        usage.write_text("accounting")
        os.utime(usage, (0, 0))
        os.utime(old, (self.clock - retention.LIFETIME, self.clock - retention.LIFETIME))
        attempt = self.state / "verification" / "old"
        attempt.mkdir(parents=True)
        with retention.locked(attempt / "live.lock"):
            os.utime(attempt, (0, 0))
            retention.sweep(now=self.clock)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertEqual(usage.read_text(), "accounting")
        self.assertTrue(attempt.exists())
        retention.sweep(now=self.clock)
        self.assertFalse(attempt.exists())

    def test_log_sweep_scans_processes_once_and_bounds_its_receipt(self):
        self.cfg.logdir.mkdir(parents=True)
        for n in range(250):
            path = self.cfg.logdir / f"old-{n}.log"
            path.write_text("diagnostic")
            os.utime(path, (0, 0))
        active = self.cfg.logdir / "active.log"
        with active.open("w") as output:
            output.write("still open")
            output.flush()
            os.utime(active, (0, 0))
            with patch.object(retention, "open_files", wraps=retention.open_files) as scan:
                result = retention.sweep(now=self.clock)
        scan.assert_called_once_with()
        self.assertTrue(active.exists())
        self.assertEqual(result["removed_count"], 250)
        self.assertEqual(len(result["removed"]), 100)
        self.assertIn(str(active), result["protected"])

    def test_cache_permission_error_does_not_abort_unrelated_reclamation(self):
        self.old()
        cache = self.cache()
        private = self.state / "home/.cache/lake/other"
        private.parent.mkdir(parents=True)
        private.write_text("other cache")
        original = shutil.rmtree

        def fail_one(path, *args, **kwargs):
            if Path(path).name.startswith(".lake"):
                raise PermissionError("fixture permission failure")
            return original(path, *args, **kwargs)

        with patch.object(shutil, "rmtree", side_effect=fail_one):
            result = retention.recycle(self.cfg, now=self.clock)
        self.assertTrue(result["errors"])
        self.assertFalse(private.exists())
        self.assertFalse(cache.exists())  # the failed delete was renamed, not lost
        self.assertTrue((self.checkout / ".lake.retention-deleting").exists())

    def test_dry_run_releases_locks_before_inspection(self):
        path = self.state / "round.lock"
        path.touch()
        with retention.locked(path, dry=True):
            with retention.locked(path):
                pass

    def test_partial_cache_failure_does_not_recycle_new_caches_next_round(self):
        self.old()
        self.cache()
        original = shutil.rmtree

        def fail_one(path, *args, **kwargs):
            if Path(path).name == ".lake.retention-deleting":
                raise PermissionError("old cache cannot be removed yet")
            return original(path, *args, **kwargs)

        with patch.object(shutil, "rmtree", side_effect=fail_one):
            retention.recycle(self.cfg, now=self.clock)
            fresh = self.state / "home/.cache/lake/new-archive"
            fresh.parent.mkdir(parents=True)
            fresh.write_text("new generation")
            replacement = self.cache()
            retention.recycle(self.cfg, now=self.clock + 1)
        self.assertTrue(fresh.exists())
        self.assertTrue(replacement.exists())
        retention.recycle(self.cfg, now=self.clock + 2)
        self.assertFalse((self.checkout / ".lake.retention-deleting").exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(replacement.exists())

    def test_pressure_cleanup_only_unlinks_closed_diagnostics(self):
        self.old()
        cache = self.cache()
        self.cfg.logdir.mkdir(parents=True)
        closed = self.cfg.logdir / "old.log"
        closed.write_text("diagnostic")
        os.utime(closed, (0, 0))
        with (
            patch.object(retention, "recycle", side_effect=AssertionError("no workspace collection on retry")),
            patch.object(retention, "collect_retired", side_effect=AssertionError("no source archival on retry")),
            patch.object(shared_mathlib, "collect", side_effect=AssertionError("no recursive GC on retry")),
        ):
            report = retention.run(diagnostics_only=True)
        self.assertFalse(closed.exists())
        self.assertTrue(cache.exists())
        self.assertEqual(report.get("protected_count", 0), 0)

    def test_cleanup_pins_activity_before_project_resolution(self):
        expected = self.root / "login/.local/state/tauceti/activity"

        def configs():
            os.environ.setdefault("TAUCETI_ACTIVITY_DIR", str(self.root / "wrong-project-activity"))
            return [self.cfg]

        with patch.dict(os.environ), patch.object(Path, "home", return_value=self.root / "login"):
            del os.environ["TAUCETI_ACTIVITY_DIR"]
            with patch.object(retention, "worker_configs", side_effect=configs):
                retention.run()
            self.assertEqual(activity.root(), expected)
        self.assertTrue((expected / "cleanup.json").exists())

    def test_status_only_reads_prepared_cleanup_data(self):
        retention.sweep(now=self.clock)
        activity.prepare(now=self.clock)
        with (
            patch.object(retention, "sweep", side_effect=AssertionError("status must not collect")),
            patch.object(Path, "iterdir", side_effect=AssertionError("status must not scan storage")),
            patch.object(Path, "rglob", side_effect=AssertionError("status must not scan storage")),
            patch.object(subprocess, "Popen", side_effect=AssertionError("status must not launch GitHub reads")),
        ):
            value = activity.cached()
        self.assertEqual(value["summary"]["storage_cleanup"]["at"], self.clock)

    def test_nonworker_state_directories_are_not_discovered(self):
        foreign = self.state.parent / "github-shared"
        foreign.mkdir()
        with patch.object(retention, "HERE", self.root), patch.object(config.Config, "resolve", return_value=self.cfg):
            self.assertEqual([cfg.wid for cfg in REAL_WORKER_CONFIGS()], [self.cfg.wid])
        self.assertFalse((foreign / "cache-generation.json").exists())

    def test_same_device_bind_mount_and_unavailable_mount_evidence_are_protected(self):
        cache = self.cache()
        root = self.checkout / ".lake"
        for platform in ("linux", "darwin"):
            for mounts in ([root / "build"], None):
                report = retention.fresh_report()
                with (
                    patch.object(sys, "platform", platform),
                    patch.object(live_use, "live_users", return_value=[]),
                    patch.object(retention, "mount_points", return_value=mounts),
                ):
                    retention.remove(root, self.checkout.parent.parent, report)
                self.assertTrue(cache.exists())
                self.assertTrue(report["protected"])

    def test_replacement_does_not_bypass_protection_on_existing_deletion(self):
        cache = self.cache()
        trash = self.checkout / ".lake.retention-deleting"
        trash.mkdir()
        (trash / "protected").write_text("mounted old generation")
        report = retention.fresh_report()
        with patch.object(retention, "mount_points", return_value=[trash]):
            retention.remove(self.checkout / ".lake", self.checkout.parent.parent, report)
        self.assertTrue(cache.exists())
        self.assertTrue((trash / "protected").exists())

    def test_daily_log_rotation_keeps_a_running_loop_bounded(self):
        with (
            patch.object(config, "_LOG_FH", None),
            patch.object(config, "_LOG_DIR", None),
            patch.object(config, "_LOG_DAY", None),
        ):
            with patch.object(config.time, "strftime", return_value="20261020"):
                config.set_log_file(self.cfg.logdir)
                first = config._LOG_FH
            with patch.object(config.time, "strftime", return_value="20261021"):
                config.log("next day")
                self.assertTrue(first.closed)
                self.assertEqual(Path(config._LOG_FH.name).name, "work-20261021.log")
                config._LOG_FH.close()

    def test_concurrent_log_rollover_does_not_close_another_threads_writer(self):
        errors = []
        with (
            patch.object(config, "_LOG_FH", None),
            patch.object(config, "_LOG_DIR", None),
            patch.object(config, "_LOG_DAY", None),
        ):
            with patch.object(config.time, "strftime", return_value="20261020"):
                config.set_log_file(self.cfg.logdir)
            barrier = threading.Barrier(8)

            def write():
                try:
                    barrier.wait()
                    config.log("concurrent rollover")
                except Exception as error:
                    errors.append(error)

            with patch.object(config.time, "strftime", return_value="20261021"):
                threads = [threading.Thread(target=write) for _ in range(8)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(5)
                self.assertFalse(errors)
                config._LOG_FH.close()
            self.assertEqual((self.cfg.logdir / "work-20261021.log").read_text().count("concurrent rollover"), 8)

    def test_managed_review_scratch_is_deleted_after_failure_and_crash(self):
        with self.assertRaisesRegex(RuntimeError, "review failed"):
            with retention.review_workspace(self.cfg) as scratch:
                (scratch / "mathlib").mkdir()
                (scratch / "mathlib/Input.lean").write_text("disposable input")
                report = retention.fresh_report()
                retention.collect_review_scratch(self.cfg, report)
                self.assertTrue(scratch.exists(), "active scratch must survive collection")
                raise RuntimeError("review failed")
        self.assertFalse(scratch.exists())
        stale = self.cfg.state / "review-work/review-crashed"
        stale.mkdir()
        atomic_json(stale / "owner.json", dict(process=live_use.process_owner() | dict(pid=99999999)))
        retention.collect_review_scratch(self.cfg, retention.fresh_report())
        self.assertFalse(stale.exists())
        self.assertFalse((self.cfg.state / "recovery-cleanup").exists())

    def test_review_scratch_collection_takes_one_process_inventory(self):
        other = SimpleNamespace(state=self.cfg.state.parent / "other-worker")
        stopped = live_use.process_owner() | dict(pid=99999999)
        for cfg, name in ((self.cfg, "review-a"), (self.cfg, "review-busy"), (other, "review-b"), (other, "review-c")):
            (cfg.state / "review-work" / name).mkdir(parents=True)
            atomic_json(cfg.state / "review-work" / name / "owner.json", dict(process=stopped))
        live = self.cfg.state / "review-work/review-live"
        live.mkdir()
        atomic_json(live / "owner.json", dict(process=live_use.process_owner()))
        busy = str((self.cfg.state / "review-work/review-busy").resolve())
        inventory = [("4242", None, "4242", [busy + "/Input.lean"])]
        with patch.object(live_use, "process_references", return_value=inventory) as scan:
            retention.collect_review_scratches([self.cfg, other], retention.fresh_report())
        self.assertEqual(scan.call_count, 1)
        self.assertEqual(
            sorted(p.name for p in (self.cfg.state / "review-work").iterdir()), ["review-busy", "review-live"]
        )
        self.assertEqual(list((other.state / "review-work").iterdir()), [])
        # No deletion candidate, no inventory at all.
        with patch.object(live_use, "process_references", return_value=inventory) as scan:
            retention.collect_review_scratches([other], retention.fresh_report())
        scan.assert_not_called()
        # An unavailable inventory protects every candidate.
        with patch.object(live_use, "process_references", return_value=None):
            retention.collect_review_scratch(self.cfg, retention.fresh_report())
        self.assertTrue((self.cfg.state / "review-work/review-busy").exists())

    def _legacy_review(self, name, *, age_days=22.0, context=None, receipt=None, owner=None):
        """A review directory as engines before durable publication left it: a plan and no record."""
        work = self.cfg.state / "review-work" / name
        for input_name in retention.REVIEW_INPUTS:
            (work / input_name / "Sub").mkdir(parents=True)
            (work / input_name / "Sub/Input.lean").write_text("disposable input")
        (work / "threads").mkdir()
        (work / "threads/proof-quality.md").write_text("rendered finding")
        atomic_json(work / "owner.json", owner or dict(finished=True))
        atomic_json(work / "post_plan.json", dict(head_sha="a" * 40, review_changed=True, threads=[]))
        if context is not None:
            atomic_json(work / "review-context.json", context)
        if receipt is not None:
            atomic_json(work / "publication.json", receipt)
        stamp = time.time() - age_days * 86400
        for path in (work / "owner.json", work / "post_plan.json"):
            os.utime(path, (stamp, stamp))
        return work

    def assert_trimmed(self, work, trimmed=True):
        for input_name in retention.REVIEW_INPUTS:
            self.assertEqual((work / input_name).exists(), not trimmed, f"{work.name}/{input_name}")
        # The rendered output always stays.
        self.assertTrue((work / "post_plan.json").is_file())
        self.assertEqual((work / "threads/proof-quality.md").read_text(), "rendered finding")

    def test_unreconcilable_review_inputs_are_trimmed_only_by_the_cleanup_command(self):
        legacy = self._legacy_review("review-legacy")
        recent = self._legacy_review("review-recent", age_days=2)
        context = self._legacy_review("review-context", context=dict(pr=7, head="a" * 40, lifecycle=2))
        prepared = self._legacy_review("review-prepared", receipt=dict(state="prepared"))
        running = self._legacy_review("review-running", owner=dict(process=live_use.process_owner()))
        crashed = self._legacy_review(
            "review-crashed", owner=dict(process=live_use.process_owner() | dict(pid=99999999))
        )
        # A round's own collection never touches rendered output, however old.
        report = retention.fresh_report()
        retention.collect_review_scratch(self.cfg, report)
        self.assert_trimmed(legacy, False)
        self.assertIn(f"{legacy}: rendered review output awaits reconciliation", report["protected"])
        report = retention.fresh_report()
        with patch.object(live_use, "process_references", return_value=[]):
            retention.collect_review_scratches([self.cfg], report, trim=retention.ReviewTrim(8))
        self.assert_trimmed(legacy)
        self.assertEqual(report["abandoned_review_work"], 1)
        # Recently touched, recoverable (a context or a receipt), running, or never finished: kept.
        for kept in (recent, context, prepared, running, crashed):
            self.assert_trimmed(kept, False)
        # A trimmed directory is not trimmed again.
        report = retention.fresh_report()
        with patch.object(live_use, "process_references", return_value=[]):
            retention.collect_review_scratches([self.cfg], report, trim=retention.ReviewTrim(8))
        self.assertNotIn("abandoned_review_work", report)
        self.assertTrue(legacy.is_dir())

    def test_an_interrupted_trim_is_finished(self):
        legacy = self._legacy_review("review-legacy")
        os.rename(legacy / "mathlib", legacy / "mathlib.retention-deleting")
        with patch.object(live_use, "process_references", return_value=[]):
            retention.collect_review_scratches([self.cfg], retention.fresh_report(), trim=retention.ReviewTrim(8))
        self.assertFalse((legacy / "mathlib.retention-deleting").exists())
        self.assert_trimmed(legacy)

    def test_a_failed_trim_is_not_counted(self):
        legacy = self._legacy_review("review-legacy")
        report = retention.fresh_report()
        with (
            patch.object(live_use, "process_references", return_value=[]),
            patch.object(shared_mathlib, "remove_tree", side_effect=OSError("busy")),
        ):
            retention.collect_review_scratches([self.cfg], report, trim=retention.ReviewTrim(8))
        self.assertTrue((legacy / "mathlib.retention-deleting").exists())
        self.assertNotIn("abandoned_review_work", report)
        self.assertTrue(report["errors"])

    def test_unreconcilable_review_inputs_referenced_by_a_process_are_kept(self):
        legacy = self._legacy_review("review-legacy")
        inventory = [("4242", None, "4242", [str(legacy / "mathlib/Sub/Input.lean")])]
        report = retention.fresh_report()
        with patch.object(live_use, "process_references", return_value=inventory):
            retention.collect_review_scratches([self.cfg], report, trim=retention.ReviewTrim(8))
        self.assert_trimmed(legacy, False)
        self.assertNotIn("abandoned_review_work", report)

    def test_unreconcilable_review_inputs_go_a_few_per_command_oldest_first(self):
        works = [self._legacy_review(f"review-{age}", age_days=age) for age in (30, 10, 20)]
        ordinary = self.cfg.state / "review-work/review-ordinary"
        ordinary.mkdir()
        atomic_json(ordinary / "owner.json", dict(finished=True))
        report = retention.fresh_report()
        trim = retention.ReviewTrim(2)
        with patch.object(live_use, "process_references", return_value=[]):
            retention.collect_review_scratches([self.cfg], report, trim=trim)
        self.assertFalse(ordinary.exists(), "ordinary scratch is not limited")
        for work, trimmed in zip(works, (True, False, True), strict=True):
            self.assert_trimmed(work, trimmed)
        self.assertEqual(report["abandoned_review_work"], 2)
        self.assertIn(f"{works[1]}: unreconcilable review inputs, deferred to a later run", report["protected"])
        # The allowance is the command's: a second root swept by the same command gets nothing.
        with patch.object(live_use, "process_references", return_value=[]):
            retention.collect_review_scratches([self.cfg], retention.fresh_report(), trim=trim)
        self.assert_trimmed(works[1], False)
        # The time slice and the run's deadline also end trimming.
        for kwargs in (
            dict(trim=retention.ReviewTrim(2, seconds=-1.0)),
            dict(trim=retention.ReviewTrim(2), deadline=0),
        ):
            with patch.object(live_use, "process_references", return_value=[]):
                retention.collect_review_scratches([self.cfg], retention.fresh_report(), **kwargs)
            self.assert_trimmed(works[1], False)
        with patch.object(live_use, "process_references", return_value=[]):
            retention.collect_review_scratches([self.cfg], retention.fresh_report(), trim=retention.ReviewTrim(2))
        self.assert_trimmed(works[1])

    def test_abandoned_review_limit(self):
        self.assertEqual(retention.abandoned_review_limit({}), retention.ABANDONED_REVIEW_PER_RUN)
        self.assertEqual(retention.abandoned_review_limit({"TAUCETI_ABANDONED_REVIEW_WORK_PER_RUN": "0"}), 0)
        self.assertEqual(retention.abandoned_review_limit({"TAUCETI_ABANDONED_REVIEW_WORK_PER_RUN": "3"}), 3)
        for bad in ("-1", "many"):
            self.assertEqual(
                retention.abandoned_review_limit({"TAUCETI_ABANDONED_REVIEW_WORK_PER_RUN": bad}),
                retention.ABANDONED_REVIEW_PER_RUN,
            )
        self.assertIn("TAUCETI_ABANDONED_REVIEW_WORK_PER_RUN", retention.COLLECTOR_ENV)

    def test_review_scratch_inventory_postdates_selection_and_expires(self):
        with patch.object(live_use, "process_references", side_effect=[[], [], []]) as scan:
            references = retention.ProcessReferences(max_age=30)
            with patch.object(retention.time, "monotonic", return_value=100):
                references.users(self.cfg.state)
            self.assertEqual(scan.call_count, 1)
            # An inventory taken at or before the directory was selected is not evidence for it.
            with patch.object(retention.time, "monotonic", return_value=110):
                references.users(self.cfg.state, after=105)
                references.users(self.cfg.state, after=105)
            self.assertEqual(scan.call_count, 2)
            with patch.object(retention.time, "monotonic", return_value=200):
                references.users(self.cfg.state)
            self.assertEqual(scan.call_count, 3)

    def test_requests_preserve_new_demand_while_debouncing_service_start(self):
        directory = activity.root()
        atomic_json(directory / "cleanup-service.json", dict(installed=True))
        with patch.object(subprocess, "run") as run, patch.object(retention.time, "time", return_value=1000):
            retention.request_cleanup()
        with patch.object(subprocess, "run") as again, patch.object(retention.time, "time", return_value=1001):
            retention.request_cleanup()
        self.assertEqual(run.call_count, 1)
        again.assert_not_called()
        self.assertEqual(read_json(directory / "cleanup-request.json"), dict(at=1001, started_at=1000))

    def test_round_starts_request_the_service_less_often_than_disk_pressure(self):
        directory = activity.root()
        atomic_json(directory / "cleanup-service.json", dict(installed=True))
        with patch.object(subprocess, "run") as run, patch.object(retention.time, "time", return_value=10000):
            retention.request_cleanup(spacing=retention.ROUND_REQUEST_SPACING)
        with patch.object(subprocess, "run") as round_start, patch.object(retention.time, "time", return_value=10400):
            retention.request_cleanup(spacing=retention.ROUND_REQUEST_SPACING)
        with patch.object(subprocess, "run") as pressure, patch.object(retention.time, "time", return_value=10400):
            retention.request_cleanup()
        self.assertEqual((run.call_count, round_start.call_count, pressure.call_count), (1, 0, 1))

    def test_daily_timer_is_persistent_and_low_priority(self):
        with (
            patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.root / "xdg")}),
            patch.object(subprocess, "run") as run,
        ):
            retention.install_timer()
        directory = self.root / "xdg/systemd/user"
        self.assertIn("OnCalendar=hourly", (directory / "tauceti-cleanup.timer").read_text())
        self.assertIn("Persistent=true", (directory / "tauceti-cleanup.timer").read_text())
        self.assertIn("IOSchedulingClass=idle", (directory / "tauceti-cleanup.service").read_text())
        self.assertIn("TAUCETI_ACTIVITY_DIR=", (directory / "tauceti-cleanup.service").read_text())
        self.assertEqual(run.call_count, 2)

    def test_timer_install_reports_unsupported_platform(self):
        with patch.object(sys, "platform", "darwin"), self.assertRaisesRegex(config.Die, "requires Linux"):
            retention.install_timer()

    def test_timer_failure_does_not_fail_an_already_started_worker_service(self):
        from tauceti_worker import worker_manager

        service = self.root / "config/systemd/user/tauceti-workers.service"
        with (
            patch.object(worker_manager, "_service_path", return_value=service),
            patch.object(worker_manager, "_systemd_unit", return_value="fixture unit"),
            patch.object(shutil, "which", return_value="systemctl"),
            patch.object(subprocess, "run"),
            patch.object(retention, "install_timer", side_effect=config.Die("fixture timer unavailable")),
        ):
            self.assertEqual(worker_manager.service_action("install", self.root / "workers.toml"), 0)
        self.assertEqual(service.read_text(), "fixture unit")

    def test_worker_service_install_writes_and_keeps_slice_limits(self):
        from tauceti_worker import worker_manager

        service = self.root / "config/systemd/user/tauceti-workers.service"
        unit = service.with_name("tauceti-workers.slice")

        def install(**limits):
            return worker_manager.service_action("install", self.root / "workers.toml", limits)

        with (
            patch.object(sys, "platform", "linux"),
            patch.object(worker_manager, "_service_path", return_value=service),
            patch.object(worker_manager, "_systemd_unit", return_value="fixture unit"),
            patch.object(shutil, "which", return_value="systemctl"),
            patch.object(subprocess, "run"),
            patch.object(retention, "install_timer"),
        ):
            self.assertEqual(install(), 0)
            self.assertNotIn("CPUQuota", unit.read_text())
            self.assertEqual(install(cpu_quota="3200%", memory_high="48G"), 0)
            self.assertIn("[Slice]\nCPUQuota=3200%\nMemoryHigh=48G\n", unit.read_text())
            # A reinstall without options keeps the installed limits; an empty value removes one.
            self.assertEqual(install(), 0)
            self.assertIn("CPUQuota=3200%\nMemoryHigh=48G\n", unit.read_text())
            self.assertEqual(install(memory_high="", memory_max="64G"), 0)
            self.assertIn("[Slice]\nCPUQuota=3200%\nMemoryMax=64G\n", unit.read_text())
            self.assertNotIn("MemoryHigh", unit.read_text())
            with self.assertRaisesRegex(worker_manager.WorkersError, "CPUQuota"):
                install(cpu_quota="32 cores")
            with self.assertRaisesRegex(worker_manager.WorkersError, "MemoryMax"):
                install(memory_max="101%")
            for option in ("cpu_quota", "memory_high", "memory_max"):
                for zero in ("0%", "0", "0.0%"):
                    with self.assertRaises(worker_manager.WorkersError):
                        install(**{option: zero})
            self.assertEqual(install(cpu_quota="12.5%", memory_high="1.5G", memory_max="12.5%"), 0)
            self.assertIn("CPUQuota=12.5%\nMemoryHigh=1.5G\nMemoryMax=12.5%\n", unit.read_text())
            # An installed value is kept as written, never silently dropped.
            unit.write_text("[Slice]\nCPUQuota=3200%\nMemoryHigh=48G \n")
            self.assertEqual(install(), 0)
            self.assertIn("[Slice]\nCPUQuota=3200%\nMemoryHigh=48G\n", unit.read_text())
            with self.assertRaisesRegex(worker_manager.WorkersError, "only to `service install`"):
                worker_manager.service_action("restart", self.root / "workers.toml", {"cpu_quota": "100%"})
            self.assertEqual(worker_manager.service_action("uninstall", self.root / "workers.toml"), 0)
        self.assertFalse(unit.exists())

    def test_worker_service_path_omits_runtime_scripts(self):
        from tauceti_worker import worker_manager

        runtime_scripts = "/fleet/worker-runtimes/old/lib/python3.14/site-packages/tauceti_worker/scripts"
        current = str(worker_manager.HERE / "scripts")
        with patch.dict(os.environ, {"PATH": os.pathsep.join([current, runtime_scripts, "/usr/bin", "/bin"])}):
            self.assertEqual(worker_manager._service_environment()["PATH"], os.pathsep.join(["/usr/bin", "/bin"]))

    def test_macos_boundary_recycles_only_the_managed_private_home(self):
        from tauceti_worker.agents import _worker_iso_home

        self.old()
        with patch.object(sys, "platform", "darwin"):
            home = _worker_iso_home(self.cfg.wid, _base=self.cfg.home)
        cache = home / ".cache/lake/artifact"
        cache.parent.mkdir(parents=True)
        cache.write_text("private generated cache")
        credentials = home / ".codex/auth.json"
        credentials.parent.mkdir()
        credentials.write_text("credentials")
        login_cache = self.cfg.home / ".cache/lake/operator-artifact"
        login_cache.parent.mkdir(parents=True)
        login_cache.write_text("operator cache")
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(live_use, "_darwin_process_references", return_value=[]),
            patch.object(retention, "mount_points", return_value=[Path("/")]),
        ):
            retention.recycle(self.cfg, now=self.clock)
        self.assertFalse(cache.exists())
        self.assertEqual(credentials.read_text(), "credentials")
        self.assertTrue(login_cache.exists())

    def test_managed_console_rotates_without_restarting_its_process(self):
        old = self.root / "managed/logs/retired/work-old.log"
        old.parent.mkdir(parents=True)
        env = dict(
            os.environ,
            TAUCETI_CONSOLE_LOG_FILE=str(old),
            TAUCETI_CONSOLE_LOG_DAY="19000101",
            TAUCETI_RUNTIME_STATUS=str(self.root / "managed-status.json"),
        )
        script = """
from tauceti_worker.config import rotate_console_log
print('before rotation', flush=True)
rotate_console_log()
print('after rotation', flush=True)
"""
        with old.open("w") as output:
            result = subprocess.run(
                [sys.executable, "-c", script], env=env, stdout=output, stderr=subprocess.STDOUT, timeout=10
            )
        self.assertEqual(result.returncode, 0)
        current = Path(read_json(self.root / "managed-status.json")["log_file"])
        self.assertEqual(old.read_text(), "before rotation\n")
        self.assertEqual(current.read_text(), "after rotation\n")

    def test_console_rotation_preserves_helper_protocol_stdout(self):
        old = self.root / "console/work-old.log"
        old.parent.mkdir()
        old.touch()
        status = self.root / "helper-status.json"
        env = dict(
            os.environ,
            TAUCETI_CONSOLE_LOG_FILE=str(old),
            TAUCETI_CONSOLE_LOG_DAY="19000101",
            TAUCETI_RUNTIME_STATUS=str(status),
        )
        script = """
from tauceti_worker.config import rotate_console_log
rotate_console_log()
print('{"result":"kept on protocol stdout"}', flush=True)
"""
        # Both streams can be helper-owned, or stderr alone can still be the managed console.
        for console_stderr in (False, True):
            with old.open("a") as output:
                result = subprocess.run(
                    [sys.executable, "-c", script],
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=output if console_stderr else subprocess.PIPE,
                    text=True,
                    timeout=10,
                )
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout.strip(), '{"result":"kept on protocol stdout"}')
            self.assertEqual(status.exists(), console_stderr)

    def test_managed_logs_cleanup_keeps_an_open_console_and_accounting(self):
        logs = self.root / "managed/logs/retired"
        logs.mkdir(parents=True)
        old = logs / "work-old.log"
        old.write_text("closed")
        os.utime(old, (0, 0))
        usage = logs / "usage.jsonl"
        usage.write_text("accounting")
        with (logs / "work-active.log").open("w") as active:
            active.write("active")
            active.flush()
            os.utime(active.name, (0, 0))
            retention.sweep(now=self.clock)
            self.assertTrue(Path(active.name).exists())
        self.assertFalse(old.exists())
        self.assertEqual(usage.read_text(), "accounting")

    def test_daily_collection_preserves_shared_reader(self):
        pool = shared_mathlib.root()
        key = "a" * 64
        entry = pool / "entries" / key
        entry.mkdir(parents=True)
        os.utime(entry, (0, 0))
        with shared_mathlib.key_lock(pool, key, exclusive=False):
            retention.sweep(now=self.clock)
        self.assertTrue(entry.exists())
        retention.sweep(now=self.clock)
        self.assertFalse(entry.exists())

    def test_codex_sessions_expire_after_a_month_and_claude_prunes_its_own(self):
        from tauceti_worker import agents

        self.assertEqual(agents._WORKER_CLAUDE_SETTINGS["cleanupPeriodDays"] * 86400, retention.TRANSCRIPT_LIFETIME)
        home, _anchor = retention.worker_home(self.cfg)
        sessions = home / ".codex/sessions"
        old = sessions / "2026/01/02/rollout-old.jsonl"
        recent = sessions / "2026/03/01/rollout-recent.jsonl"
        for path in (old, recent):
            path.parent.mkdir(parents=True)
            path.write_text("{}")
        stale = self.clock - retention.TRANSCRIPT_LIFETIME - 1
        os.utime(old, (stale, stale))
        os.utime(recent, (self.clock, self.clock))
        report = retention.fresh_report(self.clock)
        retention.expire_transcripts(self.cfg, report, now=self.clock, dry=True)
        self.assertTrue(old.exists())
        retention.expire_transcripts(self.cfg, report, now=self.clock)
        self.assertFalse(old.exists())
        self.assertFalse((sessions / "2026/01").exists())
        self.assertTrue(recent.exists())

    def test_manager_log_rotates_only_the_log_the_manager_writes(self):
        log = self.root / "manager.log"
        log.write_bytes(b"x" * 11)
        script = (
            "import sys; from pathlib import Path; from tauceti_worker import worker_manager as m\n"
            "m.rotate_log(Path(sys.argv[1]), limit=10); print('after', flush=True)\n"
            "m.rotate_log(Path(sys.argv[1]), limit=10); print('again', flush=True)\n"
        )
        with log.open("ab") as output:
            subprocess.run([sys.executable, "-c", script, str(log)], stdout=output, stderr=output, check=True)
        self.assertEqual((self.root / "manager.log.1").read_bytes(), b"x" * 11)
        self.assertEqual(log.read_text(), "after\nagain\n")
        # stderr going elsewhere (a journal, another file) stays there.
        log.write_bytes(b"z" * 11)
        errors = self.root / "errors.log"
        script_err = (
            "import sys; from pathlib import Path; from tauceti_worker import worker_manager as m\n"
            "m.rotate_log(Path(sys.argv[1]), limit=10); print('out', flush=True); print('err', file=sys.stderr)\n"
        )
        with log.open("ab") as output, errors.open("ab") as error_output:
            subprocess.run([sys.executable, "-c", script_err, str(log)], stdout=output, stderr=error_output, check=True)
        self.assertEqual(log.read_text(), "out\n")
        self.assertEqual(errors.read_text(), "err\n")
        other = self.root / "other.log"
        other.write_bytes(b"y" * 11)
        from tauceti_worker import worker_manager

        worker_manager.rotate_log(other, limit=10)  # this process does not write it
        self.assertEqual(other.read_bytes(), b"y" * 11)
        worker_manager.rotate_log(self.root / "missing.log")

    def legacy_verification_state(self, state):
        """An older release's continuation state, with links into shared Mathlib and a workspace."""
        shared = self.root / "pool" / "mathlib-source"
        (shared / "Mathlib").mkdir(parents=True, exist_ok=True)
        (shared / "Mathlib" / "Basic.lean").write_text("shared")
        candidate = state / "verification-candidates" / ("c" * 32)
        (candidate / ".lake/packages").mkdir(parents=True)
        (candidate / ".lake/packages/mathlib").symlink_to(shared, target_is_directory=True)
        os.link(self.checkout / "Source.lean", candidate / "Source.lean")
        (candidate / ".lake/build").mkdir()
        (candidate / ".lake/build/out.olean").write_text("x" * 4096)
        atomic_json(state / "verification-pending" / ("c" * 32 + ".json"), dict(root=str(candidate)))
        (state / "verification-jobs").mkdir(parents=True)
        (state / "verification-jobs" / ("c" * 32 + ".lock")).touch()
        atomic_json(state / "verification-copy-incomplete" / ("c" * 32 + ".json"), dict(version=1))
        atomic_json(state / "verification-job-index" / ("d" * 64 + ".json"), dict(id="c" * 32))
        return shared

    def assert_legacy_verification_deleted(self, state, shared):
        for name in retention.LEGACY_VERIFICATION:
            self.assertFalse((state / name).exists(), name)
            self.assertFalse((state / (name + ".retention-deleting")).exists(), name)
        self.assertEqual((shared / "Mathlib" / "Basic.lean").read_text(), "shared")
        self.assertEqual((self.checkout / "Source.lean").read_text(), "original\n")

    def test_round_start_deletes_legacy_verification_continuation_state(self):
        receipt = self.state / "verification" / "kept" / "receipt.json"
        receipt.parent.mkdir(parents=True)
        receipt.write_text("{}")
        checkpoint = self.state / "verification-checkpoints" / ("b" * 64) / "checkpoint.json"
        checkpoint.parent.mkdir(parents=True)
        checkpoint.write_text("{}")
        shared = self.legacy_verification_state(self.state)
        bubble = self.legacy_verification_state(self.state / "verification-state")
        with round_.RoundContext(self.cfg):
            pass
        self.assert_legacy_verification_deleted(self.state, shared)
        self.assert_legacy_verification_deleted(self.state / "verification-state", bubble)
        self.assertTrue(receipt.is_file())
        self.assertFalse(checkpoint.parent.parent.exists())

    def test_legacy_verification_cleanup_never_follows_symlinks(self):
        outside = self.root / "outside-candidates"
        (outside / ("c" * 32)).mkdir(parents=True)
        (outside / ("c" * 32) / "keep").write_text("not ours")
        (self.state / "verification-candidates").symlink_to(outside, target_is_directory=True)
        elsewhere = self.root / "outside-bubble-state"
        (elsewhere / "verification-pending").mkdir(parents=True)
        (elsewhere / "verification-pending" / "job.json").write_text("{}")
        (self.state / "verification-state").symlink_to(elsewhere, target_is_directory=True)
        report = retention.purge_legacy(self.state, retention.fresh_report())
        self.assertEqual((outside / ("c" * 32) / "keep").read_text(), "not ours")
        self.assertTrue((elsewhere / "verification-pending" / "job.json").exists())
        self.assertIn(str(self.state / "verification-candidates"), report["protected"])

    def test_legacy_verification_cleanup_spares_a_tree_in_use_until_released(self):
        shared = self.legacy_verification_state(self.state)
        candidate = self.state / "verification-candidates"
        with patch.object(
            live_use, "live_users", side_effect=lambda path, **_: ["1 (lake)"] if path == candidate else []
        ):
            report = retention.purge_legacy(self.state, retention.fresh_report())
        self.assertTrue(candidate.exists())
        self.assertIn(str(candidate), report["protected"])
        self.assertFalse((self.state / "verification-pending").exists())
        retention.purge_legacy(self.state, retention.fresh_report())
        self.assert_legacy_verification_deleted(self.state, shared)

    def legacy_recovery_state(self):
        """Recovery records, queues, attribution and retained checkouts from an older release."""
        record = self.state / "recovery" / "round-1"
        (record / "checkout" / "continuations").mkdir(parents=True)
        (record / "manifest.json").write_text("{}")
        work = record / "checkout" / "overlay" / "work"
        work.mkdir(parents=True)
        work.chmod(0)  # an OverlayFS work directory
        for path in (
            self.state / "recovery-index" / "ab.json",
            self.state / "recovery-cleanup" / "discarded" / "abandoned-x" / "Main.lean",
            self.state / "checkout-owners" / "TauCeti.json",
            self.state / "provider-conversations" / "round-1.json",
            self.state / "sources" / "abc" / "recovery" / "round-2" / "manifest.json",
            self.state / "sources" / "abc" / "retained-checkouts" / "TauCeti-2" / "Main.lean",
            self.state / "progress" / "retained-checkouts" / "roadmap-1" / "README.md",
            self.checkout.parent / "retained-checkouts" / "TauCeti-1" / "Main.lean",
        ):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("legacy")
        (self.state / "recovery-prepared.json").write_text("{}")
        (self.state / "recovery-save.lock").touch()

    def assert_legacy_recovery_deleted(self):
        for name in retention.LEGACY_RECOVERY:
            self.assertFalse((self.state / name).exists(), name)
        self.assertFalse((self.state / "progress" / "retained-checkouts").exists())
        self.assertFalse((self.checkout.parent / "retained-checkouts").exists())
        self.assertFalse((self.state / "sources" / "abc" / "recovery").exists())
        self.assertFalse((self.state / "sources" / "abc" / "retained-checkouts").exists())
        self.assertEqual((self.checkout / "Source.lean").read_text(), "original\n")

    def test_round_start_deletes_legacy_recovery_state(self):
        self.legacy_recovery_state()
        with round_.RoundContext(self.cfg):
            pass
        self.assert_legacy_recovery_deleted()

    def test_cleanup_collector_deletes_legacy_recovery_state_of_live_workers(self):
        self.legacy_recovery_state()
        with patch.object(retention, "workspace_idle", return_value=False):
            retention.sweep(now=self.clock)
        self.assert_legacy_recovery_deleted()

    def test_legacy_recovery_cleanup_never_follows_symlinks(self):
        outside = self.root / "outside-records"
        (outside / "r").mkdir(parents=True)
        (outside / "r" / "keep").write_text("not ours")
        (self.state / "recovery").symlink_to(outside, target_is_directory=True)
        report = retention.purge_legacy(self.state, retention.fresh_report(), checkout=self.checkout)
        self.assertEqual((outside / "r" / "keep").read_text(), "not ours")
        self.assertIn(str(self.state / "recovery"), report["protected"])

    def test_cleanup_collector_deletes_the_legacy_host_checkpoint_ledger(self):
        ledger = Path(os.environ["TAUCETI_VERIFY_STORAGE_DIR"])
        (ledger / "ledger.json").parent.mkdir(parents=True, exist_ok=True)
        (ledger / "ledger.json").write_text("{}")
        retention.sweep(now=self.clock)
        self.assertFalse(ledger.exists())

    def test_cleanup_collector_deletes_legacy_verification_state_of_idle_workers(self):
        shared = self.legacy_verification_state(self.state)
        retention.sweep(now=self.clock)
        self.assert_legacy_verification_deleted(self.state, shared)

    def test_cleanup_collector_deletes_legacy_verification_state_of_live_workers(self):
        shared = self.legacy_verification_state(self.state)
        with patch.object(retention, "workspace_idle", return_value=False):
            retention.sweep(now=self.clock)
        self.assert_legacy_verification_deleted(self.state, shared)

    def test_round_start_requests_the_fallback_collector(self):
        with round_.RoundContext(self.cfg):
            pass
        self.fallback.assert_called_once_with(activity.root())

    def test_installed_service_is_preferred_over_the_fallback(self):
        atomic_json(activity.root() / "cleanup-service.json", dict(installed=True, root=retention._covered_root()))
        with patch.object(subprocess, "run") as run:
            retention.request_cleanup(fallback=True)
        self.fallback.assert_not_called()
        self.assertEqual(run.call_args.args[0][-1], "tauceti-cleanup.service")

    def test_a_unit_collecting_registered_roots_needs_no_fallback_for_this_root(self):
        legacy = patch.object(retention, "legacy_project", return_value=True)
        legacy.start()
        self.addCleanup(legacy.stop)
        service = activity.root() / "cleanup-service.json"
        unit = dict(installed=True, root="/elsewhere", registered_roots=True)
        with patch.object(retention, "_unit_digest", return_value="this unit"):
            atomic_json(service, dict(unit, unit="this unit"))
            with patch.object(subprocess, "run"):
                retention.request_cleanup(fallback=True)  # registers this root first
            self.fallback.assert_not_called()
            self.assertIn(retention._covered_root(), map(str, retention.registered_roots()))
            for stale in (
                dict(unit, unit="a unit another activity directory wrote since"),
                dict(unit, registered_roots=False),
            ):
                atomic_json(service, stale)
                with patch.object(subprocess, "run"):
                    retention.request_cleanup(fallback=True)
        self.assertEqual(self.fallback.call_count, 2)

    def test_a_second_fallback_for_a_root_does_not_start_while_one_runs(self):
        self.real_fallback()
        marker = retention._fallback_marker(activity.root())
        with retention.locked(retention._fallback_lease(marker)), patch.object(subprocess, "Popen") as spawned:
            retention._fallback_collector(activity.root())
        spawned.assert_not_called()
        with retention.locked(retention._fallback_lease(marker)):
            self.assertEqual(retention.cmd_cleanup(self.fallback_args(marker)), 0)  # exits at once

    def fallback_args(self, marker):
        from types import SimpleNamespace

        return SimpleNamespace(
            install_timer=False, max_seconds=60, all_data_roots=True, dry_run=False, fallback_marker=marker
        )

    def test_a_fallback_waits_for_the_running_collector_then_collects(self):
        marker = activity.root() / "cleanup-fallback-test.json"
        activity.root().mkdir(parents=True, exist_ok=True)
        atomic_json(marker, dict(attempted_at=1))
        calls = []

        def run_all(**kwargs):
            calls.append(kwargs)
            if len(calls) == 2:  # waiting: the attempt is fresh and says whose root waits
                row = read_json(marker)
                self.assertGreater(row["attempted_at"], 1)
                self.assertEqual(row["root"], retention._covered_root())
            if len(calls) < 3:
                raise BlockingIOError
            return retention.fresh_report()

        with (
            patch.object(retention, "run_all", side_effect=run_all),
            patch.object(retention, "FALLBACK_LOCK_POLL", 0.01),
            patch("builtins.print"),
        ):
            self.assertEqual(retention.cmd_cleanup(self.fallback_args(marker)), 0)
        self.assertEqual(len(calls), 3)
        row = read_json(marker)
        self.assertIn("completed_at", row)
        self.assertNotIn("blocked_at", row)

    def test_a_fallback_gives_up_after_its_wait_and_says_so(self):
        marker = activity.root() / "cleanup-fallback-test.json"
        activity.root().mkdir(parents=True, exist_ok=True)
        with (
            patch.object(retention, "run_all", side_effect=BlockingIOError),
            patch.object(retention, "FALLBACK_LOCK_WAIT", 0),
            self.assertRaises(config.Die) as stopped,
        ):
            retention.cmd_cleanup(self.fallback_args(marker))
        self.assertIn("not collected", str(stopped.exception))
        row = read_json(marker)
        self.assertIn("gave_up_at", row)
        self.assertNotIn("completed_at", row)

    def test_demand_without_fallback_never_spawns(self):
        retention.request_cleanup()
        self.fallback.assert_not_called()

    def real_fallback(self):
        """Run the real launcher with only Popen replaced."""
        self.spawn.stop()
        self.addCleanup(lambda: setattr(self, "fallback", self.spawn.start()))
        enabled = patch.dict(os.environ)  # tests/run-all exports TAUCETI_BACKGROUND_CLEANUP=off
        enabled.start()
        self.addCleanup(enabled.stop)
        os.environ.pop("TAUCETI_BACKGROUND_CLEANUP", None)
        activity.root().mkdir(parents=True, exist_ok=True)

    def test_fallback_collector_runs_hourly_bounded_and_in_the_timer_context(self):
        import pwd

        self.real_fallback()
        directory = activity.root()
        worker_env = {
            "TAUCETI_ROUND_DEADLINE": "1",
            "TAUCETI_RUNTIME_STATUS": str(self.root / "status.json"),
            "TAUCETI_WORKER_ID": "w",
            "CLAUDE_CONFIG_DIR": str(self.root / "isolated/.claude"),
            "HOME": str(self.root / "isolated"),
            "TAUCETI_LEGACY_DATA_ROOT": str(self.root / "data"),
        }
        with (
            patch.object(retention.subprocess, "Popen") as popen,
            patch.object(retention.time, "time", return_value=50_000),
            patch.dict(os.environ, worker_env),
        ):
            retention.request_cleanup(fallback=True)
            retention.request_cleanup(fallback=True)
            marker = retention._fallback_marker(directory)
        self.assertEqual(popen.call_count, 1)
        argv, kwargs = popen.call_args.args[0], popen.call_args.kwargs
        self.assertEqual(
            argv[-7:],
            [
                "tauceti_worker",
                "cleanup",
                "--all-data-roots",
                "--max-seconds",
                str(retention.TIMER_SECONDS),
                "--fallback-marker",
                str(marker),
            ],
        )
        if shutil.which("nice"):
            self.assertEqual(argv[:3], ["nice", "-n", "10"])
        self.assertTrue(kwargs["start_new_session"])
        env = kwargs["env"]
        self.assertEqual(env["TAUCETI_ACTIVITY_DIR"], str(directory))
        self.assertEqual(env["TAUCETI_LEGACY_DATA_ROOT"], str((self.root / "data").resolve()))
        self.assertEqual(env["HOME"], pwd.getpwuid(os.getuid()).pw_dir)
        for name in ("TAUCETI_ROUND_DEADLINE", "TAUCETI_RUNTIME_STATUS", "TAUCETI_WORKER_ID", "CLAUDE_CONFIG_DIR"):
            self.assertNotIn(name, env)
        # A start that never reports back is retried after FALLBACK_RETRY, not after an hour.
        with (
            patch.object(retention.subprocess, "Popen") as retry,
            patch.object(retention.time, "time", return_value=50_000 + retention.FALLBACK_RETRY),
            patch.dict(os.environ, worker_env),
        ):
            retention.request_cleanup(fallback=True)
        retry.assert_called_once()
        # A completed run suppresses the next hour for this data root only.
        with patch.object(retention.time, "time", return_value=50_000 + retention.FALLBACK_RETRY + 1):
            retention.report_fallback(marker, dict(errors=[]))
        for offset, expected in ((retention.FALLBACK_INTERVAL, 0), (retention.FALLBACK_INTERVAL + 400, 1)):
            with (
                patch.object(retention.subprocess, "Popen") as later,
                patch.object(retention.time, "time", return_value=50_000 + offset),
                patch.dict(os.environ, worker_env),
            ):
                retention.request_cleanup(fallback=True)
            self.assertEqual(later.call_count, expected)
        with (
            patch.object(retention.subprocess, "Popen") as other,
            patch.object(retention.time, "time", return_value=50_000 + retention.FALLBACK_RETRY + 2),
            patch.dict(os.environ, {**worker_env, "TAUCETI_LEGACY_DATA_ROOT": str(self.root / "other")}),
        ):
            retention.request_cleanup(fallback=True)
        other.assert_called_once()

    def test_fallback_collector_honors_the_off_switch(self):
        self.real_fallback()
        with (
            patch.object(retention.subprocess, "Popen") as popen,
            patch.dict(os.environ, TAUCETI_BACKGROUND_CLEANUP="off"),
        ):
            retention.request_cleanup(fallback=True)
        popen.assert_not_called()

    def test_malformed_fallback_records_never_break_scheduling(self):
        self.real_fallback()
        marker = retention._fallback_marker(activity.root())
        for value in (None, "soon", float("inf"), float("nan"), 10**12, True, [1]):
            atomic_json(marker, dict(completed_at=value, attempted_at=value))
            with patch.object(retention.subprocess, "Popen") as popen:
                retention.request_cleanup(fallback=True)
            popen.assert_called_once()
            marker.unlink()
        marker.write_text("[]")
        with patch.object(retention.subprocess, "Popen") as popen:
            retention.request_cleanup(fallback=True)  # a non-object record is ignored, not fatal

    def test_service_marker_only_covers_the_installation_it_was_installed_for(self):
        directory = activity.root()
        atomic_json(directory / "cleanup-service.json", dict(installed=True, root=str(self.root / "elsewhere")))
        with patch.object(subprocess, "run"):
            retention.request_cleanup(fallback=True)
        self.fallback.assert_called_once_with(directory)
        self.fallback.reset_mock()
        atomic_json(directory / "cleanup-service.json", dict(installed=True, root=retention._covered_root()))
        with patch.object(subprocess, "run"):
            retention.request_cleanup(fallback=True)
        self.fallback.assert_not_called()

    def test_round_start_survives_a_failing_cleanup_request(self):
        with patch.object(retention, "request_cleanup", side_effect=RuntimeError("fixture")):
            with round_.RoundContext(self.cfg) as context:
                self.assertIsNotNone(context)

    def legacy_scratch(self, *, mode=0o1777):
        """A private stand-in for the host's temporary directory, with one tree of each kind."""
        scratch = self.root / "tmp"
        scratch.mkdir()
        scratch.chmod(mode)
        old = time.time() - 2 * retention.LEGACY_CHECK_SCRATCH_AGE
        trees = {}
        for name in (
            "local-checks-ab_d1234",
            "local-dot-notation-abcd1234",
            "local-shims-abcd1234",
            "local-guard-index-abcd1234",
            "tauceti-scripts-abcd1234",
            "tauceti-scripts-abcd1235.retention-deleting",  # an interrupted removal
            "local-checks-4026531836.1.2.3-abcd1234",  # owner-named: TauCetiTools sweeps these
            "tauceti-imports-abcd1234",  # a long-lived process keeps this
            "local-checks-abcd12345",  # not a mkdtemp name
            "other-checks-abcd1234",
        ):
            tree = scratch / name
            (tree / "TauCeti").mkdir(parents=True)
            (tree / "TauCeti" / "Basic.lean").write_text("theorem x : True := trivial\n")
            os.utime(tree, (old, old))
            trees[name] = tree
        fresh = scratch / "local-checks-fresh123"
        fresh.mkdir()
        trees["fresh"] = fresh
        # The collector's own interrupted removal is finished however recently it started.
        staged = scratch / "local-shims-fresh123.retention-deleting"
        staged.mkdir()
        trees[staged.name] = staged
        target = self.root / "linked"
        target.mkdir(exist_ok=True)
        (scratch / "local-shims-linked12").symlink_to(target)
        os.utime(scratch / "local-shims-linked12", (old, old), follow_symlinks=False)
        (scratch / "local-shims-file1234").write_text("")
        os.utime(scratch / "local-shims-file1234", (old, old))
        trees["linked"] = target
        trees["file"] = scratch / "local-shims-file1234"
        return scratch, trees

    def test_cleanup_removes_stale_owner_less_check_scratch_only(self):
        scratch, trees = self.legacy_scratch()
        swept = [
            "local-checks-ab_d1234",
            "local-dot-notation-abcd1234",
            "local-shims-abcd1234",
            "local-guard-index-abcd1234",
            "tauceti-scripts-abcd1234",
            "tauceti-scripts-abcd1235.retention-deleting",
            "local-shims-fresh123.retention-deleting",
        ]
        with patch.dict(os.environ, {"TAUCETI_CHECK_SCRATCH_DIR": str(scratch)}):
            dry = retention.run(dry=True)
            self.assertTrue(all(tree.exists() for tree in trees.values()))
            self.assertLessEqual({str(scratch / name) for name in swept}, set(dry["removed"]))
            report = retention.run()
        for name, tree in trees.items():
            self.assertEqual(tree.exists(), name not in swept, name)
        self.assertTrue((trees["linked"]).is_dir())
        self.assertTrue((scratch / "local-shims-linked12").is_symlink())
        self.assertLessEqual({str(scratch / name) for name in swept}, set(report["removed"]))
        self.assertEqual(report["errors"], [])

    def test_check_scratch_sweep_spares_used_trees_shared_roots_and_the_deadline(self):
        scratch, trees = self.legacy_scratch()
        used = trees["local-checks-ab_d1234"]
        references = [("4242", None, "4242", [str(used.resolve() / "TauCeti")])]
        report = retention.fresh_report()
        with (
            patch.dict(os.environ, {"TAUCETI_CHECK_SCRATCH_DIR": str(scratch)}),
            patch("tauceti_worker.live_use.process_references", return_value=references),
        ):
            retention.sweep_legacy_check_scratch(report, deadline=time.monotonic() - 1)
            self.assertTrue(used.exists() and trees["local-shims-abcd1234"].exists())
            retention.sweep_legacy_check_scratch(report)
        self.assertTrue(used.exists())
        self.assertIn(str(used), report["protected"])
        self.assertFalse(trees["local-shims-abcd1234"].exists())

        # A directory other users may write to, without the sticky bit, is never swept.
        shutil.rmtree(scratch)
        scratch, trees = self.legacy_scratch(mode=0o777)
        report = retention.fresh_report()
        with patch.dict(os.environ, {"TAUCETI_CHECK_SCRATCH_DIR": str(scratch)}):
            retention.sweep_legacy_check_scratch(report)
        self.assertTrue(all(tree.exists() for tree in trees.values()))
        self.assertEqual(report["removed"], [])

    def test_collection_holds_a_lock_inside_the_worker_state_root(self):
        import fcntl

        retention.run()
        lock = self.state.parent / ".cleanup.lock"
        self.assertTrue(lock.exists())
        with open(lock) as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                retention.run()

    def test_macos_open_files_treats_uninspectable_owners_as_unknown(self):
        held = self.root / "held.lock"
        held.write_text("")

        class Denied(Exception):
            pass

        class Gone(Denied):
            pass

        class Process:
            def __init__(self, uid, files=(), denied=False, exe="/opt/bin/python3", error=Denied):
                self.uid, self.files, self.denied, self.executable, self.error = uid, files, denied, exe, error

            def uids(self):
                return SimpleNamespace(real=self.uid)

            def open_files(self):
                if self.denied:
                    raise self.error()
                return [SimpleNamespace(path=str(path)) for path in self.files]

            def exe(self):
                return self.executable

            def cwd(self):
                return None

        def fake(processes):
            return SimpleNamespace(process_iter=lambda: iter(processes), Error=Denied, NoSuchProcess=Gone)

        mine = os.getuid()
        info = held.stat()
        system = Process(mine, denied=True, exe="/usr/libexec/UserEventAgent")
        with patch.dict(sys.modules, {"psutil": fake([Process(mine, [held]), system, Process(mine + 1, denied=True)])}):
            self.assertEqual(retention._open_files_psutil(), {(info.st_dev, info.st_ino)})
        with patch.dict(sys.modules, {"psutil": fake([Process(mine, [held]), Process(mine, denied=True)])}):
            self.assertIsNone(retention._open_files_psutil())
        # psutil raises RuntimeError when macOS proc_pidinfo cannot list a process's descriptors.
        failed = Process(mine, denied=True, exe="/usr/libexec/UserEventAgent", error=RuntimeError)
        with patch.dict(sys.modules, {"psutil": fake([Process(mine, [held]), failed])}):
            self.assertEqual(retention._open_files_psutil(), {(info.st_dev, info.st_ino)})
        with patch.dict(
            sys.modules, {"psutil": fake([Process(mine, [held]), Process(mine, denied=True, error=RuntimeError)])}
        ):
            self.assertIsNone(retention._open_files_psutil())

    def test_timer_unit_bounds_each_run(self):
        directory = self.root / "config/systemd/user"
        with (
            patch.object(retention.sys, "platform", "linux"),
            patch("tauceti_worker.worker_manager._service_path", return_value=directory / "tauceti-workers.service"),
            patch.object(subprocess, "run"),
        ):
            retention.install_timer()
        unit = (directory / "tauceti-cleanup.service").read_text()
        self.assertIn(f"TimeoutStartSec={retention.TIMER_TIMEOUT}", unit)
        self.assertIn(f'"--max-seconds" "{retention.TIMER_SECONDS}"', unit)
        self.assertLess(retention.TIMER_SECONDS, retention.TIMER_TIMEOUT)
        self.assertLess(retention.TIMER_TIMEOUT, 3600)


if __name__ == "__main__":
    unittest.main()
