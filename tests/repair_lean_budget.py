#!/usr/bin/env python3
"""The repair workers' host-wide Lean job budget (``tauceti_queue/repair_lean_budget.py``, decision 330 A):
the grant rule, leases between workers, the memory fallback, the compiler wrapper's slots, and the
settings' path from the controller through claims and renewals."""

import _isolated_state  # noqa: F401  (first: see tests/_isolated_state.py)

# isort: split
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from tauceti_queue import repair, repair_lean_budget, repair_sandbox, repair_task, server  # noqa: E402

budget = repair_lean_budget
GIB = budget.GIB
ROOMY = {"available": 80 * GIB, "pressure10": 1.0, "pressure60": 0.5}
TIGHT = {"available": 4 * GIB, "pressure10": 1.0, "pressure60": 0.5}
IDLE = {"critical": False, "jobs": 0}

loader = importlib.machinery.SourceFileLoader("lean_budget_wrapper", str(REPO / "scripts/tauceti-lean"))
spec = importlib.util.spec_from_loader(loader.name, loader)
wrapper = importlib.util.module_from_spec(spec)
loader.exec_module(wrapper)


def task(task_id="7", *, critical_jobs=32, host_jobs=48, settings=True):
    extra = {budget.EXTRA_KEY: {"critical_jobs": critical_jobs, "host_jobs": host_jobs}} if settings else {}
    return SimpleNamespace(task_id=task_id, extra=extra)


class Grant(unittest.TestCase):
    def grant(self, critical, leases, memory_ok=True, critical_jobs=32, host_jobs=48):
        return budget.grant(16, critical, critical_jobs, host_jobs, leases, memory_ok)

    def test_off_keeps_the_per_build_cap(self):
        for critical_jobs, host_jobs in ((0, 48), (16, 48), (8, 48), (32, 0)):
            for critical in (True, False):
                self.assertEqual(self.grant(critical, [], critical_jobs=critical_jobs, host_jobs=host_jobs), 16)

    def test_the_critical_prepare_alone_gets_the_boost(self):
        self.assertEqual(self.grant(True, [IDLE, IDLE]), 32)
        self.assertEqual(self.grant(True, [{"critical": False, "jobs": 16}, IDLE]), 32)
        self.assertEqual(self.grant(True, [{"critical": False, "jobs": 8}, {"critical": False, "jobs": 8}]), 32)

    def test_the_boost_shrinks_to_what_the_others_leave_never_below_the_cap(self):
        self.assertEqual(self.grant(True, [{"critical": False, "jobs": 16}, {"critical": False, "jobs": 8}]), 24)
        self.assertEqual(self.grant(True, [{"critical": False, "jobs": 16}, {"critical": False, "jobs": 16}]), 16)
        self.assertEqual(self.grant(True, [{"critical": False, "jobs": 30}, {"critical": False, "jobs": 16}]), 16)

    def test_no_boost_without_memory_beside_another_boost_or_an_unreadable_lease(self):
        self.assertEqual(self.grant(True, [IDLE, IDLE], memory_ok=False), 16)
        self.assertEqual(self.grant(True, [{"critical": True, "jobs": 32}, IDLE]), 16)
        self.assertEqual(self.grant(True, [{"critical": True, "jobs": None}, IDLE]), 16)
        self.assertEqual(self.grant(True, [{"critical": False, "jobs": None}, IDLE]), 16)
        self.assertEqual(
            self.grant(True, [{"critical": True, "jobs": 16}, IDLE]), 32, "a fallen-back one holds no boost"
        )

    def test_no_boost_until_every_other_worker_holds_a_lease(self):
        self.assertEqual(self.grant(True, []), 16)
        self.assertEqual(self.grant(True, [IDLE]), 16, "a worker on older code may be building unseen")

    def test_a_running_boost_is_honoured_after_boosting_stops(self):
        for critical_jobs, host_jobs in ((0, 48), (16, 48), (32, 0)):
            self.assertEqual(
                self.grant(False, [{"critical": True, "jobs": 32}], critical_jobs=critical_jobs, host_jobs=host_jobs), 8
            )
            self.assertEqual(
                self.grant(False, [{"critical": True, "jobs": None}], critical_jobs=critical_jobs, host_jobs=host_jobs),
                16,
                "no boost to come while boosting is off",
            )

    def test_the_others_share_what_the_boost_leaves(self):
        self.assertEqual(self.grant(False, []), 16)
        self.assertEqual(self.grant(False, [{"critical": False, "jobs": 16}]), 16)
        self.assertEqual(self.grant(False, [{"critical": True, "jobs": 32}]), 8)
        self.assertEqual(self.grant(False, [{"critical": True, "jobs": None}]), 8, "a boost still to come")
        self.assertEqual(self.grant(False, [{"critical": True, "jobs": 16}]), 16, "no boost held")
        self.assertEqual(self.grant(False, [{"critical": True, "jobs": 32}, {"critical": False, "jobs": 8}]), 8)
        self.assertEqual(self.grant(False, [{"critical": True, "jobs": 24}]), 12)
        self.assertEqual(self.grant(False, [{"critical": True, "jobs": 40}], critical_jobs=40), 4)

    def test_the_others_narrow_beside_a_critical_build_that_may_widen(self):
        widen = {"critical": True, "jobs": 16, "widen": True}
        self.assertEqual(self.grant(False, [widen]), 8, "as beside the boost it may still take")
        self.assertEqual(self.grant(False, [widen, {"critical": False, "jobs": 24}]), budget.MIN_SHARE)
        self.assertEqual(self.grant(False, [{**widen, "widen": False}]), 16, "a fallen-back one")
        self.assertEqual(self.grant(False, [{**widen, "jobs": 32}]), 8)
        for critical_jobs, host_jobs in ((0, 48), (16, 48), (32, 0)):
            self.assertEqual(
                self.grant(False, [widen], critical_jobs=critical_jobs, host_jobs=host_jobs), 16, "boosting off"
            )

    def test_a_late_worker_beside_a_boost_and_a_full_build_gets_the_minimum(self):
        self.assertEqual(
            self.grant(False, [{"critical": True, "jobs": 32}, {"critical": False, "jobs": 16}]), budget.MIN_SHARE
        )

    def test_three_workers_in_any_start_order_stay_within_the_budget_or_todays_worst(self):
        orders = (("c", "a", "b"), ("a", "c", "b"), ("a", "b", "c"))
        for order in orders:
            leases: dict[str, dict] = {}
            for name in order:
                critical = name == "c"
                others = list(leases.values()) + [IDLE] * (2 - len(leases))
                leases[name] = {"critical": critical, "jobs": self.grant(critical, others)}
            total = sum(lease["jobs"] for lease in leases.values())
            self.assertLessEqual(total, 48 + budget.MIN_SHARE, order)
            if order[0] == "c":
                self.assertEqual(total, 48, order)

    def test_memory_thresholds(self):
        self.assertTrue(budget.boost_allowed(ROOMY))
        self.assertFalse(budget.boost_allowed({**ROOMY, "available": 20 * GIB}))
        self.assertFalse(budget.boost_allowed({**ROOMY, "pressure60": 15.0}))
        self.assertFalse(budget.boost_allowed({**ROOMY, "pressure10": 50.0}))
        self.assertFalse(budget.boost_allowed({**ROOMY, "pressure10": None}))
        self.assertFalse(budget.boost_allowed({"available": None, "pressure10": None, "pressure60": None}))
        self.assertIsNone(budget.tight(ROOMY))
        self.assertIsNone(budget.tight({"available": None, "pressure10": None, "pressure60": None}))
        self.assertIn("GiB available", budget.tight(TIGHT))
        self.assertIsNone(budget.tight({**ROOMY, "pressure10": 45.0}), "40% counts only sustained")
        self.assertTrue(budget.pressured({**ROOMY, "pressure10": 45.0}))
        self.assertFalse(budget.pressured({**ROOMY, "pressure10": None}))
        self.assertIn("pressure", budget.tight({**ROOMY, "pressure10": 65.0}))

    def test_a_cgroup_limit_close_to_use_stops_a_boost_and_falls_back(self):
        # The repair slice's memory.high, lowered live by the fleet controller, while the host has room.
        self.assertTrue(budget.boost_allowed({**ROOMY, "headroom": None}), "no finite limit")
        self.assertTrue(budget.boost_allowed({**ROOMY, "headroom": 40 * GIB}))
        self.assertFalse(budget.boost_allowed({**ROOMY, "headroom": 20 * GIB}))
        self.assertIsNone(budget.tight({**ROOMY, "headroom": 20 * GIB}))
        self.assertIn("cgroup memory limit", budget.tight({**ROOMY, "headroom": 2 * GIB}))

    def test_the_memory_sample_reads_the_nearest_cgroup_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            proc, cg = Path(directory) / "proc", Path(directory) / "cgroup"
            (proc / "self").mkdir(parents=True)
            (proc / "meminfo").write_text("MemTotal: 134217728 kB\nMemAvailable: 100663296 kB\n")
            (proc / "self/cgroup").write_text("0::/tauceti.slice/repair.slice/worker.service\n")
            for name, high, current, file in (
                ("tauceti.slice", "max", 90, 10),
                ("tauceti.slice/repair.slice", 6, 5, 2),
                ("tauceti.slice/repair.slice/worker.service", "max", 2, 0),
            ):
                group = cg / name
                group.mkdir(parents=True)
                (group / "memory.high").write_text(f"{high if high == 'max' else high * GIB}\n")
                (group / "memory.max").write_text("max\n")
                (group / "memory.current").write_text(f"{current * GIB}\n")
                (group / "memory.stat").write_text(f"file {file * GIB}\nshmem 0\nfile_dirty {GIB // 2}\n")
            (cg / "tauceti.slice/repair.slice/worker.service/memory.pressure").write_text(
                "some avg10=1.00 avg60=1.00 avg300=1.00 total=1\nfull avg10=2.00 avg60=1.50 avg300=1.00 total=1\n"
            )

            def sample():
                return budget.memory_sample(proc=proc, cgroup_root=cg)

            # 6 GiB high, 5 GiB charged, 1.5 GiB of it clean cache: 2.5 GiB left.
            self.assertEqual(
                sample(), {"available": 96 * GIB, "pressure10": 2.0, "pressure60": 1.5, "headroom": int(2.5 * GIB)}
            )
            self.assertIn("cgroup memory limit", budget.tight(sample()))
            # A hard memory.max lower than memory.high is the nearer limit.
            (cg / "tauceti.slice/repair.slice/memory.max").write_text(f"{5 * GIB}\n")
            self.assertEqual(sample()["headroom"], int(1.5 * GIB))
            # Use far below the limit: the limit does not constrain.
            (cg / "tauceti.slice/repair.slice/memory.max").write_text("max\n")
            (cg / "tauceti.slice/repair.slice/memory.high").write_text(f"{80 * GIB}\n")
            self.assertEqual(sample()["headroom"], int(76.5 * GIB))
            self.assertTrue(budget.boost_allowed(sample()))
            # Reclaimable kernel slab (dentry/inode cache) counts as free headroom;
            # unreclaimable slab still counts as used.
            (cg / "tauceti.slice/repair.slice/memory.high").write_text(f"{6 * GIB}\n")
            (cg / "tauceti.slice/repair.slice/memory.stat").write_text(
                f"file {2 * GIB}\nshmem 0\nfile_dirty {GIB // 2}\n"
                f"slab_reclaimable {2 * GIB}\nslab_unreclaimable {GIB}\n"
            )
            self.assertEqual(sample()["headroom"], int(4.5 * GIB))
            (cg / "tauceti.slice/repair.slice/memory.high").write_text(f"{80 * GIB}\n")
            (cg / "tauceti.slice/repair.slice/memory.stat").write_text(
                f"file {2 * GIB}\nshmem 0\nfile_dirty {GIB // 2}\n"
            )
            # Unreadable memory.stat: charged memory counts in full. Missing memory.current: no figure.
            (cg / "tauceti.slice/repair.slice/memory.stat").unlink()
            self.assertEqual(sample()["headroom"], 75 * GIB)
            (cg / "tauceti.slice/repair.slice/memory.current").unlink()
            self.assertIsNone(sample()["headroom"])
            # Every limit `max`, or no limit files at all: no headroom figure, and that is no constraint.
            (cg / "tauceti.slice/repair.slice/memory.high").write_text("max\n")
            self.assertIsNone(sample()["headroom"])
            # cgroup v1: no unified hierarchy line.
            (proc / "self/cgroup").write_text("4:memory:/legacy\n")
            self.assertEqual(
                sample(), {"available": 96 * GIB, "pressure10": None, "pressure60": None, "headroom": None}
            )

    def test_the_memory_sample_reads_this_host(self):
        sample = budget.memory_sample()
        if Path("/proc/meminfo").exists():
            self.assertIsInstance(sample["available"], int)

    def test_settings_come_from_the_task_and_renewals(self):
        self.assertEqual(budget.settings(task()), (32, 48))
        self.assertEqual(budget.settings(task(settings=False)), (0, 0), "an older controller: off")
        bad = task()
        bad.extra[budget.EXTRA_KEY] = {"critical_jobs": "32", "host_jobs": 48}
        self.assertEqual(budget.settings(bad), (0, 0))
        current = task()
        budget.update_settings(current, {"critical_jobs": 0, "host_jobs": 48})
        self.assertEqual(budget.settings(current), (0, 48))
        budget.update_settings(current, None)
        self.assertEqual(budget.settings(current), (0, 48), "a renewal without the field changes nothing")


class Leases(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name) / "lean-jobs"
        self.root.mkdir()
        self.held: list[int] = []
        self.memory = patch.object(budget, "memory_sample", return_value=dict(ROOMY))
        self.memory.start()
        self.quiet = patch.object(budget, "_say")
        self.said = self.quiet.start()

    def tearDown(self):
        budget.unregister(self.root)
        self.memory.stop()
        self.quiet.stop()
        for descriptor in self.held:
            os.close(descriptor)
        self.directory.cleanup()

    def other(self, pid, *, critical, jobs, alive=True):
        """Another worker's lease, its lock held by this test while ``alive``."""
        lock = self.root / f"worker-{pid}.lock"
        lock.touch()
        (self.root / f"worker-{pid}.json").write_text(json.dumps({"critical": critical, "jobs": jobs}))
        if alive:
            descriptor = os.open(lock, os.O_RDWR)
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            self.held.append(descriptor)

    def idle_others(self):
        self.other(201, critical=False, jobs=0)
        self.other(202, critical=False, jobs=0)

    def own(self):
        return json.loads((self.root / f"worker-{os.getpid()}.json").read_text())

    def lease(self, current=None, *, critical, watch=False):
        return budget.Lease(current or task(), 16, self.root, critical=critical, watch=watch)

    @staticmethod
    def capped(env):
        """The Lean processes a build may run now: its slot limit when it has slots, else its jobs."""
        if budget.SLOTS_VARIABLE in env:
            return int((Path(env[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE).read_text())
        return int(env["LEAN_NUM_THREADS"])

    def test_a_refused_boost_widens_the_running_build_once_memory_and_the_budget_allow(self):
        # Prepare 2666 (21 Dec): available 28.3 GiB, and batch 1811's rebase task held 24 jobs.
        self.other(101, critical=False, jobs=16)
        self.other(102, critical=False, jobs=24)
        self.memory.stop()
        short = {**ROOMY, "available": 28 * GIB}
        self.memory = patch.object(budget, "memory_sample", return_value=short)
        self.memory.start()
        with self.lease(critical=True) as lease:
            env = budget.build_env(16)
            self.assertEqual(env["LEAN_NUM_THREADS"], "32", "a pool wide enough for the boost")
            self.assertEqual(env[budget.PROCESS_THREADS_VARIABLE], "16")
            self.assertEqual(self.capped(env), 16, "behind a limit at the cap")
            self.assertEqual((self.own()["jobs"], self.own()["widen"]), (16, True))
            limit = Path(env[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            lease.check(dict(short))
            lease.check(dict(ROOMY))
            self.assertEqual(limit.read_text().strip(), "16", "the others' 40 jobs leave no room")
            (self.root / "worker-102.json").write_text(json.dumps({"critical": False, "jobs": 0}))
            lease.check(dict(short))
            self.assertEqual(limit.read_text().strip(), "16", "no boost could start on this memory")
            lease.check(dict(ROOMY))
            self.assertEqual(limit.read_text().strip(), "16", "memory sampled again under the lock")
            budget.memory_sample.return_value = dict(ROOMY)
            lease.check(dict(ROOMY))
            self.assertEqual(limit.read_text().strip(), "32")
            self.assertEqual(self.own()["jobs"], 32, "the widened reservation is published")
            lease.check(dict(TIGHT))
            self.assertEqual(limit.read_text().strip(), "16", "a widened build falls back as a boosted one")
            self.assertTrue((self.root / budget.FALLBACK_FILE).exists())
            lease.check(dict(TIGHT))
            self.assertFalse(self.own()["widen"], "published at the next sample")
            self.assertEqual(self.capped(budget.build_env(16)), 16, "after its fallback: at the cap")
            self.assertFalse(self.own()["widen"])
        self.assertIn("widened while building to 32", self.said.call_args_list[-1].args[0])

    def test_an_unwidened_build_never_falls_back_or_widens_past_a_fallback_record(self):
        self.idle_others()
        path = self.root / budget.FALLBACK_FILE
        path.write_text(json.dumps({"until": time.time() + 600}))
        with self.lease(critical=True) as lease:
            env = budget.build_env(16)
            limit = Path(env[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            lease.check(dict(ROOMY))
            self.assertEqual(limit.read_text().strip(), "16", "the record holds it at the cap")
            path.unlink()
            for _ in range(budget.UNREAD_SAMPLES + 1):
                lease.check(dict(TIGHT))
                lease.check({"available": None, "pressure10": None, "pressure60": None})
            self.assertFalse(path.exists(), "no boost ran, so none fell back")
            self.assertIsNone(lease.fallback)
            lease.check(dict(ROOMY))
            self.assertEqual(limit.read_text().strip(), "32", "once the record lapses and memory allows")

    def test_a_boost_granted_narrower_widens_to_the_full_boost_later(self):
        self.other(101, critical=False, jobs=24)
        self.other(102, critical=False, jobs=0)
        with self.lease(critical=True) as lease:
            env = budget.build_env(16)
            self.assertEqual((env["LEAN_NUM_THREADS"], self.capped(env)), ("32", 24))
            (self.root / "worker-101.json").write_text(json.dumps({"critical": False, "jobs": 0}))
            lease.check(dict(ROOMY))
            self.assertEqual(self.capped(env), 32)

    def test_a_reservation_that_cannot_be_published_takes_back_the_boosts_limit(self):
        self.idle_others()
        with self.lease(critical=True) as lease:
            budget.memory_sample.return_value = {**ROOMY, "available": 20 * GIB}
            env = budget.build_env(16)
            self.assertEqual(self.capped(env), 16, "widenable")
            budget.memory_sample.return_value = dict(ROOMY)
            with patch.object(lease, "_publish", side_effect=OSError("disk full")):
                self.assertEqual(self.capped(budget.build_env(16)), 16)
            self.assertEqual(self.capped(env), 16, "the running build is not widened unreserved")
            self.assertEqual(self.own()["jobs"], 16)

    def test_a_widened_reservation_whose_slots_fail_is_taken_back(self):
        self.idle_others()
        with self.lease(critical=True) as lease:
            self.memory.stop()
            with patch.object(budget, "memory_sample", return_value={**ROOMY, "available": 20 * GIB}):
                env = budget.build_env(16)
            self.memory.start()
            with patch.object(lease, "_slots", return_value=False):
                lease.check(dict(ROOMY))
            self.assertEqual((self.capped(env), self.own()["jobs"], lease.jobs), (16, 16, 16))
            lease.check(dict(TIGHT))
            self.assertFalse((self.root / budget.FALLBACK_FILE).exists(), "nothing was boosted")

    def test_a_lookahead_beside_a_critical_build_that_may_widen_leaves_it_room(self):
        self.other(101, critical=True, jobs=16)
        (self.root / "worker-101.json").write_text(json.dumps({"critical": True, "jobs": 16, "widen": True}))
        self.other(102, critical=False, jobs=8)
        with self.lease(critical=False):
            helpers, jobs = budget.plan_lookahead(16, 24, lambda per_build, budget: (budget - per_build, 1))
            self.assertLessEqual(self.own()["jobs"], 48 - 32 - 8 + budget.MIN_SHARE)

    def test_others_narrow_beside_a_critical_build_that_may_widen(self):
        self.other(101, critical=True, jobs=16)
        (self.root / "worker-101.json").write_text(json.dumps({"critical": True, "jobs": 16, "widen": True}))
        with self.lease(critical=False):
            self.assertEqual(budget.build_env(16), {"LEAN_NUM_THREADS": "8"})

    def test_no_widenable_build_while_boosting_is_off(self):
        self.idle_others()
        self.memory.stop()
        self.memory = patch.object(budget, "memory_sample", return_value={**ROOMY, "available": 20 * GIB})
        self.memory.start()
        for critical_jobs, host_jobs in ((0, 48), (16, 48), (32, 0)):
            with self.lease(task(critical_jobs=critical_jobs, host_jobs=host_jobs), critical=True):
                self.assertEqual(budget.build_env(16), {"LEAN_NUM_THREADS": "16"})
                self.assertFalse(budget.grant(16, False, critical_jobs, host_jobs, [self.own()], True) < 16)

    def test_a_critical_build_gets_the_boost_with_its_slots(self):
        self.idle_others()
        with self.lease(critical=True) as lease:
            env = budget.build_env(16)
            self.assertEqual(env["LEAN_NUM_THREADS"], "32")
            self.assertEqual(env[budget.PROCESS_THREADS_VARIABLE], "16")
            slots = Path(env[budget.SLOTS_VARIABLE])
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "32")
            self.assertEqual(len(list(slots.glob(f"{budget.SLOT_PREFIX}*"))), 32)
            record = json.loads((self.root / f"worker-{os.getpid()}.json").read_text())
            self.assertEqual((record["critical"], record["jobs"]), (True, 32))
            self.assertEqual(budget.build_env(2), {"LEAN_NUM_THREADS": "2"}, "a helper's share is never raised")
            self.assertEqual(budget.agent_jobs(16), 16, "the agent's builds never boost")
            self.assertEqual(repair_sandbox.jobs_env({}, build=True), env, "every worker build goes through the lease")
            self.assertEqual(repair_sandbox.jobs_env({}), {"LEAN_NUM_THREADS": "16"}, "only a lake build is widened")
            self.assertEqual(lease.grants, [32, 32])
        self.assertEqual(self.own()["jobs"], 0, "the worker's lease stays, idle")
        self.assertFalse((self.root / f"slots-{os.getpid()}").exists(), "the slots go with the task")
        self.assertEqual(budget.build_env(16), {"LEAN_NUM_THREADS": "16"}, "no task: the cap")

    def test_a_critical_prepare_waits_for_its_turn_beside_two_full_builds(self):
        self.other(101, critical=False, jobs=16)
        self.other(102, critical=False, jobs=16)
        with self.lease(critical=True):
            self.assertEqual(self.capped(budget.build_env(16)), 16)
        self.assertEqual(len(list(self.root.glob("worker-*.lock"))), 3)

    def write_other(self, pid, **record):
        """Replace the lease record of a worker made with ``other``."""
        (self.root / f"worker-{pid}.json").write_text(json.dumps(record))

    def test_a_critical_task_that_has_not_built_leaves_another_ones_boost(self):
        """A head task may spend hours with its agent before its first build: the preparation beside it
        keeps its boost."""
        with self.lease(task(critical_jobs=64, host_jobs=80), critical=True):
            waiting = self.own()
        self.assertEqual(budget.grant(16, False, 64, 80, [waiting, IDLE], True), 8, "beside a preparation")
        self.other(101, critical=False, jobs=0)
        self.other(102, critical=False, jobs=0)
        with self.lease(task(critical_jobs=64, host_jobs=80), critical=True) as lease:
            env = budget.build_env(16)
            self.assertEqual(self.capped(env), 64)
            self.write_other(101, **waiting)
            lease.check(dict(ROOMY))
            self.assertEqual(self.capped(env), 64, "the running boost stays")
            self.assertEqual(self.capped(budget.build_env(16)), 64, "and so does its next build's")

    def test_of_two_critical_tasks_one_is_boosted_and_the_other_follows(self):
        """Guards existing behaviour: a second critical task builds at the cap beside a boost and widens
        when the first task ends."""
        self.other(101, critical=True, jobs=64)
        self.other(102, critical=False, jobs=0)
        with self.lease(task(critical_jobs=64, host_jobs=80), critical=True) as lease:
            env = budget.build_env(16)
            lease.check(dict(ROOMY))
            self.assertEqual(self.capped(env), 16, "never two boosts")
            self.write_other(101, critical=False, jobs=0)
            lease.check(dict(ROOMY))
            self.assertEqual(self.capped(env), 64)

    def test_the_others_narrow_for_the_heads_task_only_once_it_builds(self):
        """While the head's agent works the others keep the cap. Its first build then takes what two
        full builds leave, and widens as their tasks end and later ones start narrower."""
        self.other(101, critical=False, jobs=16)
        self.other(102, critical=False, jobs=16)
        head = SimpleNamespace(kind="rebase_conflict", diagnostics=[], **vars(task(critical_jobs=64, host_jobs=80)))
        with (
            patch.dict(os.environ, {budget.DIR_VARIABLE: str(self.root)}),
            patch.object(repair_sandbox, "lean_jobs", return_value=16),
            repair_task.lean_budget_lease(head) as lease,
        ):
            self.assertEqual(budget.agent_jobs(16), 16)
            self.assertEqual(budget.grant(16, False, 64, 80, [self.own(), {"jobs": 16}], True), 16)
            budget.plan_lookahead(16, 24, lambda per_build, jobs: (jobs - per_build, 1))
            self.assertEqual(budget.grant(16, False, 64, 80, [self.own(), {"jobs": 16}], True), 16, "with helpers")
            lease.helpers = 0  # a repair has none
            budget.memory_sample.return_value = {**ROOMY, "available": 20 * GIB}
            env = budget.build_env(16)
            self.assertEqual(self.capped(env), 16)
            self.assertEqual(budget.grant(16, False, 64, 80, [self.own(), IDLE], True), 8, "a refused boost counts")
            budget.memory_sample.return_value = dict(ROOMY)
            for jobs, limit in (((16, 16), 48), ((16, 8), 56), ((8, 8), 64)):
                self.write_other(101, critical=False, jobs=jobs[0])
                self.write_other(102, critical=False, jobs=jobs[1])
                lease.check(dict(ROOMY))
                self.assertEqual(self.capped(env), limit, jobs)

    def test_a_boost_narrows_to_fit_a_second_critical_task_and_a_third_worker(self):
        """Guards existing behaviour: the watch keeps the host's total in the budget."""
        self.idle_others()
        with self.lease(task(critical_jobs=64, host_jobs=80), critical=True) as lease:
            env = budget.build_env(16)
            self.write_other(201, critical=True, jobs=16, boosted=False, widen=True)
            lease.check(dict(ROOMY))
            self.assertEqual(self.capped(env), 64, "the two fit")
            self.write_other(202, critical=False, jobs=8)
            lease.check(dict(ROOMY))
            self.assertEqual(self.capped(env), 56)

    def test_an_older_workers_critical_task_that_has_not_built(self):
        """Its lease says ``jobs`` None and has no ``boosted``: unknown, so no boost beside it until it
        says more."""
        old = {"critical": True, "jobs": None, "widen": True}
        for lease in (old, {"critical": True}):
            self.assertFalse(budget.boosted(lease, 16))
        self.assertTrue(budget.boosted({"critical": True, "jobs": 64}, 16))
        self.idle_others()
        with self.lease(task(critical_jobs=64, host_jobs=80), critical=True) as lease:
            env = budget.build_env(16)
            self.write_other(201, **old)
            lease.check(dict(ROOMY))
            self.assertEqual(self.capped(env), 16)
            self.write_other(201, **{**old, "jobs": 16})
            lease.check(dict(ROOMY))
            self.assertEqual(self.capped(env), 64)

    def test_the_lookaheads_mathlib_replay_takes_no_boost(self):
        from tauceti_queue import repair_lookahead

        self.idle_others()
        ahead = SimpleNamespace(
            cfg=SimpleNamespace(lake=["lake"]),
            task=task(critical_jobs=64, host_jobs=80),
            worktree=self.root,
            logdir=self.root,
            env_lake={repair_sandbox.LEAN_JOBS_VARIABLE: "16"},
        )
        ahead.task.onto = "a" * 40
        with (
            self.lease(ahead.task, critical=True) as lease,
            patch.object(repair_lookahead, "git"),
            patch.object(repair_lookahead, "log"),
            patch.object(repair_sandbox, "sandbox_argv", return_value=["true"]) as sandbox,
            patch.object(repair_sandbox, "disabled", return_value=False),
        ):
            repair_lookahead.Lookahead._cache_packages(ahead)
            self.assertEqual(sandbox.call_args.kwargs["extra_env"], {"LEAN_NUM_THREADS": "16"})
            self.assertEqual((lease.grants, lease.jobs), ([], 0))

    def test_lookahead_helpers_are_not_a_boost(self):
        """A head rebase holds 16 jobs and its helpers' 8: no boost, so the preparation beside it may
        still have one. Counted as one, it would keep both tasks at the cap when neither is boosted."""
        rebase = task(critical_jobs=64, host_jobs=80)
        with self.lease(rebase, critical=True):
            self.assertEqual(budget.plan_lookahead(16, 24, lambda per_build, jobs: (jobs - per_build, 1)), (8, 1))
            held = self.own()
        self.assertEqual(held["jobs"], 24)
        self.other(101, critical=True, jobs=24)
        self.write_other(101, **held)
        self.other(102, critical=False, jobs=0)
        with self.lease(task(critical_jobs=64, host_jobs=80), critical=True):
            self.assertEqual(self.capped(budget.build_env(16)), 80 - 24)

    def test_a_critical_rebase_counts_its_own_helpers_in_the_budget(self):
        self.other(101, critical=False, jobs=16)
        self.other(102, critical=False, jobs=0)
        with self.lease(task(critical_jobs=64, host_jobs=80), critical=True) as lease:
            budget.plan_lookahead(16, 24, lambda per_build, jobs: (jobs - per_build, 1))
            env = budget.build_env(16)
            self.assertEqual(self.capped(env), 80 - 16 - 8)
            lease.check(dict(ROOMY))
            self.assertEqual(self.capped(env), 80 - 16 - 8, "nor does the watch widen past it")
            self.assertEqual(self.own()["jobs"] + 16, 80)

    def test_other_tasks_narrow_while_a_boost_runs(self):
        self.other(101, critical=True, jobs=32)
        with self.lease(critical=False):
            self.assertEqual(budget.build_env(16), {"LEAN_NUM_THREADS": "8"})
            self.assertEqual(budget.agent_jobs(16), 8)
            self.assertEqual(budget.build_env(2), {"LEAN_NUM_THREADS": "2"})
            record = json.loads((self.root / f"worker-{os.getpid()}.json").read_text())
            self.assertEqual((record["critical"], record["jobs"]), (False, 8))

    def test_a_dead_workers_lease_is_cleared(self):
        self.other(101, critical=True, jobs=32, alive=False)
        (self.root / "slots-101").mkdir()
        with self.lease(critical=False):
            self.assertEqual(budget.build_env(16), {"LEAN_NUM_THREADS": "16"})
        self.assertEqual(
            sorted(p.name for p in self.root.iterdir()),
            sorted([budget.ALLOCATION_FILE, f"worker-{os.getpid()}.json", f"worker-{os.getpid()}.lock"]),
        )

    def test_no_settings_or_no_directory_is_todays_cap(self):
        with self.lease(task(settings=False), critical=True):
            self.assertEqual(budget.build_env(16), {"LEAN_NUM_THREADS": "16"})
        with budget.Lease(task(), 16, None, critical=True, watch=False):
            self.assertEqual(budget.build_env(16), {"LEAN_NUM_THREADS": "16"})
        self.assertIsNone(budget.directory({"TAUCETI_QUEUE_TASK_ROOT": "/x/repair-2", budget.DIR_VARIABLE: "off"}))
        self.assertEqual(budget.directory({"TAUCETI_QUEUE_TASK_ROOT": "/x/repair-2"}), Path("/x/lean-jobs"))
        self.assertIsNone(budget.directory({}))

    def test_without_memory_the_critical_prepare_keeps_the_cap(self):
        self.idle_others()
        self.memory.stop()
        self.memory = patch.object(budget, "memory_sample", return_value={**ROOMY, "available": 20 * GIB})
        self.memory.start()
        with self.lease(critical=True):
            self.assertEqual(self.capped(budget.build_env(16)), 16)
        self.assertIn("critical task builds at 16", self.said.call_args_list[0].args[0])

    def test_tight_memory_narrows_the_running_build_and_holds_every_worker_back(self):
        self.idle_others()
        with self.lease(critical=True) as lease:
            slots = Path(budget.build_env(16)[budget.SLOTS_VARIABLE])
            lease.check(dict(ROOMY))
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "32")
            lease.check(dict(TIGHT))
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "16")
            self.assertEqual(self.capped(budget.build_env(16)), 16)
            record = json.loads((self.root / budget.FALLBACK_FILE).read_text())
            self.assertIn("GiB available", record["reason"])
            self.assertGreater(record["until"], time.time() + budget.FALLBACK_SECONDS - 60)
            self.assertEqual(self.own()["jobs"], 32, "its running compilers keep their reservation")
        with self.lease(critical=True):
            self.assertEqual(self.capped(budget.build_env(16)), 16, "the next prepare too")
        self.assertIn("fell back", self.said.call_args_list[-2].args[0])
        (self.root / budget.FALLBACK_FILE).write_text(json.dumps({"until": time.time() - 1}))
        with self.lease(critical=True):
            self.assertEqual(budget.build_env(16)["LEAN_NUM_THREADS"], "32", "until it lapses")

    def test_one_pressure_spike_keeps_the_boost_and_sustained_pressure_ends_it(self):
        self.idle_others()
        pressured = {**ROOMY, "available": 22 * GIB, "pressure10": 41.2, "pressure60": 22.9}
        with self.lease(critical=True) as lease:
            limit = Path(budget.build_env(16)[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            for _ in range(3):
                for _ in range(budget.FALLBACK_SAMPLES - 1):
                    lease.check(dict(pressured))
                lease.check(dict(ROOMY))
            self.assertEqual(limit.read_text().strip(), "32", "brief pressure, broken by a low sample")
            self.assertFalse((self.root / budget.FALLBACK_FILE).exists())
            for _ in range(budget.FALLBACK_SAMPLES):
                lease.check(dict(pressured))
            self.assertEqual(limit.read_text().strip(), "16")
            record = json.loads((self.root / budget.FALLBACK_FILE).read_text())
            self.assertIn(f"{budget.FALLBACK_SAMPLES} samples in a row", record["reason"])
            self.assertLess(record["until"], time.time() + budget.FALLBACK_SECONDS + 60)
        with self.lease(critical=True):
            self.assertEqual(self.capped(budget.build_env(16)), 16, "the next prepare too")

    def test_a_pressure_spike_toward_the_oomd_limit_ends_the_boost_at_once(self):
        self.idle_others()
        with self.lease(critical=True) as lease:
            limit = Path(budget.build_env(16)[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            lease.check({**ROOMY, "pressure10": budget.FALLBACK_SPIKE_PRESSURE})
            self.assertEqual(limit.read_text().strip(), "16")
            self.assertTrue((self.root / budget.FALLBACK_FILE).exists())

    def test_a_wider_boost_needs_more_memory(self):
        self.assertEqual(budget.boost_memory(64, 16), 72 * GIB, "ref-563: 1.5 GiB a job above the cap")
        self.assertEqual(budget.boost_memory(32, 16), 32 * GIB, "never below today's 32 GiB")
        self.assertEqual(budget.boost_jobs(dict(ROOMY), 16, 64), 64)
        self.assertEqual(budget.boost_jobs({**ROOMY, "available": 50 * GIB}, 16, 64), 49)
        self.assertEqual(budget.boost_jobs({**ROOMY, "headroom": 40 * GIB}, 16, 64), 42, "the cgroup limit too")
        self.assertEqual(budget.boost_jobs({**ROOMY, "available": 20 * GIB}, 16, 64), 16)
        self.assertEqual(budget.boost_jobs({**ROOMY, "pressure60": 15.0}, 16, 64), 16)
        self.idle_others()
        self.memory.stop()
        self.memory = patch.object(budget, "memory_sample", return_value={**ROOMY, "available": 50 * GIB})
        self.memory.start()
        with self.lease(task(critical_jobs=64, host_jobs=80), critical=True) as lease:
            env = budget.build_env(16)
            self.assertEqual((env["LEAN_NUM_THREADS"], self.capped(env)), ("64", 49), "what 50 GiB pays for")
            self.assertEqual(self.own()["jobs"], 49)
            lease.check(dict(ROOMY))
            self.assertEqual(self.capped(env), 49, "memory sampled again under the lock")
            budget.memory_sample.return_value = dict(ROOMY)
            lease.check(dict(ROOMY))
            self.assertEqual(self.capped(env), 64, "widens once 72 GiB is there")

    def test_a_fallen_back_task_widens_again_after_calm(self):
        self.idle_others()
        clock = {"wall": time.time(), "monotonic": time.monotonic()}

        def at(offset, sample):
            with (
                patch.object(budget.time, "time", return_value=clock["wall"] + offset),
                patch.object(budget.time, "monotonic", return_value=clock["monotonic"] + offset),
            ):
                lease.check(dict(sample))

        with self.lease(critical=True) as lease:
            limit = Path(budget.build_env(16)[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            at(0, ROOMY)
            at(0, TIGHT)
            self.assertEqual(limit.read_text().strip(), "16")
            at(10, TIGHT)
            self.assertFalse(self.own()["widen"], "the lease shows the fallback")
            env = budget.build_env(16)
            self.assertEqual((env["LEAN_NUM_THREADS"], self.capped(env)), ("32", 16), "widenable, at the cap")
            at(600, ROOMY)
            at(1000, {**ROOMY, "pressure10": 45.0})
            at(1000 + budget.FALLBACK_SECONDS - 60, ROOMY)
            self.assertEqual(limit.read_text().strip(), "16", "a pressured sample restarts the calm")
            self.assertIsNotNone(lease.fallback)
            at(1000 + budget.FALLBACK_SECONDS + 1, ROOMY)
            self.assertIsNone(lease.fallback, "calm for FALLBACK_SECONDS and the record lapsed")
            self.assertTrue(self.own()["widen"], "the others narrow beside it again")
            at(1000 + budget.FALLBACK_SECONDS + 11, ROOMY)
            self.assertEqual(limit.read_text().strip(), "32", "the running build widens again")
            with patch.object(budget.time, "time", return_value=clock["wall"] + 1000 + budget.FALLBACK_SECONDS + 15):
                self.assertEqual(budget.build_env(16)["LEAN_NUM_THREADS"], "32", "and later builds boost")
            at(1000 + budget.FALLBACK_SECONDS + 21, TIGHT)
            self.assertEqual(limit.read_text().strip(), "16", "and fall back as before")
            self.assertTrue((self.root / budget.FALLBACK_FILE).exists())
        summary = self.said.call_args_list[-1].args[0]
        self.assertIn("widened again after calm x1", summary)
        self.assertEqual(summary.count("GiB available (below 8)"), 2, summary)

    def recovered(self, lease, limit, clock):
        """Fall ``lease`` back on tight memory, then recover it after the calm; the clock offset after."""

        def at(offset, sample):
            with (
                patch.object(budget.time, "time", return_value=clock["wall"] + offset),
                patch.object(budget.time, "monotonic", return_value=clock["monotonic"] + offset),
            ):
                lease.check(dict(sample))

        at(0, ROOMY)
        at(0, TIGHT)
        self.assertEqual(limit.read_text().strip(), "16")
        at(budget.FALLBACK_SECONDS + 1, {**ROOMY, "available": 20 * GIB})
        self.assertIsNone(lease.fallback, "calm, though too little memory to boost")
        return at

    def test_a_recovered_task_below_the_boost_memory_is_an_unwidened_build(self):
        self.idle_others()
        clock = {"wall": time.time(), "monotonic": time.monotonic()}
        path = self.root / budget.FALLBACK_FILE
        with self.lease(critical=True) as lease:
            limit = Path(budget.build_env(16)[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            at = self.recovered(lease, limit, clock)
            path.unlink()
            for offset in range(2):
                at(budget.FALLBACK_SECONDS + 10 + offset, {**ROOMY, "available": 20 * GIB, "pressure10": 45.0})
            at(budget.FALLBACK_SECONDS + 20, TIGHT)
            self.assertIsNone(lease.fallback, "no boost ran since the recovery, so none fell back")
            self.assertFalse(path.exists())
            self.assertEqual(lease.pressured, 0, "samples before the next boost never count")
            budget.memory_sample.return_value = dict(ROOMY)
            at(budget.FALLBACK_SECONDS + 30, ROOMY)
            self.assertEqual(limit.read_text().strip(), "32")
            at(budget.FALLBACK_SECONDS + 40, {**ROOMY, "pressure10": 45.0})
            self.assertEqual(limit.read_text().strip(), "32", "one pressured sample in the new boost")
        self.assertEqual(len(lease.fallen), 1)

    def test_a_fallback_record_in_force_holds_the_recovery(self):
        self.idle_others()
        clock = {"wall": time.time(), "monotonic": time.monotonic()}
        path = self.root / budget.FALLBACK_FILE
        with self.lease(critical=True) as lease:
            limit = Path(budget.build_env(16)[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE

            def at(offset, sample):
                with (
                    patch.object(budget.time, "time", return_value=clock["wall"] + offset),
                    patch.object(budget.time, "monotonic", return_value=clock["monotonic"] + offset),
                ):
                    lease.check(dict(sample))

            at(0, ROOMY)
            at(0, TIGHT)
            path.write_text(json.dumps({"until": clock["wall"] + 3 * budget.FALLBACK_SECONDS}))
            at(budget.FALLBACK_SECONDS + 1, ROOMY)
            self.assertIsNotNone(lease.fallback, "another prepare's record is still in force")
            with patch.object(budget, "_write_json", side_effect=OSError("read-only")):
                at(3 * budget.FALLBACK_SECONDS + 1, ROOMY)
            self.assertIsNotNone(lease.fallback, "no recovery that cannot be published")
            at(3 * budget.FALLBACK_SECONDS + 2, ROOMY)
            self.assertIsNone(lease.fallback)
            self.assertEqual(lease.recovered, 1)
            self.assertEqual(limit.read_text().strip(), "16")

    def test_a_later_build_gets_only_what_the_memory_now_pays_for(self):
        self.idle_others()
        with self.lease(task(critical_jobs=64, host_jobs=80), critical=True):
            env = budget.build_env(16)
            self.assertEqual(self.capped(env), 64)
            budget.memory_sample.return_value = {**ROOMY, "available": 35 * GIB}
            later = budget.build_env(16)
            self.assertEqual(self.capped(later), 39, "not the earlier build's 64")
            self.assertEqual(self.own()["jobs"], 64, "the reservation never shrinks")

    def test_a_fallback_while_boosting_is_off_waits_for_it_to_come_back(self):
        self.idle_others()
        current = task()
        clock = time.monotonic()
        with self.lease(current, critical=True) as lease:
            limit = Path(budget.build_env(16)[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            budget.update_settings(current, {"critical_jobs": 0, "host_jobs": 48})
            lease.check(dict(ROOMY))
            self.assertEqual(limit.read_text().strip(), "16")
            with patch.object(budget.time, "monotonic", return_value=clock + 2 * budget.FALLBACK_SECONDS):
                lease.check(dict(ROOMY))
                self.assertIsNotNone(lease.fallback, "still off")
                budget.update_settings(current, {"critical_jobs": 32, "host_jobs": 48})
                lease.check(dict(ROOMY))
                self.assertIsNone(lease.fallback)
                lease.check(dict(ROOMY))
            self.assertEqual(limit.read_text().strip(), "32")

    def test_the_fallback_lasts_until_pressure_has_stayed_low(self):
        self.idle_others()
        path = self.root / budget.FALLBACK_FILE
        with self.lease(critical=True) as lease:
            limit = Path(budget.build_env(16)[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            lease.check(dict(TIGHT))
            first = json.loads(path.read_text())
            now = time.time()
            with patch.object(budget.time, "time", return_value=now + 600):
                lease.check({**ROOMY, "pressure10": 45.0})
            renewed = json.loads(path.read_text())
            self.assertGreater(renewed["until"], first["until"] + 500, "pressure persists: held back")
            self.assertEqual((renewed["at"], renewed["reason"]), (first["at"], first["reason"]))
            self.assertEqual(renewed["sample"]["pressure10"], 45.0)
            for later, sample in ((700, dict(ROOMY)), (800, {**ROOMY, "pressure10": 30.0})):
                with patch.object(budget.time, "time", return_value=now + later):
                    lease.check(sample)
            self.assertEqual(json.loads(path.read_text())["until"], renewed["until"], "low pressure: lapses")
            self.assertEqual(limit.read_text().strip(), "16", "the fallen-back task stays at the cap")
        self.assertIsNotNone(budget.fallback_active(self.root, renewed["until"] - 1))
        self.assertIsNone(budget.fallback_active(self.root, renewed["until"] + 1))

    def test_after_another_fallback_only_tight_memory_latches(self):
        self.idle_others()
        unread = {"available": None, "pressure10": None, "pressure60": None}
        with self.lease(critical=True) as lease:
            limit = Path(budget.build_env(16)[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            self.assertEqual(limit.read_text().strip(), "32")
            for _ in range(budget.UNREAD_SAMPLES):
                lease.check(dict(unread))
            self.assertEqual(limit.read_text().strip(), "16")
            lease.check({**ROOMY, "pressure10": 45.0})
            self.assertFalse((self.root / budget.FALLBACK_FILE).exists(), "one sample at 40% is not tight")
            for _ in range(budget.FALLBACK_SAMPLES - 1):
                lease.check({**ROOMY, "pressure10": 45.0})
            record = json.loads((self.root / budget.FALLBACK_FILE).read_text())
            self.assertIn("samples in a row", record["reason"])

    def test_a_failed_latch_write_is_retried_with_its_deadline(self):
        self.idle_others()
        path = self.root / budget.FALLBACK_FILE
        with self.lease(critical=True) as lease:
            budget.build_env(16)
            with patch.object(budget, "_write_json", side_effect=OSError("read-only")):
                lease.check(dict(TIGHT))
            self.assertFalse(path.exists())
            deadline = lease.latch["until"]
            lease.check(dict(ROOMY))
            record = json.loads(path.read_text())
            self.assertEqual(record["until"], deadline)
            self.assertEqual(record["sample"], TIGHT, "the evidence that latched it")

    def test_a_sample_taken_before_the_boost_never_counts(self):
        self.idle_others()
        moderate = {**ROOMY, "pressure10": 45.0}
        with self.lease(critical=True) as lease:
            slots = []

            def boost_meanwhile():
                # The watch's sample is taken, then the build starts (its grant samples ROOMY).
                if slots:
                    return dict(ROOMY)
                slots.append(None)
                slots[0] = Path(budget.build_env(16)[budget.SLOTS_VARIABLE])
                return dict(moderate)

            with patch.object(budget, "memory_sample", side_effect=boost_meanwhile):
                lease.check()
            for _ in range(budget.FALLBACK_SAMPLES - 1):
                lease.check(dict(moderate))
            self.assertEqual((slots[0] / budget.LIMIT_FILE).read_text().strip(), "32")
            lease.check(dict(moderate))
            self.assertEqual((slots[0] / budget.LIMIT_FILE).read_text().strip(), "16")

    def test_a_streak_skips_the_host_lock_and_the_next_sample_decides(self):
        self.idle_others()
        with self.lease(critical=True) as lease:
            limit = Path(budget.build_env(16)[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            with patch.object(budget, "allocation", side_effect=AssertionError("blocked on the host lock")):
                for _ in range(budget.FALLBACK_SAMPLES - 1):
                    lease.check({**ROOMY, "pressure10": 45.0})
                self.assertEqual(limit.read_text().strip(), "32")
                lease.check({**ROOMY, "pressure10": 45.0})
            self.assertEqual(limit.read_text().strip(), "16")

    def test_a_streak_still_honours_the_off_switch_and_unreadable_figures(self):
        self.idle_others()
        current = task()
        with self.lease(current, critical=True) as lease:
            limit = Path(budget.build_env(16)[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            budget.update_settings(current, {"critical_jobs": 0, "host_jobs": 48})
            lease.check({**ROOMY, "pressure10": 45.0})
            self.assertEqual(limit.read_text().strip(), "16")
        with self.lease(critical=True) as lease:
            limit = Path(budget.build_env(16)[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            lease.check({**ROOMY, "pressure10": None})
            for _ in range(budget.UNREAD_SAMPLES - 1):
                lease.check({**ROOMY, "available": None, "pressure10": 45.0})
            self.assertLess(lease.pressured, budget.FALLBACK_SAMPLES)
            self.assertEqual(limit.read_text().strip(), "16")
            self.assertEqual(lease.fallback["reason"], "memory figures unreadable")

    def test_no_streak_without_a_granted_boost(self):
        self.idle_others()
        with self.lease(critical=True) as lease:
            with patch.object(lease, "_publish", side_effect=OSError("disk full")):
                self.assertEqual(budget.build_env(16)["LEAN_NUM_THREADS"], "16")
            for _ in range(budget.FALLBACK_SAMPLES):
                lease.check({**ROOMY, "pressure10": 45.0})
            self.assertFalse((self.root / budget.FALLBACK_FILE).exists())

    def test_the_pressure_window_starts_with_the_boost(self):
        self.idle_others()
        with self.lease(critical=True) as lease:
            for _ in range(budget.FALLBACK_SAMPLES - 1):
                lease.check({**ROOMY, "pressure10": 45.0})
            limit = Path(budget.build_env(16)[budget.SLOTS_VARIABLE]) / budget.LIMIT_FILE
            lease.check({**ROOMY, "pressure10": 45.0})
            self.assertEqual(limit.read_text().strip(), "32")

    def test_turning_the_setting_off_narrows_the_running_build_without_holding_others(self):
        self.idle_others()
        current = task()
        with self.lease(current, critical=True) as lease:
            slots = Path(budget.build_env(16)[budget.SLOTS_VARIABLE])
            budget.update_settings(current, {"critical_jobs": 24, "host_jobs": 48})
            lease.check(dict(ROOMY))
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "24")
            budget.update_settings(current, {"critical_jobs": 0, "host_jobs": 48})
            lease.check(dict(ROOMY))
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "16")
            self.assertEqual(budget.build_env(16), {"LEAN_NUM_THREADS": "16"})
        self.assertFalse((self.root / budget.FALLBACK_FILE).exists())

    def test_the_watch_thread_samples_memory(self):
        with patch.object(budget, "WATCH_SECONDS", 0.01), self.lease(critical=True, watch=True) as lease:
            budget.build_env(16)
            deadline = time.time() + 5
            while lease.lowest_available is None and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(lease.lowest_available, ROOMY["available"])

    def test_the_sandbox_binds_a_boosted_builds_slots_before_the_root_turns_read_only(self):
        self.idle_others()
        worktree = Path(self.directory.name) / "worktree"
        worktree.mkdir()
        with (
            self.lease(critical=True),
            patch.object(repair_sandbox, "_pressure_executable", return_value=REPO / "scripts/tauceti-lean"),
        ):
            argv = repair_sandbox.sandbox_argv(["lake", "build"], worktree, {"PATH": "/usr/bin"}, bwrap="/bin/bwrap")
        slots = str(self.root / f"slots-{os.getpid()}")
        bind = next(i for i in range(len(argv) - 2) if argv[i] == "--ro-bind" and argv[i + 1] == slots)
        self.assertLess(bind, argv.index("--remount-ro"))
        self.assertIn(budget.SLOTS_VARIABLE, argv)
        self.assertEqual(argv[argv.index("LEAN_NUM_THREADS") + 1], "32")

    def test_only_a_lake_build_is_widened(self):
        self.assertTrue(repair_sandbox.lake_build(["lake", "build", "--iofail"]))
        self.assertTrue(repair_sandbox.lake_build(["/home/x/.elan/bin/lake", "build"]))
        self.assertTrue(repair_sandbox.lake_build(["env", "-u", "X", "lake", "build", "A"]))
        self.assertFalse(repair_sandbox.lake_build(["lake", "env", "lean", "A.lean"]))
        self.assertFalse(repair_sandbox.lake_build(["lake"]))
        self.assertFalse(repair_sandbox.lake_build(["bash", "build"]))
        worktree = Path(self.directory.name) / "worktree"
        worktree.mkdir()
        with (
            self.lease(critical=True),
            patch.object(repair_sandbox, "_pressure_executable", return_value=REPO / "scripts/tauceti-lean"),
        ):
            argv = repair_sandbox.sandbox_argv(["lake", "env", "lean", "A.lean"], worktree, {}, bwrap="/bin/bwrap")
            self.assertEqual(argv[argv.index("LEAN_NUM_THREADS") + 1], "16")
            self.assertNotIn(budget.SLOTS_VARIABLE, argv)
            argv = repair_sandbox.sandbox_argv(
                ["lake", "build"], worktree, {}, bwrap="/bin/bwrap", extra_env={"LEAN_NUM_THREADS": "3"}
            )
            self.assertNotIn(budget.SLOTS_VARIABLE, argv, "a command that sets its own threads keeps them")

    def test_a_lowered_budget_narrows_the_running_build(self):
        self.idle_others()
        current = task()
        with self.lease(current, critical=True) as lease:
            slots = Path(budget.build_env(16)[budget.SLOTS_VARIABLE])
            budget.update_settings(current, {"critical_jobs": 32, "host_jobs": 24})
            lease.check(dict(ROOMY))
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "24")
            self.assertEqual(self.own()["jobs"], 32)

    def test_unreadable_memory_figures_end_the_boost(self):
        self.idle_others()
        unread = {"available": None, "pressure10": None, "pressure60": None}
        with self.lease(critical=True) as lease:
            slots = Path(budget.build_env(16)[budget.SLOTS_VARIABLE])
            for _ in range(budget.UNREAD_SAMPLES - 1):
                lease.check(dict(unread))
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "32")
            lease.check(dict(unread))
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "16")
        self.assertFalse((self.root / budget.FALLBACK_FILE).exists())

    def test_grants_are_decided_under_the_host_allocation_lock(self):
        self.idle_others()
        seen = []
        real = budget.others

        def probe(root, own_pid=None):
            descriptor = os.open(root / budget.ALLOCATION_FILE, os.O_RDONLY)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append("free")
            except BlockingIOError:
                seen.append("held")
            finally:
                os.close(descriptor)
            return real(root, own_pid)

        with patch.object(budget, "others", side_effect=probe), self.lease(critical=True):
            budget.build_env(16)
        self.assertTrue(seen)
        self.assertEqual(set(seen), {"held"})

    def test_no_boost_when_the_reservation_cannot_be_published(self):
        self.idle_others()
        with self.lease(critical=True) as lease:
            with patch.object(lease, "_publish", side_effect=OSError("disk full")):
                self.assertEqual(budget.build_env(16)["LEAN_NUM_THREADS"], "16")
            self.assertEqual(lease.jobs, 0)

    def test_a_first_build_that_cannot_be_published_narrows_nobody_later(self):
        self.idle_others()
        with budget.Lease(task(), 16, self.root, critical=True, early=False, watch=False) as lease:
            with patch.object(lease, "_publish", side_effect=OSError("disk full")):
                budget.build_env(16)
            budget.plan_lookahead(16, 24, lambda per_build, jobs: (jobs - per_build, 1))
            self.assertFalse(self.own()["widen"], "published by the lookahead's plan, with no build to widen")
            budget.build_env(16)
            self.assertTrue(self.own()["widen"])

    def test_a_narrowed_task_shrinks_its_lookahead_and_reserves_it(self):
        from tauceti_queue import repair_lookahead

        self.other(101, critical=True, jobs=32)
        cfg = SimpleNamespace(lookahead_helpers=16)
        rebase = SimpleNamespace(kind="rebase_conflict", extra={budget.EXTRA_KEY: task().extra[budget.EXTRA_KEY]})
        with self.lease(rebase, critical=False):
            self.assertEqual(repair_lookahead.plan(cfg, rebase, {}), (4, 1))
            self.assertEqual(self.own()["jobs"], 8 + 4, "reserved with the serial grant")
            with patch.object(budget.Lease, "_publish", side_effect=OSError("disk full")):
                self.assertEqual(repair_lookahead.plan(cfg, rebase, {}), (1, 1))
        self.assertEqual(repair_lookahead.plan(cfg, rebase, {}), (8, 1), "without a lease, as before")

    def test_a_fallback_keeps_the_others_narrow_while_its_compilers_drain(self):
        self.other(101, critical=True, jobs=32)
        (self.root / budget.FALLBACK_FILE).write_text(json.dumps({"until": time.time() + 600, "reason": "x"}))
        with self.lease(critical=False):
            self.assertEqual(budget.build_env(16), {"LEAN_NUM_THREADS": "8"})

    def test_a_failed_narrowing_is_retried(self):
        self.idle_others()
        with self.lease(critical=True) as lease:
            slots = Path(budget.build_env(16)[budget.SLOTS_VARIABLE])
            with patch.object(budget, "_write_json_text", side_effect=OSError("read-only")):
                lease.check(dict(TIGHT))
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "32")
            lease.check(dict(ROOMY))
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "16")

    def test_either_missing_memory_figure_ends_the_boost(self):
        self.idle_others()
        with self.lease(critical=True) as lease:
            slots = Path(budget.build_env(16)[budget.SLOTS_VARIABLE])
            for _ in range(budget.UNREAD_SAMPLES):
                lease.check({**ROOMY, "pressure10": None})
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "16")

    def test_the_watch_narrows_when_the_others_reservations_are_unknown(self):
        self.idle_others()
        with self.lease(critical=True) as lease:
            slots = Path(budget.build_env(16)[budget.SLOTS_VARIABLE])
            with patch.object(budget, "allocation", side_effect=OSError("no lock")):
                lease.check(dict(ROOMY))
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "16")

    def test_a_worker_that_cannot_publish_its_task_gives_its_lease_up(self):
        with patch.object(budget.Lease, "_publish", side_effect=OSError("disk full")), self.lease(critical=False):
            self.assertFalse((self.root / f"worker-{os.getpid()}.lock").exists())
            self.assertEqual(budget.build_env(16), {"LEAN_NUM_THREADS": "16"})

    def test_group_runners_take_the_tasks_share(self):
        self.other(101, critical=True, jobs=32)
        with self.lease(critical=False):
            env = budget.child_env({"PATH": "/usr/bin"})
        self.assertEqual(env[repair_sandbox.LEAN_JOBS_VARIABLE], "8")
        self.assertEqual(budget.child_env({"PATH": "/usr/bin"}), {"PATH": "/usr/bin"}, "no lease: unchanged")

    def test_beside_a_boost_the_serial_build_and_helpers_fit_what_is_left(self):
        from tauceti_queue import repair_lookahead

        self.other(101, critical=True, jobs=32)
        self.other(102, critical=False, jobs=8)
        cfg = SimpleNamespace(lookahead_helpers=16)
        rebase = SimpleNamespace(kind="rebase_conflict", extra={budget.EXTRA_KEY: task().extra[budget.EXTRA_KEY]})
        with self.lease(rebase, critical=False):
            self.assertEqual(repair_lookahead.plan(cfg, rebase, {}), (1, 1))
            self.assertEqual(self.own()["jobs"], 8 + 1)

    def test_a_worker_leaving_the_budget_narrows_a_running_boost(self):
        self.other(201, critical=False, jobs=0)
        self.other(202, critical=False, jobs=0)
        with self.lease(critical=True) as lease:
            slots = Path(budget.build_env(16)[budget.SLOTS_VARIABLE])
            (self.root / "worker-202.lock").unlink()
            lease.check(dict(ROOMY))
            self.assertEqual((slots / budget.LIMIT_FILE).read_text().strip(), "16")

    def test_an_unreserved_build_without_the_allocation_lock_leaves_the_budget(self):
        with self.lease(critical=False) as lease:
            with patch.object(budget, "allocation", side_effect=OSError("no lock")):
                self.assertEqual(budget.build_env(16), {"LEAN_NUM_THREADS": "16"})
            self.assertFalse((self.root / f"worker-{os.getpid()}.lock").exists())
            self.assertEqual(lease.jobs, 0)

    def test_the_agent_environment_takes_the_share(self):
        self.other(101, critical=True, jobs=32)
        root = Path(self.directory.name) / "agent"
        with self.lease(critical=False):
            changes = repair.isolation_env(root)
        self.assertEqual(changes[repair_sandbox.LEAN_JOBS_VARIABLE], "8")


class Wrapper(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.slots = Path(self.directory.name)
        for index in range(3):
            (self.slots / f"slot-{index}").touch()
        self.addCleanup(self.directory.cleanup)

    def take(self):
        """``take_slot`` as a fresh wrapper process would run it, without an inherited slot."""
        os.environ.pop(wrapper.SLOT_HELD_VARIABLE, None)
        return wrapper.take_slot()

    def test_no_slots_no_wait(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(wrapper.SLOTS_VARIABLE, None)
            self.assertIsNone(wrapper.take_slot())

    def test_a_lean_holds_a_slot_below_the_limit_and_waits_when_none_is_free(self):
        (self.slots / "limit").write_text("2\n")
        held = []
        with patch.dict(os.environ, {wrapper.SLOTS_VARIABLE: str(self.slots)}):
            held.append(self.take())
            held.append(self.take())
            self.assertTrue(all(isinstance(d, int) and os.get_inheritable(d) for d in held))

            def free(_seconds):
                os.close(held.pop(0))

            with patch.object(wrapper.time, "sleep", side_effect=free) as sleep:
                held.append(self.take())
            sleep.assert_called_once()
        for descriptor in held:
            os.close(descriptor)

    def test_a_lean_started_by_a_slot_holder_runs_under_its_slot(self):
        (self.slots / "limit").write_text("1\n")
        with patch.dict(os.environ, {wrapper.SLOTS_VARIABLE: str(self.slots)}):
            os.environ.pop(wrapper.SLOT_HELD_VARIABLE, None)
            held = self.take()
            self.assertEqual(os.environ[wrapper.SLOT_HELD_VARIABLE], "1")
            with patch.object(wrapper.time, "sleep", side_effect=AssertionError("nested Lean waited")):
                self.assertIsNone(wrapper.take_slot())
            os.environ.pop(wrapper.SLOT_HELD_VARIABLE, None)
        os.close(held)

    def test_a_lowered_limit_holds_new_leans_back(self):
        (self.slots / "limit").write_text("1\n")
        with patch.dict(os.environ, {wrapper.SLOTS_VARIABLE: str(self.slots)}):
            first = self.take()

            def raise_limit(_seconds):
                (self.slots / "limit").write_text("2\n")

            with patch.object(wrapper.time, "sleep", side_effect=raise_limit):
                second = self.take()
        self.assertNotEqual(first, second)
        os.close(first)
        os.close(second)

    def test_a_lock_error_other_than_contention_never_waits(self):
        (self.slots / "limit").write_text("2\n")
        with (
            patch.dict(os.environ, {wrapper.SLOTS_VARIABLE: str(self.slots)}),
            patch.object(wrapper.fcntl, "flock", side_effect=OSError(9, "bad file descriptor")),
            patch.object(wrapper.time, "sleep", side_effect=AssertionError("waited")),
        ):
            self.assertIsNone(self.take())

    def test_an_unreadable_limit_or_missing_slots_never_block(self):
        with patch.dict(os.environ, {wrapper.SLOTS_VARIABLE: str(self.slots / "missing")}):
            self.assertIsNone(wrapper.take_slot())
        (self.slots / "limit").write_text("two\n")
        with patch.dict(os.environ, {wrapper.SLOTS_VARIABLE: str(self.slots)}):
            self.assertIsNone(wrapper.take_slot())

    def test_each_lean_of_a_boosted_build_gets_the_per_build_threads(self):
        env = {
            wrapper.SLOTS_VARIABLE: str(self.slots),
            wrapper.PROCESS_THREADS_VARIABLE: "16",
            "LEAN_NUM_THREADS": "32",
        }
        with patch.dict(os.environ, env):
            wrapper.process_threads()
            self.assertEqual(os.environ["LEAN_NUM_THREADS"], "16")
        with patch.dict(os.environ, {"LEAN_NUM_THREADS": "16", wrapper.PROCESS_THREADS_VARIABLE: "4"}):
            os.environ.pop(wrapper.SLOTS_VARIABLE, None)
            wrapper.process_threads()
            self.assertEqual(os.environ["LEAN_NUM_THREADS"], "16")

    def test_the_wrapper_and_the_worker_agree_on_the_variables(self):
        self.assertEqual(wrapper.SLOTS_VARIABLE, budget.SLOTS_VARIABLE)
        self.assertEqual(wrapper.SLOTS_VARIABLE, repair_sandbox.LEAN_SLOTS_VARIABLE)
        self.assertEqual(wrapper.PROCESS_THREADS_VARIABLE, budget.PROCESS_THREADS_VARIABLE)


class Settings(unittest.TestCase):
    def test_a_renewal_carries_the_controllers_settings(self):
        response = server._renewal(5, 123.0, lambda: {"critical_jobs": 32, "host_jobs": 48})
        self.assertEqual(
            response, {"task_id": 5, "expires_at": 123.0, "lean_budget": {"critical_jobs": 32, "host_jobs": 48}}
        )
        self.assertEqual(server._renewal(5, 123.0), {"task_id": 5, "expires_at": 123.0})

        def broken():
            raise RuntimeError("store busy")

        with self.assertLogs("tauceti_queue.server", "ERROR"):
            self.assertEqual(server._renewal(5, 123.0, broken), {"task_id": 5, "expires_at": 123.0})

    def test_the_worker_applies_a_renewals_settings_to_its_task(self):
        client = repair_task.TaskClient("http://127.0.0.1:1", "token", "w")
        current = SimpleNamespace(task_id="7", claim_token="c", renew_after=15.0, extra={})
        payload = {"expires_at": time.time() + 900, "lean_budget": {"critical_jobs": 0, "host_jobs": 48}}
        with patch.object(client, "_post", return_value=(200, payload)), patch.object(client, "_require_task"):
            client.renew(current)
        self.assertEqual(budget.settings(current), (0, 48))

    def test_the_critical_tasks_are_the_heavy_check_locks_priority_tasks(self):
        def lease(kind, *diagnostics, **extra):
            return repair_task.lean_budget_lease(
                SimpleNamespace(kind=kind, extra=extra, task_id="1", diagnostics=list(diagnostics))
            )

        with patch.dict(os.environ, {budget.DIR_VARIABLE: "off"}):
            self.assertTrue(lease("prepare", pre_rebased={"source": "a"}, background=True).critical)
            self.assertTrue(lease("repair").critical, "the head's required repair")
            self.assertTrue(lease("rebase_conflict").critical, "the head's rebase")
            self.assertFalse(lease("prepare", background=True).critical, "on the batch's own base")
            self.assertFalse(lease("pre_rebase", background=True).critical)
            self.assertFalse(lease("rebase_conflict", background=True).critical, "an open batch's rebase")
            self.assertFalse(lease("repair", background=True).critical, "an evicted batch's retained repair")
            for kind in ("parallel_check", "admission_predictions"):
                self.assertFalse(lease("repair", {"kind": kind, "proactive": True}).critical, "beside staging")
            self.assertIsNone(lease("repair").root)


if __name__ == "__main__":
    unittest.main()
